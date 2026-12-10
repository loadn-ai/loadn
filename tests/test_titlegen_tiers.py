"""轻量模型通道对应 Claude Code 档位（v0.7.90 档位批）验收。

- channel()：具体模型名（历史形态）与档位别名两种；未映射别名/缺端点密钥=不可用
- chat()：OpenAI chat/completions 与 Anthropic Messages 两种协议的请求形状与响应解析
  （httpx 打桩——零网络）；[1m] 变体标记发请求前剥掉
- 可用性判断单点 titlegen.available()：各消费点（子任务打标/技能简介/产物摘要/
  经验固化精判/自动标题）不再各自看 api_key
- settings：put_titlegen 接受 protocol/别名；get_settings 透出解析结果且不含密钥
"""
from __future__ import annotations

import json

import httpx
import pytest

from loadn import model_tiers as mt
from loadn_webui.config import CONFIG
from loadn_webui.integrations import titlegen

_TIER_VARS = ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
              "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_MODEL",
              "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_BASE_URL",
              "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "lh"))
    (tmp_path / "lh").mkdir()
    for v in _TIER_VARS:
        monkeypatch.delenv(v, raising=False)
    snap = {k: getattr(CONFIG.titlegen, k) for k in
            ("enabled", "api_base", "api_key", "model", "protocol")}
    for k in ("api_key",):
        monkeypatch.setattr(CONFIG.titlegen, k, "")
    monkeypatch.setattr(CONFIG.titlegen, "model", "doubao-seed-2-0-mini-260428")
    monkeypatch.setattr(CONFIG.titlegen, "protocol", "")
    mt.reset_cache()
    yield
    mt.reset_cache()
    for k, v in snap.items():
        setattr(CONFIG.titlegen, k, v)


def _claude_settings(tmp_path, env: dict):
    d = tmp_path / "home" / ".claude"
    d.mkdir(exist_ok=True)
    (d / "settings.json").write_text(json.dumps({"env": env}), encoding="utf-8")
    mt.reset_cache()


class _Resp:
    def __init__(self, payload: dict, status: int = 200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=httpx.Request("POST", "http://x"),
                response=httpx.Response(self.status_code, request=httpx.Request("POST", "http://x")))

    def json(self) -> dict:
        return self._payload


def _stub_httpx(monkeypatch, handler):
    """httpx.AsyncClient 打桩：记录 (url, headers, json)，返回 handler 给的响应。"""
    calls: list[dict] = []

    class _Client:
        def __init__(self, *a, **kw):
            self.timeout = kw.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append({"url": url, "headers": dict(headers or {}),
                          "json": json, "timeout": self.timeout})
            return handler(url, json)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return calls


# ---------------------------------------------------------------- channel()
def test_channel_literal_model_needs_explicit_key():
    monkey = pytest.MonkeyPatch()
    try:
        assert titlegen.available() is False                 # 无 key：历史形态不可用
        monkey.setattr(CONFIG.titlegen, "api_key", "ark-key")
        ch = titlegen.channel()
        assert ch is not None and ch.protocol == "openai" and ch.source == "titlegen"
        assert ch.base == CONFIG.titlegen.api_base and ch.model == "doubao-seed-2-0-mini-260428"
        assert "ark-key" not in repr(ch)                     # 密钥不进 repr
        d = titlegen.describe()
        assert d["available"] and "ark-key" not in json.dumps(d)
    finally:
        monkey.undo()


def test_channel_alias_follows_claude_tier(tmp_path):
    _claude_settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
                                "ANTHROPIC_AUTH_TOKEN": "tierkey1",
                                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4",
                                "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.4[1m]"})
    CONFIG.titlegen.model = "haiku"                          # 「跟 haiku 档」
    ch = titlegen.channel()
    assert ch is not None
    assert (ch.base, ch.model, ch.protocol) == \
        ("https://open.bigmodel.cn/api/anthropic", "glm-5.4", "anthropic")
    assert ch.source == "claude:env.ANTHROPIC_DEFAULT_HAIKU_MODEL"
    assert titlegen.available() is True
    r = titlegen.describe()["resolved"]
    assert r == {"model": "glm-5.4", "protocol": "anthropic",
                 "source": "claude:env.ANTHROPIC_DEFAULT_HAIKU_MODEL"}


def test_channel_alias_unmapped_or_keyless_is_unavailable(tmp_path):
    CONFIG.titlegen.model = "opus"                           # 档位未映射
    assert titlegen.channel() is None and titlegen.available() is False
    _claude_settings(tmp_path, {"ANTHROPIC_DEFAULT_OPUS_MODEL": "o-model"})   # 有模型无端点密钥
    assert titlegen.channel() is None
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(CONFIG.titlegen, "api_key", "k")       # 自有档位只有模型 → 用显式端点
        ch = titlegen.channel()
        assert ch is not None and ch.protocol == "openai" and ch.model == "o-model"
    finally:
        monkey.undo()


