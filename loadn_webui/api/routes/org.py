"""数字员工（DW）：组织架构（部门/员工 CRUD、初始化）+ 临时工池（召集/退役）。"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, HTTPException

from ... import db as db_mod
from ... import org as org_mod

router = APIRouter(prefix="/api")


def _err(e: Exception) -> HTTPException:
    """ValueError → 400/404/409（按消息关键词）；sqlite3.IntegrityError → 409。

    此前只捕 ValueError：重名员工/部门、非法 status 命中 UNIQUE/CHECK 约束
    抛的是 IntegrityError，直接 500（2026-12-08 审计 #6）。"""
    if isinstance(e, sqlite3.IntegrityError):
        return HTTPException(409, f"约束冲突：{e}")
    msg = str(e)
    code = 404 if "不存在" in msg else (409 if "已存在" in msg else 400)
    return HTTPException(code, msg)


@router.get("/org")
def get_org():
    """全架构树：部门（嵌员工）+ 池概况 {idle/busy/retired 计数}。"""
    with db_mod.conn() as c:
        return org_mod.list_org(c)


@router.post("/org/init")
def init_org():
    """一键初始化默认组织架构（8 部门 18 人；已有数据 409）。"""
    from ...security.audit import audit
    with db_mod.conn() as c:
        try:
            n = org_mod.init_org(c)
        except (ValueError, sqlite3.IntegrityError) as e:
            raise _err(e) from None
        audit("org", {"action": "org_init", "employees": n})
        return {"ok": True, "employees": n}


@router.post("/org/departments")
def create_department(body: dict):
    from ...security.audit import audit
    with db_mod.conn() as c:
        try:
            d = org_mod.upsert_department(c, body)
        except (ValueError, sqlite3.IntegrityError) as e:
            raise _err(e) from None
        audit("org", {"action": "dept_create", "name": d["name"]})
        return d


@router.patch("/org/departments/{dept_id}")
def update_department(dept_id: int, body: dict):
    with db_mod.conn() as c:
        try:
            return org_mod.upsert_department(c, body, dept_id)
        except (ValueError, sqlite3.IntegrityError) as e:
            raise _err(e) from None


@router.delete("/org/departments/{dept_id}")
def delete_department(dept_id: int):
    from ...security.audit import audit
    with db_mod.conn() as c:
        try:
            org_mod.delete_department(c, dept_id)
        except (ValueError, sqlite3.IntegrityError) as e:
            raise _err(e) from None
        audit("org", {"action": "dept_delete", "id": dept_id})
        return {"ok": True}


@router.post("/org/employees")
def create_employee(body: dict):
    from ...security.audit import audit
    with db_mod.conn() as c:
        try:
            e = org_mod.upsert_employee(c, body)
        except (ValueError, sqlite3.IntegrityError) as ex:
            raise _err(ex) from None
        audit("org", {"action": "emp_create", "name": e["name"]})
        return e


@router.patch("/org/employees/{emp_id}")
def update_employee(emp_id: int, body: dict):
    """编辑员工（persona/tools/model/status 均走此面；停用=status=disabled）。"""
    from ...security.audit import audit
    with db_mod.conn() as c:
        try:
            e = org_mod.upsert_employee(c, body, emp_id)
        except (ValueError, sqlite3.IntegrityError) as ex:
            raise _err(ex) from None
        audit("org", {"action": "emp_update", "id": emp_id,
                      "fields": sorted(body)})
        return e


@router.delete("/org/employees/{emp_id}")
def delete_employee(emp_id: int):
    from ...security.audit import audit
    with db_mod.conn() as c:
        try:
            org_mod.delete_employee(c, emp_id)
        except (ValueError, sqlite3.IntegrityError) as e:
            raise _err(e) from None
        audit("org", {"action": "emp_delete", "id": emp_id})
        return {"ok": True}


@router.post("/org/recruit")
async def recruit(body: dict):
    """召集 n 个临时工（要求 brief；LLM 生成失败自动本地兜底）→ 入池。"""
    from ...security.audit import audit
    try:
        n = int(body.get("n") or 1)
    except (TypeError, ValueError):
        raise HTTPException(400, "n 须为整数") from None
    brief = str(body.get("brief") or "")
    workers = await org_mod.recruit(n, brief)
    audit("org", {"action": "recruit", "n": len(workers), "brief": brief[:80]})
    return {"workers": workers}


@router.get("/org/pool")
def list_pool(state: str = ""):
    """临时工池（state 过滤 idle/busy/retired；缺省全部，retired 殿后）。"""
    q = ("SELECT * FROM temp_pool "
         + ("WHERE state=? " if state else "")
         + "ORDER BY CASE state WHEN 'retired' THEN 1 ELSE 0 END, id DESC")
    with db_mod.conn() as c:
        rows = [db_mod.to_dict(r) for r in
                c.execute(q, (state,) if state else ())]
        return {"pool": rows}


@router.get("/org/tasks")
def agent_tasks(name: str = "", limit: int = 50):
    """按人名查任务记录（DW-6）：正式员工 subagent_type=名（点名派发）、
    临时工 agent_name=名（出勤取名）双归属；倒序，含产物/文件计数。"""
    if not (name or "").strip():
        raise HTTPException(400, "name 必填（员工名或临时工名）")
    with db_mod.conn() as c:
        return org_mod.list_tasks_by_name(c, name.strip(), limit)


@router.delete("/org/pool/{tid}")
def retire_temp(tid: int):
    """退役临时工（软删除 state=retired，不再被取用）。"""
    with db_mod.conn() as c:
        try:
            org_mod.retire_temp(c, tid)
        except (ValueError, sqlite3.IntegrityError) as e:
            raise _err(e) from None
        return {"ok": True}


@router.get("/org/mention-list")
def mention_list():
    """DW-12：@ 提及浮层的员工平铺列表（预排序）。

    排序 = 加权分（选择次数 × 时间衰减，见 org.mention_scores）降序，
    无记录者按部门序殿后。前端本地按 @ 词过滤，不再二次请求。"""
    with db_mod.conn() as c:
        scores = org_mod.mention_scores(c)
        rows = c.execute(
            "SELECT e.name, e.title, e.duty, d.name AS dept, d.sort "
            "FROM org_employees e LEFT JOIN org_departments d "
            "ON e.dept_id = d.id WHERE e.status='active' "
            "ORDER BY d.sort, e.id").fetchall()
        emps = [{"name": r["name"], "dept": r["dept"] or "",
                 "title": r["title"] or "", "duty": (r["duty"] or "")[:60],
                 "score": round(scores.get(r["name"], 0.0), 2)}
                for r in rows]
        emps.sort(key=lambda x: -x["score"])
        return {"employees": emps}


@router.post("/org/mention")
def bump_mention(body: dict):
    """DW-12：@ 选择上报（upsert 计数+时间戳），返回该员工新加权分。"""
    name = str((body or {}).get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name 必填")
    with db_mod.conn() as c:
        try:
            score = org_mod.bump_mention(c, name)
        except (ValueError, sqlite3.IntegrityError) as e:
            raise _err(e) from None
        return {"name": name, "score": round(score, 2)}
