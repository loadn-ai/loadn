"""模型档位（tiers）单一真源：把「档位别名」解析成具体模型名。

Claude Code 用四个档位别名描述模型，每个别名可经环境变量指向第三方网关的模型 ID：

    ANTHROPIC_DEFAULT_FABLE_MODEL    旗舰档（fable）
    ANTHROPIC_DEFAULT_OPUS_MODEL     高强度档（opus）
    ANTHROPIC_DEFAULT_SONNET_MODEL   标准主模型档（sonnet；`default` 别名同义）
    ANTHROPIC_DEFAULT_HAIKU_MODEL    小快档（haiku；旧名 ANTHROPIC_SMALL_FAST_MODEL 同义）
    ANTHROPIC_MODEL                  未映射别名的一刀切兜底
    CLAUDE_CODE_SUBAGENT_MODEL       子代理（inherit=跟随主模型）

优先级（2026-12-11 用本机 claude CLI 实测，非推断）：**档位变量 > ANTHROPIC_MODEL >
内置默认**——`ANTHROPIC_MODEL=glm-5.3` 时，不带 --model 请求的是 glm-5.3（盖过
settings 顶层 model），`--model sonnet` 仍是档位变量里的 glm-5.4[1m]。settings.json
顶层 `"model"`（/model 选的档）是「没显式指定时的主模型」，别名或具体模型名均可。

loadn 的语义档位与别名一一对应：

    main      主对话      ↔ sonnet        strong  高强度  ↔ opus
    fast      轻量/后台    ↔ haiku        flagship 旗舰    ↔ fable
    subagent  子代理      ↔ CLAUDE_CODE_SUBAGENT_MODEL（inherit → main）

解析序（高 → 低）：$LOADN_HOME/config.json 的 `tiers` 段 > 进程环境变量 >
~/.claude/settings.json 的 env 块。未映射返回 None（不臆造内置模型 ID）。

本模块是引擎与 webui 的**共用件**：不得 import loadn 下任何引擎内部模块
（loadn.core/tools/providers/persistence/supervisor/cli/mcp——进程边界铁律，
tests/test_architecture.py 对赌）。只做字符串与 JSON 解析；密钥不进 Resolved/
table()（调用方要端点凭证须显式调 endpoint_for，且不得落盘/打日志）。
"""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

# Claude 档位别名 → 环境变量（元组内按优先级：新名 > 旧名）
_TIER_ENV: dict[str, tuple[str, ...]] = {
    "sonnet": ("ANTHROPIC_DEFAULT_SONNET_MODEL",),
    "opus": ("ANTHROPIC_DEFAULT_OPUS_MODEL",),
    "haiku": ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"),
    "fable": ("ANTHROPIC_DEFAULT_FABLE_MODEL",),
}
# loadn 语义档位 → Claude 别名
_SEMANTIC = {"main": "sonnet", "strong": "opus", "fast": "haiku", "flagship": "fable"}
_OVERRIDE_VAR = "ANTHROPIC_MODEL"
_SUBAGENT_VAR = "CLAUDE_CODE_SUBAGENT_MODEL"
ALIASES = frozenset({*_SEMANTIC, *_TIER_ENV, "subagent", "default", "inherit"})
TIERS = ("flagship", "strong", "main", "fast", "subagent")   # table() 展示序
_MAX_HOP = 4


@dataclass(frozen=True)
class Resolved:
    """一次别名解析的结果。model=None 表示未映射（source 说明原因）。

    source 形态：literal | config.json:tiers.<k> | env:<VAR> | claude:env.<VAR>
    | unmapped。chain 记录别名跳转链（如 subagent→inherit→main）。**不含密钥**。
    """
    model: str | None
    source: str
    requested: str
    chain: str = ""


def is_alias(name: str | None) -> bool:
    return bool(name) and (name or "").strip().lower() in ALIASES


def strip_variant(model: str | None) -> str:
    """API 侧模型名：剥掉 `[1m]` 这类客户端窗口变体标记（发请求前用）。"""
    return (model or "").split("[", 1)[0].strip() or (model or "")


def has_variant(model: str | None) -> bool:
    return "[" in (model or "") and (model or "").rstrip().endswith("]")


