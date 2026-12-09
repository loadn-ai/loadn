"""发布-升级-回滚系统（R7）：运行环境与代码仓库彻底剥离。

架构（docs/RELEASE.md）：
  /opt/loadn/releases/vX.Y.Z/   每版自包含（代码+venv+前端+行为资产默认值）
  /opt/loadn/current -> vX.Y.Z  原子符号链接（ln -sfn + mv -T 双步换）
  /opt/loadn/wheelhouse/        离线 wheel 缓存（按 lock 哈希+解释器版本复用）
  数据根 LOADN_WEBUI_HOME        原地不动（零迁移）

流水线：tag → build（archive/前端/venv/冒烟）→ upgrade（preflight/DB 备份/
等 idle/换指针/restart/healthcheck）→ 失败自动回滚（L1）。

stdlib-only（argparse/shutil/sqlite3/urllib/fcntl/subprocess）——随每个
release 分发，不依赖 fastapi；loadn-ops wrapper 保证 current venv 坏了
也能自救（回落 previous）。
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from datetime import UTC
from pathlib import Path

# ---------------------------------------------------------------- 路径常量

DEPLOY_ROOT = Path(os.environ.get("LOADN_DEPLOY_ROOT", "/opt/loadn"))
RELEASES_DIR = DEPLOY_ROOT / "releases"
WHEELHOUSE_DIR = DEPLOY_ROOT / "wheelhouse"
BUILD_DIR = DEPLOY_ROOT / "build"
STATE_DIR = DEPLOY_ROOT / "state"
LOGS_DIR = DEPLOY_ROOT / "logs"
CURRENT_LINK = DEPLOY_ROOT / "current"
DEPLOY_JSON = STATE_DIR / "deploy.json"
OPS_LOCK = STATE_DIR / "ops.lock"
OPS_LOG = LOGS_DIR / "ops.log"

DATA_ROOT = Path(os.environ.get("LOADN_WEBUI_HOME")
                 or Path.home() / ".loadn-data")  # 开源默认
def _health_url() -> str:
    """健康检查地址：跟随 server 配置（改端口后 ops 不失效）。

    独立进程（release build）可能无 config.yaml——回落默认端口与
    load_config 行为一致；导入 config 失败不炸 ops 主流程。
    """
    try:
        from .config import CONFIG
        host = CONFIG.server.host or "127.0.0.1"
        port = CONFIG.server.port or 8792
    except Exception:                                   # noqa: BLE001
        host, port = "127.0.0.1", 8792
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"                              # 探测走回环
    return f"http://{host}:{port}/api/health"
SMOKE_PORT = 8799


def _smoke_port() -> int:
    """冒烟端口：优先 SMOKE_PORT，被占（残留实例/其他项目服务撞端口）则
    向上找首个空闲——固定端口在共享主机上谁都能撞上（生产实证 2026-11-05：
    decting 项目的 probe_server 占 8799，两次 build 冒烟 bind 失败超时，
    手动起实例/health 全通——排障自舟）。"""
    import socket
    for port in range(SMOKE_PORT, SMOKE_PORT + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port          # 连不通=空闲
    return SMOKE_PORT                # 兜底（极端：连续 50 个全占）

# release 目录内必须存在的顶层（布局契约=CODE_ROOT 派生前提）
RELEASE_LAYOUT = ("loadn", "loadn_webui", "profiles", "prompts",
                  "pyproject.toml")

EXIT_OK = 0
EXIT_PRECONDITION = 2
EXIT_ROLLED_BACK = 3
EXIT_ROLLBACK_FAILED = 4


# ---------------------------------------------------------------- 基础设施

def _log(msg: str) -> None:
    """操作审计行（终端 + ops.log）。"""
    from datetime import datetime
    ts = datetime.now(UTC).isoformat(timespec="seconds")
    line = f"{ts} {msg}"
    print(line)
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with OPS_LOG.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def verify_engine_version(build_dir: Path, tag: str) -> None:
    """版本单一真源门：仓库版本必须已 bump 到 tag（v0.6.12 起取代盖章）。

    历史设计是 release 时把 tag 盖进构建树（仓库留 0.3.0），导致仓库版本
    与发布版本长期漂移（health 双版本困惑的根源）。现为 git 单一真源：
    loadn/__init__.py 与 pyproject.toml 在打 tag 前随功能提交一起 bump，
    build 时校验一致——不一致直接拒发（防「忘了 bump」静默漂移）。
    """
    import re
    for rel, pat in (("loadn/__init__.py", r'__version__\s*=\s*"[^"]*"'),
                     ("pyproject.toml", r'^version\s*=\s*"[^"]*"')):
        f = build_dir / rel
        txt = f.read_text()              # 缺文件=布局变化，让它在下面统一抛
        m = re.search(pat, txt, flags=re.M)
        ver = m.group(0).split('"')[1] if m else None
        if ver != tag.lstrip("v"):
            raise SystemExit(
                f"✗ 版本未对齐：{rel} 是 {ver}，tag 是 {tag}——"
                f"先 bump 版本再打 tag（版本随功能提交进 git，单一真源）")


@contextmanager
def _ops_lock():
    """flock 互斥——同一时刻只允许一个 ops 命令操作指针。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fh = OPS_LOCK.open("w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("✗ 另一个 ops 命令正在运行（ops.lock 被持有）", file=sys.stderr)
        fh.close()
        raise SystemExit(EXIT_PRECONDITION)
    try:
        yield
    finally:
        fh.close()


def _read_deploy_json() -> dict:
    try:
        return json.loads(DEPLOY_JSON.read_text())
    except (OSError, json.JSONDecodeError):
        return {"current": None, "previous": None, "history": []}


def _write_deploy_json(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    DEPLOY_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def _current_version() -> str | None:
    """current 符号链接指向的版本名（vX.Y.Z）。"""
    try:
        return CURRENT_LINK.resolve().name
    except OSError:
        return None


def _ver_key(name: str) -> tuple:
    """vX.Y.Z → (X, Y, Z) 数值键（语义排序）。非标准段按 0 处理兜后。

    字典序陷阱实测（2026-10-27）：sorted() 下 "v0.7.9" > "v0.7.53"——
    无版本参数 upgrade 误选 v0.7.9 而非 v0.7.53。此键修复该缺陷。
    """
    parts = name.lstrip("v").split(".")
    out = []
    for p in parts[:4]:
        digits = "".join(ch for ch in p if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out) if out else (0,)


def _list_releases() -> list[str]:
    if not RELEASES_DIR.exists():
        return []
    names = [d.name for d in RELEASES_DIR.iterdir()
             if d.is_dir() and d.name.startswith("v")
             and (d / "loadn_webui" / "ops.py").exists()]
    return sorted(names, key=_ver_key)


def _read_release_json(version: str) -> dict:
    p = RELEASES_DIR / version / "RELEASE.json"
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


# ---------------------------------------------------------------- 指针切换

def _switch_current(target: str) -> None:
    """原子换 current 符号链接：ln -s 到 tmp → mv -T rename(2) 原子替换。"""
    tmp = DEPLOY_ROOT / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(RELEASES_DIR / target)
    os.rename(tmp, CURRENT_LINK)


# ---------------------------------------------------------------- 版本命令

def cmd_versions() -> int:
    rels = _list_releases()
    if not rels:
        print("（无 release——先在代码仓执行 release build）")
        return 0
    dep = _read_deploy_json()
    cur = _current_version()
    print(f"{'版本':12s} {'git_sha':10s} {'built_at':20s} {'标记':10s} venv py")
    for v in rels:
        info = _read_release_json(v)
        sha = info.get("git_sha", "?")[:10]
        built = info.get("built_at", "?")[:19]
        marks = []
        if v == cur:
            marks.append("current")
        if v == dep.get("previous"):
            marks.append("previous")
        venv_ok = (RELEASES_DIR / v / ".venv" / "bin" / "python").exists()
        print(f"{v:12s} {sha:10s} {built:20s} {','.join(marks) or '-':10s}"
              f" {'✓' if venv_ok else '✗':4s} {info.get('python_version') or '-'}")
    return 0


def cmd_status() -> int:
    dep = _read_deploy_json()
    cur = _current_version()
    print(f"current:  {cur}")
    print(f"previous: {dep.get('previous')}")
    info = _read_release_json(cur) if cur else {}
    print(f"git_sha:  {info.get('git_sha', '?')[:16]}…")
    print(f"built_at: {info.get('built_at', '?')}")
    # 磁盘
    usage = shutil.disk_usage(DEPLOY_ROOT)
    print(f"deploy:   {DEPLOY_ROOT}（可用 {usage.free // (1<<30)}G）")
    # 引用旧 release 的活跃进程（turn 子进程可能还在跑旧 venv）
    if cur:
        for v in _list_releases():
            if v == cur:
                continue
            ref = _count_procs_referencing(v)
            if ref:
                print(f"⚠️  {v}: {ref} 个进程仍在引用（turn 收养中，不可 GC）")
    return 0


def _count_procs_referencing(version: str) -> int:
    """扫描 /proc 数有多少进程的 cmdline 或 cwd 含 release 路径。"""
    target = str(RELEASES_DIR / version)
    n = 0
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cmdline = (pid_dir / "cmdline").read_bytes().decode(errors="replace")
            cwd = os.readlink(pid_dir / "cwd")
            if target in cmdline or target in cwd:
                n += 1
        except OSError:
            continue
    return n


# ---------------------------------------------------------------- build

def cmd_release_build(tag: str, *, skip_ui: bool = False,
                      skip_smoke: bool = False) -> int:
    """从代码仓构建一个 release 到 releases/vX.Y.Z/。

    仅限在代码仓内执行（有 .git 且有 tag）。产物：
    loadn/ loadn_webui/ profiles/ prompts/ scripts/ ui/dist/ pyproject.toml
    RELEASE.json .venv/
    """
    repo = Path.cwd()
    if not (repo / ".git").exists():
        print("✗ release build 必须在代码仓内执行（cwd 无 .git）", file=sys.stderr)
        return EXIT_PRECONDITION

    # 校验 tag
    r = subprocess.run(["git", "tag", "-l", tag], cwd=repo, capture_output=True,
                       text=True)
    if r.stdout.strip() != tag:
        print(f"✗ tag {tag} 不存在（先 git tag {tag}）", file=sys.stderr)
        return EXIT_PRECONDITION

    # 校验树干净（tag 是发布闸门——脏树意味着发布内容不确定）
    r = subprocess.run(["git", "status", "--porcelain"], cwd=repo,
                       capture_output=True, text=True)
    if r.stdout.strip() and not skip_smoke:
        dirty = r.stdout.strip().split("\n")[:3]
        print(f"✗ 工作树有未提交改动：{dirty}（commit 后再 build，或 --skip-smoke 调试）",
              file=sys.stderr)
        return EXIT_PRECONDITION

    git_sha = subprocess.run(["git", "rev-parse", tag], cwd=repo,
                             capture_output=True, text=True).stdout.strip()

    # 1) git archive 导出
    build_dir = BUILD_DIR / tag
    if build_dir.exists():
        shutil.rmtree(build_dir)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[1/5] git archive {tag} → {build_dir}")
    subprocess.run(["git", "archive", tag, f"--prefix={tag}/",
                    f"--output={build_dir}.tar"], cwd=repo, check=True)
    subprocess.run(["tar", "-xf", f"{build_dir}.tar", "-C", BUILD_DIR], check=True)
    (BUILD_DIR / f"{tag}.tar").unlink()
    verify_engine_version(build_dir, tag)
    print(f"[1/5] 引擎包版本盖章 → {tag}（loadn --version 与平台 release 对齐）")

    # 2) 前端构建
    if not skip_ui:
        print("[2/5] npm run build（复用仓库 node_modules）")
        ui_src = repo / "ui"
        r = subprocess.run(["npm", "run", "build"], cwd=ui_src,
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            print(f"✗ 前端构建失败：{r.stderr[-300:]}", file=sys.stderr)
            return EXIT_PRECONDITION
        dist_src = ui_src / "dist"
        dist_dst = build_dir / "ui" / "dist"
        dist_dst.parent.mkdir(parents=True, exist_ok=True)
        if dist_dst.exists():
            shutil.rmtree(dist_dst)
        shutil.copytree(dist_src, dist_dst)
        # v0.7.64：mermaid UMD 单文件进包（/assets/mermaid.min.js 托管的
        # 回落位——md?render=html 预览文档引用；源码树走 node_modules）
        mmd = ui_src / "node_modules" / "mermaid" / "dist" / "mermaid.min.js"
        if mmd.is_file():
            static_dst = (build_dir / "loadn_webui" / "exporter" / "static")
            static_dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(mmd, static_dst / "mermaid.min.js")
    else:
        print("[2/5] 跳过前端构建（--skip-ui）")

    # 3) wheelhouse 预热
    lock_file = repo / "requirements.prod.lock"
    if not lock_file.exists():
        print("✗ requirements.prod.lock 不存在", file=sys.stderr)
        return EXIT_PRECONDITION
    lock_hash = _file_hash(lock_file)
    # venv 基础解释器先定：wheelhouse 按解释器版本分键（cp312 轮子装不进
    # 别的版本），预热也要用同一个解释器下载
    build_py = _build_python()
    if not build_py:
        return EXIT_PRECONDITION
    py_ver = _py_version(build_py) or (0, 0)
    wh = WHEELHOUSE_DIR / _wheelhouse_name(lock_hash, py_ver)
    print(f"[3/5] wheelhouse {wh.name}（{'命中' if wh.exists() else '预热中'}）"
          f"· 解释器 {build_py}（{'.'.join(map(str, py_ver))}）")
    if not wh.exists():
        wh.mkdir(parents=True)
        r = subprocess.run(
            [build_py, "-m", "pip", "download",
             "-r", str(lock_file), "-d", str(wh)],
            cwd=repo, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            shutil.rmtree(wh, ignore_errors=True)
            print(f"✗ wheelhouse 预热失败：{r.stderr[-300:]}", file=sys.stderr)
            return EXIT_PRECONDITION

    # 4) 先 mv 到 releases/（venv 必须在最终位置创建——console script 的
    #    shebang 嵌入绝对路径，先建后移会导致解释器路径指向已删除的 build/）
    RELEASES_DIR.mkdir(parents=True, exist_ok=True)
    dst = RELEASES_DIR / tag
    if dst.exists():
        print(f"⚠️  {dst} 已存在，覆盖")
        shutil.rmtree(dst)
    os.rename(build_dir, dst)
    build_dir = dst

    # venv 构建（在最终位置）
    print("[4/5] venv 构建（离线安装）")
    venv_dir = build_dir / ".venv"
    # 基础解释器由 _build_python 选定（≥ MIN_PY 且树在沙箱可见路径）：
    # venv 的 bin/python 是符号链→指向开发环境路径（/data/code/...）或 uv
    # 家目录时，沙箱不挂载即断（exit 126 实测根因）
    _venv_build(venv_dir, build_py, wh, lock_file, build_dir)

    # console script 自举改写（见 _patch_entry_scripts docstring：生产
    # agent 以 `python3 $CLI` 形态调用是宪法模板历史教法，系统解释器
    # 绕过 shebang 必炸 No module named——自举段让它任意解释器可跑）
    _patch_entry_scripts(venv_dir)

    # 5) RELEASE.json + 冒烟
    from datetime import datetime
    release_info = {
        "version": tag, "git_sha": git_sha, "tag": tag,
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "lock_hash": lock_hash,
        # venv 基础解释器（repair-venv 复用；无此键=3.10 时代的老 release）
        "python": build_py, "python_version": ".".join(map(str, py_ver)),
    }
    (build_dir / "RELEASE.json").write_text(
        json.dumps(release_info, ensure_ascii=False, indent=2))

    if not skip_smoke:
        print("[5/5] 冒烟测试（throwaway HOME，绝不碰生产数据根）")
        r = _smoke_test(build_dir)
        if r != 0:
            print(f"✗ 冒烟失败（exit {r}）", file=sys.stderr)
            shutil.rmtree(build_dir, ignore_errors=True)
            return EXIT_PRECONDITION

    # mv 已在 venv 构建前完成
    _log(f"release build {tag} sha={git_sha[:10]} lock={lock_hash} "
         f"py={'.'.join(map(str, py_ver))}")
    print(f"✓ release {tag} → {dst}")
    return EXIT_OK


def _file_hash(p: Path) -> str:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest()[:8]


# ---------------------------------------------------------------- venv 解释器

# 包 requires-python >=3.11（v0.7.85 起 3.10 退役——Pillow/soupsieve 的修复版
# 都要 3.11；tests/test_ops 对赌本常量与 pyproject 一致）。venv 的 bin/python 是
# 指向基础解释器的符号链，解释器树必须在沙箱可见路径（/usr、/opt）——uv 家目录
# 树（~/.local/share/uv）沙箱不挂载，引擎子进程 exit 126。
MIN_PY = (3, 11)
_PY_CANDIDATES = (
    "/usr/bin/python3",                    # 系统解释器（版本够时优先，沿用既有行为）
    "/usr/local/bin/python3.12", "/usr/local/bin/python3.11",
    "/opt/py312/bin/python3.12", "/opt/py311/bin/python3.11",   # 独立解释器树
)


def _py_version(exe: str) -> tuple[int, int] | None:
    """解释器 (major, minor)；跑不起来返 None。"""
    try:
        r = subprocess.run(
            [exe, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        major, minor = r.stdout.strip().split(".")
        return int(major), int(minor)
    except ValueError:
        return None


def _build_python() -> str | None:
    """建 venv 用的基础解释器（≥ MIN_PY）。找不到打印指引返 None（exit 2 语义）。

    顺序：$LOADN_BUILD_PYTHON（显式指定，不存在/版本不足直接拒）→
    _PY_CANDIDATES 首个可用且达标的 → sys.executable（非 Linux 无沙箱的兜底）。
    """
    env = os.environ.get("LOADN_BUILD_PYTHON", "").strip()
    cands = [env] if env else [*_PY_CANDIDATES, sys.executable]
    short: list[str] = []
    for exe in cands:
        if not exe or not Path(exe).is_file():
            if env:
                print(f"✗ LOADN_BUILD_PYTHON={exe} 不存在", file=sys.stderr)
                return None
            continue
        v = _py_version(exe)
        if v and v >= MIN_PY:
            return exe
        short.append(f"{exe}（{'.'.join(map(str, v)) if v else '不可执行'}）")
    if env:
        print(f"✗ LOADN_BUILD_PYTHON={env} 版本不足（需 ≥"
              f"{'.'.join(map(str, MIN_PY))}）", file=sys.stderr)
        return None
    print(f"✗ 找不到 Python ≥{'.'.join(map(str, MIN_PY))} 的解释器"
          "（包 requires-python 已提到 3.11，3.10 于 v0.7.85 退役）", file=sys.stderr)
    for s in short:
        print(f"  候选 {s} 版本不足", file=sys.stderr)
    print("  → 装一个 3.11/3.12（解释器树须在沙箱可见路径 /usr 或 /opt），"
          "或 LOADN_BUILD_PYTHON=/path/to/python3.12 显式指定", file=sys.stderr)
    return None


def _wheelhouse_name(lock_hash: str, py_ver: tuple[int, int]) -> str:
    """wheelhouse 目录名 = lock 哈希 + 解释器版本（轮子带 cpXY 标签不跨版本）。

    无后缀的旧名（v0.7.84 及更早）= 3.10 时代产物，仅 repair-venv 老 release 时沿用。
    """
    return f"{lock_hash}-py{py_ver[0]}{py_ver[1]}"


def _venv_build(venv_dir: Path, base_py: str, wh: Path,
                lock_file: Path | None, pkg_dir: Path) -> None:
    """base_py 建 venv → 离线装 pip/setuptools → lock 清单 → -e 装包本身。

    release build 与 repair-venv 共用（两条路径建出的 venv 必须同构）；
    任何一步失败由 check=True 抛 CalledProcessError，调用方按 exit 2 处理。
    """
    venv_python = venv_dir / "bin" / "python"
    subprocess.run([base_py, "-m", "venv", str(venv_dir)], check=True)
    subprocess.run(
        [str(venv_python), "-m", "pip", "install", "--no-index",
         "--find-links", str(wh), "setuptools>=61", "wheel", "pip",
         "-q"], check=True, timeout=300)
    if lock_file is not None and lock_file.exists():
        subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--no-index",
             "--find-links", str(wh), "-r", str(lock_file), "-q"],
            check=True, timeout=600)
    subprocess.run(
        [str(venv_python), "-m", "pip", "install", "--no-deps",
         "--no-build-isolation", "-e", str(pkg_dir), "-q"],
        check=True, timeout=300)


def _patch_entry_scripts(venv_dir: Path) -> None:
    """console script 自举改写（release build venv 构建后调用）。

    背景（2026-10-22 生产报障）：workspace 宪法模板历史教法
    ``python3 "$LOADN_CLI" r search …``（历史教法用旧品牌变量名）——以系统 python3 显式执行
    venv console script 时 shebang 被绕过，``from loadn_webui.cli
    import main`` 在系统解释器下必炸 ``No module named loadn_webui``
    （多个任务连环报障；v0.7.30 时段同坑当时仅 agent 侧绕过）。

    修法：在 pip 生成的 console script（loadn / loadn-web）shebang 之后
    插入自举段——目标包不可 import 时 re-exec 同目录 venv python
    （与 shebang 同源），任意解释器调用形态统一收敛到正确解释器；
    直接执行（shebang 生效）零影响。幂等（标记行已存在则跳过）。"""
    import re as _re
    for name in ("loadn", "loadn-web"):
        f = venv_dir / "bin" / name
        if not f.exists():
            continue
        src = f.read_text()
        if "_loadn_bootstrap" in src:
            continue
        m = _re.search(r"^from (\S+) import", src, _re.M)
        if not m:
            continue
        pkg = m.group(1)
        boot = (
            f"# _loadn_bootstrap: 任意解释器调用自举——`python3 <script>` 形态绕过\n"
            f"# shebang 时（目标包 {pkg} 在系统解释器不可达）re-exec 同目录\n"
            f"# venv python（与 shebang 同源）；直接执行不受影响。\n"
            "import os as _bos, sys as _bsys\n"
            "try:\n"
            f"    import {pkg}  # noqa: F401  探测包可达\n"
            "except ModuleNotFoundError:\n"
            "    # 防死循环哨兵：execv 继承 environ——re-exec 过仍失败=venv 真不可用\n"
            "    # （argv[0] 不可作判据：CPython 启动时把 sys.argv[0] 重写为脚本\n"
            "    # 路径，解释器自身的 argv[0] 被丢弃；realpath(executable) 亦不可——\n"
            "    # venv python 与系统 python3 常解析到同一二进制 symlink 链）\n"
            "    if _bos.environ.get('_LOADN_ENTRY_BOOT'):\n"
            "        raise\n"
            "    _py = _bos.path.join(_bos.path.dirname(_bos.path.abspath(__file__)), 'python')\n"
            "    if not _bos.path.exists(_py):\n"
            "        _py = _py + '3'\n"
            "    if _bos.path.exists(_py):\n"
            "        _bos.environ['_LOADN_ENTRY_BOOT'] = '1'\n"
            "        _bos.execv(_py, [_py, _bos.path.abspath(__file__)] + _bsys.argv[1:])\n"
            "    raise\n"
        )
        lines = src.splitlines(keepends=True)
        insert_at = 0
        for i, ln in enumerate(lines):
            if ln.startswith("#!"):
                insert_at = i + 1
                break
        lines.insert(insert_at, "\n" + boot)
        f.write_text("".join(lines))
        print(f"    bootstrap → {f.name}")


def _smoke_test(release_dir: Path) -> int:
    """在临时 HOME + 固定端口起一个实例，验 /api/health 后 kill。

    绝不碰生产数据根（双实例会触发 recover_after_restart 双收养+误杀）。
    """
    import tempfile
    with tempfile.TemporaryDirectory(prefix="loadn_smoke_") as tmp:
        env = {
            **{k: v for k, v in os.environ.items()
               if k in ("PATH", "HOME", "LANG")},
            "LOADN_WEBUI_HOME": tmp,
            "LOADN_STEALTH": "off",       # 冒烟不走 GLM
        }
        venv_python = release_dir / ".venv" / "bin" / "python"
        port = _smoke_port()
        proc = subprocess.Popen(
            [str(venv_python), "-m", "loadn_webui", "serve",
             "--port", str(port)],
            cwd=str(release_dir), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for _ in range(30):
                time.sleep(1)
                try:
                    resp = urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/health", timeout=3)
                    if resp.status == 200:
                        data = json.loads(resp.read())
                        rel = data.get("release", {})
                        ver = rel.get("version", "")
                        if ver and ver != release_dir.name:
                            print(f"  冒烟版本不符：{ver} ≠ {release_dir.name}")
                            return 1
                        print(f"  冒烟 ✓ /api/health 200（release={ver or 'N/A'}）")
                        return 0
                except Exception:          # noqa: BLE001
                    continue
            print("  冒烟超时（30s 无 health 响应）")
            return 1
        finally:
            proc.terminate()
            proc.wait(timeout=10)


# ---------------------------------------------------------------- upgrade

def refresh_default_assets(new_root: Path) -> int:
    """升级时刷新数据根**未定制**的默认行为资产（prompts/ + profiles/）。

    数据根同名文件覆盖代码根（behavior_dirs 数据根优先），但部署期复制
    的默认拷贝从不跟随版本更新——v0.7.2 的执行环境节曾被 v0.6.x 旧拷贝
    遮蔽（生产实证：新会话宪法缺节，agent 全程在 sandbox 容器打转）。
    profiles/ 同款潜伏（2026-10-22 实证：新增 chat 角色被数据根旧
    registry.yaml 遮蔽，仓内新增角色进不了老部署）。
    判定：数据根文件与**任一历史 release 的同名原版**逐字节相同 = 未
    定制的旧拷贝 → 用新版覆盖；全部不同 = 用户定制 → 保留不动。
    数据根**缺失**的默认文件直接拷入（新角色/新模板文件必须能落地）。
    """
    import filecmp

    from .config import PATHS
    n = 0
    for sub in ("prompts", "profiles"):
        data_dir = PATHS["root"] / sub
        new_dir = new_root / sub
        if not new_dir.is_dir():
            continue
        data_dir.mkdir(parents=True, exist_ok=True)
        for f in sorted(new_dir.iterdir()):
            if not f.is_file():
                continue
            dst = data_dir / f.name
            if not dst.exists():
                shutil.copy2(f, dst)          # 缺失=新默认文件直接落地
                n += 1
                continue
            pristine = any(
                (rel / sub / f.name).is_file()
                and filecmp.cmp(dst, rel / sub / f.name, shallow=False)
                for rel in RELEASES_DIR.iterdir() if rel.is_dir())
            if pristine:
                shutil.copy2(f, dst)
                n += 1
    if n:
        _log(f"refresh_default_assets: {n} 个未定制默认资产已跟随新版")
    return n


def _refresh_session_settings() -> int:
    """存量会话 settings 重刷（v0.7.6 执行域门：直跑档位 deny sandbox 容器
    bash）。write_settings 是 settings 唯一真源，重写幂等——scaffold/rerender
    只覆盖新会话与 profile 变更路径，存量会话靠升级时本扫描补写。"""
    try:
        from . import db as db_mod
        from . import profile as profile_mod
        from . import workspace as ws_mod
    except Exception:                                   # noqa: BLE001 — 扫描失败不阻断升级
        return 0
    n = 0
    try:
        with db_mod.conn() as c:
            rows = c.execute(
                "SELECT id, profile, workspace FROM sessions"
                " WHERE workspace IS NOT NULL").fetchall()
        for row in rows:
            try:
                prof = profile_mod.get(row["profile"] or "assistant")
                ws_mod.write_settings(Path(row["workspace"]), row["id"], prof)
                n += 1
            except Exception:                           # noqa: BLE001 — 单会话失败不拖累整体
                continue
    except Exception:                                   # noqa: BLE001
        return n
    return n


def cmd_upgrade(version: str | None = None, *, wait_idle: int = 1800,
                health_timeout: int = 90, no_backup: bool = False,
                yes: bool = False, require_idle: bool = False,
                resume: bool = True) -> int:
    """升级到指定版本（缺省=最新已 build 的）。失败自动回滚（L1）。

    resume（v0.7.89，默认开）：healthcheck 通过后对被 3.5 步优雅停的 turn 投递
    平台续跑消息——「stopped 可续」从「有个按钮」变成「真的会续」；--no-resume 关。"""
    with _ops_lock():
        rels = _list_releases()
        if not rels:
            print("✗ 无可用 release", file=sys.stderr)
            return EXIT_PRECONDITION
        target = version or rels[-1]
        if target not in rels:
            print(f"✗ {target} 不在 releases/（可用：{', '.join(rels[-3:])}）",
                  file=sys.stderr)
            return EXIT_PRECONDITION
        cur = _current_version()
        if target == cur:
            print(f"✓ 已是 {target}（current 就指向它）")
            return EXIT_OK

        # 1) preflight
        print(f"[1/5] preflight（目标 {target}）")
        problems = _preflight(RELEASES_DIR / target)
        if problems:
            for p in problems:
                print(f"  ✗ {p}", file=sys.stderr)
            return EXIT_PRECONDITION

        # 1.5) 严格模式：有活跃 turn 直接拒绝（动任何东西之前——DB 备份/
        #      资产重刷都不做）。沙箱任务升级必被打断（die-with-parent），
        #      直跑任务虽收养续跑但网页断流——非空闲升级须显式决策。
        if require_idle:
            active = _active_turns()
            if active:
                print(f"✗ --require-idle：{len(active)} 个活跃 turn 未完成，拒绝升级", file=sys.stderr)
                for t in active[:5]:
                    print(f"   · turn {t['id']}  {t['session_id']}", file=sys.stderr)
                return EXIT_PRECONDITION

        # 2) DB 备份
        if not no_backup:
            print("[2/5] DB 备份（backup API，保留 3 份）")
            _backup_db(target)
        # 2.5) 默认行为资产刷新（未定制的数据根 prompts 跟随新版——
        # 十三轮修：防旧拷贝遮蔽 release 模板）
        try:
            _n = refresh_default_assets(RELEASES_DIR / target)
            if _n:
                print(f"     默认资产刷新 { _n } 项（未定制拷贝）")
        except Exception as e:                          # noqa: BLE001
            print(f"  ⚠️ 默认资产刷新失败（不阻断）：{e}")
        # 2.6) 存量会话 settings 补写（执行域门——v0.7.6 起 off 档 deny
        # sandbox 容器 bash；三起生产实证的结构性防线）
        try:
            _m = _refresh_session_settings()
            print(f"     会话 settings 重刷 {_m} 个（执行域门）")
        except Exception as e:                          # noqa: BLE001
            print(f"  ⚠️ 会话 settings 重刷失败（不阻断）：{e}")

        # 3) 等 idle（升级对活跃 turn 的影响分两档：直跑档收养续跑——
        #    KillMode=process 幸存；沙箱档 die-with-parent 同死必被打断
        #    → interrupted+半程抢救，需用户手动「继续」——故非空闲升级须可见）
        print(f"[3/5] 等 idle（超时 {wait_idle}s，--wait-idle 0 跳过）")
        if wait_idle > 0:
            ok = _wait_idle(wait_idle, yes=yes)
            if not ok:
                return EXIT_PRECONDITION
        else:
            # 强切可见性（--yes 也打印——2026-10-26 v0.7.51 教训：静默强切
            # 打断两个生产任务且被标 done 假完成；历史 18 例同源）：先走
            # stop 优雅停（见 3.5），未能停的将被 restart 强制中断
            active = _active_turns()
            if active:
                print(f"  ⚠ 跳过等待：{len(active)} 个活跃 turn——将先走 stop 优雅停"
                      f"（stopped 可续），未能停的将被 restart 强制中断", file=sys.stderr)
                for t in active[:5]:
                    print(f"     · turn {t['id']}  {t['session_id']}", file=sys.stderr)

        # 3.5) 活跃 turn 优雅停（无条件——等 idle 通过后也可能有新 turn 竞态
        #      进场；无活跃时零成本直接过）：restart 裸停机会让引擎收 SIGTERM
        #      把半程 turn 收尾成 done（假完成，2026-10-26 v0.7.51 生产实证）。
        #      走平台 stop 通道 = 引擎正常停轮，turn 标 stopped（前端明示可续）
        active_before = _active_turns()          # 升级续跑的名单（见 5/5 之后）
        lingering = _graceful_stop_active()
        if lingering:
            print(f"  ⚠ {len(lingering)} 个 turn 未能优雅停止（restart 将强制中断）：",
                  file=sys.stderr)
            for t in lingering[:5]:
                print(f"     · turn {t['id']}  {t['session_id']}", file=sys.stderr)
        stopped = [t for t in active_before
                   if t["id"] not in {x["id"] for x in lingering}]

        # 4) 换指针 + restart
        print(f"[4/5] 切换 current: {cur} → {target}")
        old = cur
        _switch_current(target)
        r = subprocess.run(["sudo", "-n", "systemctl", "restart", "loadn"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            print(f"✗ systemctl restart 失败：{r.stderr[-200:]}", file=sys.stderr)
            # 自动回滚
            if old:
                print(f"  自动回滚 → {old}")
                _switch_current(old)
                subprocess.run(["sudo", "-n", "systemctl", "restart", "loadn"],
                               timeout=60)
            return EXIT_ROLLED_BACK

        # 5) healthcheck
        print(f"[5/5] healthcheck（超时 {health_timeout}s，验证 release={target}）")
        ok = _healthcheck(health_timeout, expect=target)
        dep = _read_deploy_json()
        if ok:
            dep["previous"] = old
            dep["current"] = target
            dep.setdefault("history", []).append({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "action": "upgrade", "from": old, "to": target,
                "result": "ok"})
            _write_deploy_json(dep)
            _log(f"upgrade {old} → {target} ok")
            print(f"✓ 升级成功：{target}（previous={old}）")
            # 5.5) 升级续跑（v0.7.89）：被 3.5 步停掉的 turn 不是任务结束——给它们
            #      投平台续跑，别让任务断在半路等用户自己发现。失败只提示不回滚
            #      （升级本身已成功）；未能优雅停的（lingering）不在此列，上面已点名。
            if stopped:
                if resume:
                    resumed = _resume_stopped_after_upgrade(stopped, target)
                    _log(f"resume after upgrade → {target}: "
                         f"{[(t['id'], t.get('new_turn')) for t in resumed]}")
                    print(f"  升级续跑：{len(resumed)}/{len(stopped)} 个被停 turn 已投递继续")
                else:
                    print(f"  --no-resume：{len(stopped)} 个被停 turn 未续跑——"
                          f"请到对应会话手动「继续」（turn "
                          f"{', '.join(str(t['id']) for t in stopped[:5])}）")
            return EXIT_OK

        # 失败 → 自动回滚
        print(f"✗ healthcheck 失败——自动回滚 → {old}", file=sys.stderr)
        if old:
            _switch_current(old)
            subprocess.run(["sudo", "-n", "systemctl", "restart", "loadn"],
                           timeout=60)
            time.sleep(3)
            rb_ok = _healthcheck(30, expect=old)
            dep.setdefault("history", []).append({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "action": "upgrade", "from": old, "to": target,
                "result": "failed_auto_rollback"})
            _write_deploy_json(dep)
            _log(f"upgrade {old} → {target} FAILED, rolled back to {old}")
            if rb_ok:
                print(f"✓ 已回滚到 {old}（服务正常）", file=sys.stderr)
                return EXIT_ROLLED_BACK
            print("✗✗ 回滚后 healthcheck 也失败！手动恢复见 docs/RELEASE.md L3",
                  file=sys.stderr)
            return EXIT_ROLLBACK_FAILED
        return EXIT_ROLLED_BACK


def _preflight(release_dir: Path) -> list[str]:
    problems = []
    # release 完整性
    for item in RELEASE_LAYOUT:
        if not (release_dir / item).exists():
            problems.append(f"release 缺 {item}")
    venv_py = release_dir / ".venv" / "bin" / "python"
    if not venv_py.exists():
        problems.append("release 缺 .venv")
    else:
        r = subprocess.run(
            [str(venv_py), "-c", "import loadn_webui, loadn"],
            cwd=str(release_dir), capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            problems.append(f"venv import 失败：{r.stderr[-150:]}")
    # 数据根
    for f in ("config.yaml", "var/loadn.db", "var/server_token"):
        p = DATA_ROOT / f
        if not p.exists():
            problems.append(f"数据根缺 {f}（{p}）")
        elif not os.access(p, os.R_OK):
            problems.append(f"不可读：{p}")
    # vault 属主警告（不阻断）
    vault = DATA_ROOT / "var" / "vault.enc"
    if vault.exists() and not os.access(vault, os.R_OK):
        print(f"  ⚠️  {vault} 不可读（属主 root？chown <运行用户> 后不再告警）")
    # 磁盘
    usage = shutil.disk_usage(DEPLOY_ROOT)
    if usage.free < 2 << 30:
        problems.append(f"磁盘可用 <2G（{usage.free >> 30}G）")
    return problems


def _backup_db(target: str) -> Path:
    """sqlite3 backup API（WAL 安全）→ var/backups/db-pre-<target>.db，保留 3 份。"""
    src = DATA_ROOT / "var" / "loadn.db"
    backups = DATA_ROOT / "var" / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    dst = backups / f"db-pre-{target}.db"
    src_conn = sqlite3.connect(str(src))
    dst_conn = sqlite3.connect(str(dst))
    with dst_conn:
        src_conn.backup(dst_conn)
    src_conn.close()
    dst_conn.close()
    # 保留 3 份：按 mtime 排序 + 刚写的 dst 永在保护集（文件名排序在
    # 版本号回退时会判反新旧，v0.3.0 备份把自己删掉的实测教训）
    old_files = sorted((f for f in backups.glob("db-pre-*.db") if f != dst),
                       key=lambda f: f.stat().st_mtime)
    for f in old_files[:-2]:
        f.unlink()
    print(f"  备份 → {dst}（{dst.stat().st_size >> 20}MB）")
    return dst


def _wait_idle(timeout_s: int, *, yes: bool = False) -> bool:
    """轮询 DB 等 turns 无 queued/running。超时询问（--yes 跳过=强切）。"""
    db = DATA_ROOT / "var" / "loadn.db"
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            n = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE status IN"
                " ('queued','running')").fetchone()[0]
            conn.close()
        except sqlite3.Error:
            n = 0  # DB 不可读时不阻塞（preflight 已单独检查）
        if n == 0:
            print("  idle ✓（无 queued/running turn）")
            return True
        print(f"  {n} 个活跃 turn，等待…（{int(time.monotonic()-t0)}s/{timeout_s}s）")
        time.sleep(30)
    if yes:
        # 实测勘误：沙箱 turn 带 --die-with-parent，主进程死=沙箱同死，
        # 「KillMode=process 幸存+收养」对沙箱 turn 不成立——强切必打断
        active = _active_turns()
        print(f"  超时但 --yes：强切（将打断 {len(active)} 个活跃 turn）",
              file=sys.stderr)
        for t in active[:5]:
            print(f"     · turn {t['id']}  {t['session_id']}", file=sys.stderr)
        if active:
            _log(f"upgrade FORCE-SWITCH sacrificing turns: "
                 f"{[t['id'] for t in active]}")
        return True
    print(f"  超时 {timeout_s}s——仍非 idle。加 --yes 强切或延长 --wait-idle",
          file=sys.stderr)
    return False


def _active_turns() -> list[dict]:
    """当前 queued/running 的 turn（强切点名 / 升级续跑用；mode 随原 turn）。"""
    db = DATA_ROOT / "var" / "loadn.db"
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        rows = conn.execute(
            "SELECT id, session_id, mode FROM turns WHERE status IN"
            " ('queued','running') ORDER BY id").fetchall()
        conn.close()
        return [{"id": r[0], "session_id": r[1], "mode": r[2]} for r in rows]
    except sqlite3.Error:
        return []


# 升级续跑消息（v0.7.89）：前缀「【平台通知」属引擎 _PLATFORM_USER_PREFIXES——
# 续跑判定器取「当前任务」时跳过它，不会把这条当成新的用户任务。
RESUME_AFTER_UPGRADE_TEXT = (
    "【平台通知】服务刚升级到 {target}，你上一轮是被平台升级流程优雅停止的——"
    "不是任务结束、也不是用户叫停。请从中断处继续执行当前任务：先核对工作区"
    "现场（PROGRESS/已改文件），不要重做已完成的步骤；上一条回复若只写了一半，"
    "补完后立即执行其「下一步」。")


def _resume_stopped_after_upgrade(stopped: list[dict], target: str) -> list[dict]:
    """升级成功后对被 3.5 步优雅停的 turn 投递平台续跑消息（走与自动续跑同一入口
    POST /api/sessions/{sid}/messages → ENGINE.submit，mode 随原 turn）。

    为什么要有这一步（2026-12-08 v0.7.88 生产实证）：升级把另一个会话正在跑的
    turn 优雅停成 stopped 后就没人管了——任务断在半路，要等用户自己发现再点
    「继续」。「可续」只是前端有个按钮，不是真的会续。

    排除发起升级的会话自身（环境变量 LOADN_SESSION_ID）：它的执行体在 upgrade
    子进程之外还活着，再投一条会与之并行。失败不阻断——升级已经成功，续跑只是
    善后；返回投递成功的 turn。
    """
    import urllib.error
    from urllib.parse import quote

    if not stopped:
        return []
    base = _health_url().rsplit("/api/health", 1)[0]
    tok = _health_token()
    me = os.environ.get("LOADN_SESSION_ID") or ""
    text = RESUME_AFTER_UPGRADE_TEXT.format(target=target)
    done: list[dict] = []
    for t in stopped:
        if t["session_id"] == me:
            print(f"  升级续跑：跳过发起升级的会话 {me}（其执行体仍在运行）")
            continue
        body = json.dumps({"text": text, "mode": t.get("mode") or "foreground"},
                          ensure_ascii=False).encode()
        # 会话 id 必须百分号编码：http.client 把请求行按 ASCII 编码，裸拼含中文的
        # sid（生产会话 id 全是「日期-中文标题」形态）抛 UnicodeEncodeError——被下面的
        # 「失败不致命」吞成「请手动继续」，升级续跑对全部生产会话静默失效
        # （v0.7.89 发版前复核抓出；对赌夹具原先只用 ASCII 的 "s-a"）。
        req = urllib.request.Request(
            f"{base}/api/sessions/{quote(t['session_id'], safe='')}/messages", data=body,
            method="POST", headers={"Content-Type": "application/json"})
        if tok:
            req.add_header("Authorization", f"Bearer {tok}")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.loads(r.read() or b"{}")
            new_tid = (d.get("turn") or {}).get("id")
            print(f"  升级续跑：turn {t['id']} → 新 turn {new_tid}（会话 {t['session_id']}）")
            done.append({**t, "new_turn": new_tid})
        except urllib.error.HTTPError as e:
            print(f"  ⚠ 升级续跑 turn {t['id']} 失败（HTTP {e.code}）——请在该会话手动「继续」",
                  file=sys.stderr)
        except Exception as e:                        # noqa: BLE001 网络层——不阻断
            print(f"  ⚠ 升级续跑 turn {t['id']} 失败：{e}——请在该会话手动「继续」",
                  file=sys.stderr)
    return done


def _graceful_stop_active(timeout_s: int = 30) -> list[dict]:
    """restart 前对活跃 turn 走平台 stop 通道（优雅收尾=stopped 可续）。

    生产实证（2026-10-26 v0.7.51）：--wait-idle 0 --yes 强切后裸 restart，
    直跑档引擎收 SIGTERM 把半程 turn 收尾成 done（假完成）——用户以为任务
    正常结束，实际工作断在半路。stop 事件让引擎走正常停轮：turn 标 stopped
    （前端明示、可手动「继续」）。语义：
      - HTTP 200 → 已受理，轮询等优雅收尾（默认 30s）
      - HTTP 404 → turn 已结束（无需停，视为成功）
      - 其他错误/超时 → 记入返回值（restart 兜底强制中断，调用方打印可见）
    幂等：无活跃 turn 时直接返回空。
    """
    import urllib.error

    active = _active_turns()
    if not active:
        return []
    tok = _health_token()
    base = _health_url().rsplit("/api/health", 1)[0]
    accepted: list[dict] = []
    lingering: list[dict] = []
    for t in active:
        try:
            req = urllib.request.Request(
                f"{base}/api/turns/{t['id']}/stop", method="POST")
            if tok:
                req.add_header("Authorization", f"Bearer {tok}")
            urllib.request.urlopen(req, timeout=5)
            accepted.append(t)
        except urllib.error.HTTPError as e:
            if e.code == 404:                  # 已结束——无需停
                accepted.append(t)
            else:
                print(f"  ⚠ stop turn {t['id']} 请求失败（HTTP {e.code}）",
                      file=sys.stderr)
                lingering.append(t)
        except Exception as e:                  # noqa: BLE001 网络层失败——restart 兜底
            print(f"  ⚠ stop turn {t['id']} 请求失败：{e}", file=sys.stderr)
            lingering.append(t)
    if not accepted:
        return lingering
    # 等优雅收尾（stop 事件 → 引擎停轮收尾要一点时间；DB 状态翻 done/stopped
    # 即离场）。超时仍在 queued/running 的如实上报。
    t0 = time.monotonic()
    acc_ids = {t["id"] for t in accepted}
    while time.monotonic() - t0 < timeout_s:
        still = {t["id"] for t in _active_turns()} & acc_ids
        if not still:
            return lingering
        time.sleep(2)
    for t in accepted:
        if t["id"] in {x["id"] for x in _active_turns()}:
            lingering.append(t)
    return lingering


def _health_token() -> str:
    """healthcheck 鉴权 token：人配 server.token > 机生 var/server_token。

    token 生效的生产面裸请求必 401（机生 token 14 天宽限期一过）——曾致
    upgrade healthcheck 误判失败连滚两级（2026-10-08 v0.7.0/v0.7.3/v0.7.5
    三连实证：新版本实际已在跑，纯探测无凭证）。
    """
    try:
        from .config import CONFIG
        if CONFIG.server.token:
            return CONFIG.server.token
    except Exception:                                   # noqa: BLE001 — 探测辅助
        pass
    p = DATA_ROOT / "var" / "server_token"
    try:
        return p.read_text().strip() if p.exists() else ""
    except OSError:
        return ""


def _healthcheck(timeout_s: int, *, expect: str | None = None) -> bool:
    """轮询 /api/health 至 200；expect 时验证 release 版本字段。

    带 Bearer 凭证（服务面 token 生效后裸探测 401，见 _health_token）。
    """
    tok = _health_token()
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            req = urllib.request.Request(_health_url())
            if tok:
                req.add_header("Authorization", f"Bearer {tok}")
            resp = urllib.request.urlopen(req, timeout=5)
            if resp.status == 200:
                if expect:
                    data = json.loads(resp.read())
                    rel = (data.get("release") or {}).get("version", "")
                    if rel != expect:
                        print(f"  health 200 但 release={rel} ≠ {expect}，等…")
                        time.sleep(3)
                        continue
                return True
        except Exception:                  # noqa: BLE001
            pass
        time.sleep(3)
    return False


# ---------------------------------------------------------------- rollback

def cmd_rollback(version: str | None = None, *, yes: bool = False) -> int:
    """回滚到指定版本（缺省=deploy.json 的 previous）。"""
    with _ops_lock():
        dep = _read_deploy_json()
        target = version or dep.get("previous")
        if not target:
            print("✗ 无回滚目标（deploy.json 无 previous，且未指定版本）",
                  file=sys.stderr)
            return EXIT_PRECONDITION
        if target not in _list_releases():
            print(f"✗ {target} 不在 releases/", file=sys.stderr)
            return EXIT_PRECONDITION
        cur = _current_version()
        if target == cur:
            print(f"✓ 已是 {target}")
            return EXIT_OK

        # schema_rev 门禁
        problems = _schema_gate(target)
        if problems and not yes:
            for p in problems:
                print(f"  ⚠️  {p}", file=sys.stderr)
            print("  加 --yes 确认回滚", file=sys.stderr)
            return EXIT_PRECONDITION

        print(f"回滚：{cur} → {target}")
        _switch_current(target)
        r = subprocess.run(["sudo", "-n", "systemctl", "restart", "loadn"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            print(f"✗ restart 失败：{r.stderr[-200:]}", file=sys.stderr)
            return EXIT_ROLLBACK_FAILED
        time.sleep(3)
        if _healthcheck(60, expect=target):
            dep["current"] = target
            dep["previous"] = cur
            dep.setdefault("history", []).append({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "action": "rollback", "from": cur, "to": target,
                "result": "ok"})
            _write_deploy_json(dep)
            _log(f"rollback {cur} → {target} ok")
            print(f"✓ 回滚成功：{target}")
            return EXIT_OK
        print("✗ 回滚后 healthcheck 失败", file=sys.stderr)
        return EXIT_ROLLBACK_FAILED


def _schema_gate(target: str) -> list[str]:
    """回滚 schema_rev 门禁：目标版本声明 rev < DB rev → 警告（additive-only
    契约下旧代码可跑新 schema，多余列无害）；目标缺列 → 无法检测（旧版
    RELEASE.json 可能没写 schema_rev），仅在两者都有时比对。"""
    problems = []
    db = DATA_ROOT / "var" / "loadn.db"
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        row = conn.execute(
            "SELECT value FROM kv WHERE key='schema_rev'").fetchone()
        conn.close()
        db_rev = int(row[0]) if row else 0
    except (sqlite3.Error, TypeError):
        return problems
    target_info = _read_release_json(target)
    target_rev = target_info.get("schema_rev", db_rev)  # 缺省视为同版
    if target_rev < db_rev:
        problems.append(
            f"schema_rev 降级：目标 {target}(rev={target_rev}) < "
            f"DB(rev={db_rev})——additive-only 契约下可跑（多余列无害）")
    return problems


# ---------------------------------------------------------------- GC

def cmd_gc(keep: int = 4) -> int:
    """清理旧 release（保护 current/previous/被进程引用/schema_rev 兜底）。"""
    with _ops_lock():
        rels = _list_releases()
        dep = _read_deploy_json()
        cur = _current_version()
        prev = dep.get("previous")
        # 受保护集合
        protected = set()
        if cur:
            protected.add(cur)
        if prev:
            protected.add(prev)
        # 被进程引用的
        for v in rels:
            if v not in protected and _count_procs_referencing(v):
                protected.add(v)
                print(f"  保护 {v}（{_count_procs_referencing(v)} 个进程引用）")
        # schema_rev 兜底：保留能看懂当前 DB schema 的最新版本
        if len(rels) > 1:
            protected.add(rels[-1])  # 最新的总是保留

        deletable = [v for v in rels if v not in protected]
        # keep = 总保留数下限；protected 数已超 keep 则全可删非保护项
        protected_count = len(protected & set(rels))
        to_keep_non_protected = max(0, keep - protected_count)
        to_delete = deletable[to_keep_non_protected:]
        if not to_delete:
            print("无待清理 release（全受保护或在保留数内）")
            return 0
        for v in to_delete:
            d = RELEASES_DIR / v
            size_mb = sum(f.stat().st_size for f in d.rglob("*")
                          if f.is_file()) >> 20
            shutil.rmtree(d)
            print(f"  删除 {v}（~{size_mb}MB）")
        _log(f"gc keep={keep} deleted={','.join(to_delete)}")
    return 0


# ---------------------------------------------------------------- repair-venv

def cmd_repair_venv(version: str) -> int:
    """从 wheelhouse 离线重建某 release 的 venv（L4 恢复路径）。"""
    rel_dir = RELEASES_DIR / version
    if not rel_dir.exists():
        print(f"✗ {version} 不存在", file=sys.stderr)
        return EXIT_PRECONDITION
    info = _read_release_json(version)
    lock_hash = info.get("lock_hash", "")
    recorded = info.get("python") or ""
    if recorded:
        # v0.7.85+：复用建包时的解释器（wheelhouse 按其版本分键）；解释器
        # 已不在则按规则重选（对应版本的 wheelhouse 不在会如实拒绝）
        py_ver = _py_version(recorded) if Path(recorded).is_file() else None
        if py_ver is None or py_ver < MIN_PY:
            recorded = _build_python() or ""
            if not recorded:
                return EXIT_PRECONDITION
            py_ver = _py_version(recorded) or (0, 0)
        wh = WHEELHOUSE_DIR / _wheelhouse_name(lock_hash, py_ver)
    else:
        # v0.7.84 及更早：3.10 时代 release——系统 python3 + 无后缀 wheelhouse
        recorded = "/usr/bin/python3"
        if not Path(recorded).exists():
            recorded = sys.executable       # 兜底（非 Linux 场景）
        wh = WHEELHOUSE_DIR / lock_hash
    if not wh.exists():
        print(f"✗ wheelhouse/{wh.name} 不存在（需从代码仓重建）", file=sys.stderr)
        return EXIT_PRECONDITION
    venv_dir = rel_dir / ".venv"
    if venv_dir.exists():
        shutil.rmtree(venv_dir)
    _venv_build(venv_dir, recorded, wh, rel_dir / "requirements.prod.lock", rel_dir)
    print(f"✓ venv 重建完成 → {venv_dir}（解释器 {recorded}）")
    _log(f"repair-venv {version} py={recorded}")
    return EXIT_OK
