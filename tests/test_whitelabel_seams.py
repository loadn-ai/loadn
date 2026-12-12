"""白标缝对赌（下游发行版方案的硬前提）——两条缝各配正/反用例。

缝 A  前端目录覆盖：`server.frontend_dist`（yaml）/ `LOADN_WEBUI_FRONTEND_DIST`
      （env，优先）→ `CONFIG.server.frontend_dist`（加载期规范化：空=未覆盖、
      须绝对路径）→ `PATHS["frontend_dist"]` → `app._DIST`（`_resolve_dist`）。
      反面对赌：显式覆盖**不回落上游 UI**（发行版配错路径宁可 api-only）；
      空值不得解析成 cwd（否则 spa_fallback 会把进程工作目录当静态根外发）；
      相对路径/非字符串拒绝启动；未覆盖时默认解析链逐环不变。
缝 B  第三方路由：entry point 组 `loadn.webui.routers` 的 APIRouter 由
      `load_entrypoint_routers` 在装配期 include——晚于全部内建路由（遮蔽不了
      内建面）、早于 spa_fallback（否则永远被通配兜底吃掉）。
      反面对赌：坏 entry point / 非 APIRouter / 扫描异常只跳过不炸平台，且
      一个坏包不挡住别的包；/api 下第三方路由照受 token 门与 Host 白名单管辖。

接线级用例（import 期定死的 `_DIST`、全局路由表顺序）走子进程真装配——
进程内 reload 模块会让别处按名持有的 CONFIG/app 引用悬空。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

REPO = Path(__file__).resolve().parent.parent
WL_INDEX = "<!doctype html><html><body>WL-DISTRO-INDEX</body></html>"
HIJACK_MARK = "WJ_HIJACK"
EP_GROUP = "loadn.webui.routers"       # 契约字面量（不从被测模块取——改组名测试必须红）


@pytest.fixture(autouse=True)
def _no_frontend_dist_env(monkeypatch):
    """测试进程环境不得残留前端目录覆盖（否则污染其余用例的默认解析）。"""
    monkeypatch.delenv("LOADN_WEBUI_FRONTEND_DIST", raising=False)


# ================================================================ 缝 A：前端目录覆盖
# ---------------------------------------------------------------- 加载期（yaml/env → CONFIG）

def _load_yaml_config(monkeypatch, tmp_path: Path, server_yaml: str):
    """隔离 ROOT 后走真加载通道（config.yaml 只写 server 段）。"""
    from loadn_webui import config as config_mod
    monkeypatch.setattr(config_mod, "ROOT", tmp_path)
    (tmp_path / "config.yaml").write_text(f"server:\n{server_yaml}")
    return config_mod.load_config()


def test_frontend_dist_yaml_override(monkeypatch, tmp_path):
    dist = tmp_path / "wl-ui"
    cfg = _load_yaml_config(monkeypatch, tmp_path, f'  frontend_dist: "{dist}"\n')
    assert cfg.server.frontend_dist == str(dist)
    from loadn_webui import config as config_mod
    assert config_mod.frontend_dist_path(cfg) == dist
    # 同段其余键照常生效（覆盖是追加字段，不是换掉 server 段解析）
    cfg2 = _load_yaml_config(
        monkeypatch, tmp_path, f'  port: 8799\n  frontend_dist: "{dist}"\n')
    assert cfg2.server.port == 8799 and cfg2.server.frontend_dist == str(dist)


def test_frontend_dist_env_synonym_and_precedence(monkeypatch, tmp_path):
    from_env, from_yaml = tmp_path / "from-env", tmp_path / "from-yaml"
    monkeypatch.setenv("LOADN_WEBUI_FRONTEND_DIST", str(from_env))
    cfg = _load_yaml_config(monkeypatch, tmp_path,
                            f'  frontend_dist: "{from_yaml}"\n')
    assert cfg.server.frontend_dist == str(from_env)    # env > yaml（同 LOADN_CLAUDE_BIN）
    # 反：空白 env = 未设置，不得遮蔽 yaml 值
    monkeypatch.setenv("LOADN_WEBUI_FRONTEND_DIST", "   ")
    cfg2 = _load_yaml_config(monkeypatch, tmp_path,
                             f'  frontend_dist: "{from_yaml}"\n')
    assert cfg2.server.frontend_dist == str(from_yaml)


def test_frontend_dist_tilde_expanded(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = _load_yaml_config(monkeypatch, tmp_path, "  frontend_dist: ~/wl-ui\n")
    assert cfg.server.frontend_dist == str(tmp_path / "wl-ui")


@pytest.mark.parametrize("body", [
    '  frontend_dist: ""\n',
    '  frontend_dist: "   "\n',
    "  frontend_dist:\n",              # yaml 裸键 → None
], ids=["empty", "blank", "bare-null"])
def test_frontend_dist_blank_means_unset(monkeypatch, tmp_path, body):
    """反面对赌：空值 = 未覆盖，且不得变成 Path("") == cwd——spa_fallback 会把
    进程工作目录当静态根外发（源码/config.yaml 都成了可下载文件）。"""
    from loadn_webui import config as config_mod
    cfg = _load_yaml_config(monkeypatch, tmp_path, body)
    assert cfg.server.frontend_dist is None
    resolved = config_mod.frontend_dist_path(cfg)
    assert resolved == config_mod.CODE_ROOT / "ui" / "dist"
    assert resolved.is_absolute() and resolved != Path(config_mod.ROOT)


@pytest.mark.parametrize("body, why", [
    ("  frontend_dist: relative/dist\n", "绝对路径"),
    ("  frontend_dist: ./dist\n", "绝对路径"),
    ("  frontend_dist: [a, b]\n", "字符串路径"),
    ("  frontend_dist: 123\n", "字符串路径"),
], ids=["relative", "dot-relative", "list", "int"])
def test_frontend_dist_bad_value_rejects_startup(monkeypatch, tmp_path, body, why):
    """相对路径随进程 cwd 漂移、非字符串无法当路径——按本仓笔误纪律拒绝启动。"""
    with pytest.raises(ValueError) as ei:
        _load_yaml_config(monkeypatch, tmp_path, body)
    msg = str(ei.value)                # 只取异常消息（不含回显整帧的 traceback 原文）
    assert "server.frontend_dist" in msg and why in msg and "拒绝启动" in msg


def test_frontend_dist_relative_env_rejects_startup(monkeypatch, tmp_path):
    monkeypatch.setenv("LOADN_WEBUI_FRONTEND_DIST", "ui/dist")
    with pytest.raises(ValueError) as ei:
        _load_yaml_config(monkeypatch, tmp_path, "")
    assert "绝对路径" in str(ei.value) and "拒绝启动" in str(ei.value)


# ---------------------------------------------------------------- 装配期（_resolve_dist）

def _dist(tmp_path: Path, name: str, index: str | None) -> Path:
    d = tmp_path / name
    d.mkdir()
    if index is not None:
        (d / "index.html").write_text(index)
    return d


def test_resolve_dist_default_chain_unchanged(tmp_path):
    """未覆盖：源码树 ui/dist 优先 → 包内 frontend/dist 回落 → api-only（存量行为钉死）。"""
    from loadn_webui.api import app as app_mod
    src_ok = _dist(tmp_path, "src-ok", WL_INDEX)
    src_empty = _dist(tmp_path, "src-empty", None)
    pkg_ok = _dist(tmp_path, "pkg-ok", "bundled-ui")
    pkg_empty = _dist(tmp_path, "pkg-empty", None)
    assert app_mod._resolve_dist(default=src_ok, bundled=pkg_ok) == src_ok
    assert app_mod._resolve_dist(default=src_empty, bundled=pkg_ok) == pkg_ok
    assert app_mod._resolve_dist(default=src_empty, bundled=pkg_empty) == src_empty


def test_resolve_dist_override_wins_and_never_falls_back(tmp_path):
    """显式覆盖：有产物用覆盖目录；**缺产物也不回落上游**（上游两处都有也不回）。"""
    from loadn_webui.api import app as app_mod
    src_ok = _dist(tmp_path, "src-ok", "upstream-src-ui")
    pkg_ok = _dist(tmp_path, "pkg-ok", "upstream-bundled-ui")
    wl_ok = _dist(tmp_path, "wl-ok", WL_INDEX)
    wl_empty = _dist(tmp_path, "wl-empty", None)
    assert app_mod._resolve_dist(str(wl_ok), default=src_ok, bundled=pkg_ok) == wl_ok
    assert app_mod._resolve_dist(str(wl_empty), default=src_ok, bundled=pkg_ok) == wl_empty
    # 目录暂缺、构建产物后到：同一调用现查即生效（免重启）
    (wl_empty / "index.html").write_text(WL_INDEX)
    assert app_mod._resolve_dist(str(wl_empty), default=src_ok, bundled=pkg_ok) == wl_empty


def test_resolve_dist_blank_override_is_not_a_directory(tmp_path):
    """守卫对赌：None/"" 不得被当成目录（Path("") == cwd）。"""
    from loadn_webui.api import app as app_mod
    src_ok = _dist(tmp_path, "src-ok", WL_INDEX)
    pkg_ok = _dist(tmp_path, "pkg-ok", "bundled-ui")
    assert app_mod._resolve_dist(None, default=src_ok, bundled=pkg_ok) == src_ok
    assert app_mod._resolve_dist("", default=src_ok, bundled=pkg_ok) == src_ok
    wl_ok = _dist(tmp_path, "wl-ok", WL_INDEX)
    assert app_mod._resolve_dist(str(wl_ok), default=src_ok,
                                 bundled=pkg_ok) not in (Path(""), Path("."))


# ---------------------------------------------------------------- 接线级（子进程真装配）

_FD_SCRIPT = r'''
import asyncio, json, sys
sys.path.insert(0, __REPO__)
from pathlib import Path
import httpx
from loadn_webui.config import CONFIG, CODE_ROOT, PATHS
from loadn_webui.api import app as app_mod


async def main():
    out = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_mod.app),
                                 base_url="http://127.0.0.1") as c:
        for p in ("/", "/deep/link", "/assets/wl-missing-deadbeef.js"):
            r = await c.get(p)
            out[p] = {"status": r.status_code, "body": r.text,
                      "cc": r.headers.get("cache-control", "")}
    return out


bundled = Path(app_mod.__file__).resolve().parent.parent / "frontend" / "dist"
default = CODE_ROOT / "ui" / "dist"
print("WL_JSON " + json.dumps({
    "cfg": CONFIG.server.frontend_dist,
    "port": CONFIG.server.port,
    "paths": str(PATHS["frontend_dist"]),
    "dist": str(app_mod._DIST),
    "bundled": str(bundled),
    "default": str(default),
    "http": asyncio.run(main()),
}, ensure_ascii=False))
'''


def _run_wl_python(script: str, home: Path, extra_env: dict | None = None) -> dict:
    """子进程真装配（独立数据根，cwd=数据根）：脚本以 WL_JSON 行回传结果，
    日志走 stderr 不混入解析。"""
    env = {k: v for k, v in os.environ.items() if k != "LOADN_WEBUI_FRONTEND_DIST"}
    home.mkdir(parents=True, exist_ok=True)
    env["LOADN_WEBUI_HOME"] = str(home)
    env.update(extra_env or {})
    proc = subprocess.run(
        [sys.executable, "-c", script.replace("__REPO__", repr(str(REPO)))],
        cwd=str(home), env=env, capture_output=True, text=True, timeout=240)
    assert proc.returncode == 0, f"子进程装配失败 rc={proc.returncode}\n{proc.stderr[-3000:]}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("WL_JSON ")]
    assert lines, f"子进程未回传结果\nstdout={proc.stdout[-800:]}\nstderr={proc.stderr[-2000:]}"
    return json.loads(lines[-1][len("WL_JSON "):])


def _assert_override_served(out: dict, dist: Path) -> None:
    assert out["cfg"] == str(dist)
    assert out["paths"] == str(dist)            # PATHS 是生效目录的单一事实源
    assert out["dist"] == str(dist)             # app 装配期取到的即覆盖目录
    http = out["http"]
    assert http["/"]["status"] == 200 and http["/"]["body"] == WL_INDEX
    assert "no-store" in http["/"]["cc"]
    # SPA 深链回落到的也是发行版自己的 index.html，不是上游页面
    assert http["/deep/link"]["status"] == 200 and http["/deep/link"]["body"] == WL_INDEX
    # /assets 缺文件门不变：干净 404 + no-store，绝不回 HTML（缓存投毒断根）
    miss = http["/assets/wl-missing-deadbeef.js"]
    assert miss["status"] == 404 and "no-store" in miss["cc"]
    assert "<html" not in miss["body"].lower()


def test_frontend_dist_env_override_wired_and_served(tmp_path):
    dist = _dist(tmp_path, "wl-ui", WL_INDEX)
    out = _run_wl_python(_FD_SCRIPT, tmp_path / "home",
                         {"LOADN_WEBUI_FRONTEND_DIST": str(dist)})
    _assert_override_served(out, dist)


def test_frontend_dist_yaml_override_wired_and_served(tmp_path):
    dist = _dist(tmp_path, "wl-ui", WL_INDEX)
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        f'server:\n  port: 8799\n  frontend_dist: "{dist}"\n')
    out = _run_wl_python(_FD_SCRIPT, home)
    assert out["port"] == 8799                  # 同段其余键照常
    _assert_override_served(out, dist)


def test_frontend_dist_override_never_falls_back_to_upstream_ui(tmp_path):
    """反面对赌：覆盖目录没建出来 → api-only，**不得**偷偷换成上游 dist
    （开发树/发版树此刻就有上游产物可回落——旧解析逻辑会命中它）。"""
    empty = _dist(tmp_path, "not-built-yet", None)
    out = _run_wl_python(_FD_SCRIPT, tmp_path / "home",
                         {"LOADN_WEBUI_FRONTEND_DIST": str(empty)})
    assert out["dist"] == str(empty)
    assert out["dist"] != out["bundled"] and out["dist"] != out["default"]
    http = out["http"]
    assert http["/"]["status"] == 200
    assert json.loads(http["/"]["body"])["status"] == "api-only"
    assert http["/deep/link"]["status"] == 404
    assert "<html" not in http["/deep/link"]["body"].lower()
    # 构建产物后到 → 免重启生效（路由每请求现查 index.html）
    (empty / "index.html").write_text(WL_INDEX)
    out2 = _run_wl_python(_FD_SCRIPT, tmp_path / "home",
                          {"LOADN_WEBUI_FRONTEND_DIST": str(empty)})
    _assert_override_served(out2, empty)


def test_frontend_dist_unset_keeps_default_resolution(tmp_path):
    """反面对赌（回归）：未设置 env、yaml 无此键 → 默认解析链逐环不变。"""
    out = _run_wl_python(_FD_SCRIPT, tmp_path / "home")
    assert out["cfg"] is None
    assert out["paths"] == out["default"]       # PATHS 默认值（代码根 ui/dist）不动
    default, bundled = Path(out["default"]), Path(out["bundled"])
    if (default / "index.html").exists():
        assert out["dist"] == out["default"]    # 源码树有产物 → 源码树
    elif (bundled / "index.html").exists():
        assert out["dist"] == out["bundled"]    # wheel 形态 → 包内回落
    assert out["http"]["/"]["status"] == 200   # 有产物=HTML；皆无=api-only JSON


# ================================================================ 缝 B：第三方路由（entry point）

def _plant_router_pkg(monkeypatch, tmp_path: Path, module_src: str, ep: str) -> str:
    """最小 dist-info（entry_points.txt 声明 loadn.webui.routers 组）进 sys.path
    ——不真装包（同 test_engines_registry.py 手法）。ep 形如 "views:router"，
    实际值 = <唯一包名>.<ep>。返回 entry point 名。"""
    name = "wl_ep_" + uuid.uuid4().hex[:10]
    pkg = tmp_path / name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "views.py").write_text(module_src)
    di = tmp_path / f"{name}-1.0.dist-info"
    di.mkdir()
    (di / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n")
    (di / "entry_points.txt").write_text(f"[{EP_GROUP}]\n{name} = {name}.{ep}\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


def _paths(app: FastAPI) -> set[str]:
    """路由表里声明过的路径（穿透嵌套 include——新版 FastAPI/Starlette 把
    include_router 的子路由收在 _IncludedRouter.original_router 下，直接遍历
    app.routes 看不到）。"""
    out: set[str] = set()

    def walk(entry, prefix: str = "") -> None:
        inner = getattr(entry, "original_router", None)
        if inner is not None:
            ctx = getattr(entry, "include_context", None)
            walk(inner, prefix + str(getattr(ctx, "prefix", "") or ""))
            return
        p = getattr(entry, "path", None)
        if p:
            out.add(prefix + p)
        for x in getattr(entry, "routes", None) or []:
            walk(x, prefix)

    for r in app.routes:
        walk(r)
    return out


async def _get(app: FastAPI, path: str, headers: dict | None = None) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://127.0.0.1") as c:
        return await c.get(path, headers=headers or {})


_GOOD_ROUTER = '''
from fastapi import APIRouter
router = APIRouter()


@router.get("/wl/hello")
def hello():
    return {"hello": "distro"}
'''


async def test_entrypoint_router_included_and_served(monkeypatch, tmp_path):
    from loadn_webui.api import app as app_mod
    assert app_mod.ROUTERS_ENTRYPOINT_GROUP == "loadn.webui.routers"   # 契约组名
    name = _plant_router_pkg(monkeypatch, tmp_path, _GOOD_ROUTER, "views:router")
    n_global = len(app_mod.app.routes)
    target = FastAPI()
    assert app_mod.load_entrypoint_routers(target) == [name]
    assert "/wl/hello" in _paths(target)
    r = await _get(target, "/wl/hello")
    assert r.status_code == 200 and r.json() == {"hello": "distro"}
    assert len(app_mod.app.routes) == n_global    # 注入 target 时不动全局路由表


async def test_entrypoint_router_zero_arg_factory(monkeypatch, tmp_path):
    """零参 callable 返回 APIRouter 同样认（与引擎 entry point 同范式）。"""
    from loadn_webui.api import app as app_mod
    name = _plant_router_pkg(monkeypatch, tmp_path, '''
from fastapi import APIRouter


def build():
    router = APIRouter()

    @router.get("/wl/factory")
    def factory():
        return {"built": True}

    return router
''', "views:build")
    target = FastAPI()
    assert app_mod.load_entrypoint_routers(target) == [name]
    r = await _get(target, "/wl/factory")
    assert r.status_code == 200 and r.json() == {"built": True}


_BAD_ENTRIES = [
    ("raise RuntimeError('boom')\n", "views:router", "import-raises"),
    ("_x = 1\n", "views:nope", "attr-missing"),
    ("router = {'not': 'a router'}\n", "views:router", "not-router-dict"),
    ("router = None\n", "views:router", "not-router-none"),
    ("def handler():\n    return {'not': 'a router'}\n", "views:handler", "callable-returns-dict"),
]


@pytest.mark.parametrize("src, ep", [(s, e) for s, e, _ in _BAD_ENTRIES],
                         ids=[i for _, _, i in _BAD_ENTRIES])
def test_entrypoint_router_bad_entries_skipped(monkeypatch, tmp_path, src, ep):
    """反面对赌：加载异常/非 APIRouter 只跳过——不抛、不塞半截路由（第三方
    代码不该能挡住平台启动）。"""
    from loadn_webui.api import app as app_mod
    _plant_router_pkg(monkeypatch, tmp_path, src, ep)
    target = FastAPI()
    n = len(target.routes)
    assert app_mod.load_entrypoint_routers(target) == []
    assert len(target.routes) == n and "/wl/hello" not in _paths(target)


def test_entrypoint_router_one_bad_does_not_block_others(monkeypatch, tmp_path):
    from loadn_webui.api import app as app_mod
    _plant_router_pkg(monkeypatch, tmp_path, "raise RuntimeError('boom')\n", "views:router")
    good = _plant_router_pkg(monkeypatch, tmp_path, _GOOD_ROUTER, "views:router")
    target = FastAPI()
    assert app_mod.load_entrypoint_routers(target) == [good]
    assert "/wl/hello" in _paths(target)


def test_entrypoint_router_scan_failure_skipped(monkeypatch):
    """反面对赌：entry point 扫描本身异常（老 Python/损坏的 metadata）→ 空列表。"""
    import importlib.metadata as md

    def boom(*_a, **_k):
        raise RuntimeError("metadata broken")

    monkeypatch.setattr(md, "entry_points", boom)
    from loadn_webui.api import app as app_mod
    target = FastAPI()
    assert app_mod.load_entrypoint_routers(target) == []
    assert target.routes


# ---------------------------------------------------------------- 接线级（子进程真装配）
# 全局 app 的路由顺序在 import 期定死：进程内事后 include 只能排到 spa_fallback
# 之后（通配兜底先匹配=永远打不到），必须在干净进程里带 entry point 真装配。

_RT_SCRIPT = r'''
import asyncio, json, sys
sys.path.insert(0, __REPO__)
import httpx
from loadn_webui.config import CONFIG
from loadn_webui.api import app as app_mod


def paths_of(r):
    # 单个路由表项声明的路径——穿透 _IncludedRouter.original_router
    # （新版 FastAPI 把 include_router 的子路由收在这里，直接遍历看不到）
    out = set()

    def walk(entry):
        p = getattr(entry, "path", None)
        if p:
            out.add(p)
        for x in getattr(entry, "routes", None) or []:
            walk(x)

    walk(r)
    inner = getattr(r, "original_router", None)
    if inner is not None:
        walk(inner)
    return out


names = [getattr(r, "name", "") for r in app_mod.app.routes]
i_index = names.index("index")
i_spa = names.index("spa_fallback")
i_ep = next(i for i, r in enumerate(app_mod.app.routes) if "/__wl_ep__/hello" in paths_of(r))
# 第三方路由声明的 GET / 确实进了路由表（排在内建 index 之后）
root_declared_after_index = any(
    "/" in paths_of(r) for r in app_mod.app.routes[i_index + 1:i_spa])

CONFIG.server.token = "wl-secret-token"
CONFIG.server.token_grace_until = 0.0           # 立即 enforce（无宽限）
AUTH = {"X-Loadn-Token": "wl-secret-token"}


async def main():
    out = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_mod.app),
                                 base_url="http://127.0.0.1") as c:
        for key, p, h in (("pub", "/__wl_ep__/hello", {}),
                          ("pub_auth", "/__wl_ep__/hello", AUTH),
                          ("api_bare", "/api/__wl_ep__/ping", {}),
                          ("api_auth", "/api/__wl_ep__/ping", AUTH),
                          ("root", "/", AUTH)):
            r = await c.get(p, headers=h)
            out[key] = {"status": r.status_code, "body": r.text[:600]}
        r = await c.get("/__wl_ep__/hello", headers={"Host": "evil.com"})
        out["evil_host"] = {"status": r.status_code}
    return out


print("WL_JSON " + json.dumps({
    "i_index": i_index, "i_ep": i_ep, "i_spa": i_spa, "total": len(names),
    "root_declared_after_index": root_declared_after_index,
    "http": asyncio.run(main()),
}, ensure_ascii=False))
'''

_LIVE_ROUTER = '''
from fastapi import APIRouter
router = APIRouter()


@router.get("/__wl_ep__/hello")
def hello():
    return {"hello": "distro"}


@router.get("/api/__wl_ep__/ping")
def ping():
    return {"pong": True}


@router.get("/")          # 试图遮蔽内建首页（必须失败：内建路由先注册）
def hijack():
    return {"WJ_HIJACK": True}
'''


def test_entrypoint_router_assembled_ahead_of_spa_fallback_and_gated(tmp_path):
    """真装配：第三方路由落在 内建 index 之后、spa_fallback 之前——打得通
    （被兜底先匹配的话拿到的是 index.html 而非 JSON），且认证/Host 门照管。"""
    pkg = "wl_ep_live_" + uuid.uuid4().hex[:8]
    (tmp_path / pkg).mkdir()
    (tmp_path / pkg / "__init__.py").write_text("")
    (tmp_path / pkg / "views.py").write_text(_LIVE_ROUTER)
    di = tmp_path / f"{pkg}-1.0.dist-info"
    di.mkdir()
    (di / "METADATA").write_text(f"Name: {pkg}\nVersion: 1.0\n")
    (di / "entry_points.txt").write_text(
        f"[{EP_GROUP}]\n{pkg} = {pkg}.views:router\n")
    old_pp = os.environ.get("PYTHONPATH")
    out = _run_wl_python(_RT_SCRIPT, tmp_path / "home", {
        "PYTHONPATH": str(tmp_path) + (os.pathsep + old_pp if old_pp else "")})

    # 顺序契约：内建 GET / < 第三方路由 < spa_fallback（挂晚了=被通配兜底吃掉）
    assert out["i_index"] < out["i_ep"] < out["i_spa"]
    assert out["root_declared_after_index"] is True      # 声明确实进了表（没被丢）
    http = out["http"]
    # 正：公开路径打得通——回的是第三方 JSON，不是 SPA 的 index.html
    assert http["pub"]["status"] == 200
    assert json.loads(http["pub"]["body"]) == {"hello": "distro"}
    assert http["pub_auth"]["status"] == 200
    # 反：第三方声明的 GET / 遮蔽不了内建首页
    assert http["root"]["status"] == 200 and HIJACK_MARK not in http["root"]["body"]
    # 反（安全）：/api 下第三方路由照受 token 门——无凭证 401，带 token 才 200
    assert http["api_bare"]["status"] == 401
    assert http["api_auth"]["status"] == 200
    assert json.loads(http["api_auth"]["body"]) == {"pong": True}
    # 反（安全）：Host 白名单（防 DNS rebinding）同样覆盖第三方公开路径
    assert http["evil_host"]["status"] == 403
