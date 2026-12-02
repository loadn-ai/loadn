"""R7 发布系统单元测试（tmp_path 假部署根+假数据根，绝不碰生产）。"""
from __future__ import annotations

import json

import pytest

from loadn_webui import ops


@pytest.fixture()
def fake_env(tmp_path, monkeypatch):
    """假部署根+假数据根（ops 全部路径 env 覆盖）。"""
    deploy = tmp_path / "deploy"
    data = tmp_path / "data"
    for d in ("releases", "wheelhouse", "state", "logs"):
        (deploy / d).mkdir(parents=True)
    (data / "var").mkdir(parents=True)
    # 最小数据根（preflight 要求）
    (data / "config.yaml").write_text("# test\n")
    (data / "var" / "loadn.db").write_bytes(b"")
    (data / "var" / "server_token").write_text("test-token")

    monkeypatch.setattr(ops, "DEPLOY_ROOT", deploy)
    monkeypatch.setattr(ops, "RELEASES_DIR", deploy / "releases")
    monkeypatch.setattr(ops, "WHEELHOUSE_DIR", deploy / "wheelhouse")
    monkeypatch.setattr(ops, "STATE_DIR", deploy / "state")
    monkeypatch.setattr(ops, "LOGS_DIR", deploy / "logs")
    monkeypatch.setattr(ops, "CURRENT_LINK", deploy / "current")
    monkeypatch.setattr(ops, "DEPLOY_JSON", deploy / "state" / "deploy.json")
    monkeypatch.setattr(ops, "OPS_LOCK", deploy / "state" / "ops.lock")
    monkeypatch.setattr(ops, "OPS_LOG", deploy / "logs" / "ops.log")
    monkeypatch.setattr(ops, "DATA_ROOT", data)
    return {"deploy": deploy, "data": data}


def _make_release(env: dict, version: str, schema_rev: int = 1,
                  broken: bool = False):
    d = env["deploy"] / "releases" / version
    for item in ops.RELEASE_LAYOUT:
        if item == "pyproject.toml":
            (d / item).write_text("[project]\nname='loadn'\n")
        else:
            (d / item).mkdir(parents=True, exist_ok=True)
    (d / "loadn_webui" / "ops.py").write_text("# stub")
    (d / ".venv" / "bin").mkdir(parents=True)
    if not broken:
        (d / ".venv" / "bin" / "python").write_text("#!/bin/sh\n")
    (d / "RELEASE.json").write_text(json.dumps({
        "version": version, "git_sha": "a" * 40, "tag": version,
        "built_at": "2026-09-23T00:00:00+00:00", "lock_hash": "abc12345",
        "schema_rev": schema_rev}))
    return d


# ---------------------------------------------------------------- versions

def test_verify_engine_version_gate(tmp_path):
    """版本单一真源门：一致过；任一漂移拒（SystemExit 带先 bump 指引）。"""
    b = tmp_path
    (b / "loadn").mkdir()
    (b / "loadn" / "__init__.py").write_text(
        '"""pkg"""\n__version__ = "0.6.13"\n')
    (b / "pyproject.toml").write_text(
        '[project]\nname = "loadn-web"\nversion = "0.6.13"\n')
    ops.verify_engine_version(b, "v0.6.13")            # 双一致 → 过（不抛）
    # __init__ 漂移 → 拒；pyproject 漂移 → 拒（两形对赌）
    (b / "loadn" / "__init__.py").write_text('__version__ = "0.3.0"\n')
    with pytest.raises(SystemExit, match="先 bump"):
        ops.verify_engine_version(b, "v0.6.13")
    (b / "loadn" / "__init__.py").write_text('__version__ = "0.6.13"\n')
    (b / "pyproject.toml").write_text('version = "0.3.0"\n')
    with pytest.raises(SystemExit, match="0.3.0"):
        ops.verify_engine_version(b, "v0.6.13")
    # 只读不写：漂移时原文件保持原样（不再盖章改写构建树）
    assert 'version = "0.3.0"' in (b / "pyproject.toml").read_text()


