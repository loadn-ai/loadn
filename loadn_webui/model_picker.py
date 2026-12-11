"""聊天框模型选择（2026-12 用户需求：模型切换直接放聊天窗口，可选「支持的模型」）。

给 Composer 的模型胶囊供数：某会话**当前内核下可选的模型** + **下一轮实际会下发
哪个**。选中值写会话级覆盖 params.model（属性面板同一字段；下一轮生效）。

候选来源（去重归并，档位在前）：
1. 档位模型：loadn.model_tiers 解析 flagship/strong/main/fast 档得到的**具体模型**。
   同一具体模型被多个档指向 → 归并成一行（desc 列出档位别名）。
2. 端点模型清单：问当前内核会打的模型网关——Anthropic 形态 GET /v1/models、
   OpenAI 兼容 GET /models。网关说有就是有；失败/不支持 → 只给档位模型
   （降级不报错，reason 说明）。成功缓存 10 分钟，失败缓存 1 分钟。

安全边界：
- 端点与密钥来自本机配置（进程环境 / ~/.claude/settings.json env /
  $LOADN_HOME/config.json），**不由请求参数决定**——URL 路径固定、不吃用户输入，
  无 SSRF 面；
- 密钥只进请求头：不落盘、不打日志、不进响应（缓存键只存 SHA-256 指纹）；
- 平台不 import 引擎内部模块（架构铁律）——loadn 内核的端点解析在此按
  loadn.providers.provider_config 的同序**复刻**；auth.json 凭据库不复刻
  （只靠它的部署列表会 401 → 自动降级为仅档位模型，引擎本身不受影响）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from urllib.parse import urlsplit

from loadn import model_tiers

from .util import get_logger

log = get_logger(__name__)

_TTL_OK_S = 600.0        # 成功缓存 10 分钟（网关上新模型最迟 10 分钟可见）
_TTL_FAIL_S = 60.0       # 失败短缓存：网关抖动/密钥轮换后 1 分钟内自愈
_TIMEOUT_S = 6.0         # 单页请求超时（胶囊展开在等，不能久）
_MAX_PAGES = 5           # Anthropic 形态分页上限（limit=1000/页）
_MAX_ITEMS = 500         # 清单条数封顶（防异常网关把菜单撑爆）
_MAX_ID_LEN = 100        # 与 params.validate 的 model 长度上限一致
_TIER_ORDER = ("flagship", "strong", "main", "fast")        # 展示序：强 → 快
_TIER_ALIAS = {"flagship": "fable", "strong": "opus", "main": "sonnet", "fast": "haiku"}
_ANTHROPIC_VERSION = "2023-06-01"
# 非对话模型（OpenAI 兼容网关常把 embedding/语音/图像模型一并列出）
_NON_CHAT_RE = re.compile(
    r"embed|whisper|tts|dall-?e|rerank|moderation|speech|transcri|realtime|"
    r"image|video|sora|veo|imagen|cogview|cogvideo|cogspeech|vidu|voice|asr|ocr|audio",
    re.I)

_cache: dict[tuple, tuple[float, dict]] = {}
_transport = None        # httpx.AsyncBaseTransport；测试注入 MockTransport


def reset_cache() -> None:
    """测试用：清模型清单缓存。"""
    _cache.clear()


# ---------------------------------------------------------------- 端点解析
def _own_config() -> dict:
    """$LOADN_HOME/config.json（坏文件按无）。"""
    from loadn import loadn_home  # 顶层函数，非引擎内部模块
    try:
        own = json.loads((loadn_home() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return own if isinstance(own, dict) else {}


def _gateway_active() -> bool:
    """出口代理开启时，引擎只认虚拟网关域（claude_runner 注入
    ANTHROPIC_BASE_URL=http://llm-gw.internal + dummy token），真上游与密钥由网关
    从 settings env 注入——清单得问同一个上游。"""
    from .config import CONFIG
    return bool(CONFIG.security.egress_proxy_port)


def _settings_layer() -> tuple[str, str]:
    """settings 层的 (base_url, key)。网关开启 = 网关会打的上游（单一真源：
    egress_proxy._upstream_creds）；关闭 = 进程环境 > settings env（引擎经
    spawn 白名单继承宿主的 ANTHROPIC_*）。"""
    if _gateway_active():
        from .security.egress_proxy import _upstream_creds
        return _upstream_creds()
    env = os.environ
    senv = model_tiers.claude_settings_env()
    base = (env.get("ANTHROPIC_BASE_URL") or senv.get("ANTHROPIC_BASE_URL") or "").strip()
    key = (env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")
           or senv.get("ANTHROPIC_AUTH_TOKEN") or senv.get("ANTHROPIC_API_KEY") or "").strip()
    return base, key


def engine_endpoint(engine: str) -> dict:
    """某内核会打的模型端点 {"provider","base_url","api_key","model"}。

    **含密钥**：调用方只许进请求头，不得落盘/打日志/进响应。

    claude 内核：协议恒为 Anthropic Messages；端点/密钥 = settings 层（见
    _settings_layer）。
    loadn 内核：与引擎 provider_config 同序——$LOADN_HOME/config.json >
    环境层（config.yaml engines.loadn 经 build_env 注入 > 进程继承的 LOADN_*）>
    settings 层。
    """
    from .config import CONFIG
    env = os.environ
    senv = model_tiers.claude_settings_env()
    base, key = _settings_layer()
    if engine != "loadn":
        return {"provider": "anthropic", "base_url": base, "api_key": key, "model": ""}

    spec = CONFIG.engines.loadn          # config.yaml engines.loadn（spawn 时注入引擎 env）
    provider = ((spec.provider or "").strip().lower()
                or (env.get("LOADN_PROVIDER") or "").strip().lower() or "anthropic")
    # provider_config 的默认模型：settings 的 sonnet 档/ANTHROPIC_MODEL → 环境层
    model = ((senv.get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "").strip()
             or (senv.get("ANTHROPIC_MODEL") or "").strip())
    for n in ("ANTHROPIC_MODEL", "LOADN_MODEL"):
        if (env.get(n) or "").strip():
            model = env[n].strip()
    if (spec.base_url or "").strip():
        base = spec.base_url.strip()
    elif (env.get("LOADN_BASE_URL") or "").strip():
        base = env["LOADN_BASE_URL"].strip()
    if (spec.api_key or "").strip():
        key = spec.api_key.strip()
    elif (env.get("LOADN_API_KEY") or "").strip():
        key = env["LOADN_API_KEY"].strip()
    own = _own_config()                  # 自有 config.json：最高优先
    provider = str(own.get("provider") or provider)
    base = str(own.get("base_url") or base)
    key = str(own.get("api_key") or key)
    model = str(own.get("model") or model)
    return {"provider": provider.lower(), "base_url": base, "api_key": key,
            "model": model}


def _proxy_from_settings() -> str | None:
    """~/.claude/settings.json env 里的 HTTPS 代理（cc-plan 出海方案会给 Claude Code
    配；引擎走它，清单请求也走同一个才到得了同一网关）。进程环境代理由
    httpx trust_env 自理。"""
    senv = model_tiers.claude_settings_env()
    for n in ("HTTPS_PROXY", "https_proxy"):
        v = (senv.get(n) or "").strip()
        if v:
            return v
    return None


# ---------------------------------------------------------------- 清单抓取
def _clean_id(raw) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s or len(s) > _MAX_ID_LEN or any(ch.isspace() for ch in s) \
            or any(ord(ch) < 32 for ch in s) or _NON_CHAT_RE.search(s):
        return ""
    return s


def _parse_rows(data) -> list[dict]:
    """Anthropic / OpenAI 两种清单响应同形：{"data":[{"id","display_name"?}]}。"""
    rows = data.get("data") if isinstance(data, dict) else None
    out, seen = [], set()
    for m in rows if isinstance(rows, list) else []:
        mid = _clean_id(m.get("id") if isinstance(m, dict) else m)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        name = m.get("display_name") if isinstance(m, dict) else None
        out.append({"id": mid, "name": name.strip() if isinstance(name, str) else ""})
        if len(out) >= _MAX_ITEMS:
            break
    return out


def _reason(e: BaseException) -> str:
    """失败原因（人读，**不含 URL/响应体/密钥**）。"""
    import httpx
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        return {401: "鉴权失败（HTTP 401）", 403: "无权限（HTTP 403）",
                404: "端点不提供模型清单（HTTP 404）",
                429: "限流（HTTP 429）"}.get(code, f"HTTP {code}")
    if isinstance(e, httpx.TimeoutException):
        return "超时"
    if isinstance(e, httpx.ConnectError):
        return "连接失败"
    if isinstance(e, httpx.ProxyError):
        return "代理失败"
    if isinstance(e, ValueError):            # json 解析失败
        return "响应不是合法 JSON"
    return type(e).__name__


async def _fetch(provider: str, ep: dict) -> list[dict]:
    import httpx

    base = ep["base_url"].rstrip("/")
    headers = {"Accept": "application/json", "User-Agent": "loadn-model-picker/1"}
    kw = {"timeout": _TIMEOUT_S}
    if _transport is not None:
        kw["transport"] = _transport
    elif (p := _proxy_from_settings()):
        kw["proxy"] = p
    async with httpx.AsyncClient(**kw) as cl:
        if provider in ("openai", "openai_compat", "openai-compatible"):
            headers["Authorization"] = f"Bearer {ep['api_key']}"
            urls = [f"{base}/models"] if base.endswith("/v1") \
                else [f"{base}/models", f"{base}/v1/models"]
            out: list[dict] = []
            for i, u in enumerate(urls):
                r = await cl.get(u, headers=headers)
                if r.status_code == 404 and i + 1 < len(urls):
                    continue                       # 不带 /v1 的 base 换带 /v1 再试
                r.raise_for_status()
                out = _parse_rows(r.json())
                break
            return out
        # Anthropic Messages 形态（两种鉴权头都带：官方认 x-api-key，部分网关只认 Bearer）
        headers.update({"x-api-key": ep["api_key"],
                        "Authorization": f"Bearer {ep['api_key']}",
                        "anthropic-version": _ANTHROPIC_VERSION})
        root = base[:-3] if base.endswith("/v1") else base
        params: dict = {"limit": 1000}
        out = []
        for _ in range(_MAX_PAGES):
            r = await cl.get(f"{root}/v1/models", headers=headers, params=params)
            r.raise_for_status()
            d = r.json()
            out.extend(_parse_rows(d))
            if not isinstance(d, dict):
                break
            more = d.get("has_more", d.get("hasMore"))     # 官方 snake / 网关 camel
            last = d.get("last_id", d.get("lastId"))
            if not more or not last or len(out) >= _MAX_ITEMS:
                break
            params = {"limit": 1000, "after_id": last}
        return out


async def list_endpoint_models(engine: str) -> dict:
    """→ {"ok","host","provider","reason","models":[{"id","name"}],"cached","age_s"}。

    永不抛（网络/鉴权/解析失败 → ok=False + reason），按端点+密钥指纹缓存。
    """
    ep = engine_endpoint(engine)
    host = ""
    if ep["base_url"]:
        host = urlsplit(ep["base_url"]).hostname or ""
    provider = ep["provider"]
    if provider == "fake":
        return {"ok": False, "host": host, "provider": provider,
                "reason": "fake 引擎无模型清单", "models": [], "cached": False}
    if not ep["base_url"] or not ep["api_key"]:
        return {"ok": False, "host": host, "provider": provider,
                "reason": "未配置模型端点或密钥", "models": [], "cached": False}

    fp = hashlib.sha256(ep["api_key"].encode()).hexdigest()[:12]
    ckey = (engine, provider, ep["base_url"], fp)
    hit = _cache.get(ckey)
    now = time.monotonic()
    if hit and hit[0] > now:
        return {**hit[1], "cached": True}

    try:
        models = await _fetch(provider, ep)
        out = {"ok": True, "host": host, "provider": provider, "reason": "",
               "models": models}
        _cache[ckey] = (now + _TTL_OK_S, out)
        log.info("模型清单（%s，%s）：%d 个", engine, host, len(models))
    except Exception as e:  # noqa: BLE001 —— 清单是增强面，任何失败都降级不外抛
        out = {"ok": False, "host": host, "provider": provider,
               "reason": _reason(e), "models": []}
        _cache[ckey] = (now + _TTL_FAIL_S, out)
        log.warning("模型清单（%s，%s）失败：%s", engine, host, out["reason"])
    return {**out, "cached": False}


# ---------------------------------------------------------------- 归并与生效值
def _nat_key(s: str) -> tuple:
    """自然序键（glm-5.10 > glm-5.9 > glm-5-flash）：数字段按数值比。"""
    return tuple((1, int(t), "") if t.isdigit() else (0, 0, t)
                 for t in re.split(r"(\d+)", s.lower()))


def _same_name(a: str, b: str) -> bool:
    norm = lambda x: re.sub(r"[\s\-_]", "", x.lower())   # noqa: E731
    return bool(a) and norm(a) == norm(b)


def tier_groups() -> list[tuple[str, list[str]]]:
    """档位 → [(具体模型, [指向它的档位别名…])]（未映射档跳过；按展示序）。"""
    groups: dict[str, list[str]] = {}
    for tier in _TIER_ORDER:
        m = model_tiers.resolve(tier).model
        if m:
            groups.setdefault(m, []).append(_TIER_ALIAS[tier])
    return list(groups.items())


async def catalog(engine: str) -> tuple[list[dict], dict]:
    """可选模型行 + 端点信息。行 = {"value","label","kind","model","desc"}：
    value=写进 params.model 的值；model=该行对应的具体模型。"""
    items: list[dict] = []
    seen: set[str] = set()
    tier_base: dict[str, str] = {}
    for concrete, aliases in tier_groups():
        if concrete.lower() in seen:
            continue
        seen.add(concrete.lower())
        tier_base[model_tiers.strip_variant(concrete).lower()] = concrete
        items.append({"value": concrete, "label": concrete, "kind": "tier",
                      "model": concrete, "desc": "档位模型（" + " · ".join(aliases) + "）"})
    lst = await list_endpoint_models(engine)
    rows = sorted(lst["models"], key=lambda r: _nat_key(r["id"]), reverse=True)
    for r in rows:
        b = model_tiers.strip_variant(r["id"]).lower()
        if b in tier_base or b in seen:
            continue                    # 网关的 glm-5.4 与档位的 glm-5.4[1m] 是同一个
        seen.add(b)
        items.append({"value": r["id"], "label": r["id"], "kind": "endpoint",
                      "model": r["id"],
                      "desc": r["name"] if not _same_name(r["name"], r["id"]) else ""})
    info = {k: lst[k] for k in ("ok", "host", "provider", "reason", "cached")}
    info["count"] = len(lst["models"])
    return items, info


def _engine_own_default(engine: str) -> tuple[str | None, str | None, str]:
    """引擎在「不带 --model」时会自己选哪个模型（展示用）→ (模型, 来源, 未知时的原因)。

    未知不臆造：如 Claude Code 顶层 model 是未映射的档位别名时，它用自家内置
    默认——平台说不清是哪个，如实给原因。"""
    if engine == "loadn":
        raw = engine_endpoint("loadn")["model"]
        m = model_tiers.apply_alias(raw) if raw else None
        if m:
            return m, "loadn", ""
        return None, None, "loadn 未配置默认模型，由引擎按自身规则选"
    um = model_tiers.claude_user_model().strip()
    m = model_tiers.claude_default_model().model
    if m:
        return m, "claude", ""
    if um:
        return None, None, f"Claude Code 顶层 model「{um}」未映射到具体模型，由其内置默认决定"
    return None, None, "档位未映射，由 Claude Code 内置默认决定"


def _resolve(engine: str, raw: str | None, plan_round: bool = False) -> str | None:
    """与下发同源：engine._turn_model（显式选模 > 规划轮档位 > 引擎默认；认别名）。"""
    from . import engine as engine_mod
    return engine_mod._turn_model(engine, raw, plan_round)


def current(sess: dict, prof) -> dict:
    """下一轮实际会下发的模型 + 来源。

    explicit=会话覆盖的原始值（别名或具体名）；无覆盖时 explicit=None、
    model=引擎默认链解析出的具体模型（source=profile/engine/claude/loadn；
    None=引擎内置默认，平台不替它猜）。default=清掉覆盖后会回到的模型。
    """
    from . import engines as engines_mod
    from . import params as params_mod
    engine = (sess.get("engine_override") or sess.get("engine")
              or engines_mod.default_engine())
    ov = params_mod.load(sess.get("params_json"))
    prof_model = (getattr(prof, "model", None) or "").strip() or None

    # 默认链：profile.model → 引擎默认（config）→ 内核自己会选的（展示用）
    m = _resolve(engine, prof_model)
    if m:
        dmodel, dsource, dnote = m, ("profile" if prof_model else "engine"), ""
    else:
        dmodel, dsource, dnote = _engine_own_default(engine)
    default = {"model": dmodel, "source": dsource, "note": dnote}

    explicit = str(ov["model"]).strip() if ov.get("model") else None
    if explicit:
        model, source = _resolve(engine, explicit) or explicit, "session"
    else:
        model, source = default["model"], default["source"]

    # 规划轮/子代理（透明化：显式选模也管规划轮；子代理走全局档位）
    plan_m = _resolve(engine, explicit or prof_model, True) or model
    sub_m = model_tiers.subagent_default().model
    return {"engine": engine, "explicit": explicit, "model": model, "source": source,
            "default": default, "plan_model": plan_m, "subagent_model": sub_m}


async def menu(sess: dict, prof) -> dict:
    """模型胶囊数据源：GET /api/sessions/{sid}/models 的响应体（不含密钥）。"""
    cur = current(sess, prof)
    items, info = await catalog(cur["engine"])
    return {"engine": cur["engine"], "current": cur, "items": items, "endpoint": info}
