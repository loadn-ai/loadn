"""upgrade 非空闲守卫（require-idle / 跳过等待可见性）。

背景（2026-10-10 用户实证）：升级重启对活跃 turn 两档影响——直跑档
KillMode=process 幸存+收养续跑；沙箱档 --die-with-parent 同死必被打断
（DB 历史 18 例 server_restart 中断）。--wait-idle 0 静默强切是主因。

对赌：
① --require-idle 有活跃 turn：preflight 后、DB 备份/资产重刷**之前**拒绝
   （零副作用退出）；
② --require-idle 空闲：放行到后续步骤（这里 mock 备份抛标记异常截断）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from loadn_webui import ops as ops_mod


def _patch_stubs(monkeypatch, *, active: list[dict]) -> None:
    monkeypatch.setattr(ops_mod, "_list_releases", lambda: ["v9.9.9"])
    monkeypatch.setattr(ops_mod, "_current_version", lambda: "v0.0.1")
    monkeypatch.setattr(ops_mod, "_preflight", lambda _p: [])
    monkeypatch.setattr(ops_mod, "_active_turns", lambda: active)


def test_require_idle_rejects_before_any_side_effect(monkeypatch, capsys):
    """>>> 有活跃 turn：EXIT_PRECONDITION 且未动 DB 备份/资产。"""
    _patch_stubs(monkeypatch, active=[{"id": 42, "session_id": "s-x"}])
    touched = []
    monkeypatch.setattr(ops_mod, "_backup_db",
                        lambda *a, **k: touched.append("backup") or Path("/tmp/x"))
    rc = ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True, require_idle=True)
    assert rc == ops_mod.EXIT_PRECONDITION
    assert not touched, "严格模式必须在 DB 备份之前拒绝（零副作用）"
    err = capsys.readouterr().err
    assert "42" in err and "--require-idle" in err


def test_require_idle_passes_when_idle(monkeypatch):
    """>>> 空闲：放行（用备份标记异常截断流程，证走到 [2/5]）。"""
    _patch_stubs(monkeypatch, active=[])

    class _Stop(Exception):
        pass

    monkeypatch.setattr(ops_mod, "_backup_db",
                        lambda *a, **k: (_ for _ in ()).throw(_Stop()))
    with pytest.raises(_Stop):
        ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True, require_idle=True)


def test_skip_wait_warns_on_active_turns(monkeypatch, capsys):
    """>>> --wait-idle 0 且活跃 turn：非 --yes 时 stderr 强警告（含中断语义）。"""
    _patch_stubs(monkeypatch, active=[{"id": 7, "session_id": "s-y"}])

    class _Stop(Exception):
        pass

    # 拦在 restart 之前（警告发生在 [3/5]，随后切指针——用换指针函数截断）
    monkeypatch.setattr(ops_mod, "_switch_current",
                        lambda *a, **k: (_ for _ in ()).throw(_Stop()))
    monkeypatch.setattr(ops_mod, "_backup_db", lambda *a, **k: Path("/tmp/x"))
    monkeypatch.setattr(ops_mod, "refresh_default_assets", lambda _p: 0)
    monkeypatch.setattr(ops_mod, "_refresh_session_settings", lambda: 0)
    monkeypatch.setattr(ops_mod, "_graceful_stop_active", lambda **k: [])
    with pytest.raises(_Stop):
        ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=False)
    err = capsys.readouterr().err
    assert "跳过等待" in err and "优雅停" in err, "跳过等待必须有 stop 优雅停语义警告"


def test_yes_skip_wait_also_warns(monkeypatch, capsys):
    """>>> --wait-idle 0 --yes 强切也打印警告（v0.7.51 教训：静默强切
    打断两个生产任务且被标 done 假完成——可见性不随 --yes 丢失）。"""
    _patch_stubs(monkeypatch, active=[{"id": 9, "session_id": "s-z"}])

    class _Stop(Exception):
        pass

    monkeypatch.setattr(ops_mod, "_switch_current",
                        lambda *a, **k: (_ for _ in ()).throw(_Stop()))
    monkeypatch.setattr(ops_mod, "_backup_db", lambda *a, **k: Path("/tmp/x"))
    monkeypatch.setattr(ops_mod, "refresh_default_assets", lambda _p: 0)
    monkeypatch.setattr(ops_mod, "_refresh_session_settings", lambda: 0)
    monkeypatch.setattr(ops_mod, "_graceful_stop_active", lambda **k: [])
    with pytest.raises(_Stop):
        ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True)
    err = capsys.readouterr().err
    assert "跳过等待" in err and "turn 9" in err, "--yes 强切也必须点名活跃 turn"


def test_graceful_stop_called_before_switch(monkeypatch):
    """>>> 3.5 步优雅停在换指针/restart 之前（顺序对赌）。"""
    _patch_stubs(monkeypatch, active=[{"id": 11, "session_id": "s-o"}])
    calls: list[str] = []

    class _Stop(Exception):
        pass

    monkeypatch.setattr(ops_mod, "_graceful_stop_active",
                        lambda **k: calls.append("stop") or [])
    monkeypatch.setattr(ops_mod, "_backup_db", lambda *a, **k: Path("/tmp/x"))
    monkeypatch.setattr(ops_mod, "refresh_default_assets", lambda _p: 0)
    monkeypatch.setattr(ops_mod, "_refresh_session_settings", lambda: 0)
    monkeypatch.setattr(ops_mod, "_switch_current",
                        lambda *a, **k: calls.append("switch") or (_ for _ in ()).throw(_Stop()))
    with pytest.raises(_Stop):
        ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True)
    assert calls == ["stop", "switch"], f"stop 必须先于换指针：{calls}"


# ------------------------------------------------------ _graceful_stop_active 单元
def test_graceful_stop_happy_and_404(monkeypatch):
    """>>> 200 受理→轮询收尾完成；404=已结束同视为成功；均无 lingering。"""
    import urllib.error as ue

    monkeypatch.setattr(ops_mod, "_health_token", lambda: "T")
    monkeypatch.setattr(ops_mod, "_health_url",
                        lambda: "http://127.0.0.1:8792/api/health")
    monkeypatch.setattr(ops_mod, "_active_turns", lambda: (
        [{"id": 1, "session_id": "a"}, {"id": 2, "session_id": "b"}]
        if not hasattr(test_graceful_stop_happy_and_404, "done") else []))
    calls: list[str] = []

    def fake(req, timeout=0):                    # noqa: ANN001
        calls.append(req.full_url)
        if req.full_url.endswith("/api/turns/2/stop"):
            raise ue.HTTPError(req.full_url, 404, "gone", None, None)
        test_graceful_stop_happy_and_404.done = True   # type: ignore[attr-defined]
        return "resp"

    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", fake)
    out = ops_mod._graceful_stop_active(timeout_s=1)
    assert out == [], "200 受理（1）+404 已结束（2）都不应 lingering"
    assert len(calls) == 2 and calls[0].endswith("/api/turns/1/stop")
    assert calls[1].endswith("/api/turns/2/stop")
    del test_graceful_stop_happy_and_404.done    # type: ignore[attr-defined]


def test_graceful_stop_timeout_and_http_error(monkeypatch, capsys):
    """>>> 超时未收尾/HTTP 5xx：如实 lingering（restart 兜底+调用方可见）。"""
    import urllib.error as ue

    monkeypatch.setattr(ops_mod, "_health_token", lambda: "T")
    monkeypatch.setattr(ops_mod, "_health_url",
                        lambda: "http://127.0.0.1:8792/api/health")

    # 场景 A：恒活跃（超时路径；timeout_s=0 直落终判，不等 2s 轮询）
    monkeypatch.setattr(ops_mod, "_active_turns",
                        lambda: [{"id": 5, "session_id": "s"}])
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen",
                        lambda req, timeout=0: "resp")
    out = ops_mod._graceful_stop_active(timeout_s=0)
    assert [t["id"] for t in out] == [5], "恒活跃超时必须上报 lingering"

    # 场景 B：HTTP 500 → 立即 lingering（stderr 有失败点名）
    def boom(req, timeout=0):                    # noqa: ANN001
        raise ue.HTTPError(req.full_url, 500, "boom", None, None)

    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", boom)
    out = ops_mod._graceful_stop_active(timeout_s=1)
    assert [t["id"] for t in out] == [5]
    assert "HTTP 500" in capsys.readouterr().err


# ------------------------------------------- 升级续跑（v0.7.89）：被优雅停的 turn 真的会续
def _patch_upgrade_to_success(monkeypatch, *, active, lingering, posts: list):
    """把 upgrade 桩到「healthcheck 通过」之后：restart/healthcheck/deploy.json 全假。"""
    _patch_stubs(monkeypatch, active=active)
    monkeypatch.setattr(ops_mod, "_backup_db", lambda *a, **k: Path("/tmp/x"))
    monkeypatch.setattr(ops_mod, "refresh_default_assets", lambda _p: 0)
    monkeypatch.setattr(ops_mod, "_refresh_session_settings", lambda: 0)
    monkeypatch.setattr(ops_mod, "_graceful_stop_active", lambda **k: lingering)
    monkeypatch.setattr(ops_mod, "_switch_current", lambda *a, **k: None)
    monkeypatch.setattr(ops_mod.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 0, "stderr": ""})())
    monkeypatch.setattr(ops_mod, "_healthcheck", lambda *a, **k: True)
    monkeypatch.setattr(ops_mod, "_read_deploy_json", lambda: {})
    monkeypatch.setattr(ops_mod, "_write_deploy_json", lambda d: None)
    monkeypatch.setattr(ops_mod, "_log", lambda msg: None)
    monkeypatch.setattr(ops_mod, "_health_token", lambda: "T")
    monkeypatch.setattr(ops_mod, "_health_url",
                        lambda: "http://127.0.0.1:8792/api/health")

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"turn": {"id": 9001, "status": "queued"}}'

    def fake_urlopen(req, timeout=0):               # noqa: ANN001
        posts.append((req.full_url, req.data.decode()))
        return _Resp()

    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", fake_urlopen)


def test_upgrade_resumes_stopped_turns_and_skips_caller(monkeypatch, capsys):
    """>>> 升级成功后被优雅停的 turn 各投一条平台续跑（mode 随原 turn、带 target、
    前缀「【平台通知」），发起升级的会话自身跳过（其执行体还活着，再投=并行）。"""
    posts: list = []
    active = [{"id": 1, "session_id": "s-a", "mode": "foreground"},
              {"id": 2, "session_id": "s-me", "mode": "background"}]
    _patch_upgrade_to_success(monkeypatch, active=active, lingering=[], posts=posts)
    monkeypatch.setenv("LOADN_SESSION_ID", "s-me")
    rc = ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True)
    assert rc == ops_mod.EXIT_OK
    assert [u for u, _ in posts] == ["http://127.0.0.1:8792/api/sessions/s-a/messages"], posts
    body = posts[0][1]
    assert '"mode": "foreground"' in body and "v9.9.9" in body and "【平台通知" in body
    out = capsys.readouterr().out
    assert "升级续跑：1/2" in out and "跳过发起升级的会话 s-me" in out


def test_upgrade_resume_urlencodes_non_ascii_session_id(monkeypatch, capsys):
    """>>> 会话 id 含中文（生产 318/318 都是「日期-中文标题」形态）：续跑 URL 必须
    百分号编码。http.client 把请求行按 ASCII 编码——裸拼中文 sid 抛 UnicodeEncodeError，
    被「失败不致命」吞成「请手动继续」，升级续跑对全部生产会话静默失效（v0.7.89
    发版前复核抓出；夹具原先只用 ASCII 的 "s-a"，且 fake_urlopen 不走 http.client）。"""
    import urllib.parse as up

    posts: list = []
    sid = "20261006_0119-新任务7227"
    _patch_upgrade_to_success(
        monkeypatch, active=[{"id": 3, "session_id": sid, "mode": "foreground"}],
        lingering=[], posts=posts)
    monkeypatch.setenv("LOADN_SESSION_ID", "")
    inner = ops_mod.urllib.request.urlopen

    def ascii_like_urlopen(req, timeout=0):            # noqa: ANN001
        req.full_url.encode("ascii")                   # http.client 的真实行为
        return inner(req, timeout=timeout)

    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", ascii_like_urlopen)
    rc = ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True)
    assert rc == ops_mod.EXIT_OK
    assert len(posts) == 1, "中文 sid 必须真的投出去（旧代码：UnicodeEncodeError 被吞，0 投递）"
    path = up.urlparse(posts[0][0]).path
    assert path == f"/api/sessions/{up.quote(sid, safe='')}/messages"
    assert up.unquote(path) == f"/api/sessions/{sid}/messages"
    assert posts[0][0].isascii()
    assert "升级续跑：1/1" in capsys.readouterr().out


def test_upgrade_resume_respects_mode_and_lingering(monkeypatch):
    """>>> 未能优雅停的（lingering）不在续跑名单；background turn 续跑仍是 background。"""
    posts: list = []
    active = [{"id": 5, "session_id": "s-x", "mode": "background"},
              {"id": 6, "session_id": "s-y", "mode": "foreground"}]
    _patch_upgrade_to_success(monkeypatch, active=active,
                              lingering=[{"id": 6, "session_id": "s-y"}], posts=posts)
    monkeypatch.setenv("LOADN_SESSION_ID", "")
    rc = ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True)
    assert rc == ops_mod.EXIT_OK
    assert [u for u, _ in posts] == ["http://127.0.0.1:8792/api/sessions/s-x/messages"]
    assert '"mode": "background"' in posts[0][1]


def test_upgrade_no_resume_flag_posts_nothing(monkeypatch, capsys):
    """>>> --no-resume：不投递，但点名被停 turn 让用户手动续（可见性不丢）。"""
    posts: list = []
    _patch_upgrade_to_success(monkeypatch, active=[{"id": 7, "session_id": "s-z"}],
                              lingering=[], posts=posts)
    rc = ops_mod.cmd_upgrade("v9.9.9", wait_idle=0, yes=True, resume=False)
    assert rc == ops_mod.EXIT_OK and posts == []
    out = capsys.readouterr().out
    assert "--no-resume" in out and "turn 7" in out


def test_upgrade_idle_path_resumes_nothing(monkeypatch):
    """>>> 等 idle 等到了（没停任何 turn）：不投续跑。"""
    posts: list = []
    _patch_upgrade_to_success(monkeypatch, active=[], lingering=[], posts=posts)
    monkeypatch.setattr(ops_mod, "_wait_idle", lambda *a, **k: True)
    rc = ops_mod.cmd_upgrade("v9.9.9", wait_idle=5, yes=False)
    assert rc == ops_mod.EXIT_OK and posts == []


def test_resume_stopped_failure_is_visible_not_fatal(monkeypatch, capsys):
    """>>> 投递 HTTP 500：不抛、stderr 点名让用户手动续、返回里没有它。"""
    import urllib.error as ue

    monkeypatch.setattr(ops_mod, "_health_token", lambda: "T")
    monkeypatch.setattr(ops_mod, "_health_url",
                        lambda: "http://127.0.0.1:8792/api/health")
    monkeypatch.setenv("LOADN_SESSION_ID", "")

    def boom(req, timeout=0):                       # noqa: ANN001
        raise ue.HTTPError(req.full_url, 500, "boom", None, None)

    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", boom)
    out = ops_mod._resume_stopped_after_upgrade([{"id": 8, "session_id": "s"}], "v9.9.9")
    assert out == []
    err = capsys.readouterr().err
    assert "turn 8" in err and "HTTP 500" in err
