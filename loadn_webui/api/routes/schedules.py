"""定时调度：cron 任务的 CRUD 与挂载。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ... import db as db_mod
from ... import profile as profile_mod
from ...util import iso

router = APIRouter(prefix="/api")

from datetime import UTC

from ._common import _job_fields


@router.get("/schedules")
def list_schedules(sid: str = ""):
    """全局定时任务列表（每行带 session_title/cron_desc，前端直显）。"""
    from ...cron import describe
    from ...security import userauth as _ua
    _u = _ua.current_user()
    with db_mod.conn() as c:
        rows = [db_mod.to_dict(r) for r in db_mod.list_jobs(c, sid or None)]
        titles = {r["id"]: r["title"]
                  for r in c.execute("SELECT id, title FROM sessions")}
    if _u is not None and _u["role"] != "admin":
        # 多用户批2：普通用户见自己的 + 系统内置（心跳对全员有意义且
        # 已被 403 守卫不可编辑）+ 无主 legacy（归并前窗口）
        rows = [r for r in rows if r.get("is_system")
                or r.get("owner_id") in (None, _u["id"])]
    for row in rows:
        row["session_title"] = titles.get(row.get("session_id"))
        row["cron_desc"] = describe(row["cron"]) if row.get("cron") else None
    return {"schedules": rows}
@router.post("/schedules")
def create_schedule_global(body: dict):
    """全局建 job：body 带 kind（message 需 session_id；new_session 到点新建）。
    replace_same_label=True 时同 label 且 active 的旧 job 先删（A-3a）。"""
    fields = _job_fields(body, None)
    from ...security import userauth as _ua
    _u = _ua.current_user()
    if _u is not None:
        fields["owner_id"] = _u["id"]
    replaced = 0
    with db_mod.conn() as c:
        if body.get("replace_same_label") and fields.get("label"):
            replaced = db_mod.delete_active_same_label(
                c, fields["label"], fields.get("session_id"))
        jid = db_mod.create_job(c, **fields)
        job = db_mod.to_dict(db_mod.get_job(c, jid))
    return {"ok": True, "job": job, "replaced": replaced}
@router.patch("/schedules/{jid}")
def patch_schedule(jid: int, body: dict):
    # 二轮修#13：内置 system job（🫀心跳）禁改——label/cron/max_fires
    # 是三防的档位参数，改动即绕过降频语义；去重键=恒定形态而非 label。
    # 唯一放行：status-only（暂停/恢复）——提示语「停用走暂停」的兑现，
    # 暂停心跳 ≠ 永久关闭是两档能力
    from ... import db as _db
    from ...security import userauth as _ua
    _u = _ua.current_user()
    with _db.conn() as _c:
        row = _db.get_job(_c, jid)
    if row is not None and not _ua.owner_ok(row, _u) and not row["is_system"]:
        raise HTTPException(404, f"schedule 不存在: {jid}")   # 越权不暴露
    if row is not None and row["is_system"] \
            and set(body.keys()) - {"status"}:
        raise HTTPException(403, "内置任务（🫀 心跳巡检）不可编辑——"
                                 "停用走暂停，永久关闭删除后即不重建")
    if row is not None and row["is_system"] and _u is not None \
            and _u["role"] != "admin":
        # 内置 job 的暂停/恢复对普通用户保持可用（全员有意义）——
        # 上面 403 只拦档位字段；这里放行 status-only
        pass
    """改 label/prompt/max_fires/status/触发时刻（cron|at|in|every_s）与
    new_session 的 title/profile/engine。触发字段改动会重算 due_at（cron
    真源）；done 是终态不复活——要重跑就删了重建。"""
    from datetime import datetime

    from ...cron import next_run_iso, parse_cron
    from ...scheduler import parse_when
    with db_mod.conn() as c:
        job = db_mod.get_job(c, jid)
        if job is None:
            raise HTTPException(404, f"schedule 不存在: {jid}")
        updates: dict = {}
        if "label" in body:
            updates["label"] = str(body["label"] or "").strip()[:80] or None
        if "prompt" in body:
            prompt = str(body["prompt"] or "").strip()
            if not prompt:
                raise HTTPException(400, "prompt 不能为空")
            updates["prompt"] = prompt
        # 目标契约（GC-1）：任务目标+成功判据，唤醒对账置顶注入
        if "goal" in body:
            goal = str(body["goal"] or "").strip()
            if goal and len(goal) > 2000:
                raise HTTPException(400, "goal 需 ≤2000 字")
            updates["goal"] = goal or None
        # 值守豁免（EX/rev23）：用户显式声明该任务预期值守——dormant 门
        # 达限不暂停它（生产实证 c5cb 虚拟币 7×24 轻值守被误暂停循环）
        if "exempt_dormant" in body:
            updates["exempt_dormant"] = 1 if body["exempt_dormant"] else 0
        if "max_fires" in body:
            mf = int(body["max_fires"])
            if not 1 <= mf <= 100000:
                raise HTTPException(400, "max_fires 需在 1-100000")
            updates["max_fires"] = mf
        if (job["kind"] or "message") == "new_session":
            if "title" in body:
                updates["title"] = str(body["title"] or "").strip()[:80] or None
            if "profile" in body:
                prof = str(body["profile"] or "").strip()
                if prof and prof != "auto":
                    if prof not in profile_mod.load_registry():
                        raise HTTPException(400, f"未知 profile：{prof}")
                updates["profile"] = prof or None
            if "engine" in body:
                eng = str(body["engine"] or "").strip()
                if eng:
                    from ... import engines as engines_mod
                    if eng not in engines_mod.ENGINES:
                        raise HTTPException(400, f"未知引擎：{eng}")
                updates["engine"] = eng or None
        # 触发改期矩阵：给 cron → 清 every；给 at/in → 清 cron；单 every_s 只换间隔
        now = datetime.now(UTC)
        touch_trigger = ("cron" in body) or ("at" in body) or ("in" in body)
        if touch_trigger and job["status"] == "done":
            raise HTTPException(400, "job 已完成（done），改触发需删除后重建")
        cron = str(body.get("cron") or "").strip()
        at, in_ = str(body.get("at") or "").strip(), str(body.get("in") or "").strip()
        if cron:
            try:
                parse_cron(cron)
            except ValueError as e:
                raise HTTPException(400, str(e))
            updates.update(cron=cron, every_s=None, due_at=next_run_iso(cron, now))
        elif at or in_:
            try:
                updates.update(cron=None, due_at=parse_when(at=at, in_=in_, base=now))
            except ValueError as e:
                raise HTTPException(400, str(e))
        if "every_s" in body:
            every_s = body["every_s"]
            if every_s is not None:
                every_s = int(every_s)
                if not 60 <= every_s <= 86400 * 30:
                    raise HTTPException(400, "every_s 需在 60s-30天（递归间隔）")
            updates["every_s"] = every_s
        status = body.get("status")
        if status is not None:
            if status not in ("active", "paused"):
                raise HTTPException(400, "status 只能是 active|paused")
            if job["status"] == "done":
                raise HTTPException(400, "job 已完成（done），不能改状态——要重跑就删除后重建")
            if status == "active" and job["status"] != "active":
                # 恢复的 cron job：due_at 已过期 → 从现在重算（跳过错过的时刻，
                # 与停机 misfire 补投一次区分开）；at/in 类不动（保留补投语义）
                cron_val = updates.get("cron", job["cron"])
                due = updates.get("due_at", job["due_at"])
                if cron_val and due and due <= iso():
                    updates["due_at"] = next_run_iso(cron_val, now)
            updates["status"] = status
        db_mod.update_job(c, jid, **updates)
        job = db_mod.to_dict(db_mod.get_job(c, jid))
    return {"ok": True, "job": job}
@router.delete("/schedules/{jid}")
def delete_schedule(jid: int):
    from ...security import userauth as _ua
    _u = _ua.current_user()
    with db_mod.conn() as c:
        row = db_mod.get_job(c, jid)
        if row is None or (not row["is_system"]
                           and not _ua.owner_ok(row, _u)):
            raise HTTPException(404, f"schedule 不存在: {jid}")
        was_system = row["is_system"]
        # 内置心跳删除=永久关闭：仅 admin（普通用户误删会让全员心跳停摆）
        if was_system and _u is not None and _u["role"] != "admin":
            raise HTTPException(403, "内置任务删除需要管理员")
        db_mod.delete_job(c, jid)
    if was_system:
        # 二轮修#13：删除内置心跳 = 显式永久关闭（记 kv 哨兵——重启的
        # ensure_heartbeat 见哨兵不重建；原「删即关」重启就复活）
        c2 = None
        try:
            c2 = db_mod.conn()
            with c2 as cc:
                cc.execute("INSERT OR REPLACE INTO kv(key, value) "
                           "VALUES('heartbeat_disabled', '1')")
        except Exception:                              # noqa: BLE001 — kv 缺表等
            pass
    return {"ok": True}
