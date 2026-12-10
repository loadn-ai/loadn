"""轻量模型通道：会话自动标题 / 自动续跑判定 / 子任务打标 / 技能中文简介 /
经验固化精判 / 产物摘要共用。

触发链路（自动标题）：engine.submit → kv 标记 title_auto:<sid> 仍存在 且 配置启用 →
后台任务生成 → 落库 + session_meta 事件（侧边栏即时刷新）。

通道参数由 channel() 单点解析（配置 titlegen 段）：
- model 是**具体模型名**（历史形态）：api_base + api_key（默认火山方舟 OpenAI 兼容）；
- model 是 **Claude Code 档位别名**（haiku/sonnet/opus/fable/fast…，2026-12 档位批）：
  模型 + 端点 + 密钥都跟该档——来源序与 Claude Code 一致（$LOADN_HOME/config.json
  tiers > 环境变量 > ~/.claude/settings.json，解析见 loadn/model_tiers.py）；协议按
  端点形态判（…/api/anthropic → Anthropic Messages；否则 OpenAI 兼容）。
  「跟 haiku 档」= 把 titlegen.model 设成 haiku，管理面一键可切、改回即回退。
- 未映射别名 / 缺端点密钥 → 通道不可用（available()=False），不把别名串发网关。

密钥只进请求头：Channel.key 不进 repr、不落日志、不进命令行。

优先级：用户显式标题 / 手动改名 > 自动标题（成功或手动改名后清标记，只生成一次）。
失败静默跳过（打日志），绝不阻塞 turn。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config import CONFIG
from ..util import get_logger

log = get_logger(__name__)

FLAG = "title_auto:{sid}"          # kv 标记：会话标题可被自动生成
_MAX_TITLE = 40                    # db 上限 80，展示留余量
ANTHROPIC_VERSION = "2023-06-01"

_SYSTEM = ("你为任务平台起标题。根据用户消息生成一个简短的中文标题：不超过14个字，"
           "概括任务主题；不要引号、书名号、句号或 emoji；直接输出标题本身，不要任何解释；"
           "消息是外语也输出中文标题。")


@dataclass(frozen=True)
class Channel:
    """一次解析出的通道参数。key 只许进请求头（repr 不带）。"""
    base: str                 # 端点根（不含 /chat/completions 与 /v1/messages）
    key: str = field(repr=False)
    model: str = ""           # 具体模型名（可带 [1m] 窗口变体标记）
    protocol: str = "openai"  # openai | anthropic
    source: str = "titlegen"  # titlegen | env:… | claude:env.… | config.json:tiers.…


def channel() -> Channel | None:
    """轻量模型通道参数；不可用返回 None（未启用/未配/别名未映射/缺端点密钥）。"""
    cfg = CONFIG.titlegen
    model = (cfg.model or "").strip()
    if not cfg.enabled or not model:
        return None
    proto = (getattr(cfg, "protocol", "") or "").strip().lower()
    if proto not in ("", "openai", "anthropic"):
        log.warning("titlegen.protocol=%r 不认识（openai|anthropic|留空自动），按自动处理", proto)
        proto = ""
    from loadn import model_tiers
    r = model_tiers.resolve(model)
    if r.source == "literal":
        if not (cfg.api_key and cfg.api_base):
            return None
        return Channel(cfg.api_base, cfg.api_key, model, proto or "openai", "titlegen")
    if r.model is None:
        return None                     # 未映射别名：不把 "haiku" 原样发网关
    base, key = model_tiers.endpoint_for(r)
    if base and key:
        # 档位来源自带端点（Claude Code 的 ANTHROPIC_BASE_URL/密钥）
        return Channel(base, key, r.model, proto or model_tiers.protocol_of(base), r.source)
    if cfg.api_base and cfg.api_key:    # 自有 tiers 段（只有模型、没端点）→ 用显式端点
        return Channel(cfg.api_base, cfg.api_key, r.model, proto or "openai", r.source)
    return None


def available() -> bool:
    """轻量模型通道是否可用（已启用且模型/端点/密钥齐，或档位别名已映射）。"""
    return channel() is not None


def describe() -> dict:
    """诊断视图（**不含密钥**）：管理面/`loadn-web models tiers` 用。"""
    cfg = CONFIG.titlegen
    ch = channel()
    return {"enabled": bool(cfg.enabled), "model": cfg.model,
            "protocol": getattr(cfg, "protocol", "") or "",
            "api_base": cfg.api_base, "api_key_set": bool(cfg.api_key),
            "available": ch is not None,
            "resolved": ({"model": ch.model, "protocol": ch.protocol, "source": ch.source}
                         if ch else None)}


def _api_model(name: str) -> str:
    """API 侧模型名：带 [1m] 这类窗口变体标记的剥掉（Claude Code 客户端标记，网关不认）。"""
    from loadn import model_tiers
    return model_tiers.strip_variant(name) if model_tiers.has_variant(name) else name


def _sanitize(raw: str) -> str:
    t = (raw or "").strip()
    t = re.sub(r'^[\s"“”‘’\'《》「」『』]+', "", t)
    t = re.sub(r'[\s"“”‘’\'《》「」『』。.，,；;！!？?]+$', "", t)
    t = re.sub(r"\s+", " ", t)
    return t[:_MAX_TITLE]


async def chat(system: str, user: str, *, max_tokens: int = 64,
               timeout: float = 20, temperature: float = 0.3) -> str:
    """轻量模型单轮对话——两种协议（OpenAI chat/completions、Anthropic Messages）。
    通道不可用抛 RuntimeError；HTTP 错误上抛由调用方决定降级。"""
    ch = channel()
    if ch is None:
        raise RuntimeError("轻量模型通道不可用：titlegen 未启用/未配模型，或档位别名"
                           "未映射、缺端点密钥")
    import httpx
    headers = {"content-type": "application/json"}
    if ch.protocol == "anthropic":
        base = ch.base.rstrip("/")
        if base.endswith("/v1/messages"):
            base = base[: -len("/v1/messages")]
        url = f"{base}/v1/messages"
        # 两种鉴权头都带：官方与 Z.AI 等网关对 x-api-key / Bearer 各认其一
        headers.update({"x-api-key": ch.key, "Authorization": f"Bearer {ch.key}",
                        "anthropic-version": ANTHROPIC_VERSION})
        payload = {"model": _api_model(ch.model), "max_tokens": max_tokens,
                   "temperature": temperature, "system": system,
                   "messages": [{"role": "user", "content": user}]}
    else:
        base = ch.base.rstrip("/").removesuffix("/chat/completions")
        url = f"{base}/chat/completions"
        headers["Authorization"] = f"Bearer {ch.key}"
        payload = {"model": _api_model(ch.model), "max_tokens": max_tokens,
                   "temperature": temperature,
                   "messages": [{"role": "system", "content": system},
                                {"role": "user", "content": user}]}
    async with httpx.AsyncClient(timeout=timeout) as cl:
        r = await cl.post(url, headers=headers, json=payload)
        r.raise_for_status()
        data = r.json()
    if ch.protocol == "anthropic":
        return str("".join(b.get("text") or "" for b in (data.get("content") or [])
                           if isinstance(b, dict) and b.get("type") == "text"))
    return str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")


async def _chat(system: str, user: str, max_tokens: int = 64) -> str:
    return await chat(system, user, max_tokens=max_tokens)


async def generate_title(text: str) -> str | None:
    """纯生成（通道不可用返回 None；接口失败记日志返回 None）。"""
    if not (available() and text.strip()):
        return None
    try:
        raw = await _chat(_SYSTEM, (text or "")[:2000])
    except Exception as e:  # noqa: BLE001 —— 标题失败不影响任务
        log.warning("自动标题生成失败: %s", e)
        return None
    return _sanitize(raw) or None


async def maybe_auto_title(sid: str, text: str) -> None:
    """标记仍在（未被手动改名/尚未成功过）才会写标题；成功后清标记。"""
    from .. import db as db_mod
    from ..engine import ENGINE

    title = await generate_title(text)
    if not title:
        return
    with db_mod.conn() as c:
        if db_mod.kv_get(c, FLAG.format(sid=sid)) is None:
            return                      # 期间已被手动改名或已生成过
        db_mod.kv_del(c, FLAG.format(sid=sid))
        db_mod.update_session(c, sid, title=title)
    ENGINE.publish(sid, "session_meta", {"title": title})
    log.info("自动标题 sid=%s → %s", sid, title)