def test_versions_lists(fake_env):
    _make_release(fake_env, "v1.0.0")
    _make_release(fake_env, "v1.0.1")
    assert ops.cmd_versions() == 0
    # _list_releases 只收有 loadn_webui/ops.py 的目录
    assert ops._list_releases() == ["v1.0.0", "v1.0.1"]


def test_versions_empty(fake_env):
    assert ops.cmd_versions() == 0


# ---------------------------------------------------------------- 指针

def test_switch_current_atomic(fake_env):
    _make_release(fake_env, "v1.0.0")
    _make_release(fake_env, "v1.0.1")
    ops._switch_current("v1.0.0")
    assert ops._current_version() == "v1.0.0"
    ops._switch_current("v1.0.1")
    assert ops._current_version() == "v1.0.1"
    # tmp 文件不残留
    assert not (fake_env["deploy"] / ".current.tmp").exists()


# ---------------------------------------------------------------- deploy.json

def test_deploy_json_roundtrip(fake_env):
    dep = {"current": "v1.0.0", "previous": None, "history": []}
    ops._write_deploy_json(dep)
    assert ops._read_deploy_json() == dep


# ---------------------------------------------------------------- GC

def test_gc_protects_current_and_previous(fake_env):
    for v in ("v0.9.0", "v1.0.0", "v1.0.1", "v1.0.2"):
        _make_release(fake_env, v)
    ops._switch_current("v1.0.1")
    ops._write_deploy_json(
        {"current": "v1.0.1", "previous": "v1.0.0", "history": []})
    ops.cmd_gc(keep=2)     # 保留 2 个+current+previous
    remaining = ops._list_releases()
    assert "v1.0.1" in remaining       # current 不删
    assert "v1.0.0" in remaining       # previous 不删
    assert "v1.0.2" in remaining       # 最新不删（schema_rev 兜底）
    assert "v0.9.0" not in remaining   # 最旧的可删


def test_gc_protects_referenced_by_process(fake_env):
    _make_release(fake_env, "v0.9.0")
    _make_release(fake_env, "v1.0.0")
    ops._switch_current("v1.0.0")
    ops._write_deploy_json(
        {"current": "v1.0.0", "previous": None, "history": []})
    # 模拟有进程引用 v0.9.0
    ops._count_procs_referencing = lambda v: 5 if v == "v0.9.0" else 0
    ops.cmd_gc(keep=0)
    assert "v0.9.0" in ops._list_releases()   # 被引用不删


# ---------------------------------------------------------------- schema gate

def test_schema_gate_downgrade_warns(fake_env):
    _make_release(fake_env, "v1.0.0", schema_rev=1)
    # 模拟 DB rev=2
    import sqlite3
    db = fake_env["data"] / "var" / "loadn.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,"
                 " value TEXT)")
    conn.execute("INSERT INTO kv VALUES('schema_rev','2')")
    conn.commit(); conn.close()
    problems = ops._schema_gate("v1.0.0")
    assert problems and "降级" in problems[0]


def test_schema_gate_same_rev_no_problem(fake_env):
    _make_release(fake_env, "v1.0.0", schema_rev=1)
    import sqlite3
    db = fake_env["data"] / "var" / "loadn.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,"
                 " value TEXT)")
    conn.execute("INSERT INTO kv VALUES('schema_rev','1')")
    conn.commit(); conn.close()
    assert ops._schema_gate("v1.0.0") == []


# ---------------------------------------------------------------- health

def test_healthcheck_unreachable(fake_env, monkeypatch):
    monkeypatch.setattr(ops, "_health_url",
                         lambda: "http://127.0.0.1:1/api/health")
    assert not ops._healthcheck(1)


