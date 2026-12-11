"""聊天框模型选择（loadn_webui/model_picker.py + GET /sessions/{sid}/models）验收。

- 端点解析：claude 内核 ANTHROPIC_*（进程环境 > settings）；loadn 内核与
  provider_config 同序（config.json > LOADN_* env > settings）——密钥只进请求头
- 清单抓取：Anthropic 形态 /v1/models（双鉴权头 + 分页 hasMore/has_more）、
  OpenAI 兼容 /models（base 不带 /v1 时换 /v1 重试）；非对话模型/坏 id 过滤
- 降级与缓存：失败不外抛（reason 不含响应体/密钥）、失败短缓存、成功长缓存
- 归并：档位模型按具体模型归并（多档同模型一行）、网关同名模型去重、自然序倒排
- 生效值：显式覆盖（别名也解析）> profile > 引擎默认；规划轮/子代理透明化
- 路由：响应不含密钥；详情带 model_now；选中值=params.model（整体替换语义）
"""
from __future__ import annotations

import json
import os
import types
from pathlib import Path

import httpx
import pytest

from loadn import model_tiers as mt
from loadn_webui import model_picker as mp
from loadn_webui.config import CONFIG

_ALL_VARS = ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
             "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
             "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_MODEL",
             "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_BASE_URL",
             "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
             "LOADN_PROVIDER", "LOADN_BASE_URL", "LOADN_API_KEY", "LOADN_MODEL",
             "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
_KEY = "uk77"      # 不足 10 字符：不撞 gitleaks generic-api-key（CI secrets job 扫全历史）


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "loadn_home"))
    for v in _ALL_VARS:
        monkeypatch.delenv(v, raising=False)
    mt.reset_cache()
    mp.reset_cache()
    # 网关上游凭证在 egress_proxy 里有模块级缓存——每个用例从 settings 重读
    from loadn_webui.security import egress_proxy
    monkeypatch.setattr(egress_proxy, "_UPSTREAM", None)
    # 测试服务的 lifespan 会把出口代理实际端口回写进全局 CONFIG（同进程之后的所有
    # 用例都看得到——单跑本文件时是 0、全量时非 0）。本文件的用例逐个显式声明
    # 「网关开/关」，不吃这份泄漏态
    monkeypatch.setattr(CONFIG.security, "egress_proxy_port", 0)
    yield
    mt.reset_cache()
    mp.reset_cache()


def _gw(monkeypatch, handler, base="https://gw.example/api/anthropic"):
    """把 claude 内核指到 MockTransport 上的假网关。"""
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", _KEY)
    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(handler))