# ---------------------------------------------------------------- 来源读取
_settings_cache: tuple[str, int, int, dict] | None = None


def claude_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def claude_settings_env(path: Path | None = None) -> dict:
    """~/.claude/settings.json 的 env 块（path+mtime+size 缓存；读不到给空 dict）。

    缓存键带 mtime/size：cc-plan 之类工具切方案重写文件后下一次调用即见新值。
    """
    global _settings_cache
    p = path or claude_settings_path()
    try:
        st = p.stat()
    except OSError:
        return {}
    key = (str(p), st.st_mtime_ns, st.st_size)
    if _settings_cache is not None and _settings_cache[:3] == key:
        return _settings_cache[3]
    try:
        env = json.loads(p.read_text(encoding="utf-8")).get("env") or {}
    except (OSError, ValueError):
        env = {}
    env = dict(env) if isinstance(env, dict) else {}
    _settings_cache = (*key, env)
    return env


def claude_user_model(path: Path | None = None) -> str:
    """settings.json 顶层的 "model"（/model 选的档：别名或具体模型名）；无则空串。"""
    p = path or claude_settings_path()
    try:
        v = json.loads(p.read_text(encoding="utf-8")).get("model")
    except (OSError, ValueError, AttributeError):
        return ""
    return str(v).strip() if v is not None else ""


def reset_cache() -> None:
    """测试用：清 settings 缓存。"""
    global _settings_cache
    _settings_cache = None


