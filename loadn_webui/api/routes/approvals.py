"""审批面：决策/消费确认码/详情。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ... import db as db_mod
from ...engine import ENGINE

router = APIRouter(prefix="/api")


async def _inject_confirm_code(sid: str, aid: int, code: str,
                               summary: str) -> bool:
    """批准后把一次性确认码注回发起审批的会话（Web 端；Telegram 渠道的
    同款实现见 channels.py approval_callback 的 _steer）。运行中 → 插话
    实时注入（agent 在同一 turn 内读到码即可 --confirm）；否则排队新 turn。
    no_plan：平台通知不是用户新任务，不参与规划判定。"""
    from ...security.audit import audit
    text = (f"【平台通知·审批 #{aid} 已批准】你申请的「{summary[:120]}」已由"
            f"用户在网页上批准。一次性确认码：{code}（10 分钟内有效）——请立即"
            f"在原命令末尾追加 --confirm {code} 重跑执行，不必再向用户索要确认码。")
    try:
        if ENGINE.steer_if_running(sid, text) is None:
            await ENGINE.submit(sid, text, mode="background", no_plan=True)
        audit("permission_decision",
              {"action": "approval_code_injected", "source": "web-approval",
               "id": aid}, sid=sid)
        return True
    except Exception as e:                          # noqa: BLE001 — 批准已生效不回滚
        audit("permission_decision",
              {"action": "approval_code_inject_failed", "source": "web-approval",
               "id": aid, "err": str(e)[:160]}, sid=sid)
        return False


@router.post("/approvals/{aid}/decide")
async def decide_approval(aid: int, body: dict):
    """用户裁决（token 面）：{approve: bool}。批准响应携带一次性明文码。

    AC-4.2：admin 角色可裁决全平台待审（管理面「驳回」止损入口——批准
    语义不变仍走会话内确认码）；decided_by 记 'admin' 区分审计。

    批准即注码（2026-11-23 复盘）：批准带出码后平台立即把码注回会话。
    此前码只在浏览器卡片上，要用户手工抄码打字发给 agent——生产实测
    批准→执行 p50=64s/p90=209s，agent 等不到码就重新发起（同动作最多
    6 次、11 月 19 条批准从未执行）。注入失败不回滚批准：响应
    injected=False，卡片保留明文码供手工转述（兜底通道不变）。
    端点为 async：注码需在主 loop 上 await submit。"""
    from ...security import approve as approve_mod
    from ...security import userauth as _ua
    # 多用户批2：裁决权=会话属主（越权=404 不暴露存在性；token/宽限通道
    # user=None 放行——CLI 与渠道线程兼容）
    _u = _ua.current_user()
    # 注意 _u 是 sqlite3.Row（session_user fetchone），无 .get——下标访问
    _is_admin = _u is not None and _u["role"] == "admin"
    if _u is not None and not _is_admin:
        try:
            _sid = approve_mod.status(aid)["sid"]
        except LookupError as e:
            raise HTTPException(404, str(e))
        with db_mod.conn() as _c:
            _sess = db_mod.get_session(_c, _sid)
        if _sess is None or not _ua.owner_ok(_sess, _u):
            raise HTTPException(404, f"approval not found: {aid}")
    try:
        out = approve_mod.decide(aid, bool(body.get("approve")),
                                 by="admin" if _is_admin else "user")
    except LookupError as e:
        raise HTTPException(404, str(e))
    injected = False
    if out.get("ok"):
        st = approve_mod.status(aid)
        ENGINE.publish(st["sid"], "approval",
                       {"kind": "decided", "id": aid, "status": out["status"]})
        if out.get("code"):            # 仅「批准且带一次性码」的动作类型
            injected = await _inject_confirm_code(
                st["sid"], aid, out["code"], str(st.get("summary") or ""))
    return {**out, "injected": injected}
@router.get("/approvals/{aid}")
def approval_status(aid: int):
    from ...security import approve as approve_mod
    try:
        return approve_mod.status(aid)
    except LookupError as e:
        raise HTTPException(404, str(e))
@router.post("/approvals/consume")
def consume_approval(body: dict):
    """CLI 执行前验证（token 面）：{sid, action_type, params, confirm_code}。"""
    from ...security import approve as approve_mod
    return approve_mod.consume(
        str(body.get("sid") or ""), str(body.get("action_type") or ""),
        dict(body.get("params") or {}), str(body.get("confirm_code") or ""))