def _tiers(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(f"ANTHROPIC_DEFAULT_{k.upper()}_MODEL", v)


# ---------------------------------------------------------------- 端点解析
def test_engine_endpoint_precedence(monkeypatch, tmp_path):
    d = tmp_path / "home" / ".claude"
    d.mkdir()
    (d / "settings.json").write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": "https://s.example/api",
        "ANTHROPIC_AUTH_TOKEN": "s-key",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "s-model"}}), encoding="utf-8")
    mt.reset_cache()
    ep = mp.engine_endpoint("claude")
    assert ep == {"provider": "anthropic", "base_url": "https://s.example/api",
                  "api_key": "s-key", "model": ""}
    # 进程环境 > settings
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://e.example/api")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "e-key")
    ep = mp.engine_endpoint("claude")
    assert (ep["base_url"], ep["api_key"]) == ("https://e.example/api", "e-key")
    # loadn 内核：settings 的模型 → LOADN_* 环境变量 → 自有 config.json
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN")
    ep = mp.engine_endpoint("loadn")
    assert (ep["provider"], ep["model"]) == ("anthropic", "s-model")
    monkeypatch.setenv("LOADN_PROVIDER", "OpenAI")
    monkeypatch.setenv("LOADN_BASE_URL", "https://o.example/v1")
    monkeypatch.setenv("LOADN_API_KEY", "o-key")
    monkeypatch.setenv("LOADN_MODEL", "o-model")
    ep = mp.engine_endpoint("loadn")
    assert (ep["provider"], ep["base_url"], ep["api_key"], ep["model"]) == \
        ("openai", "https://o.example/v1", "o-key", "o-model")
    home = Path(os.environ["LOADN_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps({
        "provider": "openai", "base_url": "https://c.example/v1",
        "api_key": "c-key", "model": "c-model"}), encoding="utf-8")
    ep = mp.engine_endpoint("loadn")
    assert (ep["base_url"], ep["api_key"], ep["model"]) == \
        ("https://c.example/v1", "c-key", "c-model")
    # 坏 config.json 按无（不炸）
    (home / "config.json").write_text("{not json", encoding="utf-8")
    assert mp.engine_endpoint("loadn")["model"] == "o-model"

    # config.yaml engines.loadn（spawn 时经 build_env 注入引擎 env）高于进程继承的 LOADN_*
    monkeypatch.setattr(CONFIG.engines.loadn, "provider", "openai")
    monkeypatch.setattr(CONFIG.engines.loadn, "base_url", "https://y.example/v1")
    monkeypatch.setattr(CONFIG.engines.loadn, "api_key", "y-key")
    ep = mp.engine_endpoint("loadn")
    assert (ep["provider"], ep["base_url"], ep["api_key"]) == \
        ("openai", "https://y.example/v1", "y-key")
    # 出口网关开启：引擎只认虚拟网关域，真上游 = 网关从 settings env 读的那份
    # （守护进程自己的 ANTHROPIC_* 环境变量到不了上游）
    monkeypatch.setattr(CONFIG.security, "egress_proxy_port", 18080)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://daemon-env.example/api")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "daemon-env-key")
    assert mp.engine_endpoint("claude")["base_url"] == "https://s.example/api"
    assert mp.engine_endpoint("claude")["api_key"] == "s-key"
    for k in ("provider", "base_url", "api_key"):
        monkeypatch.setattr(CONFIG.engines.loadn, k, None)
    monkeypatch.delenv("LOADN_BASE_URL")
    monkeypatch.delenv("LOADN_API_KEY")
    ep = mp.engine_endpoint("loadn")             # loadn 内核的 settings 层同理
    assert (ep["base_url"], ep["api_key"]) == ("https://s.example/api", "s-key")
    # 网关关闭：进程环境 > settings（引擎经 spawn 白名单继承宿主 ANTHROPIC_*）
    monkeypatch.setattr(CONFIG.security, "egress_proxy_port", 0)
    ep = mp.engine_endpoint("claude")
    assert (ep["base_url"], ep["api_key"]) == \
        ("https://daemon-env.example/api", "daemon-env-key")


# ---------------------------------------------------------------- 清单抓取
async def test_fetch_anthropic_pages_headers_and_filters(monkeypatch):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["x-api-key"] == _KEY
        assert request.headers["authorization"] == f"Bearer {_KEY}"
        assert request.headers["anthropic-version"] == "2023-06-01"
        if request.url.params.get("after_id") == "glm-5.4":
            return httpx.Response(200, json={
                "data": [{"id": "glm-5.3-flash", "display_name": "GLM-5.3-Flash"},
                         {"id": "x" * 101}], "hasMore": False})
        return httpx.Response(200, json={
            "data": [{"id": "glm-5.4", "display_name": "GLM-5.4"},
                     {"id": "text-embedding-3-small"},
                     {"id": "bad id"}, {"id": "glm-5.4"}, 42],
            "hasMore": True, "lastId": "glm-5.4"})

    _gw(monkeypatch, handler)
    d = await mp.list_endpoint_models("claude")
    assert d["ok"] is True and d["host"] == "gw.example" and d["cached"] is False
    assert d["models"] == [{"id": "glm-5.4", "name": "GLM-5.4"},
                           {"id": "glm-5.3-flash", "name": "GLM-5.3-Flash"}]
    assert len(calls) == 2
    assert str(calls[0].url) == "https://gw.example/api/anthropic/v1/models?limit=1000"
    assert calls[1].url.path == "/api/anthropic/v1/models"


