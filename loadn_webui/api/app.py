"""FastAPI 装配：lifespan（单实例闸/孤儿回收/重启恢复）、W0 Web 面加固、SSE、静态前端。

W0（2026-09-22，T1 零点击 RCE 链修复）：
- Host 白名单（回环 ∪ server.extra_hosts ∪ share 域名）——防 DNS rebinding；
- token 认证强制（Bearer / X-Workdaddy-Token / ?token= 兼容 / SSE 一次性 ticket），
  机生 token 14 天宽限 warn→enforce，比较常量时间；
- 管理面（skills/skillhub/tools/settings/schedules 非 GET）独立 X-Workdaddy-Admin
  头，无宽限立即 enforce——跨域简单请求带不了自定义头，天然免疫 CSRF；
- /docs、/openapi.json、/redoc 纳入认证；
- frontend/dist 存在则挂 SPA（非 /api 404 → index.html fallback）。白标缝两条：
  前端目录可显式覆盖（server.frontend_dist / LOADN_WEBUI_FRONTEND_DIST，
  `_resolve_dist`——显式指定即不回落上游 UI）；entry point 组
  ``loadn.webui.routers`` 的第三方路由晚于全部内建路由、早于 SPA fallback
  挂载（`load_entrypoint_routers`，范式同 engines 的 entry point 注册表）。
"""
from __future__ import annotations

import asyncio
import fcntl
import gzip
import hmac
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from ..claude_runner import reap_orphans
from ..config import CONFIG, PATHS, admin_token_value, resolve_runtime_token
from ..engine import ENGINE
from ..integrations.share import share_router
from ..util import get_logger
from . import routes
from .sse import event_stream

log = get_logger(__name__)

# 单实例锁持有句柄（进程生命周期内不能被 GC 关闭释放）
_SERVE_LOCK_FH = None
_EGRESS: list = [None]             # W5.1 代理实例（lifespan 起/停）

# SSE 一次性 ticket（W0.3）：ticket -> 过期 epoch。single-use（验证即摘除）+30s。
_TICKET_TTL_S = 30
_TICKETS: dict[str, float] = {}

# 管理面前缀（W0.4）：非 GET/HEAD/OPTIONS 一律要求 X-Workdaddy-Admin。
_ADMIN_PREFIXES = ("/api/skills", "/api/skillhub", "/api/tools",
                   "/api/settings", "/api/admin",
                   "/api/memory")
# 多用户批2：/api/hooks 与 /api/schedules 写面降为普通面——owner 复核在
# 路由内（建号落主/列表过滤/patch+delete 属主 404）；hooks 触发面 token
# 即凭证不变

# 管理面敏感读清单（AC-1.1 读面分级）：cookie 登录用户对这些 GET 也要求
# admin 角色——凭证平台名/审计流/安全姿态/外联域名/渠道绑定/目标策略/
# 全量设置属平台级数据，普通用户可读与「属主隔离」承诺相悖（横向信息
# 泄露面）。token 双头通道不判（CLI/存量部署语义不变，W0 测试锁定）。
# /api/admin/tasks 不在此列：路由内已做属主过滤（非 admin 只见自己的）。
_ADMIN_READ_PREFIXES = ("/api/admin/vault", "/api/admin/security",
                        "/api/admin/audit", "/api/admin/egress",
                        "/api/admin/channels", "/api/admin/target-policy",
                        "/api/admin/approvals", "/api/admin/resources",
                        "/api/admin/system", "/api/settings")

# 会话级破坏性端点（W6.4）：路径形如 /api/sessions/{sid}/kill，前缀表
# 表达不了通配，按末段判定（kill/rollback/unlock 非法 GET 一律双头）
_SESSION_ADMIN_SUFFIXES = ("kill", "rollback", "unlock")

# 宽限期告警限流（5 分钟一条，防日志刷屏）
_GRACE_WARN_EVERY_S = 300
_last_grace_warn = 0.0


def _issue_ticket() -> str:
    now = time.time()
    for t in [t for t, exp in _TICKETS.items() if exp < now]:
        _TICKETS.pop(t, None)
    ticket = secrets.token_urlsafe(24)
    _TICKETS[ticket] = now + _TICKET_TTL_S
    return ticket