def test_channel_disabled_or_empty_model():
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(CONFIG.titlegen, "api_key", "k")
        assert titlegen.available() is True
        monkey.setattr(CONFIG.titlegen, "enabled", False)
        assert titlegen.available() is False
        monkey.setattr(CONFIG.titlegen, "enabled", True)
        monkey.setattr(CONFIG.titlegen, "model", "  ")
        assert titlegen.available() is False
    finally:
        monkey.undo()


# ---------------------------------------------------------------- chat() 两种协议
async def test_chat_anthropic_protocol(tmp_path, monkeypatch):
    _claude_settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
                                "ANTHROPIC_AUTH_TOKEN": "tierkey1",
                                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4[1m]"})
    CONFIG.titlegen.model = "fast"
    calls = _stub_httpx(monkeypatch, lambda url, body: _Resp(
        {"content": [{"type": "text", "text": "改备份脚本"}], "stop_reason": "end_turn"}))
    out = await titlegen.chat("系统", "用户消息", max_tokens=64, timeout=9)
    assert out == "改备份脚本"
    (c,) = calls
    assert c["url"] == "https://open.bigmodel.cn/api/anthropic/v1/messages"
    assert c["headers"]["x-api-key"] == "tierkey1"
    assert c["headers"]["Authorization"] == "Bearer tierkey1"
    assert c["headers"]["anthropic-version"] == "2023-06-01"
    assert c["json"]["model"] == "glm-5.4"                   # [1m] 发请求前剥掉
    assert c["json"]["system"] == "系统"
    assert c["json"]["messages"] == [{"role": "user", "content": "用户消息"}]
    assert c["json"]["max_tokens"] == 64 and c["timeout"] == 9


async def test_chat_openai_protocol_unchanged_shape(monkeypatch):
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(CONFIG.titlegen, "api_key", "ark-key")
        calls = _stub_httpx(monkeypatch, lambda url, body: _Resp(
            {"choices": [{"message": {"content": "标题"}}]}))
        out = await titlegen.chat("系统", "用户消息", max_tokens=32, temperature=0)
    finally:
        monkey.undo()
    assert out == "标题"
    (c,) = calls
    assert c["url"] == "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    assert c["headers"]["Authorization"] == "Bearer ark-key"
    assert "x-api-key" not in c["headers"]
    assert c["json"]["model"] == "doubao-seed-2-0-mini-260428"
    assert c["json"]["messages"][0] == {"role": "system", "content": "系统"}
    assert c["json"]["max_tokens"] == 32 and c["json"]["temperature"] == 0


async def test_chat_unavailable_raises_and_title_degrades(tmp_path, monkeypatch):
    CONFIG.titlegen.model = "haiku"                          # 未映射

    def _boom(url, body):                                    # 打桩在，但不该被调到
        raise AssertionError("通道不可用时不应发请求")
    calls = _stub_httpx(monkeypatch, _boom)
    with pytest.raises(RuntimeError):
        await titlegen.chat("s", "u")
    assert titlegen.available() is False
    assert await titlegen.generate_title("一段足够长的用户消息内容") is None   # 静默降级
    assert calls == []


async def test_chat_http_error_propagates(tmp_path, monkeypatch):
    _claude_settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
                                "ANTHROPIC_AUTH_TOKEN": "k",
                                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"})
    CONFIG.titlegen.model = "haiku"
    _stub_httpx(monkeypatch, lambda url, body: _Resp({"error": "x"}, status=429))
    with pytest.raises(httpx.HTTPStatusError):
        await titlegen.chat("s", "u")
    assert await titlegen.generate_title("一段足够长的用户消息内容") is None   # 失败静默


