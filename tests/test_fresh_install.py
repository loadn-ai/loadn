"""全新环境安装→配置→使用 开箱即对赌（v0.7.89；2026-12-08 python:3.12-slim 容器实证）。

实验定谳（按 README/init 模板走）：
- 按模板注释填 OpenAI 兼容端点（provider: openai_compat + /api/paas/v4）→ webui 没把
  provider 注入引擎 → Anthropic 协议打 /v1/messages 404；且 provider 错误处理对
  `{"error": "<str>"}`/非 JSON 体调 .get() → AttributeError 把真因盖掉；
- `r fetch` 的 CDP 兜底脚本路径硬编码 site-packages/scripts/ 在 pip 形态落空；
- 默认 sandbox: bwrap 而最小安装无 bwrap → 每次启动 WARNING；角色默认引用 7 个
  平台技能而技能库为空 → 每次建会话 7 条 WARNING；
- 新会话 API 回 engine=claude（列默认历史值）直到首条消息才切 loadn；
- 钩子拦截 curl 白名单外域名只说「不在白名单」不说怎么走。
"""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from loadn_webui.config import CONFIG


# ------------------------------------------------------------ ① provider 注入
def test_loadn_spec_injects_provider_base_url_key(monkeypatch):
    """config.yaml engines.loadn 的 provider/base_url/api_key 三件都要进引擎 env——
    模板推荐的 `provider: openai_compat` 写了必须生效。"""
    from loadn_webui.engines.loadn import LoadnSpec
    e = CONFIG.engines.loadn
    monkeypatch.setattr(e, "provider", "openai_compat")
    monkeypatch.setattr(e, "base_url", "https://open.bigmodel.cn/api/paas/v4")
    monkeypatch.setattr(e, "api_key", "k-1")
    env = LoadnSpec().build_env()
    assert env["LOADN_PROVIDER"] == "openai_compat"
    assert env["LOADN_BASE_URL"] == "https://open.bigmodel.cn/api/paas/v4"
    assert env["LOADN_API_KEY"] == "k-1"


def test_loadn_spec_no_provider_key_when_unset(monkeypatch):
    from loadn_webui.engines.loadn import LoadnSpec
    monkeypatch.setattr(CONFIG.engines.loadn, "provider", None)
    assert "LOADN_PROVIDER" not in LoadnSpec().build_env()


# ------------------------------------------------------------ ② provider 错误不被掩盖
def _resp(status: int, body: bytes) -> httpx.Response:
    req = httpx.Request("POST", "https://x.test/api/paas/v4/v1/messages")
    return httpx.Response(status, content=body, request=req)


def test_anthropic_status_error_str_error_body():
    """`{"error":"Not Found"}`（裸字符串）→ 不抛 AttributeError，文本含原因与 404 提示。"""
    from loadn.providers.anthropic import _status_error
    exc = _status_error(_resp(404, b'{"error":"Not Found"}'), b'{"error":"Not Found"}')
    assert "HTTP 404" in str(exc) and "Not Found" in str(exc)
    assert "provider" in str(exc) and "openai_compat" in str(exc)


def test_anthropic_status_error_non_json_body():
    from loadn.providers.anthropic import _status_error
    exc = _status_error(_resp(404, b"<html>404 page</html>"), b"<html>404 page</html>")
    assert "404 page" in str(exc)


def test_anthropic_status_error_dict_body_unchanged():
    from loadn.providers.anthropic import _status_error
    exc = _status_error(_resp(400, b'{"error":{"message":"bad request"}}'),
                        b'{"error":{"message":"bad request"}}')
    assert "HTTP 400: bad request" in str(exc) and "provider" not in str(exc)


def test_openai_compat_status_error_hint_on_404():
    from loadn.providers.openai_compat import _status_error
    exc = _status_error(_resp(404, b'{"error":"no route"}'), b'{"error":"no route"}')
    assert "no route" in str(exc) and "chat/completions" in str(exc)