async def test_fetch_openai_form_tries_v1_when_base_lacks_it(monkeypatch):
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert request.headers["authorization"] == f"Bearer {_KEY}"
        assert "x-api-key" not in request.headers          # OpenAI 形态不带
        if request.url.path == "/models":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json={"object": "list", "data": [
            {"id": "deepseek-chat"}, {"id": "whisper-1"}]})

    monkeypatch.setenv("LOADN_PROVIDER", "openai")
    monkeypatch.setenv("LOADN_BASE_URL", "https://o.example")
    monkeypatch.setenv("LOADN_API_KEY", _KEY)
    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(handler))
    d = await mp.list_endpoint_models("loadn")
    assert d["ok"] is True and d["models"] == [{"id": "deepseek-chat", "name": ""}]
    assert paths == ["/models", "/v1/models"]

    # base 已带 /v1：只打一次；404 即失败（不再叠 /v1）
    paths.clear()
    monkeypatch.setenv("LOADN_BASE_URL", "https://o.example/v1")

    def gone(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(404, json={"error": "not found"})

    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(gone))
    mp.reset_cache()
    d = await mp.list_endpoint_models("loadn")
    assert d["ok"] is False and d["reason"] == "端点不提供模型清单（HTTP 404）"
    assert paths == ["/v1/models"]


async def test_list_failure_degrades_cached_and_never_leaks_key(monkeypatch):
    n = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(401, json={"error": f"bad key {_KEY}"})

    _gw(monkeypatch, handler)
    d1 = await mp.list_endpoint_models("claude")
    assert d1["ok"] is False and d1["reason"] == "鉴权失败（HTTP 401）"
    assert d1["models"] == [] and d1["cached"] is False
    d2 = await mp.list_endpoint_models("claude")            # 失败短缓存
    assert d2["cached"] is True and n["calls"] == 1
    assert _KEY not in json.dumps([d1, d2], ensure_ascii=False)   # 响应体也不外泄
    assert "bad key" not in d1["reason"]

    # 缓存到期 → 重试并成功；成功后长缓存
    n["calls"] = 0

    def ok_handler(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(200, json={"data": [{"id": "m-1"}]})

    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(ok_handler))
    ckey = next(iter(mp._cache))
    mp._cache[ckey] = (0.0, mp._cache[ckey][1])
    d3 = await mp.list_endpoint_models("claude")
    assert d3["ok"] is True and d3["models"] == [{"id": "m-1", "name": ""}]
    d4 = await mp.list_endpoint_models("claude")
    assert d4["cached"] is True and n["calls"] == 1

    # 超时/连接失败/非 JSON：各给一句人读原因
    for exc, why in ((httpx.ReadTimeout("t"), "超时"),
                     (httpx.ConnectError("c"), "连接失败")):
        mp.reset_cache()
        def _raise(request: httpx.Request, _e=exc) -> httpx.Response:
            raise _e
        monkeypatch.setattr(mp, "_transport", httpx.MockTransport(_raise))
        d = await mp.list_endpoint_models("claude")
        assert d["ok"] is False and d["reason"] == why
    mp.reset_cache()
    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(200, text="<html>not json</html>")))
    d = await mp.list_endpoint_models("claude")
    assert d["ok"] is False and d["reason"] == "响应不是合法 JSON"


async def test_list_skips_network_when_unconfigured_or_fake(monkeypatch):
    def boom(request: httpx.Request) -> httpx.Response:
        raise AssertionError("未配置端点不应发起请求")

    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(boom))
    d = await mp.list_endpoint_models("claude")
    assert d["ok"] is False and d["reason"] == "未配置模型端点或密钥"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gw.example/api")   # 有 base 无密钥
    d = await mp.list_endpoint_models("claude")
    assert d["reason"] == "未配置模型端点或密钥"          # 同样不打
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", _KEY)
    monkeypatch.setenv("LOADN_PROVIDER", "fake")
    d = await mp.list_endpoint_models("loadn")
    assert d["ok"] is False and d["reason"] == "fake 引擎无模型清单"