# ---------------------------------------------------------------- 消费点的可用性单点
async def test_consumers_gate_on_available_not_raw_key(tmp_path, monkeypatch):
    """别名模式下 titlegen.api_key 为空——消费点仍应工作（此前各自看 api_key 会误判未配置）。"""
    from loadn_webui import db as db_mod
    from loadn_webui.api.routes import consolidate as croute
    from loadn_webui.artifacts import ensure_summaries
    from loadn_webui.integrations import skill_zh, subtask
    monkeypatch.setattr(db_mod, "PATHS", {"root": tmp_path, "var": tmp_path / "var",
                                          "db": tmp_path / "var" / "loadn.db"})
    with db_mod.conn() as c:
        c.execute("INSERT INTO sessions(id, title) VALUES('s1','分类')")
        c.execute("INSERT INTO artifacts(session_id, path, kind, title, mtime) "
                  "VALUES('s1','artifacts/a.md','md','a.md',0)")
    _claude_settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
                                "ANTHROPIC_AUTH_TOKEN": "tierkey1",
                                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"})
    CONFIG.titlegen.model = "haiku"
    assert CONFIG.titlegen.api_key == ""                     # 历史口径下=「未配置」
    called: list = []

    async def _fake_chat(system, user, **kw):
        called.append(1)
        if str(user).startswith("用户消息："):                 # 经验固化精判的提示形状
            return '{"verdict":"teach","rule":"先看日志","reusable":true}'
        return "[]"

    monkeypatch.setattr(titlegen, "chat", _fake_chat)
    monkeypatch.setattr(titlegen, "_chat", _fake_chat)
    text = "帮我把备份脚本改成每天三点上传并保留七天"
    assert await subtask._decide("s1", text) == (None, [])     # 子任务打标：过了可用性门
    assert await skill_zh.translate_one("deploy", "Deploy the app") == "[]"   # 技能中文简介
    assert await ensure_summaries("s1") == 0                   # 产物摘要：过了门（空数组=0 行）
    adj = await croute._llm_adjudicate({"trigger": "以后先看日志", "body": "x"})
    assert adj == {"verdict": "teach", "rule": "先看日志"}     # 精判：api_key 为空也工作
    assert len(called) == 4
    # 关掉通道 → 全部静默跳过、零调用
    CONFIG.titlegen.enabled = False
    assert await subtask._decide("s1", text) == (None, [])
    assert await skill_zh.translate_one("deploy", "Deploy the app") is None
    assert await ensure_summaries("s1") == 0
    assert await croute._llm_adjudicate({"trigger": "t", "body": "x"}) is None
    assert len(called) == 4


def test_engine_title_gate_uses_available():
    """自动标题的点火门（engine.submit）不得再直接看 titlegen.api_key。"""
    import inspect

    from loadn_webui import engine
    src = inspect.getsource(engine.Engine.submit) if hasattr(engine, "Engine") \
        else inspect.getsource(engine)
    assert "CONFIG.titlegen.enabled and CONFIG.titlegen.api_key" not in src
    assert "_titlegen_mod.available()" in src


# ---------------------------------------------------------------- settings
def test_put_titlegen_accepts_alias_and_protocol(tmp_path, monkeypatch):
    from loadn_webui import settings_admin
    monkeypatch.setattr(settings_admin, "_conf_path", lambda: tmp_path / "config.yaml")
    out = settings_admin.put_titlegen({"model": "haiku", "protocol": "anthropic"})
    tg = out["titlegen"]
    assert tg["model"] == "haiku" and tg["protocol"] == "anthropic"
    assert tg["available"] is False and tg["resolved"] is None   # 未映射：如实显示不可用
    _claude_settings(tmp_path, {"ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
                                "ANTHROPIC_AUTH_TOKEN": "tierkey1",
                                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"})
    out = settings_admin.get_settings()
    tg = out["titlegen"]
    assert tg["available"] is True
    assert tg["resolved"]["model"] == "glm-5.4" and tg["resolved"]["protocol"] == "anthropic"
    assert "tierkey1" not in json.dumps(out, ensure_ascii=False)
    out = settings_admin.put_titlegen({"protocol": ""})          # 清回自动
    assert out["titlegen"]["protocol"] == ""
    import yaml
    assert yaml.safe_load((tmp_path / "config.yaml").read_text())["titlegen"]["protocol"] == ""
    with pytest.raises(ValueError):
        settings_admin.put_titlegen({"protocol": "grpc"})
    with pytest.raises(ValueError):
        settings_admin.put_titlegen({"model": "   "})


# ---------------------------------------------------------------- 诊断面（API + CLI）
async def test_models_tiers_route_has_no_secrets(client, tmp_path):
    """GET /api/models/tiers：档位表 + 轻量通道/规划轮解析结果，任何登录用户可读，不含密钥。"""
    d = tmp_path / "home" / ".claude"
    d.mkdir(parents=True)
    (d / "settings.json").write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": "https://gw.example/api/anthropic",
        "ANTHROPIC_AUTH_TOKEN": "tierkey1",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.4"}}), encoding="utf-8")
    mt.reset_cache()
    r = await client.get("/api/models/tiers")
    assert r.status_code == 200, r.text
    body = r.json()
    rows = {x["tier"]: x for x in body["tiers"]["tiers"]}
    assert rows["fast"]["model"] == "glm-5.4" and "strong" in rows and "subagent" in rows
    assert body["plan"]["model_tier"] == "strong" and "haiku" in body["plan"]["aliases"]
    assert "resolved" in body["titlegen"]
    assert "tierkey1" not in json.dumps(body, ensure_ascii=False)


def test_cli_models_tiers(capsys):
    """loadn-web models tiers：档位表 + 轻量通道 + 规划轮档位三段诊断。"""
    from loadn_webui.cli import main
    assert main(["models", "tiers"]) == 0
    out = capsys.readouterr().out
    assert "规划轮模型档" in out and "轻量模型通道" in out and "flagship" in out