# ------------------------------------------------------------ ③ CDP 兜底脚本路径（pip 形态）
def test_fetch_via_cdp_uses_fetch_script_path_and_sys_executable(monkeypatch, tmp_path):
    """子进程 argv[0]=sys.executable、argv[1]=_fetch_script_path()（wheel 内无执行位，
    路径不得硬编码 parent.parent.parent/scripts/）。"""
    import asyncio
    import sys

    from loadn_webui.integrations import resources as res
    from loadn_webui.workspace import _fetch_script_path
    captured: dict = {}

    class _P:
        returncode = 0

        async def communicate(self):
            return json.dumps({"ok": True, "title": "T"}).encode(), b""

    async def fake_exec(*argv, **kw):
        captured["argv"] = argv
        return _P()

    monkeypatch.setattr(res.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(res, "_res", lambda: type("R", (), {"cdp_url": "http://127.0.0.1:9222"})())
    monkeypatch.setattr(res, "_sec", lambda k: "")
    monkeypatch.setattr(res, "PATHS", {**res.PATHS, "root": tmp_path})
    html_out = tmp_path / "x.html"
    html_out.write_text("<html><body>" + "a" * 300 + "</body></html>")
    asyncio.run(res._fetch_via_cdp("https://example.com", wait=0.5, html_out=html_out))
    script = _fetch_script_path()
    assert script.exists(), "fetch_page.py 应随包存在（源码树或 wheel 内）"
    assert captured["argv"][0] == sys.executable
    assert captured["argv"][1] == str(script)


# ------------------------------------------------------------ ④ init 模板按环境/按参数
def test_init_sandbox_follows_bwrap_presence(tmp_path, monkeypatch):
    from loadn_webui import init_cmd
    real_which = init_cmd.shutil.which

    def which_no_bwrap(name, *a, **k):
        return None if name == "bwrap" else real_which(name, *a, **k)

    monkeypatch.setattr(init_cmd.shutil, "which", which_no_bwrap)
    assert init_cmd.cmd_init(str(tmp_path)) == 0
    cfg = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "sandbox: off" in cfg and "sandbox: bwrap" not in cfg.split("\n")[0]
    assert "sandbox: off" in cfg

    monkeypatch.setattr(init_cmd.shutil, "which", lambda name, *a, **k: "/usr/bin/bwrap")
    root2 = tmp_path / "d2"
    assert init_cmd.cmd_init(str(root2)) == 0
    assert "sandbox: bwrap" in (root2 / "config.yaml").read_text(encoding="utf-8")


def test_init_template_documents_both_endpoint_forms_and_egress(tmp_path):
    """模板：两种端点写法都在 engines.loadn 段内、provider 与协议匹配的说明、
    egress 白名单从 SecurityConfig 渲染（不手抄）、不引用 pip 用户拿不到的本地 example。"""
    from loadn_webui import init_cmd
    init_cmd.cmd_init(str(tmp_path))
    cfg = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "provider: openai_compat" in cfg and "provider: anthropic" in cfg
    assert "/api/paas/v4" in cfg and "/api/anthropic" in cfg
    assert "egress_allow:" in cfg
    for d in init_cmd._default_egress_allow():
        assert f"- {d}" in cfg, d
    assert "见 config.yaml.example" not in cfg
    assert "github.com/loadn-ai/loadn/blob/main/config.yaml.example" in cfg


@pytest.mark.parametrize("base_url, want", [
    ("https://open.bigmodel.cn/api/anthropic", "anthropic"),
    ("https://open.bigmodel.cn/api/paas/v4", "openai_compat"),
    ("https://api.deepseek.com/v1", "openai_compat"),
    ("", "openai_compat"),
])
def test_guess_provider(base_url, want):
    from loadn_webui.init_cmd import guess_provider
    assert guess_provider(base_url) == want


def test_init_params_render_provider_line(tmp_path):
    from loadn_webui import init_cmd
    rc = init_cmd.cmd_init(str(tmp_path), base_url="https://api.deepseek.com/v1",
                           api_key="sk-x", model="deepseek-chat")
    assert rc == 0
    cfg = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "provider: openai_compat" in cfg and "api_key: sk-x" in cfg
    assert "model: deepseek-chat" in cfg and "base_url: https://api.deepseek.com/v1" in cfg
    assert "# provider: anthropic" not in cfg, "实值替换后不再留注释写法"
    # 显式 --provider 优先
    root2 = tmp_path / "d2"
    init_cmd.cmd_init(str(root2), base_url="https://h/api/paas/v4", api_key="k", provider="anthropic")
    assert "provider: anthropic" in (root2 / "config.yaml").read_text(encoding="utf-8")


def test_init_engine_block_is_loadable_yaml(tmp_path):
    """渲染结果必须是合法 YAML 且 engines.loadn 段落对（init 参数形态）。"""
    import yaml

    from loadn_webui import init_cmd
    init_cmd.cmd_init(str(tmp_path), base_url="https://open.bigmodel.cn/api/paas/v4",
                      api_key="k", model="glm-4.6")
    d = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert d["engines"]["default"] == "loadn"
    assert d["engines"]["loadn"] == {"provider": "openai_compat", "model": "glm-4.6",
                                     "base_url": "https://open.bigmodel.cn/api/paas/v4",
                                     "api_key": "k"}
    assert isinstance(d["security"]["egress_allow"], list) and "open.bigmodel.cn" in d["security"]["egress_allow"]


# ------------------------------------------------------------ ⑤ 技能挂载噪音
def test_mount_unknown_skills_is_one_info_not_warnings(tmp_path, caplog):
    from loadn_webui import skills as skills_mod
    monkey_home = tmp_path / "ws"
    monkey_home.mkdir()
    with caplog.at_level(logging.INFO, logger="loadn_webui.skills"):
        mounted = skills_mod.mount(monkey_home, ["doc-export", "file-parse", "web-hands-on"])
    assert mounted == []
    warns = [r for r in caplog.records if r.levelno >= logging.WARNING and "未知 skill" in r.getMessage()]
    assert not warns, [r.getMessage() for r in warns]
    infos = [r for r in caplog.records if "未知 skill" in r.getMessage()]
    assert len(infos) == 1 and "doc-export" in infos[0].getMessage()


# ------------------------------------------------------------ ⑥ 新会话 engine 列=配置默认
def test_create_session_writes_configured_default_engine():
    """新会话 sessions.engine 写配置默认（此前落列默认 'claude'——API/UI 在首条消息前
    显示的是假引擎，首条消息才「引擎切换 claude → loadn」）。"""
    from loadn_webui import db as db_mod
    from loadn_webui import profile as profile_mod
    from loadn_webui import workspace as ws_mod
    prof = profile_mod.get("assistant") or profile_mod.auto_match("hi")
    sid, _ = ws_mod.create_session("fresh-engine-test", prof, [], None)
    with db_mod.conn() as c:
        row = db_mod.get_session(c, sid)
    assert row["engine"] == CONFIG.engines.default   # init 模板 default: loadn；测试树无 config=claude


def test_create_session_session_id_follows_engine_domain(monkeypatch):
    """engine 列写真引擎后会话 id 占位必须跟引擎 id 域走（CI 450e691 四 job 同一例红）：
    uuid 域（claude/loadn）fresh `--session-id` 用的就是建会话时的 uuid；"any" 域
    （opencode ses_… 引擎自建）写空串——此前一律写 uuid4，opencode 会话不再经
    _align_engine 清占位，fast-fail 无 result 路径把假 id 留在 sessions/turns 行。"""
    import dataclasses
    import uuid as uuid_mod

    from loadn_webui import db as db_mod
    from loadn_webui import profile as profile_mod
    from loadn_webui import workspace as ws_mod
    base = profile_mod.get("assistant") or profile_mod.auto_match("hi")

    monkeypatch.setattr(CONFIG.engines, "default", "opencode")
    sid, _ = ws_mod.create_session("fresh-any-domain", base, [], None)
    with db_mod.conn() as c:
        row = db_mod.get_session(c, sid)
    assert row["engine"] == "opencode"
    assert row["session_fresh"] == 1
    assert row["claude_session_id"] == ""          # any 域：空串起步，引擎自建 ses_…

    monkeypatch.setattr(CONFIG.engines, "default", "loadn")
    sid2, _ = ws_mod.create_session("fresh-uuid-domain", base, [], None)
    with db_mod.conn() as c:
        row2 = db_mod.get_session(c, sid2)
    assert row2["engine"] == "loadn"
    assert uuid_mod.UUID(row2["claude_session_id"]).version == 4   # uuid 域：真 --session-id

    monkeypatch.setattr(CONFIG.engines, "default", "claude")
    sid3, _ = ws_mod.create_session("fresh-bogus-engine", dataclasses.replace(base, engine="nope"), [], None)
    with db_mod.conn() as c:
        row3 = db_mod.get_session(c, sid3)
    assert row3["engine"] == "claude"               # 未知名与 engines.resolve 同口径回落 claude
    assert uuid_mod.UUID(row3["claude_session_id"]).version == 4


def test_create_session_engine_follows_profile_engine(monkeypatch):
    """profile.engine > config 默认（与 _run_turn 的 resolve 口径一致）：角色指定引擎时
    首条消息前 engine 列就是该引擎，而非配置默认。"""
    import dataclasses

    from loadn_webui import db as db_mod
    from loadn_webui import profile as profile_mod
    from loadn_webui import workspace as ws_mod
    monkeypatch.setattr(CONFIG.engines, "default", "claude")
    base = profile_mod.get("assistant") or profile_mod.auto_match("hi")
    sid, _ = ws_mod.create_session("fresh-profile-engine", dataclasses.replace(base, engine="opencode"), [], None)
    with db_mod.conn() as c:
        row = db_mod.get_session(c, sid)
    assert row["engine"] == "opencode"
    assert row["claude_session_id"] == ""


# ------------------------------------------------------------ ⑦ 拦截文案给路标
def test_policy_block_message_points_to_fetch_channel(tmp_path, monkeypatch):
    from loadn_webui.security import policy as pol
    monkeypatch.setattr(CONFIG.security, "egress_mode", "enforce")
    monkeypatch.setattr(CONFIG.security, "egress_allow", ["open.bigmodel.cn"])
    monkeypatch.chdir(tmp_path)
    d = pol.check_command("curl -s https://not-allowed.example.org/x", source="hook")
    assert d.action == pol.ACTION_BLOCK
    assert "r fetch" in d.reason and "egress_allow" in d.reason


def test_egress_hint_covers_not_listed_domain(monkeypatch):
    from loadn_webui.integrations import resources as res
    monkeypatch.setattr(CONFIG.security, "egress_mode", "enforce")
    monkeypatch.setattr(CONFIG.security, "egress_allow", ["open.bigmodel.cn"])
    assert "curl 直连" in res._egress_hint("https://open.bigmodel.cn/x")
    h = res._egress_hint("https://example.com/x")
    assert "egress_allow" in h and "enforce" in h
    monkeypatch.setattr(CONFIG.security, "egress_mode", "warn")
    assert res._egress_hint("https://example.com/x") == ""


# ------------------------------------------------------------ ⑧ 远程访问 403 给路标
def test_forbidden_host_response_has_hint():
    """按 IP/域名远程访问（Host 不在白名单）的 403 必须说明加 extra_hosts——
    此前只有 {"error":"forbidden host"}，用户以为服务没起来。"""
    import asyncio

    from loadn_webui.api.app import host_guard_middleware

    class _Req:
        headers = {"host": "10.0.0.5:18792"}

    async def _call_next(_r):
        raise AssertionError("不应放行")

    resp = asyncio.run(host_guard_middleware(_Req(), _call_next))
    assert resp.status_code == 403
    body = json.loads(resp.body)
    assert body["error"] == "forbidden host"
    assert "extra_hosts" in body["hint"] and "10.0.0.5" in body["hint"]


def test_init_template_mentions_extra_hosts_for_remote(tmp_path):
    from loadn_webui import init_cmd
    init_cmd.cmd_init(str(tmp_path))
    cfg = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "extra_hosts" in cfg and "forbidden host" in cfg