def _norm_host(host: str) -> str:
    """Host 头归一（去端口；IPv6 字面量去方括号）。"""
    h = (host or "").strip().lower()
    if h.startswith("["):                     # [::1]:8792 / [::1]
        return h.split("]")[0].lstrip("[")
    return h.rsplit(":", 1)[0] if ":" in h else h


def _allowed_hosts() -> set[str]:
    hosts = {"127.0.0.1", "localhost", "::1"}
    hosts |= {_norm_host(h) for h in (CONFIG.server.extra_hosts or [])}
    base = (getattr(CONFIG.share, "base_url", "") or "").strip()
    if base:
        hosts.add((urlsplit(base).hostname or "").lower())
    return hosts


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _SERVE_LOCK_FH
    from ..config import ensure_dirs, migrate_legacy_db
    from ..scheduler import get_scheduler
    app.state.loop = asyncio.get_running_loop()   # 同步路由线程安全投递用
    ensure_dirs()
    resolve_runtime_token()   # W0.1：token 空 → 生成 var/server_token + 14 天宽限
    _mig = migrate_legacy_db()   # R2.5：旧 var/workdaddy.db → var/loadn.db（copy）
    if _mig is not None:
        log.info("[R2.5] 旧库迁移完成 → %s", _mig)
    # 三轮修（backlog 清）：session_events 启动全局清扫——保留策略原本
    # 只在该会话下一 turn 收尾时触发（长期不活跃会话的存量永不收缩，
    # 生产 63% 超期）。'*' 广播行由调度 tick 常态清（另一路）
    try:
        from datetime import datetime, timedelta

        from .. import db as _db
        cutoff = (datetime.now(UTC)
                  - timedelta(days=CONFIG.run.events_retain_days
                              + 1)).isoformat()
        final = ("done", "error", "stopped", "interrupted")
        marks = ",".join("?" * len(final))
        with _db.conn() as c:
            cur = c.execute(
                f"DELETE FROM session_events WHERE turn_id IN ("
                f"SELECT id FROM turns WHERE status IN ({marks}) "
                f"AND COALESCE(started_at,'') != '' "
                f"AND COALESCE(started_at,'') < ?) AND session_id != '*'",
                (*final, cutoff))
            gone = cur.rowcount or 0
            gone += _db.prune_broadcast(c, cutoff)
        if gone:
            log.info("启动清扫：过期事件行 %d", gone)
    except Exception:                                      # noqa: BLE001
        log.exception("启动事件清扫失败（不阻断启动）")
    # 资源密钥明文 → vault（一次性；迁移后 config.yaml 密钥字段清空）
    from ..security import vault as vault_mod
    _moved = vault_mod.migrate_res_secrets()
    if _moved:
        log.info("[资源密钥] config.yaml 明文已迁 vault（AES-GCM）：%s", _moved)
    # W5.1：出口白名单代理（引擎 env 通道接管；enforce 由 security.egress_mode）
    from ..security.egress_proxy import EgressProxy
    try:
        from ..config import PATHS as _P
        _EGRESS[0] = EgressProxy(
            port=CONFIG.security.egress_proxy_port,
            uds_path=str(_P["run"] / "egress.sock"))
        CONFIG.security.egress_proxy_port = await _EGRESS[0].start()
    except OSError:
        log.exception("egress 代理绑定失败（多实例/端口占用）——本实例无代理")
    # W2：沙箱档位启动解析（探测→降档 fail-closed）+ sandbox_tier 审计留痕
    from ..security import sandbox as sandbox_mod
    sandbox_mod.resolve_and_audit()
    # 单实例闸（2026-09-17 事故）：双 serve 抢端口时，败者在 bind 失败前也会先跑
    # lifespan——孤儿清理/中断恢复会直接误伤胜者正在跑的 turn（systemd
    # Restart=always 每 5s 拉起僵尸实例，几小时内三批把活跃 turn 标成
    # interrupted，用户新消息 6 秒内被秒杀）。flock 排他：拿不到锁 = 已有实例
    # 在管平台，干净退出、不碰任何状态（配 unit Restart=on-failure 即不再重试）。
    _SERVE_LOCK_FH = open(PATHS["run"] / "serve.lock", "w")
    try:
        fcntl.flock(_SERVE_LOCK_FH, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.warning("serve.lock 已被持有（已有实例在跑），本实例直接退出")
        os._exit(0)
    # 顺序关键：先恢复收养（claimed pids）再清孤儿——否则幸存 worker 被误杀
    recovered = ENGINE.recover_after_restart()
    reaped = reap_orphans(skip=recovered["claimed_pids"])
    sched = get_scheduler(ENGINE)
    # 测试树禁服务端循环（LOADN_TEST_NO_SCHEDULER）：测试自己 tick——
    # 服务端 20s 扫描与测试 tick 的 due_jobs/claim 窗口竞态是 fire_once
    # 等 flaky 的根因（CAS 已堵双 fire，窗口仍窄存）
    import os as _os
    if not _os.environ.get("LOADN_TEST_NO_SCHEDULER"):
        sched.start()      # durable：停机期间到期的 job 重启后由首轮扫描补投
    # P11：内置 heartbeat 巡检 schedule（幂等；删 job 即关）
    from ..scheduler import ensure_heartbeat
    ensure_heartbeat(ENGINE)
    # P9 双向渠道：配置启用才起轮询线程（token 在 vault，白名单在 config）
    from ..integrations.channels import get_service
    _ch = get_service(ENGINE)
    if CONFIG.channels.telegram_enabled:
        _ch.start(loop=app.state.loop)
    log.info("loadn webui 启动：孤儿清理 %d，收养 %s 补记账 %s interrupted %d requeue %s",
             reaped, recovered["adopted"], recovered["finished"],
             recovered["interrupted"], recovered["requeued"])
    yield
    await sched.stop()
    from ..integrations.channels import get_service as _gs
    _gs(ENGINE).stop()
    if _EGRESS[0] is not None:
        await _EGRESS[0].stop()
    # 优雅停：turn 子进程独立 session 存活（配 systemd KillMode=process），
    # CancelledError 路径不杀——下次启动 recover_after_restart 收养续跑


def check_auth(request: Request) -> bool:
    """token 校验（常量时间）。通道：SSE ticket（single-use）> 头/Bearer/?token=。

    给了 ticket 参数即只认 ticket（无效直接拒，不回退 token——防混绕）。
    ?token= 为兼容通道（脚本/SSE 旧用法），宽限期结束次版本移除。
    """
    token = CONFIG.server.token
    if not token:
        return True
    tk = request.query_params.get("ticket")
    if tk is not None:
        exp = _TICKETS.pop(tk, None)          # single-use：取出即消费
        return exp is not None and exp >= time.time()
    # 生产实证（2026-10-08）：客户端存了含非 ASCII 的坏 token（粘贴整段
    # 提示文字进 token 框）→ compare_digest 对非 ASCII str 抛 TypeError
    # → 500。防御：统一 utf-8/replace 编码为 bytes 再比较（恒定耗时不减）
    def _cmp(supplied: str) -> bool:
        try:
            return hmac.compare_digest(
                supplied.encode("utf-8", "replace"), token.encode())
        except (AttributeError, UnicodeError):
            return False

    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and _cmp(auth[7:]):
        return True
    # 双名：X-Loadn-*（R9 品牌名）+ X-Workdaddy-*（存量 CLI/脚本兼容层）
    supplied = (request.headers.get("X-Loadn-Token", "")
                or request.headers.get("X-Workdaddy-Token", ""))
    if _cmp(supplied):
        return True
    if _cmp(request.query_params.get("token", "")):
        return True
    return False


def _in_grace() -> bool:
    g = CONFIG.server.token_grace_until
    return g > 0 and time.time() < g


def _grace_warn(request: Request) -> None:
    global _last_grace_warn
    now = time.time()
    if now - _last_grace_warn >= _GRACE_WARN_EVERY_S:
        _last_grace_warn = now
        days = max(0.0, (CONFIG.server.token_grace_until - now) / 86400)
        log.warning("[W0] token 宽限期内放行未认证请求 %s %s（剩 %.1f 天后强制认证；"
                    "前端刷新一次按提示输入 token 即可）",
                    request.method, request.url.path, days)


def _is_admin_plane(path: str, method: str) -> bool:
    if method in ("GET", "HEAD", "OPTIONS"):
        return False
    if path.startswith(_ADMIN_PREFIXES):
        return True
    return (path.startswith("/api/sessions/")
            and path.rsplit("/", 1)[-1] in _SESSION_ADMIN_SUFFIXES)


def _admin_read_required(path: str, method: str) -> bool:
    """敏感读面（AC-1.1）：cookie 用户需 admin 角色；token 通道不判。"""
    return (method in ("GET", "HEAD")
            and path.startswith(_ADMIN_READ_PREFIXES))


app = FastAPI(title="loadn webui", lifespan=lifespan)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """W0：token 认证（/api + /docs + /openapi.json + /redoc）+ 管理面 admin 头。

    /share（公开只读设计）与 SPA 静态资源不设防——SPA 加载本身无敏感数据，
    且 token 输入页需要先能加载。管理面无宽限：token 生效即要求 admin 头
    （跨域简单请求带不了自定义头 → CSRF 免疫，T1a）。
    """
    path = request.url.path
    token = CONFIG.server.token
    # 八轮（多用户）：cookie 会话通道——有效会话即认证通过（user 挂
    # request.state 供属主判定）；/api/auth/* 自带校验不在此拦
    from ..security import userauth as _ua
    request.state.user = _ua.session_user(
        request.cookies.get(_ua.COOKIE_NAME, ""))
    _ua.set_current_user(request.state.user)   # sync 路由线程池取上下文
    if path.startswith("/api/auth/"):
        return await call_next(request)
    if request.state.user is not None:
        # 已登录：普通面放行；管理面（含敏感读面 AC-1.1）要求 admin 角色
        # （token 双头通道继续兼容——CLI/存量部署不经 cookie）
        if request.state.user["role"] != "admin" and (
                _is_admin_plane(path, request.method)
                or _admin_read_required(path, request.method)):
            return JSONResponse({"error": "admin required"}, status_code=403)
        return await call_next(request)
    protected = (path.startswith("/api") or path in ("/docs", "/openapi.json")
                 or path.startswith(("/docs", "/redoc")))
    if token and protected:
        # 1) 管理面：独立 admin 头（先查，无宽限）
        if _is_admin_plane(path, request.method):
            admin = admin_token_value()
            supplied = (request.headers.get("X-Loadn-Admin", "")
                        or request.headers.get("X-Workdaddy-Admin", ""))
            if not supplied or not hmac.compare_digest(supplied, admin):
                return JSONResponse({"error": "admin required"}, status_code=403)
            return await call_next(request)
        # 2) 普通面：token（宽限期内无凭证放行+限流告警）
        if not check_auth(request):
            if _in_grace():
                _grace_warn(request)
            else:
                return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/api/sse-ticket")
async def sse_ticket(request: Request):
    """W0.3 SSE 一次性票：EventSource 带不了自定义头，先认证取票再连流。"""
    return {"ticket": _issue_ticket(), "expires_in": _TICKET_TTL_S}


@app.middleware("http")
async def host_guard_middleware(request: Request, call_next):
    """W0.2 Host 白名单（防 DNS rebinding）。

    Starlette 后注册 = 外层：须在 auth 之前执行（定义在本文件 auth 之后注册）。
    """
    host = _norm_host(request.headers.get("host", ""))
    if not host or host not in _allowed_hosts():
        bad = request.headers.get("host")
        log.warning("[W0] Host 拒绝：%r 不在白名单", bad)
        # 响应里给路标（v0.7.89）：远程按 IP/域名访问时最常见的 403——不说明白用户
        # 只会以为服务没起来（2026-12-08 全新安装实证：容器 IP 访问只拿到 forbidden host）
        return JSONResponse({
            "error": "forbidden host",
            "hint": (f"Host {bad!r} 不在白名单（防 DNS rebinding：回环 ∪ server.extra_hosts）——"
                     "远程访问请把访问用的 IP/域名加入 config.yaml server.extra_hosts 后重启"),
        }, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def gzip_json_middleware(request: Request, call_next):
    """只压 JSON 响应（SSE/文件下载不动——gzip 缓冲会拖垮流式输出）。

    远程打开大会话：messages blocks_json 明细动辄数 MB 裸传，gzip 后 ~1/8。
    客户端 httpx/浏览器对 Content-Encoding 全部透明解压。"""
    resp = await call_next(request)
    if (resp.status_code != 200
            or "gzip" not in request.headers.get("accept-encoding", "")
            or not resp.headers.get("content-type", "").startswith("application/json")):
        return resp
    body = b"".join([chunk async for chunk in resp.body_iterator])
    gz = gzip.compress(body, 6) if len(body) >= 1024 else body
    # 重建 Response 必须承袭原响应自定义头（如 ingest 直通道的 CORS 头），
    # 只排除由本中间件/传输层重新生成的表示头
    headers = {k: v for k, v in resp.headers.items()
               if k.lower() not in ("content-length", "content-encoding", "vary",
                                    "content-type", "server", "date")}
    headers["Vary"] = "Accept-Encoding"
    if len(gz) < len(body):
        headers["Content-Encoding"] = "gzip"
        return Response(content=gz, status_code=200,
                        media_type="application/json", headers=headers)
    return Response(content=body, status_code=200,
                    media_type="application/json", headers=headers)


from .routes import auth as auth_routes  # noqa: E402

app.include_router(auth_routes.router)
app.include_router(routes.router)


# 预览渲染资源（v0.7.64）：md?render=html 的自包含文档引用站内 mermaid
# UMD 单文件（IIFE 全量，无懒加载 chunk 依赖）。双路径：源码树
# node_modules（开发态）→ 包内 exporter/static（release build 时拷入）。
# 注册须早于下方 spa_fallback（显式路径优先通配）；内容随版本更新，
# 缓存一天。
# /share 公开只读路由（auth 中间件只护 /api）：注册须早于下方 spa_fallback
app.include_router(share_router)
# P3：webhook 公开触发面（/hooks/{token}，token 即凭证——在 /api 外，
# auth 中间件不护；host_guard 照守）。须早于 spa_fallback 注册。
from .routes.hooks import pub as hooks_pub_router  # noqa: E402

app.include_router(hooks_pub_router)


@app.get("/api/sessions/{sid}/events")
async def sse_events(sid: str, request: Request):
    # 多用户：属主收口走详情/消息/live 同一道门。此前只判「会话存在」——任何登录
    # 用户拿到会话 id（截图/分享链接里就有）即可订阅他人的实时输出（2026-12-12
    # 双用户实测 200）。token 通道 user=None 照旧放行（CLI/存量部署语义不变）。
    from .routes._common import _get_session_or_404
    _get_session_or_404(sid)
    return await event_stream(sid, request)


# ---------------------------------------------------------------- 静态前端（SPA）
def _resolve_dist(override: str | None = None, default: Path | None = None,
                  bundled: Path | None = None) -> Path:
    """前端产物目录解析（白标缝，tests/test_whitelabel_seams.py 对赌）。

    override = 显式指定（server.frontend_dist / env LOADN_WEBUI_FRONTEND_DIST，
    config 加载期已规范化为绝对路径）：**只认它**——目录暂缺 index.html 也不
    回落上游 UI（发行版配错路径宁可 api-only，不可露出上游品牌界面）。
    index()/spa_fallback 每请求现查 index.html，目录后到的构建产物免重启生效。
    未覆盖：源码树 CODE_ROOT/ui/dist（PATHS["frontend_dist"]）优先 → 包内
    loadn_webui/frontend/dist 回落（wheel 形态 PyPI 用户开箱有 UI）→ 两处皆无
    才 api-only。default/bundled 参数仅供测试注入落点（缺省=真实位置）。
    """
    if override:
        p = Path(override)
        if not (p / "index.html").exists():
            log.warning("[白标] server.frontend_dist=%s 下无 index.html——api-only"
                        "（显式覆盖不回落上游 UI；构建产物就位后免重启生效）", p)
        return p
    dist = default if default is not None else PATHS["frontend_dist"]
    if (dist / "index.html").exists():
        return dist
    # app.py 位于 loadn_webui/api/ 子包——包根需两级 parent
    pkg_bundled = bundled if bundled is not None else (
        Path(__file__).resolve().parent.parent / "frontend" / "dist")
    if (pkg_bundled / "index.html").exists():
        return pkg_bundled
    return dist


_DIST = _resolve_dist(CONFIG.server.frontend_dist)


@app.get("/")
async def index():
    p = _DIST / "index.html"
    if p.exists():
        return FileResponse(p, headers={"Cache-Control": "no-store"})
    return JSONResponse({"name": "loadn webui", "status": "api-only",
                         "hint": "frontend/dist 不存在；API 文档见 /docs"},
                        # 与 dist 分支同语义：未构建落点也不可被代理缓存
                        # （构建部署后切换不落灰；/assets 404 门同款 no-store）
                        headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- 第三方路由（白标缝）
# entry point 组 ``loadn.webui.routers``：发行版/第三方包在自身 pyproject 声明
#     [project.entry-points."loadn.webui.routers"]
#     quantman = "quantman_web.api:router"      # APIRouter 实例或零参 callable
# 平台装配期挂载，范式同 engines/__init__.py 的 load_entrypoint_engines：单项
# 加载失败只告警、不炸平台。**位置契约**：晚于全部内建路由（含 GET /——同名
# 遮蔽不了内建面，内建行为不因装了第三方包而变），早于下方 spa_fallback
# （通配兜底按注册序匹配，晚于它注册的路由永远匹配不到）。中间件栈（Host
# 白名单 / token 认证 / gzip）对第三方路由同样生效：挂 /api 下即受 token 门
# 管辖；挂在 /api 外的公开面须自带凭证（同 /share、/hooks 先例）。
ROUTERS_ENTRYPOINT_GROUP = "loadn.webui.routers"


def load_entrypoint_routers(target: FastAPI | None = None) -> list[str]:
    """第三方路由挂载：include entry point 组 ``loadn.webui.routers`` 的 APIRouter。

    值须是 APIRouter 实例（或返回它的零参 callable）。返回成功挂载的 entry
    point 名；非 APIRouter / 加载异常只告警跳过（第三方代码不该能挡住启动）。
    target 缺省=本模块 app（测试可传独立 FastAPI 实例，不动全局路由表）。
    """
    import warnings
    from importlib.metadata import entry_points
    app_target = target if target is not None else app
    loaded: list[str] = []
    try:
        eps = entry_points(group=ROUTERS_ENTRYPOINT_GROUP)
    except Exception:                      # noqa: BLE001 — 老 Python 兼容
        return loaded
    for ep in eps:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                obj = ep.load()
            router = obj() if callable(obj) and not isinstance(obj, APIRouter) else obj
            if isinstance(router, APIRouter):
                app_target.include_router(router)
                loaded.append(ep.name)
                log.info("第三方路由挂载：%s (%s) routes=%d",
                         ep.name, ep.value, len(router.routes))
            else:
                log.warning("entry point %s 不是 APIRouter，跳过", ep.name)
        except Exception:                  # noqa: BLE001
            log.warning("第三方路由 %s 加载失败（忽略）", ep.name, exc_info=True)
    return loaded


load_entrypoint_routers()   # import 即挂载（须早于下方 spa_fallback，见上）


@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    if full_path.startswith(("api", "docs", "openapi.json", "redoc")):
        return JSONResponse({"error": "not found"}, status_code=404)
    if full_path:
        p = (_DIST / full_path).resolve()
        try:
            p.relative_to(_DIST.resolve())
        except ValueError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if p.is_file():
            # 构建产物带内容哈希（index-<hash>.js/css）→ 不可变缓存一年：
            # 代理/浏览器缓存正确响应是安全且想要的。升级窗口期 dist 半切换
            # 时的缺文件见下方 assets 门——绝不能落进 index.html fallback
            return FileResponse(p, headers={
                "Cache-Control": "public, max-age=31536000, immutable"})
        if full_path.startswith("assets/"):
            # **缓存投毒断根（v0.6.9 实证修复）**：/assets/ 下缺文件若回
            # index.html（200 text/html），代理会把这个响应当 css/js 缓存
            # ——浏览器拒载（MIME 严格检查）= 全站裸样式，且缓存毒性持续
            # 到过期。哈希名缺失只可能是升级半切换瞬态 → 干净 404 + no-store
            return JSONResponse({"error": "asset not found"},
                                status_code=404,
                                headers={"Cache-Control": "no-store"})
    idx = _DIST / "index.html"
    if idx.exists():
        return FileResponse(idx, headers={"Cache-Control": "no-store"})
    return JSONResponse({"error": "not found"}, status_code=404)