# ---------------------------------------------------------------- 归并
async def test_catalog_merges_tiers_with_endpoint_list(monkeypatch):
    _tiers(monkeypatch, opus="glm-5.4[1m]", sonnet="glm-5.4[1m]", haiku="glm-5.3-flash")
    _gw(monkeypatch, lambda req: httpx.Response(200, json={"data": [
        {"id": "glm-4.5"}, {"id": "glm-4.6"}, {"id": "glm-5-turbo"},
        {"id": "glm-5.3-flashx", "display_name": "GLM-5.3-FlashX"},
        {"id": "glm-5.3-flash", "display_name": "GLM-5.3-Flash"},
        {"id": "glm-5.4", "display_name": "GLM-5.4"},
        {"id": "glm-5.3", "display_name": "GLM-5.3（稳定版）"}]}))
    items, info = await mp.catalog("claude")
    assert items == [
        {"value": "glm-5.4[1m]", "label": "glm-5.4[1m]", "kind": "tier",
         "model": "glm-5.4[1m]", "desc": "档位模型（opus · sonnet）"},
        {"value": "glm-5.3-flash", "label": "glm-5.3-flash", "kind": "tier",
         "model": "glm-5.3-flash", "desc": "档位模型（haiku）"},
        {"value": "glm-5.3-flashx", "label": "glm-5.3-flashx", "kind": "endpoint",
         "model": "glm-5.3-flashx", "desc": ""},
        {"value": "glm-5.3", "label": "glm-5.3", "kind": "endpoint",
         "model": "glm-5.3", "desc": "GLM-5.3（稳定版）"},
        {"value": "glm-5-turbo", "label": "glm-5-turbo", "kind": "endpoint",
         "model": "glm-5-turbo", "desc": ""},
        {"value": "glm-4.6", "label": "glm-4.6", "kind": "endpoint",
         "model": "glm-4.6", "desc": ""},
        {"value": "glm-4.5", "label": "glm-4.5", "kind": "endpoint",
         "model": "glm-4.5", "desc": ""},
    ]                                   # glm-5.4 并入档位行 glm-5.4[1m]；自然序倒排
    assert info == {"ok": True, "host": "gw.example", "provider": "anthropic",
                    "reason": "", "cached": False, "count": 7}


async def test_catalog_degrades_to_tiers_when_listing_fails(monkeypatch):
    _tiers(monkeypatch, sonnet="glm-5.4[1m]")
    _gw(monkeypatch, lambda req: httpx.Response(500))
    items, info = await mp.catalog("claude")
    assert [i["value"] for i in items] == ["glm-5.4[1m]"]
    assert info["ok"] is False and info["reason"] == "HTTP 500"
    assert info["host"] == "gw.example"


# ---------------------------------------------------------------- 边界与常量（突变存活补刀）
async def test_pagination_caps_and_page_size(monkeypatch):
    """分页参数与封顶：每页 limit=1000、after_id 续页；网关永远说「还有」时最多 _MAX_PAGES 页。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": [{"id": f"m-{len(calls)}"}],
                                           "has_more": True, "last_id": f"m-{len(calls)}"})

    _gw(monkeypatch, handler)
    d = await mp.list_endpoint_models("claude")
    assert d["ok"] is True and len(calls) == mp._MAX_PAGES == 5
    assert calls[0].url.params["limit"] == "1000" and "after_id" not in calls[0].url.params
    assert calls[1].url.params["after_id"] == "m-1" and calls[1].url.params["limit"] == "1000"


async def test_items_capped_at_max(monkeypatch):
    """异常网关一页回 501 条 → 只收 _MAX_ITEMS 条（防把菜单撑爆）。"""
    _gw(monkeypatch, lambda req: httpx.Response(200, json={
        "data": [{"id": f"m-{i:04d}"} for i in range(501)]}))
    d = await mp.list_endpoint_models("claude")
    assert len(d["models"]) == mp._MAX_ITEMS == 500
    assert d["models"][-1]["id"] == "m-0499"


async def test_reason_phrases_for_common_statuses(monkeypatch):
    _gw(monkeypatch, lambda req: httpx.Response(403))
    assert (await mp.list_endpoint_models("claude"))["reason"] == "无权限（HTTP 403）"
    mp.reset_cache()
    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(429)))
    assert (await mp.list_endpoint_models("claude"))["reason"] == "限流（HTTP 429）"
    mp.reset_cache()
    monkeypatch.setattr(mp, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(503)))
    assert (await mp.list_endpoint_models("claude"))["reason"] == "HTTP 503"


async def test_settings_proxy_is_passed_to_client(monkeypatch, tmp_path):
    """settings env 里的 HTTPS_PROXY 要带给 httpx（出海方案下引擎走它，清单请求也得走
    同一个代理才到得了网关）；没配则不传 proxy。"""
    d = tmp_path / "home" / ".claude"
    d.mkdir()
    (d / "settings.json").write_text(json.dumps({"env": {}}, ensure_ascii=False), encoding="utf-8")
    mt.reset_cache()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gw.example/api/anthropic")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", _KEY)
    monkeypatch.setattr(mp, "_transport", None)          # 走真实客户端构造路径
    seen: dict = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"id": "m-1"}]}

    class _Client:
        def __init__(self, **kw):
            seen.update(kw)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None, params=None):
            seen["url"] = url
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    assert (await mp.list_endpoint_models("claude"))["ok"] is True
    assert "proxy" not in seen and seen["timeout"] == mp._TIMEOUT_S
    assert seen["url"] == "https://gw.example/api/anthropic/v1/models"

    (d / "settings.json").write_text(
        json.dumps({"env": {"https_proxy": "http://127.0.0.1:7897"}}), encoding="utf-8")
    mt.reset_cache()
    mp.reset_cache()                                      # 成功结果有 10 分钟缓存
    seen.clear()
    assert (await mp.list_endpoint_models("claude"))["ok"] is True
    assert seen["proxy"] == "http://127.0.0.1:7897"


async def test_anthropic_base_already_ends_with_v1(monkeypatch):
    """base 自带 /v1（部分代理的写法）：拼成 /v1/models，不叠成 /v1/v1/models。"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "m-1"}]})

    _gw(monkeypatch, handler, base="https://gw.example/v1")
    d = await mp.list_endpoint_models("claude")
    assert d["ok"] is True
    assert seen == ["https://gw.example/v1/models?limit=1000"]


