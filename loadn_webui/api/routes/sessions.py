"""会话生命周期：建/列/详情/参数覆盖/删 + egress 视图/live 转发/快照回滚/熔断。"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request

from ... import artifacts as art
from ... import db as db_mod
from ... import profile as profile_mod
from ... import skills as skills_mod
from ... import workspace as ws_mod
from ...config import CONFIG
from ...engine import ENGINE

router = APIRouter(prefix="/api")

from ._common import (
    MSG_PAGE,
    _apply_partition_mutex,
    _fold_blocks,
    _get_session_or_404,
    _job_fields,
)


@router.post("/sessions")
async def create_session(body: dict):
    # 默认标题不再硬编码「新任务」：零输入时由 workspace 层落时间短语，
    # 且目录名免词（纯时间戳+随机）
    title = (body.get("title") or body.get("first_message") or "").strip()[:80]
    prof_name = body.get("profile") or "auto"
    text_probe = f"{title} {body.get('first_message') or ''}"
    prof = (profile_mod.get(prof_name) if prof_name != "auto"
            else profile_mod.auto_match(text_probe))
    skills = body.get("skills")
    if skills is None:
        skills = list(prof.skills)
    mcp = body.get("mcp") or None
    project_id = (body.get("project_id") or "").strip() or None
    category_id = body.get("category_id")   # 分类内直接新建：落位即分类
    # 规划默认档（2026-11-23）：新会话取 CONFIG.plan.default_mode（生产 2=
    # 自动），body.plan_mode 可显式指定 0/1/2。校验前置（坏值不留下半成品
    # 会话）；赋值在首条消息投递前——首条消息即参与规划判定。只作用于新建。
    if "plan_mode" in body:
        _pm = body["plan_mode"]
        if isinstance(_pm, bool):
            _pm = 1 if _pm else 0
        if not isinstance(_pm, int) or _pm not in (0, 1, 2):
            raise HTTPException(
                400, "plan_mode 需为 0（关）| 1（一律先规划）| 2（自动）")
    else:
        _pm = CONFIG.plan.default_mode
    if category_id is not None:
        with db_mod.conn() as c:
            if not isinstance(category_id, int) or db_mod.get_category(c, category_id) is None:
                raise HTTPException(404, f"category 不存在: {category_id}")
    if project_id:
        with db_mod.conn() as c:
            proj = db_mod.get_project(c, project_id)
        if proj is None or proj["status"] != "active":
            raise HTTPException(404, f"project 不存在或已归档: {project_id}")
        # 子任务的 skills/mcp 缺省取项目存的（create_session 内处理）
        if body.get("skills") is None:
            skills = None
        if body.get("mcp") is None:
            mcp = None
    sid, ws = ws_mod.create_session(title, prof, skills, mcp, project_id=project_id)
    if "plan_mode" in body:
        # 显式给了就写（含 0=关）：create_session 汇聚点已落 CONFIG.plan.default_mode
        # （v0.7.88 默认自动规划），旧写法 `if _pm:` 会把显式的 0 吞成默认档
        with db_mod.conn() as c:
            db_mod.update_session(c, sid, touch=False, plan_mode=_pm)
    if category_id is not None:
        with db_mod.conn() as c:
            db_mod.update_session(c, sid, touch=False, category_id=category_id)
    # 八轮（多用户）：cookie 通道建的会话落属主（token 通道 None=legacy 归并）
    from ...security import userauth as _ua
    _u = _ua.current_user()
    if _u is not None:
        with db_mod.conn() as c:
            db_mod.update_session(c, sid, owner_id=_u["id"])
    # T10 模型库联动：未显式指定 engine 且库里有启用的默认模型 → 会话吃
    # provider 体系（engine_override=loadn）+ params.model 指到该模型 id
    # （端点/密钥由 apply 写全局 config.json，provider_config 最高优先级）
    if not (body.get("engine") or "").strip():
        with db_mod.conn() as c:
            dm = c.execute(
                "SELECT model FROM models WHERE is_default=1 AND enabled=1"
            ).fetchone()
        if dm and dm["model"]:
            import json as _json
            with db_mod.conn() as c:
                sess_row = db_mod.get_session(c, sid)
                params = _json.loads(sess_row["params_json"] or "{}") \
                    if sess_row["params_json"] else {}
                params["model"] = dm["model"]
                db_mod.update_session(c, sid, touch=False,
                                      engine_override="loadn",
                                      params_json=_json.dumps(
                                          params, ensure_ascii=False))
    with db_mod.conn() as c:
        # 未显式命名 → 允许自动标题（成功生成或手动改名后清标记）
        if not (body.get("title") or "").strip():
            db_mod.kv_set(c, f"title_auto:{sid}", "1")
        # 零选择创建（auto + 无首条消息）→ 首条真实消息时重新匹配角色
        if prof_name == "auto" and not (body.get("first_message") or "").strip():
            db_mod.kv_set(c, f"profile_auto:{sid}", "1")
    if body.get("first_message"):
        await ENGINE.submit(sid, body["first_message"])
    with db_mod.conn() as c:
        sess = db_mod.to_dict(db_mod.get_session(c, sid))
    return {"session": sess}
@router.get("/sessions")
def list_sessions(limit: int = 0, offset: int = 0, include_archived: bool = True):
    """会话列表（侧栏）。PERF-1 热路径重写：单连接+批量聚合——此前每
    session N+1（active_turns/usage_totals/kv_get/next_wake，其中 usage_totals
    全量重扫该会话所有 turns 逐行 2 次 json.loads+逐模型计价，next_wake 还
    各自再开连接），189 会话一次请求 ≈2N+2 条连接×每条重跑 DDL+迁移。

    usage 改读 sessions.usage_json/cost_usd（engine 每 turn 收尾增量维护的
    物化字段）；cost_api_usd 不再重算（Sidebar 有 ?? cost_usd 后备，逐模型
    计价的真实成本看详情页——_get_session_or_404 保留 usage_totals）。
    """
    from ...security import userauth as _ua
    _u = _ua.current_user()
    with db_mod.conn() as c:
        # 八轮：cookie 普通用户只见自己的（admin/owner=NULL legacy 由 admin 见）
        rows = [db_mod.to_dict(r) for r in db_mod.list_sessions(
            c, include_archived=include_archived,
            owner_id=(_u["id"] if _u is not None and _u["role"] != "admin" else None),
            limit=(limit or None), offset=offset)]
        # 批量：每会话最近一条 active turn / 自动角色标记 / 下次唤醒
        act = db_mod.active_turns_latest(c)
        pa = db_mod.kv_get_prefix(c, "profile_auto:")
        jobs = db_mod.list_jobs(c, active_only=True)   # active 全局小表
    wake: dict[str, dict] = {}
    for j in jobs:    # ORDER BY due_at → 每会话首见即最近一次
        sid = j["session_id"]
        if sid and sid not in wake:
            wake[sid] = {"id": j["id"], "label": j["label"], "due_at": j["due_at"],
                         "every_s": j["every_s"], "cron": j["cron"],
                         "fires": j["fires"], "max_fires": j["max_fires"]}
    for r in rows:
        at = act.get(r["id"])
        r["active_turn"] = db_mod.to_dict(at) if at else None
        # 物化 usage 组装（形状与 usage_totals 兼容；坏值容错回 {}）
        try:
            u = json.loads(r.get("usage_json") or "{}")
        except (TypeError, ValueError):
            u = {}
        tin = u.get("input_tokens") or 0
        tout = u.get("output_tokens") or 0
        cr = u.get("cache_read_input_tokens") or 0
        cw = u.get("cache_creation_input_tokens") or 0
        r["usage"] = {"in": tin, "out": tout, "total": tin + tout,
                      "cache_read": cr, "cache_write": cw,
                      "total_all": tin + tout + cr + cw,
                      "cost_usd": round(r.get("cost_usd") or 0, 4)}
        # 聊天框模式下拉读列表（轮询），这里带上自动角色标记
        r["profile_auto"] = f"profile_auto:{r['id']}" in pa
        r["next_wake"] = wake.get(r["id"])
    return {"sessions": rows}
@router.get("/sessions/{sid}")
def session_detail(sid: str, request: Request):
    sess = _get_session_or_404(sid)
    from ... import archive as archive_mod
    with db_mod.conn() as c:
        # PERF-4 历史分页：首屏只铺最新 MSG_PAGE 条尾窗，更早的由前端
        # 「加载更多」按 before_id 走 /messages/page 回源（此前全量下发，
        # 历史任务多的会话详情响应动辄数 MB，打开要卡数秒）
        sess["messages"] = [db_mod.to_dict(r) for r in
                            db_mod.list_messages_tail(c, sid, MSG_PAGE)]
        sess["messages_earlier"] = (
            db_mod.count_messages_before(c, sid, sess["messages"][0]["id"])
            if sess["messages"] else 0)
        # PERF-2：冷归档折叠计数（前端渲染「⋯ N 条已归档」提示行）
        sess["messages_folded"] = archive_mod.folded_count(c, sid)
        for m in sess["messages"]:
            if m.get("role") == "assistant":          # 附件块在 user 消息里，不动
                m["blocks_json"] = _fold_blocks(m.get("blocks_json"))
        sess["turns"] = [db_mod.to_dict(r) for r in c.execute(
            "SELECT * FROM turns WHERE session_id=? ORDER BY id", (sid,)).fetchall()]
        sess["subtasks"] = [db_mod.to_dict(r) for r in db_mod.list_subtasks(c, sid)]
        sess["schedules"] = [db_mod.to_dict(r) for r in db_mod.list_jobs(c, sid)]
    sess["artifacts"] = art.list_artifacts(sid)
    sess["skills_available"] = [s["name"] for s in skills_mod.available()]
    # 属性面板「模型参数」三件套：覆盖 / 生效值 / profile 侧默认（占位提示用）
    from ... import params as params_mod
    prof = profile_mod.get(sess["profile"])
    sess["params"] = params_mod.load(sess.get("params_json"))
    sess["params_effective"] = params_mod.effective(prof, sess["params"])
    sess["params_profile"] = params_mod.defaults(prof)
    # 聊天框模型胶囊：下一轮实际会下发的模型（与属性面板 params.model 同源）
    from ... import model_picker
    sess["model_now"] = model_picker.current(sess, prof)
    from ...scheduler import next_wake
    sess["next_wake"] = next_wake(sid)
    with db_mod.conn() as c:
        sess["profile_auto"] = bool(db_mod.kv_get(c, f"profile_auto:{sid}"))
    # 摘要回填兜底：单 turn 会话收尾那次若静默失败（模型格式漂移）没有下次
    # 收尾可重试——打开会话（看产物面板）即再触发（NULL 行才做事，幂等）。
    # 本路由是同步 def（线程池），经主循环线程安全投递
    if any(a.get("summary") is None for a in sess["artifacts"]):
        import asyncio
        loop = getattr(request.app.state, "loop", None)
        if loop is not None:
            asyncio.run_coroutine_threadsafe(
                _quiet_summary_backfill(sid), loop)
    return sess


async def _quiet_summary_backfill(sid: str) -> None:
    try:
        await art.ensure_summaries(sid)
    except Exception:  # noqa: BLE001 —— 兜底路径，任何失败不响应用户请求
        pass
@router.get("/sessions/{sid}/egress")
def session_egress(sid: str, n: int = 50):
    """会话外联视图（属性面板「安全与外联」段）：模式/白名单/本会话临时
    授权/最近外联事件。会话面 GET 不经 admin 门（单用户部署双令牌同发）。

    事件只含新版权起的记录（旧 egress_request 行无会话归属，append-only
    不可回填）——UI 文案已注明。
    """
    _get_session_or_404(sid)
    n = max(1, min(200, n))
    from ... import params as params_mod
    from ...security import audit as audit_mod
    from ...security import egress_grants
    events = []
    for r in audit_mod.tail(n, "egress_request", sid=sid):
        d = json.loads(r["detail_json"])
        events.append({"ts": r["ts"], **d})
    with db_mod.conn() as c:
        sess = db_mod.get_session(c, sid)
    override = params_mod.session_egress_override(sess["params_json"] if sess else None)
    return {"mode": CONFIG.security.egress_mode,
            "effective": override or CONFIG.security.egress_mode,
            "override": override,              # null=跟随全局（面板 chip 态）
            "on_deny": CONFIG.security.egress_on_deny,
            "ask_wait_s": CONFIG.security.egress_ask_wait_s,
            "allow": CONFIG.security.egress_allow,
            "grants": egress_grants.list_active(sid=sid),
            "events": events}


@router.get("/sessions/{sid}/models")
async def session_models(sid: str):
    """聊天框模型胶囊数据源：当前内核下可选模型（档位模型 + 网关模型清单，
    清单失败降级为仅档位）+ 当前/默认生效模型。不含密钥；端点由本机配置
    决定、不吃请求参数（无 SSRF 面）。"""
    sess = _get_session_or_404(sid)
    prof = profile_mod.get(sess["profile"])
    from ... import model_picker
    return await model_picker.menu(sess, prof)


@router.get("/sessions/{sid}/live")
def session_live(sid: str):
    """进行中 turn 的实时快照（刷新/重进会话后前端据此重建 live：停止按钮+过程流水）。"""
    _get_session_or_404(sid)
    with db_mod.conn() as c:
        act = db_mod.active_turns(c, sid)
    if not act:
        return {"live": None}
    # 优先 running：串行队列里有排队的后续消息时（act[-1] 是最新 queued），
    # live 应报告真正在跑的 turn，否则前端重进会话会把流水挂到排队 turn 上
    t = next((r for r in act if r["status"] == "running"), act[-1])
    at = ENGINE.active.get(t["id"])
    items: list[dict] = []
    if at:
        # blocks 已是穿插时间线（thinking/tool/text 按真实顺序）——直接映射；
        # at.texts 不再尾部追加（与 text 块同源，会重复）
        for b in at.blocks:
            if b.get("type") == "thinking":
                items.append({"kind": "thinking", "text": b.get("text", "")})
            elif b.get("type") == "text":
                items.append({"kind": "text", "text": b.get("text", "")})
            elif b.get("type") == "tool":
                items.append({"kind": "tool", **{k: b.get(k) for k in
                            ("id", "name", "brief", "input", "result", "is_error",
                             "agent_id", "agent_name", "agent_n", "agent_role",
                             "subagent_type")}})
    # 截尾：深度研究一小时能积累数百节点（实测 627 条/860KB），全量下发会把
    # 重进会话的首帧渲染压垮；前端 live 只渲染尾部窗口，完整过程结束落库可回看
    items = items[-200:]
    return {"live": {"turnId": t["id"], "status": t["status"], "items": items,
                     "todos": list(at.todos) if at else [],
                     "startedAt": t["started_at"]}}
@router.patch("/sessions/{sid}")
async def patch_session(sid: str, body: dict):
    _get_session_or_404(sid)     # 404 探测（行内容不需要）
    if "project_id" in body:
        # 移动 = 只改 DB 不搬文件 → artifacts/shares 相对路径悬空指向不存在的
        # 目录。v1 禁止；要归组就在目标项目下新建子任务。
        raise HTTPException(400, "暂不支持移动会话到项目（工作区不迁移）；"
                                 "请在项目下新建子任务")
    updates = {}
    if "title" in body:
        updates["title"] = str(body["title"])[:80]
    if "status" in body:
        if body["status"] not in ("active", "archived"):
            raise HTTPException(400, "status 只能是 active|archived")
        updates["status"] = body["status"]
    if "starred" in body:
        # 纯标记位：不扰动 updated_at（否则点星会把会话顶到列表最上）
        updates["starred"] = 1 if bool(body["starred"]) else 0
    if "pinned" in body:
        updates["pinned"] = 1 if bool(body["pinned"]) else 0
    if "auto_continue" in body:
        # 自动续跑（rev18）：纯行为开关不扰动 updated_at——1=turn 完成后
        # todo 未完自动投「继续」开新 turn（上限/清零见 engine._maybe_auto_continue）
        updates["auto_continue"] = 1 if bool(body["auto_continue"]) else 0
    if "plan_mode" in body:
        # 规划模式（rev22/rev23）：纯行为开关——1=新任务一律先进 plan 轮（只读
        # 规划+计划卡裁决），批准才投执行；2=自动（复杂任务先规划、轻量应答
        # 直接执行，判定见 engine._plan_auto_needs）；0=关。新会话默认档见
        # CONFIG.plan.default_mode（2026-11-23 起默认 2——反转 rev22「默认
        # 关」：生产 99% 会话从未开启）。bool 兼容旧前端（True→1/False→0）。
        v = body["plan_mode"]
        if isinstance(v, bool):
            pm = 1 if v else 0
        else:
            try:
                pm = int(v)
            except (TypeError, ValueError):
                pm = 1 if bool(v) else 0
        updates["plan_mode"] = pm if pm in (0, 1, 2) else (1 if pm > 0 else 0)
    if "verify_cmd" in body:
        # AV 验收命令：JSON 数组 ≤5 条×300 字，平台在 turn done 后独立执行
        # （退出码即裁决）。真源在 DB——agent 工作区不可写（验收 channel 在
        # agent 权限边界外）。null/[] = 关闭验收。
        raw = body.get("verify_cmd")
        if raw is None:
            updates["verify_cmd"] = None
        else:
            if not isinstance(raw, list) or len(raw) > 5:
                raise HTTPException(400, "verify_cmd 需为 ≤5 条的命令列表")
            cmds = [str(x).strip() for x in raw if str(x).strip()]
            if len(cmds) > 5:
                raise HTTPException(400, "verify_cmd 需为 ≤5 条的命令列表")
            if any(len(s) > 300 for s in cmds):
                raise HTTPException(400, "单条验收命令 ≤300 字")
            updates["verify_cmd"] = json.dumps(cmds, ensure_ascii=False) if cmds else None
    if "category_id" in body:
        # 移动到自定义分类（null = 回「最近」）；纯分区操作同样不 touch
        cid = body.get("category_id")
        if cid is not None:
            with db_mod.conn() as c:
                if not isinstance(cid, int) or db_mod.get_category(c, cid) is None:
                    raise HTTPException(404, f"category 不存在: {cid}")
        updates["category_id"] = cid
    _apply_partition_mutex(body, updates)
    if "profile" in body:
        p = str(body["profile"])
        if p == "auto":
            # 聊天框选「✨ 自动」：保持当前角色，下一条消息重新匹配
            with db_mod.conn() as c:
                db_mod.kv_set(c, f"profile_auto:{sid}", "1")
        else:
            prof = profile_mod.get(p)
            with db_mod.conn() as c:
                db_mod.kv_del(c, f"profile_auto:{sid}")
            updates["profile"] = prof.name
            ws_mod.rerender(sid, prof_name=prof.name)
    skills = body.get("skills")
    if skills is not None:
        updates["skills_json"] = json.dumps([str(s) for s in skills], ensure_ascii=False)
        # v0.6：子任务目录私有（settings/skills 任务级）——rerender 对子任务
        # 只重挂任务目录不碰项目宪法；项目属主会话仍走全量重渲染
        ws_mod.rerender(sid, skills=[str(s) for s in skills])
    if "mcp" in body:
        updates["mcp_json"] = json.dumps(body.get("mcp") or {}, ensure_ascii=False)
        ws_mod.write_mcp_json(ws_mod.ws_of(sid), body.get("mcp") or {})
    if "engine" in body:
        # 聊天框内核切换：会话级覆盖（下一 turn 生效；id 迁移由引擎的
        # _align_engine 在 turn 启动时处理）。null/空串 = 回到跟随配置。
        from ... import engines as engines_mod
        val = body.get("engine")
        if val in (None, "", False):
            updates["engine_override"] = None
        else:
            name = str(val)
            if name not in engines_mod.ENGINES:
                raise HTTPException(400, f"未知引擎：{name}"
                                    f"（可用：{sorted(engines_mod.ENGINES)}）")
            updates["engine_override"] = name
    if "params" in body:
        # 会话级参数覆盖（属性面板「模型参数」）：整体替换语义（与 skills/
        # mcp 一致），null = 全清跟随 profile；下一 turn 生效
        from ... import params as params_mod
        try:
            updates["params_json"] = params_mod.validate(body.get("params"))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        # egress 档变更同步进会话快照（hook 门对齐——沙箱内读快照）
        ov = params_mod.load(updates["params_json"])
        ws_mod.write_egress_snapshot(
            ws_mod.ws_of(sid),
            mode=(ov.get("egress") if isinstance(ov, dict) else None))
    if updates:
        # 纯分区标记（收藏/置顶/分类）不 touch：分区操作不该把会话顶到「最近」最上
        pure_partition = {"starred", "pinned", "category_id"}
        with db_mod.conn() as c:
            db_mod.update_session(c, sid, touch=not set(updates) <= pure_partition, **updates)
            if "title" in updates:            # 手动改名优先，停用自动标题
                db_mod.kv_del(c, f"title_auto:{sid}")
        if updates.get("status") == "archived":
            # EG-R1：归档即关会话 egress 通道（端口只增不减的泄漏修复；
            # 失败不影响归档本身）
            try:
                from ...security.egress_proxy import get_proxy
                proxy = get_proxy()
                if proxy:
                    proxy.close_session(sid)
            except Exception:                              # noqa: BLE001
                pass
    return {"ok": True, "session": _get_session_or_404(sid)}
@router.delete("/sessions/{sid}")
def delete_session(sid: str, purge: bool = False):
    _get_session_or_404(sid)
    # EG-R1：删除/归档即关会话 egress 通道（purge 前置——后面可能 return）
    try:
        from ...security.egress_proxy import get_proxy
        proxy = get_proxy()
        if proxy:
            proxy.close_session(sid)
    except Exception:                                      # noqa: BLE001
        pass
    if not purge:
        with db_mod.conn() as c:
            db_mod.update_session(c, sid, status="archived")
        return {"ok": True, "archived": sid}
    for t in ENGINE.active.values():
        if t.session_id == sid:
            raise HTTPException(409, "会话有 turn 在跑，先停止")
    import shutil

    from ... import archive as archive_mod
    ws = ws_mod.ws_of(sid)
    with db_mod.conn() as c:
        # 共享工作区引用计数：兄弟 session（含归档）或项目行还指着该目录时
        # 只删 DB 行——目录属主未清零前 rmtree 会连坐别人的文件
        shared = db_mod.workspace_refcount(c, str(ws), exclude_sid=sid) > 0
        db_mod.delete_session(c, sid)
    if not shared:
        shutil.rmtree(ws, ignore_errors=True)
    archive_mod.purge_archive(sid)   # PERF-2：归档分片随会话同生命周期
    return {"ok": True, "deleted": sid}
@router.get("/sessions/{sid}/messages/page")
def get_messages_page(sid: str, before_id: int, limit: int = MSG_PAGE):
    """历史分页回源（PERF-4）：id < before_id 的最新 limit 条（id 升序），
    与前端已加载尾窗严格衔接（无重复/无跳号——before_id=当前最早已加载
    消息 id，页内全部更早且连续）。earlier=本页之前还剩多少条（0=到底，
    前端收起「加载更多」）。assistant 块折叠口径与详情一致。属主门随
    _get_session_or_404（他人会话=404 不暴露存在性）。"""
    _get_session_or_404(sid)
    limit = max(1, min(500, limit))
    with db_mod.conn() as c:
        msgs = [db_mod.to_dict(r) for r in
                db_mod.list_messages_before(c, sid, before_id, limit)]
        earlier = (db_mod.count_messages_before(c, sid, msgs[0]["id"])
                   if msgs else 0)
    for m in msgs:
        if m.get("role") == "assistant":          # 附件块在 user 消息里，不动
            m["blocks_json"] = _fold_blocks(m.get("blocks_json"))
    return {"messages": msgs, "earlier": earlier}
@router.get("/sessions/{sid}/messages/archived")
def get_archived_messages(sid: str):
    """回源折叠段（PERF-2）：id 升序返回归档分片全文。属主门随
    _get_session_or_404（他人会话=404 不暴露存在性）。坏分片 500 带文件名，
    不静默吞半截。"""
    _get_session_or_404(sid)
    from ... import archive as archive_mod
    try:
        msgs = archive_mod.read_archived(sid)
    except ValueError as e:
        raise HTTPException(500, str(e))
    return {"messages": msgs, "count": len(msgs)}
@router.get("/sessions/{sid}/snapshots")
def get_snapshots(sid: str):
    from ... import workspace as ws_mod
    from ...security.policy import list_snapshots
    _get_session_or_404(sid)
    return {"snapshots": list_snapshots(ws_mod.ws_of(sid))}
@router.post("/sessions/{sid}/rollback")
def post_rollback(sid: str, body: dict):
    from ... import workspace as ws_mod
    from ...security.policy import rollback
    _get_session_or_404(sid)
    return rollback(ws_mod.ws_of(sid), str(body.get("point") or ""))
@router.post("/sessions/{sid}/kill")
def kill_session(sid: str):
    """会话级 kill：停活跃 turn + 熔断（新消息拒绝）。管理面（admin 头）。"""
    _get_session_or_404(sid)
    from ... import db as db_mod
    from ...engine import ENGINE
    from ...security import canary as canary_mod
    stopped = []
    with db_mod.conn() as c:
        rows = c.execute("SELECT id FROM turns WHERE session_id=? AND"
                         " status IN ('running','queued')", (sid,)).fetchall()
    for r in rows:
        if ENGINE.stop_turn(r["id"]):
            stopped.append(r["id"])
    canary_mod.lock_session(sid, "kill switch（用户/自动触发）")
    return {"ok": True, "stopped_turns": stopped, "locked": True}
@router.post("/sessions/{sid}/unlock")
def unlock_session(sid: str):
    from ...security import canary as canary_mod
    return {"ok": canary_mod.unlock_session(sid)}
@router.get("/sessions/{sid}/approvals")
def list_approvals(sid: str):
    _get_session_or_404(sid)
    from ...security import approve as approve_mod
    return {"approvals": approve_mod.list_pending(sid)}
@router.get("/sessions/{sid}/timeline")
def session_timeline(sid: str):
    """P3-7 压缩时间线数据：沿会话的 turn 刻度 + compact 标记（何时裁了
    多少 token，hover=被裁摘要首行）。只读扫 transcript 尾部事件。"""
    _get_session_or_404(sid)
    import json as _json

    from ...engines.loadn import loadn_home
    p = loadn_home() / "sessions" / sid / "transcript.jsonl"
    try:
        lines = p.read_text(encoding="utf-8",
                            errors="replace").splitlines()[-500:]
    except OSError:
        return {"timeline": []}
    out: list[dict] = []
    for ln in lines:
        try:
            ev = _json.loads(ln)
        except ValueError:
            continue
        et = ev.get("type")
        payload = ev.get("payload") or {}
        if et == "result":
            usage = payload.get("usage") or {}
            out.append({"kind": "turn",
                        "turns": payload.get("num_turns"),
                        "tokens": (usage.get("input_tokens") or 0)
                        + (usage.get("output_tokens") or 0)})
        elif et == "compact":
            summary = str(payload.get("summary") or "")
            first = next((ln.strip() for ln in summary.splitlines()
                          if ln.strip()), "")
            out.append({"kind": "compact",
                        "tokens_cropped": payload.get("tokens_cropped"),
                        "summary_first": first[:120]})
    return {"timeline": out}
@router.post("/sessions/{sid}/approvals")
def create_approval(sid: str, body: dict):
    """agent CLI 发起（token 面）：{action_type, params, note} → {id, summary}。"""
    _get_session_or_404(sid)
    from ...engine import ENGINE
    from ...security import approve as approve_mod
    from ...security import target_policy as tp
    action_type = str(body.get("action_type") or "")
    params = dict(body.get("params") or {})
    # P10 决策序（外部副作用动作；bash_allow 等本地动作不进此表）：never→
    # 建+自动否决（全链路留痕）；always→建+自动批准（码随响应给 agent，
    # 即用即 consume——常设决定语义）；ask/无记录→原审批门
    policy = (tp.decide("action", action_type) if action_type != "bash_allow"
              else "ask")
    if params.get("host"):                  # 带目标域名的动作叠加 host 维度
        host_pol = tp.decide("host", str(params["host"]))
        policy = min((policy, host_pol),
                     key=lambda m: {"never": 0, "ask": 1, "always": 2}[m])
    try:
        out = approve_mod.create(sid, action_type, params,
                                 note=str(body.get("note") or ""),
                                 turn_id=body.get("turn_id"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if policy == "never":
        d = approve_mod.decide(out["id"], False, by="target_policy")
        # 二轮修#17：并发已裁决（webui/TG 抢先 Approve）时 decide 返回
        # ok:False——重读真态，approved 即把码带出（fail-open 窗口虽窄，
        # 但 silent deny→approved 的真相不能瞒）
        if not d.get("ok"):
            try:
                real = approve_mod.status(out["id"]).get("status")
            except LookupError:
                real = "gone"
            if real == "approved":
                ENGINE.publish(sid, "approval", {"kind": "decided",
                                                 "id": out["id"],
                                                 "status": "approved"})
                return {**out, "policy": "never",
                        "status": "approved-race",
                        "note": "并发窗口内已被批准（码经审批面发放）"}
        ENGINE.publish(sid, "approval", {"kind": "request", **out})
        ENGINE.publish(sid, "approval", {"kind": "decided", "id": out["id"],
                                         "status": "denied"})
        return {**out, "policy": "never", "status": "denied"}
    if policy == "always":
        d = approve_mod.decide(out["id"], True, by="target_policy")
        ENGINE.publish(sid, "approval", {"kind": "request", **out})
        ENGINE.publish(sid, "approval", {"kind": "decided", "id": out["id"],
                                         "status": "approved"})
        return {**out, "policy": "always", "status": "approved",
                "code": d.get("code")}
    ENGINE.publish(sid, "approval", {"kind": "request", **out})
    return out
@router.post("/sessions/{sid}/schedules")
def create_schedule(sid: str, body: dict):
    """会话内建 job（恒 message 动作——到点向该会话投递/插话）。
    replace_same_label=True 时同 label 且 active 的旧 job 先删（A-3a）。"""
    _get_session_or_404(sid)
    body = {**body, "kind": "message"}
    fields = _job_fields(body, sid)
    from ...security import userauth as _ua
    _u = _ua.current_user()
    if _u is not None:
        fields["owner_id"] = _u["id"]
    replaced = 0
    with db_mod.conn() as c:
        if body.get("replace_same_label") and fields.get("label"):
            replaced = db_mod.delete_active_same_label(
                c, fields["label"], sid)
        jid = db_mod.create_job(c, **fields)
        job = db_mod.to_dict(db_mod.get_job(c, jid))
    return {"ok": True, "job": job, "replaced": replaced}
@router.get("/sessions/{sid}/tree")
def get_tree(sid: str):
    _get_session_or_404(sid)
    return {"tree": art.tree(sid)}


@router.get("/sessions/{sid}/plan")
def get_plan(sid: str):
    """当前待裁决计划（无=None——前端进会话时补拉渲染计划卡）。"""
    _get_session_or_404(sid)
    with db_mod.conn() as c:
        raw = db_mod.kv_get(c, f"plan:{sid}")
    if not raw:
        return {"plan": None}
    try:
        return {"plan": json.loads(raw)}
    except (ValueError, TypeError):
        return {"plan": None}


@router.post("/sessions/{sid}/plan/decide")
async def decide_plan(sid: str, body: dict):
    """计划卡裁决（rev22/rev23）：
    approve → 计划步骤转 todos（与自动续跑同源）+ 投执行 turn（任务原文+
    计划全文+「用户已批准」）；abort → 清计划不投。修订不走本端点——用户
    直接发新消息即修订（有未裁决计划在场时自动再进 plan 轮，见
    engine._plan_should_trigger）。
    rev23 卡上交互回传：steps=用户勾选/编辑后的步骤覆盖（空串剔除）；
    answers=对计划 questions 的逐条答复（列表按序对齐 / dict 按问题原文
    匹配；空/缺省回落「按计划执行」）——提问闭环在卡上完成，不用再发消息。"""
    from ...engine import ENGINE as _ENG
    _get_session_or_404(sid)
    action = body.get("action")
    if action not in ("approve", "abort"):
        raise HTTPException(400, "action 需为 approve|abort")
    with db_mod.conn() as c:
        raw = db_mod.kv_get(c, f"plan:{sid}")
    if not raw:
        raise HTTPException(404, "无待裁决计划")
    try:
        plan = json.loads(raw)
    except (ValueError, TypeError):
        with db_mod.conn() as c:
            db_mod.kv_del(c, f"plan:{sid}")
        raise HTTPException(500, "计划数据损坏已清理，请重新规划")
    # 卡上编辑态覆盖（rev23）：steps 只认非空字符串（≤500 字 ×20，同收割上限）
    if isinstance(body.get("steps"), list):
        edited = [str(s).strip()[:500] for s in body["steps"]
                  if str(s).strip()][:20]
        if edited:
            plan["steps"] = edited
    # 作废仍在排队的规划轮（2026-12-11 「按钮无法点击」批）：planq 指向的 tid 若还
    # 在队列里，裁决后它开跑时 planq 已删 → 被当普通轮执行原始消息（用户贴的卡片
    # 文字/修订意见会被当任务跑）。排队中的直接标 stopped（worker 的
    # UPDATE … WHERE status='queued' 不命中即跳过）；已在跑的规划轮不打断——
    # 其收割因 planq 已删自然作废。此前按钮 disabled={busy} 挡住了这条路。
    try:
        with db_mod.conn() as c:
            pq_tid = json.loads(db_mod.kv_get(c, f"planq:{sid}") or "{}").get("tid")
    except (ValueError, TypeError, AttributeError):
        pq_tid = None
    with db_mod.conn() as c:
        db_mod.kv_del(c, f"plan:{sid}")
        db_mod.kv_del(c, f"planq:{sid}")
    if pq_tid:
        with db_mod.conn() as c:
            pq_turn = db_mod.get_turn(c, pq_tid)
        if pq_turn is not None and pq_turn["status"] == "queued":
            await _ENG.stop_turn(pq_tid)
    if action == "abort":
        _ENG.publish(sid, "plan_decided", {"action": "abort"})
        return {"ok": True, "action": "abort"}
    # approve：步骤 → todos（TodoWrite 同构字段），执行指令投新 turn。
    # todos 在场使 _plan_should_trigger 返回 False——执行轮不会被再拦进
    # plan 阶段（天然防环）。
    steps = [s for s in (plan.get("steps") or []) if str(s).strip()]
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"todos:{sid}", json.dumps(
            [{"subject": str(s)[:500], "status": "pending"} for s in steps]
            or [{"subject": "执行已批准的计划", "status": "pending"}],
            ensure_ascii=False))
    lines = ["【计划已获用户批准——按以下计划执行，不要再规划，直接动手】",
             f"用户任务：{plan.get('task') or ''}", "",
             f"目标：{plan.get('goal') or ''}"]
    if steps:
        lines.append("步骤：")
        lines += [f"{i+1}. {s}" for i, s in enumerate(steps)]
    for k, head in (("files", "涉及文件/资源"), ("risks", "风险与对策")):
        v = plan.get(k) or []
        if v:
            lines.append(f"{head}：" + "；".join(str(x) for x in v))
    # 提问答复（rev23 自动回复闭环 / 2026-12-11 选项批）：questions 已归一化为
    # {q, options, default}（旧 kv 里的纯字符串按无选项开放问题兼容）。
    # 用户答复优先（dict 按问题原文 / list 按序）；未答复但模型标了默认选项的，
    # 自动应用默认（用户只需点一下批准）；都没有 → 平台裁决「按计划执行」。
    from ...engine import _norm_question
    questions = [_norm_question(q) for q in (plan.get("questions") or [])]
    questions = [q for q in questions if q["q"]]
    answered: list[tuple[str, str]] = []
    answered_qs: set[str] = set()
    answers = body.get("answers")
    if questions and isinstance(answers, dict):
        for qd in questions:
            a = answers.get(qd["q"])
            if a is not None and str(a).strip():
                answered.append((qd["q"], str(a).strip()[:500]))
                answered_qs.add(qd["q"])
    elif questions and isinstance(answers, list):
        for i, qd in enumerate(questions):
            if i < len(answers) and answers[i] is not None and str(answers[i]).strip():
                answered.append((qd["q"], str(answers[i]).strip()[:500]))
                answered_qs.add(qd["q"])
    for qd in questions:                      # 未答复 → 应用默认选项（如有）
        if qd["q"] in answered_qs or qd["default"] is None:
            continue
        opts = qd["options"]
        if isinstance(qd["default"], int) and 0 <= qd["default"] < len(opts):
            answered.append((qd["q"],
                             f"{opts[qd['default']]}（应用计划默认项）"))
    if answered:
        lines.append("计划中待确认问题的执行口径（用户答复/默认项优先）：")
        lines += [f"问：{q}\n答：{a}" for q, a in answered]
        unanswered = [qd["q"] for qd in questions if qd["q"] not in dict(answered)]
        if unanswered:
            lines.append("其余问题未特别答复（平台裁决：按计划执行）："
                         + "；".join(unanswered))
    elif questions:
        lines.append("计划中待确认问题的平台裁决（默认按计划执行）："
                     + "；".join(qd["q"] for qd in questions))
    lines.append("完成每步后更新 todo 状态；全部完成后收束交付。")
    tid = await _ENG.submit(sid, "\n".join(lines))
    _ENG.publish(sid, "plan_decided", {"action": "approve", "exec_turn": tid})
    return {"ok": True, "action": "approve", "exec_turn": tid}