def test_refresh_session_settings_sweep(fake_env, monkeypatch, tmp_path):
    """升级扫描：全部会话 settings 重刷（执行域门补写）；单会话失败跳过
    不拖累整体（否定路径对赌）。"""
    import types

    from loadn_webui import db as db_mod
    from loadn_webui import profile as profile_mod
    from loadn_webui import workspace as ws_mod

    rows = [{"id": "s1", "profile": "assistant",
             "workspace": str(tmp_path / "s1")},
            {"id": "bad", "profile": None,
             "workspace": str(tmp_path / "gone")},
            {"id": "s2", "profile": "assistant",
             "workspace": str(tmp_path / "s2")}]

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            class _R:
                @staticmethod
                def fetchall():
                    return rows
            return _R()

    calls = []
    monkeypatch.setattr(db_mod, "conn", lambda: _Ctx())
    monkeypatch.setattr(profile_mod, "get",
                        lambda name: types.SimpleNamespace(disabled=True))
    monkeypatch.setattr(ws_mod, "write_settings",
                        lambda ws, sid, prof: calls.append(sid))
    n = ops._refresh_session_settings()
    assert n == 3 and calls == ["s1", "bad", "s2"]   # profile 缺省回落 assistant

    # 单会话写失败：跳过但不炸整体（计数只含成功）
    def _boom(ws, sid, prof):
        if sid == "s1":
            raise RuntimeError("disk full")
        calls.append(sid)
    monkeypatch.setattr(ws_mod, "write_settings", _boom)
    calls.clear()
    n = ops._refresh_session_settings()
    assert n == 2 and "s1" not in calls


def test_healthcheck_sends_bearer_token(fake_env, monkeypatch):
    """healthcheck 必带 Bearer 凭证（否定路径对赌：服务面 token 生效后
    裸探测 401——曾致 upgrade 误判回滚，新版本实际已在跑）。人配
    server.token 优先；清空回落机生 var/server_token 文件。"""
    captured = {}

    class _Resp:
        status = 200

        def read(self):
            return json.dumps({"release": {"version": "v1.0.0"}}).encode()

    def _fake_urlopen(req, timeout=0):
        captured["auth"] = req.headers.get("Authorization")
        return _Resp()

    monkeypatch.setattr(ops, "_health_url",
                        lambda: "http://fake/api/health")
    monkeypatch.setattr(ops.urllib.request, "urlopen", _fake_urlopen)
    from loadn_webui.config import CONFIG
    monkeypatch.setattr(CONFIG.server, "token", "human-tk")
    assert ops._healthcheck(2, expect="v1.0.0")
    assert captured["auth"] == "Bearer human-tk"
    monkeypatch.setattr(CONFIG.server, "token", "")   # 回落机生文件
    assert ops._healthcheck(2, expect="v1.0.0")
    assert captured["auth"] == "Bearer test-token"    # fake_env 已备


def test_healthcheck_no_token_no_header(fake_env, monkeypatch):
    """无任何 token（fresh 开源部署首启）→ 不带 Authorization 头
    （空值头不发——服务端空 Bearer 也是脏请求），200 语义照判。"""
    captured = {}

    class _Resp:
        status = 200

        def read(self):
            return b"{}"

    def _fake_urlopen(req, timeout=0):
        captured["auth"] = req.headers.get("Authorization")
        return _Resp()

    monkeypatch.setattr(ops, "_health_url",
                        lambda: "http://fake/api/health")
    monkeypatch.setattr(ops.urllib.request, "urlopen", _fake_urlopen)
    (fake_env["data"] / "var" / "server_token").unlink()
    from loadn_webui.config import CONFIG
    monkeypatch.setattr(CONFIG.server, "token", "")
    assert ops._healthcheck(2)
    assert not captured["auth"]


# ---------------------------------------------------------------- preflight

def test_preflight_missing_venv(fake_env):
    d = _make_release(fake_env, "v1.0.0", broken=True)
    problems = ops._preflight(d)
    assert any("venv" in p for p in problems)


def test_preflight_venv_import_fails(fake_env, monkeypatch):
    """venv 存在但 import 失败（假 python 文件→mock subprocess）"""
    import types
    d = _make_release(fake_env, "v1.0.0")
    mock_result = types.SimpleNamespace(returncode=1, stderr="ModuleNotFoundError")
    monkeypatch.setattr(ops.subprocess, "run", lambda *a, **k: mock_result)
    problems = ops._preflight(d)
    assert any("import 失败" in p for p in problems)