async def test_natural_order_multidigit_versions(monkeypatch):
    """自然序：glm-5.10 排在 glm-5.9 前（字符串序会排反）。"""
    _gw(monkeypatch, lambda req: httpx.Response(200, json={"data": [
        {"id": "abc-2"}, {"id": "glm-5.9"}, {"id": "abc-11"}, {"id": "glm-5.10"}]}))
    items, _ = await mp.catalog("claude")
    assert [i["value"] for i in items] == ["glm-5.10", "glm-5.9", "abc-11", "abc-2"]


# ---------------------------------------------------------------- 生效值
def _sess(**kw) -> dict:
    return {"engine": None, "engine_override": None, "params_json": None, **kw}


def _prof(model=None):
    return types.SimpleNamespace(model=model)


def test_current_explicit_alias_literal_profile_and_default(monkeypatch):
    _tiers(monkeypatch, opus="glm-5.4[1m]", sonnet="glm-5.4[1m]", haiku="glm-5.3-flash")
    monkeypatch.setattr(CONFIG.claude, "model", None)
    monkeypatch.setattr(CONFIG.engines.claude, "model", None)

    c = mp.current(_sess(engine="claude"), _prof())
    assert c["explicit"] is None and c["source"] == "claude"     # 内核默认≡sonnet 档
    assert c["model"] == "glm-5.4[1m]" and c["default"] == {
        "model": "glm-5.4[1m]", "source": "claude", "note": ""}

    c = mp.current(_sess(engine="claude", params_json='{"model": "haiku"}'), _prof())
    assert (c["explicit"], c["model"], c["source"]) == ("haiku", "glm-5.3-flash", "session")
    assert c["default"]["model"] == "glm-5.4[1m]"                # 清掉覆盖会回到它

    c = mp.current(_sess(engine="claude", params_json='{"model": "gpt-x"}'), _prof())
    assert (c["explicit"], c["model"]) == ("gpt-x", "gpt-x")     # 具体名原样

    c = mp.current(_sess(engine="claude"), _prof("opus"))
    # profile 的模型不算「会话指定」（跟随默认行仍选中）；生效值按 profile 解析
    assert (c["explicit"], c["model"], c["source"]) == (None, "glm-5.4[1m]", "profile")

    # 引擎默认（config）：引擎配置 > 内核自选
    monkeypatch.setattr(CONFIG.claude, "model", "cfg-model")
    c = mp.current(_sess(engine="claude"), _prof())
    assert (c["model"], c["source"]) == ("cfg-model", "engine")

    # 引擎解析：会话覆盖 > 会话默认 > 平台默认
    monkeypatch.setattr(CONFIG.claude, "model", None)
    assert mp.current(_sess(engine="loadn", engine_override="claude"), _prof())["engine"] \
        == "claude"
    assert mp.current(_sess(engine="loadn"), _prof())["engine"] == "loadn"