def own_tiers() -> dict:
    """$LOADN_HOME/config.json 的 tiers 段（自有覆盖，最高优先；坏文件按无）。"""
    try:
        from loadn import loadn_home  # 顶层函数，非引擎内部模块
        own = json.loads((loadn_home() / "config.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 配置坏不炸解析
        return {}
    t = own.get("tiers") if isinstance(own, dict) else None
    return dict(t) if isinstance(t, dict) else {}


# ---------------------------------------------------------------- 解析
def resolve(name: str | None, *, env: Mapping[str, str] | None = None,
            settings_env: Mapping[str, str] | None = None,
            own: Mapping[str, str] | None = None, _depth: int = 0) -> Resolved:
    """别名 → 具体模型名。具体模型名原样返回（保留 [1m] 后缀）。

    未映射：model=None、source=unmapped（调用方自行回落，不臆造内置模型 ID）。
    """
    raw = (name or "").strip()
    if not raw:
        return Resolved(None, "literal:empty", raw)
    key = raw.lower()
    if key not in ALIASES:
        return Resolved(raw, "literal", raw)
    if _depth > _MAX_HOP:
        return Resolved(None, "unmapped:别名循环", raw)
    env = os.environ if env is None else env
    senv = claude_settings_env() if settings_env is None else settings_env
    own = own_tiers() if own is None else own
    kw = dict(env=env, settings_env=senv, own=own, _depth=_depth + 1)

    # 1) 自有 config.json tiers（语义名或别名名都可作键；值可再是别名）
    for k in (key, _SEMANTIC.get(key, key)):
        v = (own.get(k) or "").strip() if isinstance(own, Mapping) else ""
        if v:
            if v.lower() in ALIASES:
                r = resolve(v, **kw)
                if r.model:
                    return replace(r, requested=raw, chain=f"{key}→{r.requested}")
                continue                 # 自有值指向未映射别名 → 落到下层来源
            return Resolved(v, f"config.json:tiers.{k}", raw)

    # 2) 子代理：专用来源（config.json tiers.subagent 已在第 1 步查过）；
    #    无 / inherit → 跟随主模型（展示用；引擎侧消费走 subagent_default）
    if key == "subagent":
        r = _subagent_var(env=env, senv=senv, kw=kw)
        if r is not None:
            return replace(r, requested=raw)
        m = resolve("main", **kw)
        return replace(m, requested=raw, chain=f"subagent→inherit→{m.chain or 'main'}")
    if key == "inherit":
        r = resolve("main", **kw)
        return replace(r, requested=raw, chain=f"inherit→{r.chain or 'main'}")

    # 3) 档位变量：进程环境 > ~/.claude/settings.json env（default ≡ sonnet）
    target = "sonnet" if key == "default" else _SEMANTIC.get(key, key)
    for scope, get in (("env:", env.get), ("claude:env.", senv.get)):
        for var in _TIER_ENV[target]:
            v = (get(var) or "").strip()
            if v:
                if v.lower() in ALIASES:
                    r = resolve(v, **kw)
                    if r.model:
                        return replace(r, requested=raw, chain=f"{key}→{r.requested}")
                    continue
                return Resolved(v, f"{scope}{var}", raw)

    # 4) ANTHROPIC_MODEL 兜底（实测：档位变量 > ANTHROPIC_MODEL > 内置）
    for scope, get in (("env:", env.get), ("claude:env.", senv.get)):
        v = (get(_OVERRIDE_VAR) or "").strip()
        if v:
            return Resolved(v, f"{scope}{_OVERRIDE_VAR}", raw)
    return Resolved(None, "unmapped", raw)


def resolve_model(name: str | None, **kw) -> str | None:
    """便捷口：只要具体模型名（未映射 → None）。"""
    return resolve(name, **kw).model


def _subagent_var(*, env: Mapping[str, str], senv: Mapping[str, str],
                  kw: dict) -> Resolved | None:
    """CLAUDE_CODE_SUBAGENT_MODEL（进程环境 > ~/.claude/settings.json env）；无 → None。

    值为 `inherit` 时跳过当前来源看下一来源（两处都没具体值 → None，由调用方回落
    主模型）；指向未映射别名同样落到下一来源——与档位变量的处理同构。
    """
    for scope, get in (("env:", env.get), ("claude:env.", senv.get)):
        v = (get(_SUBAGENT_VAR) or "").strip()
        if not v or v.lower() == "inherit":
            continue
        if v.lower() in ALIASES:
            r = resolve(v, **kw)
            if r.model:
                return replace(r, chain=f"subagent→{r.requested}")
            continue
        return Resolved(v, f"{scope}{_SUBAGENT_VAR}", "subagent")
    return None


def subagent_default(*, env: Mapping[str, str] | None = None,
                     settings_env: Mapping[str, str] | None = None,
                     own: Mapping[str, str] | None = None) -> Resolved:
    """子代理**未写 model** 时的全局默认（对位 Claude Code 的 CLAUDE_CODE_SUBAGENT_MODEL）。

    来源序：$LOADN_HOME/config.json 的 tiers.subagent > CLAUDE_CODE_SUBAGENT_MODEL
    （进程环境 > ~/.claude/settings.json env）；值可为具体模型名或档位别名。
    未设 / `inherit` / 指向未映射别名 → model=None，**由调用方回落自己的主模型**
    （引擎主模型可能来自更高优先的自有 config，与本模块的 main 档未必一致，所以
    这里不替调用方回落 main——resolve("subagent") 的回落链只用于展示）。
    agent 定义显式 `model: inherit` 不走这里：那是「=主模型」，与 Claude Code 一致。
    """
    env = os.environ if env is None else env
    senv = claude_settings_env() if settings_env is None else settings_env
    own = own_tiers() if own is None else own
    kw = dict(env=env, settings_env=senv, own=own)
    v = (own.get("subagent") or "").strip() if isinstance(own, Mapping) else ""
    if v and v.lower() != "inherit":
        if v.lower() in ALIASES:
            r = resolve(v, **kw)
            if r.model:
                return replace(r, chain=f"subagent→{r.requested}")
        else:
            return Resolved(v, "config.json:tiers.subagent", "subagent")
    r = _subagent_var(env=env, senv=senv, kw=kw)
    return r if r is not None else Resolved(None, "unmapped", "subagent")


def apply_alias(model: str | None, fallback: str | None = None) -> str | None:
    """给「可能是别名」的模型串用：别名且已映射 → 具体模型；否则 fallback（缺省原值）。

    未映射别名回落 fallback 而不是把 "haiku" 原样发给网关（那会 400 模型不存在）。
    """
    r = resolve(model)
    if r.source == "literal":
        return r.model
    return r.model or fallback


def claude_default_model(**kw) -> Resolved:
    """Claude Code「不带 --model」时会用哪个模型（复刻其选择逻辑，用于诊断对齐）：

    settings 顶层 model（别名→解析；具体模型名→原样）> default（≡sonnet 档）链。
    顶层是未映射别名时 Claude Code 用其内置模型——这里如实给 None。
    """
    m = claude_user_model().strip()
    if m:
        r = resolve(m, **kw)
        return replace(r, chain=f"settings.model({m})")
    return resolve("default", **kw)


def endpoint_for(r: Resolved, *, env: Mapping[str, str] | None = None,
                 settings_env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """解析结果所依附的端点与密钥 (base_url, api_key)——仅 env:/claude: 来源有值。

    取值序与 providers.provider_config 一致：进程环境变量 > ~/.claude/settings.json。
    **密钥**：调用方只许进请求头，不得落盘、打日志、进命令行。
    """
    if not (r.source.startswith("env:") or r.source.startswith("claude:")):
        return "", ""
    e = os.environ if env is None else env
    s = claude_settings_env() if settings_env is None else settings_env

    def _key(d: Mapping[str, str]) -> str:
        return (d.get("ANTHROPIC_AUTH_TOKEN") or d.get("ANTHROPIC_API_KEY") or "").strip()

    return ((e.get("ANTHROPIC_BASE_URL") or "").strip()
            or (s.get("ANTHROPIC_BASE_URL") or "").strip(),
            _key(e) or _key(s))


def protocol_of(base_url: str) -> str:
    """端点形态 → 协议：Anthropic Messages 形态（路径以 /anthropic 结尾）或 OpenAI 兼容。"""
    path = (base_url or "").rstrip("/").split("://", 1)[-1].split("/", 1)
    tail = ("/" + path[1]) if len(path) > 1 else ""
    return "anthropic" if tail.rstrip("/").endswith("/anthropic") else "openai"


# ---------------------------------------------------------------- 诊断
def table(**kw) -> dict:
    """档位表（诊断用；**不含密钥**）。"""
    rows = []
    for tier in TIERS:
        r = resolve(tier, **kw)
        rows.append({"tier": tier, "alias": {"main": "sonnet", "strong": "opus",
                                             "fast": "haiku", "flagship": "fable",
                                             "subagent": "CLAUDE_CODE_SUBAGENT_MODEL"}[tier],
                     "model": r.model, "source": r.source, "chain": r.chain})
    d = resolve("default", **kw)
    um = claude_user_model().strip()
    cr = (resolve(um, **kw) if um else None)
    override = ""
    for _scope, get in (("env", (kw.get("env") or os.environ).get),
                        ("claude:env", (kw.get("settings_env") or claude_settings_env()).get)):
        override = (get(_OVERRIDE_VAR) or "").strip()
        if override:
            break
    return {
        "tiers": rows,
        "default": {"model": d.model, "source": d.source},
        "claude_model": {
            "model": um,
            "resolved": (cr.model if cr else None),
            "note": ("" if not um or (cr and cr.model)
                     else "顶层 model 是未映射别名：Claude Code 会用其内置模型，"
                          "loadn 引擎不跟随（设对应 ANTHROPIC_DEFAULT_*_MODEL 可对齐）"),
        },
        "override": {"var": _OVERRIDE_VAR, "model": override},
        "settings": {"path": str(claude_settings_path()),
                     "present": claude_settings_path().exists()},
    }


def format_table(t: dict) -> str:
    """table() → 人读文本（CLI 输出）。"""
    lines = [f"Claude Code 设置：{t['settings']['path']}"
             + ("" if t["settings"]["present"] else "（不存在）")]
    for row in t["tiers"]:
        model = row["model"] or "（未映射）"
        chain = f"  链：{row['chain']}" if row["chain"] else ""
        lines.append(f"  {row['tier']:9s} {row['alias']:28s} → {model}"
                     f"   [{row['source']}{chain}]")
    cm = t["claude_model"]
    lines.append(f"  顶层 model：{cm['model'] or '（未设）'}"
                 + (f" → {cm['resolved']}" if cm["resolved"] else "")
                 + (f"  {cm['note']}" if cm["note"] else ""))
    if t["override"]["model"]:
        lines.append(f"  {t['override']['var']}：{t['override']['model']}（未映射别名的兜底）")
    return "\n".join(lines)