def test_preflight_missing_data(fake_env, monkeypatch):
    import types
    d = _make_release(fake_env, "v1.0.0")
    mock_result = types.SimpleNamespace(returncode=0, stderr="")
    monkeypatch.setattr(ops.subprocess, "run", lambda *a, **k: mock_result)
    monkeypatch.setattr(ops, "DATA_ROOT", fake_env["data"] / "nonexistent")
    problems = ops._preflight(d)
    assert any("数据根" in p for p in problems)


def test_backup_retention_version_downgrade(fake_env, monkeypatch):
    """备份保留：版本回退（1.x→0.x）时刚写的备份不许被文件名排序自删。"""
    import time as _time
    bk = fake_env["data"] / "var" / "backups"
    bk.mkdir(parents=True)
    # 预置 3 份「更新」的旧备份（mtime 更晚，但文件名排序在 v0.3.0 之后）
    for i, v in enumerate(("v1.0.0", "v1.0.2", "v1.0.3")):
        f = bk / f"db-pre-{v}.db"
        f.write_bytes(b"x" * 8)
        stamp = _time.time() + 100 + i   # mtime 在未来也无所谓，只要有序
        import os as _os
        _os.utime(f, (stamp, stamp))
    ops._backup_db("v0.3.0")
    assert (bk / "db-pre-v0.3.0.db").exists(), "新备份被保留了"
    assert len(list(bk.glob("db-pre-*.db"))) == 3, "总量仍是 3 份"


# ---------------------------------------------------------------- venv 解释器（v0.7.85：3.10 退役）

def _fake_python(path, ver: str) -> str:
    """假解释器脚本：-c 探版本打印 ver；其余调用一律 exit 0。"""
    path.write_text(f'#!/bin/sh\nif [ "$1" = "-c" ]; then echo "{ver}"; fi\nexit 0\n')
    path.chmod(0o755)
    return str(path)


def _recording_run(calls: list):
    """subprocess.run 替身：记录命令行，全部成功。"""
    import types

    def run(cmd, **kw):
        calls.append([str(c) for c in cmd])
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    return run


def test_min_py_agrees_with_pyproject():
    """单一真源对赌：ops.MIN_PY 必须等于 pyproject requires-python 的下限。"""
    import re
    from pathlib import Path
    pyproject = Path(ops.__file__).resolve().parents[1] / "pyproject.toml"
    m = re.search(r'requires-python\s*=\s*">=(\d+)\.(\d+)"', pyproject.read_text())
    assert m, "pyproject requires-python 形态变了"
    assert ops.MIN_PY == (int(m.group(1)), int(m.group(2)))


def test_build_python_env_override_wins(tmp_path, monkeypatch):
    """LOADN_BUILD_PYTHON 显式指定：版本达标即用（候选表不参与）。"""
    py = _fake_python(tmp_path / "python3.12", "3.12")
    monkeypatch.setenv("LOADN_BUILD_PYTHON", py)
    monkeypatch.setattr(ops, "_PY_CANDIDATES", ("/nonexistent",))
    assert ops._build_python() == py


def test_build_python_env_rejects_missing_and_old(tmp_path, monkeypatch, capsys):
    """显式指定的路径不存在/版本不足：直接拒并说明（不静默回落候选表）。"""
    monkeypatch.setenv("LOADN_BUILD_PYTHON", str(tmp_path / "nope"))
    assert ops._build_python() is None
    assert "不存在" in capsys.readouterr().err
    old = _fake_python(tmp_path / "python3.10", "3.10")
    monkeypatch.setenv("LOADN_BUILD_PYTHON", old)
    assert ops._build_python() is None
    assert "版本不足" in capsys.readouterr().err


def test_build_python_walks_candidates_skipping_old(tmp_path, monkeypatch):
    """无 env：候选表按序探版本，跳过旧版本/不存在的，取首个达标的。"""
    old = _fake_python(tmp_path / "python3.10", "3.10")
    new = _fake_python(tmp_path / "python3.12", "3.12")
    monkeypatch.delenv("LOADN_BUILD_PYTHON", raising=False)
    monkeypatch.setattr(ops, "_PY_CANDIDATES", (old, str(tmp_path / "absent"), new))
    assert ops._build_python() == new