def test_current_unknown_default_reports_reason(monkeypatch, tmp_path):
    """默认模型说不清时不臆造：Claude Code 顶层 model 是未映射档位 → 用其内置默认，
    平台如实给原因；loadn 未配默认模型同理。"""
    d = tmp_path / "home" / ".claude"
    d.mkdir()
    (d / "settings.json").write_text(
        json.dumps({"model": "fable", "env": {}}), encoding="utf-8")
    mt.reset_cache()
    monkeypatch.setattr(CONFIG.claude, "model", None)
    monkeypatch.setattr(CONFIG.engines.claude, "model", None)
    monkeypatch.setattr(CONFIG.engines.loadn, "model", None)
    c = mp.current(_sess(engine="claude"), _prof())
    assert (c["model"], c["source"], c["explicit"]) == (None, None, None)
    assert c["default"]["model"] is None and "fable" in c["default"]["note"]
    # 显式选一个 → 不再依赖说不清的默认
    c = mp.current(_sess(engine="claude", params_json='{"model": "glm-5.4"}'), _prof())
    assert (c["model"], c["source"]) == ("glm-5.4", "session")
    c = mp.current(_sess(engine="loadn"), _prof())
    assert c["model"] is None and "未配置默认模型" in c["default"]["note"]


def test_current_plan_and_subagent_transparency(monkeypatch):
    _tiers(monkeypatch, opus="glm-5.4[1m]", sonnet="glm-5.3-flash")
    monkeypatch.setattr(CONFIG.claude, "model", None)
    monkeypatch.setattr(CONFIG.engines.claude, "model", None)
    monkeypatch.setattr(CONFIG.plan, "model_tier", "strong")
    c = mp.current(_sess(engine="claude", params_json='{"model": "sonnet"}'), _prof())
    assert c["plan_model"] == "glm-5.3-flash"    # 显式选模也管规划轮（与下发同源）
    assert c["subagent_model"] is None           # 未配 → 跟随主模型
    c = mp.current(_sess(engine="claude"), _prof())
    assert c["plan_model"] == "glm-5.4[1m]"      # 未显式选模：规划轮走 strong 档
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "glm-5.3-flash")
    mt.reset_cache()
    assert mp.current(_sess(engine="claude"), _prof())["subagent_model"] == "glm-5.3-flash"


# ---------------------------------------------------------------- 路由
async def test_route_models_and_detail_model_now(client, monkeypatch):
    _tiers(monkeypatch, sonnet="glm-5.4[1m]", haiku="glm-5.3-flash")
    _gw(monkeypatch, lambda req: httpx.Response(200, json={"data": [
        {"id": "glm-5.4"}, {"id": "glm-4.6"}]}))
    # 测试服务开着出口网关时端点取 settings 层（网关注入的上游凭证）——环境变量与
    # settings 两处给同一份，网关开/关两形态都指向 MockTransport 上的假网关
    sd = Path(os.environ["HOME"]) / ".claude"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "settings.json").write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
        "ANTHROPIC_AUTH_TOKEN": _KEY}}), encoding="utf-8")
    mt.reset_cache()
    sid = (await client.post("/api/sessions", json={"title": "模型胶囊"})
           ).json()["session"]["id"]

    r = await client.get(f"/api/sessions/{sid}/models")
    assert r.status_code == 200
    d = r.json()
    assert set(d) == {"engine", "current", "items", "endpoint"}
    assert d["current"]["explicit"] is None
    assert [i["value"] for i in d["items"]] == ["glm-5.4[1m]", "glm-5.3-flash", "glm-4.6"]
    assert _KEY not in r.text

    det = (await client.get(f"/api/sessions/{sid}")).json()
    assert det["model_now"]["explicit"] is None and det["model_now"]["model"]

    # 选模型 = 会话级覆盖 params.model；其他覆盖键保留（整体替换语义由前端负责，
    # 这里验证的是后端原样落库 + model_now 跟随）
    r = await client.patch(f"/api/sessions/{sid}",
                           json={"params": {"effort": "high", "model": "glm-4.6"}})
    assert r.status_code == 200
    det = (await client.get(f"/api/sessions/{sid}")).json()
    mn = det["model_now"]
    assert (mn["explicit"], mn["model"], mn["source"]) == ("glm-4.6", "glm-4.6", "session")
    d = (await client.get(f"/api/sessions/{sid}/models")).json()
    assert d["current"]["model"] == "glm-4.6"
    assert d["current"]["default"]["model"] == "glm-5.4[1m]"

    assert (await client.get("/api/sessions/nope-sid/models")).status_code == 404