def test_build_python_none_found_prints_hint(tmp_path, monkeypatch, capsys):
    """全军覆没：None + 指引（含 LOADN_BUILD_PYTHON 教法）；sys.executable 兜底也参与判定。"""
    import sys
    old = _fake_python(tmp_path / "python3.10", "3.10")
    monkeypatch.delenv("LOADN_BUILD_PYTHON", raising=False)
    monkeypatch.setattr(ops, "_PY_CANDIDATES", (old,))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "gone"))
    assert ops._build_python() is None
    err = capsys.readouterr().err
    assert "找不到 Python" in err and "LOADN_BUILD_PYTHON=" in err
    assert old in err, "版本不足的候选要列出来"


def test_wheelhouse_name_carries_python_version():
    """wheelhouse 目录名 = lock 哈希 + 解释器版本（cp312 轮子不跨版本）。"""
    assert ops._wheelhouse_name("c9a2ca1e", (3, 12)) == "c9a2ca1e-py312"


def _release_with_python(env, version: str, python: str | None):
    d = _make_release(env, version)
    if python:
        info = json.loads((d / "RELEASE.json").read_text())
        info["python"] = python
        info["python_version"] = "3.12"
        (d / "RELEASE.json").write_text(json.dumps(info))
    return d


def test_repair_venv_new_release_reuses_recorded_python(fake_env, monkeypatch, tmp_path):
    """v0.7.85+ release：复用 RELEASE.json 记录的解释器 + 带版本的 wheelhouse。"""
    py = _fake_python(tmp_path / "python3.12", "3.12")
    _release_with_python(fake_env, "v0.7.85", py)
    (fake_env["deploy"] / "wheelhouse" / "abc12345-py312").mkdir()
    monkeypatch.setattr(ops, "_py_version", lambda exe: (3, 12) if exe == py else None)
    calls: list = []
    monkeypatch.setattr(ops.subprocess, "run", _recording_run(calls))
    assert ops.cmd_repair_venv("v0.7.85") == ops.EXIT_OK
    assert calls[0][:3] == [py, "-m", "venv"]
    # 所有带 --find-links 的 pip 调用都指向带版本的 wheelhouse（-e 本包 --no-deps 不带，不计）
    fl = [c for c in calls if "--find-links" in c]
    assert fl, "至少有一步 pip 安装"
    assert all("abc12345-py312" in " ".join(c) for c in fl), "pip 必须指向带版本的 wheelhouse"


def test_repair_venv_new_release_missing_versioned_wheelhouse(fake_env, monkeypatch, tmp_path, capsys):
    """新版 release 只有旧名 wheelhouse：如实拒绝，不动 venv（不拿 3.10 轮子硬装）。"""
    py = _fake_python(tmp_path / "python3.12", "3.12")
    _release_with_python(fake_env, "v0.7.85", py)
    (fake_env["deploy"] / "wheelhouse" / "abc12345").mkdir()
    monkeypatch.setattr(ops, "_py_version", lambda exe: (3, 12) if exe == py else None)
    calls: list = []
    monkeypatch.setattr(ops.subprocess, "run", _recording_run(calls))
    assert ops.cmd_repair_venv("v0.7.85") == ops.EXIT_PRECONDITION
    assert "abc12345-py312" in capsys.readouterr().err
    assert calls == []


def test_repair_venv_legacy_release_keeps_312_era_path(fake_env, monkeypatch):
    """v0.7.84 及更早（RELEASE.json 无 python 键）：系统 python3 + 无后缀 wheelhouse 照旧。"""
    import sys
    _release_with_python(fake_env, "v0.7.84", None)
    (fake_env["deploy"] / "wheelhouse" / "abc12345").mkdir()
    calls: list = []
    monkeypatch.setattr(ops.subprocess, "run", _recording_run(calls))
    assert ops.cmd_repair_venv("v0.7.84") == ops.EXIT_OK
    assert calls[0][0] in ("/usr/bin/python3", sys.executable)
    assert calls[0][1:3] == ["-m", "venv"]
    fl = [c for c in calls if "--find-links" in c]
    assert fl and all("abc12345-py3" not in " ".join(c) for c in fl), "老 release 不该去找带版本的 wheelhouse"
