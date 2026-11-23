"""不可逆动作审批中心（W1-2 MVP）——确认码门，summary 平台渲染防伪造。

核心反注入设计（v1.1 §14-2）：
- summary **由平台从结构化参数渲染**（收件人=to 字段值、金额、目标域），
  agent 只能附 agent_note（UI 弱化展示「来自 agent 的说明」）——注入者
  控制不了用户在卡片上看到的目标地址。
- 执行需 confirm_code（用户批准时一次性生成的 6 位码，明文只在批准响应
  里出现一次）+ params_hash 比对（批准 A 不能执行 B）。
- fail-closed：TTL 600s 过期 → expired；码错/参数不符/重复消费 → 拒。
- 单次有效：consume 即 executed。

首批覆盖：mail_send（r mail --to）/ account_write（r account --set）。
sms/notify 的不可逆面（网关发信）随 W1-b 评估接入（r sms 为收码读操作）。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from datetime import datetime, timezone

from ..config import PATHS
from ..util import get_logger
from .audit import audit

log = get_logger(__name__)

DEFAULT_TTL_S = 600


def default_ttl_s() -> int:
    """审批卡默认 TTL（security.approval_ttl_s 接线；范围校验在 load_config）。"""
    from ..config import CONFIG
    try:
        return int(CONFIG.security.approval_ttl_s or DEFAULT_TTL_S)
    except (TypeError, ValueError):
        return DEFAULT_TTL_S

ACTION_TYPES = {
    "mail_send": "发邮件",
    "account_write": "写凭证",
    "account_delete": "删凭证",
    "sms_send": "发短信",
    "wechat_send": "发微信",
    "pay": "支付",
    "browser_export": "导出登录态",
    # 网络侧不可逆面：任务级临时放行外联域（限时+审计+到期收回）
    "egress": "临时放行外联",
    # 执行侧规则化（P0-4b）：批准 = 把 token 前缀规则写进会话工作区
    # .loadn/policy.json（下轮生效，同类命令不再 ask）
    "bash_allow": "放行 Bash 命令规则",
    # 浏览器侧（P2-5）：公网域首次 browser.open 的确认门
    "browser_open": "浏览器打开外部域",
}

# r 子命令 → 动作类型单一真源（G5 修复，2026-11-16）：CLI flag 注入、
# 门调用、网关告警三处共用——此前 irreversible_tools("account_write") 与
# rcmd("account") 双词汇表无映射，网关告警对 account 永不命中（死代码）。
# 新增 gated 子命令：在此登记 + cli 侧经 _add_approval_args 注入 flag。
R_GATED_COMMANDS: dict[str, str] = {
    "mail": "mail_send",
    "account": "account_write",       # --set 走 account_write；
    # --del 走 account_delete（同 rcmd 两种门径，cli 分支各自传 action_type）
}


def _render_summary(action_type: str, params: dict) -> str:
    """平台渲染（agent 不可控）。各动作类型的「用户必须看到什么」。"""
    if action_type == "mail_send":
        return (f"发邮件 → {params.get('to', '?')}"
                f"：{(params.get('subject') or '')[:60]}")
    if action_type == "account_write":
        fields = ",".join(sorted(k for k in params if k != "platform")) or "?"
        return f"写凭证 {params.get('platform', '?')}（字段：{fields}）"
    if action_type == "account_delete":
        return f"删凭证 {params.get('platform', '?')}（不可逆，整条移除）"
    if action_type == "sms_send":
        return f"发短信 → {params.get('to', '?')}：{(params.get('text') or '')[:60]}"
    if action_type == "pay":
        return f"支付 {params.get('amount', '?')} → {params.get('to', '?')}"
    if action_type == "wechat_send":
        return f"发微信 → {params.get('to', '?')}：{(params.get('text') or '')[:60]}"
    if action_type == "wechat_export":
        return f"导出登录态：{params.get('target', '?')}"
    if action_type == "bash_allow":
        prefix = params.get("prefix") or []
        note = (params.get("justification") or "")[:60]
        return (f"放行命令规则：{' '.join(str(x) for x in prefix) or '?'}"
                + (f"（{note}）" if note else ""))
    if action_type == "browser_open":
        return f"浏览器打开外部域：{params.get('host', '?')}"
    if action_type == "egress":
        ttl = int(params.get("ttl_s") or 7200)
        h, m = ttl // 3600, (ttl % 3600) // 60
        dur = f"{h}h{m:02d}m" if h else f"{m}m"
        return f"临时放行外联域 {params.get('host', '?')}（{dur}，仅本任务沙箱）"
    return f"{ACTION_TYPES.get(action_type, action_type)} {json.dumps(params, ensure_ascii=False)[:80]}"


def _params_hash(params: dict) -> str:
    return hashlib.sha256(json.dumps(params, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _conn() -> sqlite3.Connection:
    PATHS["db"].parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(PATHS["db"], timeout=10)
    c.row_factory = sqlite3.Row
    return c


_DDL = """
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sid TEXT NOT NULL,
  turn_id INTEGER,
  action_type TEXT NOT NULL,
  summary TEXT NOT NULL,
  agent_note TEXT,
  params_json TEXT NOT NULL,
  params_hash TEXT NOT NULL,
  confirm_code_hash TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  decided_at TEXT, decided_by TEXT, executed_at TEXT,
  ttl_s INTEGER NOT NULL DEFAULT 600
);
CREATE INDEX IF NOT EXISTS idx_approvals_sid ON approvals(sid, status);
"""

_ensured = False


def _ensure(c: sqlite3.Connection) -> None:
    global _ensured
    if not _ensured:
        c.executescript(_DDL)
        _ensured = True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create(sid: str, action_type: str, params: dict, note: str = "",
           turn_id: int | None = None, ttl_s: int = DEFAULT_TTL_S) -> dict:
    """创建审批请求（pending）+ 审计 + 返回（码不在此步出现）。"""
    if action_type not in ACTION_TYPES:
        raise ValueError(f"未知动作类型 {action_type!r}")
    if action_type == "egress":
        # host 提前验：非法请求在创建即拒，不留到裁决时才炸
        from .egress_grants import valid_host
        if not valid_host(str(params.get("host") or "")):
            raise ValueError("egress 审批需要合法 host（params.host，如 api.example.com）")
    if action_type == "bash_allow":
        # prefix 提前验（P0-4b）：token 数组形态，坏前缀创建即拒
        from loadn.bash_policy import parse_rules
        try:
            parse_rules([{"prefix": params.get("prefix") or [],
                          "decision": "allow"}])
        except ValueError as e:
            raise ValueError(f"bash_allow 审批需要合法 params.prefix：{e}") from None
    with _conn() as c:
        _ensure(c)
        cur = c.execute(
            "INSERT INTO approvals (sid, turn_id, action_type, summary, agent_note,"
            " params_json, params_hash, status, created_at, ttl_s)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, turn_id, action_type, _render_summary(action_type, params),
             (note or "")[:500], json.dumps(params, ensure_ascii=False),
             _params_hash(params), "pending", _now(), ttl_s))
        aid = cur.lastrowid
    audit("approval_request",
          {"id": aid, "sid": sid, "action_type": action_type,
           "summary": _render_summary(action_type, params),
           "agent_note": (note or "")[:200]}, sid=sid, turn_id=turn_id)
    try:                                   # P9b：渠道审批键盘（无绑定/未启用静默）
        from ..integrations.channels import get_service
        get_service(None).notify_approval(
            aid, sid, _render_summary(action_type, params))
    except Exception:                                  # noqa: BLE001
        pass
    return {"id": aid, "summary": _render_summary(action_type, params),
            "ttl_s": ttl_s}


def _grant_browser_single_step(sid: str, params_json: str) -> None:
    """P13 复查修#4：browser_open 批准 → 会话工作区落单步票（一次性、
    5 分钟有效）。browser_mcp 敏感冻结路径验票消费——只放行下一个动作。"""
    import json as _json
    import time as _time
    try:
        import json as _j
        params = _j.loads(params_json or "{}")
        host = str(params.get("host") or "")
        if not host:
            return
        from .. import workspace as _ws
        d = _ws.ws_of(sid) / ".loadn"   # 二轮修#5：DB 感知真工作区
        d.mkdir(parents=True, exist_ok=True)
        (d / "browser-allow-once.json").write_text(_json.dumps({
            "host": host, "exp": _time.time() + 300}),
            encoding="utf-8")
    except Exception as e:                              # noqa: BLE001 — 票失败不挡批准
        log.warning("P13 单步票写入失败（批准已生效，agent 侧将保持冻结）"
                    " sid=%s: %r", sid, e)              # 二轮修：留痕可排查


def decide(aid: int, approve: bool, by: str = "user") -> dict:
    """用户裁决。批准 → 生成一次性 6 位码（明文只在本响应出现一次）。

    三轮修：BEGIN IMMEDIATE 把 SELECT→UPDATE 包成一个写事务（Telegram
    轮询线程 × webui 线程池双开时，第二方 SELECT 见到第一方终态走
    「非 pending」分支——原 deferred 事务 SELECT 不持写锁，两方都过
    pending 检查后 UPDATE 盲写互踩：否决可覆盖批准）。"""
    with _conn() as c:
        _ensure(c)
        c.execute("BEGIN IMMEDIATE")            # 写锁先行（串行化裁决——
        # 须在 _ensure 后：executescript 会隐式提交挂起事务）
        row = c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
        if row is None:
            raise LookupError(f"approval {aid} 不存在")
        if row["status"] != "pending":
            return {"ok": False, "status": row["status"],
                    "error": "非 pending 状态（不可重复裁决）"}
        if _expired(row):
            c.execute("UPDATE approvals SET status='expired', decided_at=? "
                      "WHERE id=?", (_now(), aid))
            audit("approval_decision", {"id": aid, "decision": "expired"},
                  sid=row["sid"])
            return {"ok": False, "status": "expired", "error": "已超时"}
        if approve:
            if row["action_type"] == "egress":
                # 效果在裁决即生效（执行方是平台=授权落表，无 agent 侧确认码/
                # 消费步）；审批行直接终态 executed，授权到期自动失效
                from . import egress_grants
                params = json.loads(row["params_json"])
                host = egress_grants.valid_host(str(params.get("host") or ""))
                if not host:
                    return {"ok": False, "status": "pending",
                            "error": "params.host 非法，未生效"}
                # 未带 ttl_s → 0，交由 grant() 取其模块默认（配置+钳制）。
                # 原写法 egress_grants.DEFAULT_TTL_S 属性不存在（存量笔误）：
                # 唯一生产创建方 egress_proxy 恒带 ttl_s 故潜伏；其余调用方
                # 不带 ttl_s 时批准即 AttributeError 500、审批卡 pending 到过期
                ttl = int(params.get("ttl_s") or 0)
                g = egress_grants.grant(row["sid"], host, ttl, approval_id=aid)
                c.execute("UPDATE approvals SET status='executed', decided_at=?,"
                          " decided_by=?, executed_at=? WHERE id=?",
                          (_now(), by, _now(), aid))
                audit("approval_decision",
                      {"id": aid, "decision": "approved-executed", "host": host},
                      sid=row["sid"])
                return {"ok": True, "status": "executed", "granted": g}
            if row["action_type"] == "bash_allow":
                # P0-4b：裁决即规则化——token 前缀规则写进会话工作区
                # .loadn/policy.json（flock 原子），引擎下轮加载生效；审批行
                # 直接终态 executed（与 egress 同款「执行方=平台」语义）
                from loadn.bash_policy import amend_policy, parse_rules

                from ..workspace import ws_of
                params = json.loads(row["params_json"])
                prefix = params.get("prefix")
                try:
                    parse_rules([{"prefix": prefix or [],
                                  "decision": "allow"}])   # 前置校验，坏前缀不落盘
                    rule = amend_policy(
                        ws_of(row["sid"]),
                        prefix=prefix or [],
                        decision="allow",
                        justification=str(params.get("justification") or "")[:200],
                        source=f"approval:{aid}")
                except ValueError as e:
                    return {"ok": False, "status": "pending",
                            "error": f"prefix 非法，未生效：{e}"}
                # 回写改变信任摘要 → 平台（合法写方）re-admit 刷新之
                #（write_settings 同款）；agent 私改 policy.json 不经此路，
                # 摘要不匹配 → 规则不加载（A6 攻击面）
                try:
                    from loadn.truststore import admit as _admit
                    _admit(ws_of(row["sid"]))
                except Exception:                            # noqa: BLE001
                    pass
                c.execute("UPDATE approvals SET status='executed', decided_at=?,"
                          " decided_by=?, executed_at=? WHERE id=?",
                          (_now(), by, _now(), aid))
                audit("approval_decision",
                      {"id": aid, "decision": "approved-executed",
                       "bash_prefix": prefix},
                      sid=row["sid"])
                return {"ok": True, "status": "executed", "rule": rule}
            code = f"{secrets.randbelow(1000000):06d}"
            code_hash = hashlib.sha256(code.encode()).hexdigest()
            c.execute("UPDATE approvals SET status='approved', decided_at=?,"
                      " decided_by=?, confirm_code_hash=?"
                      " WHERE id=? AND status='pending'",
                      (_now(), by, code_hash, aid))
            if c.execute("SELECT changes()").fetchone()[0] == 0:
                return {"ok": False, "status": "concurrent",
                        "error": "并发裁决窗口（他方先落）"}
            audit("approval_decision", {"id": aid, "decision": "approved"},
                  sid=row["sid"])
            if row["action_type"] == "browser_open":
                _grant_browser_single_step(row["sid"], row["params_json"])
            return {"ok": True, "status": "approved", "code": code}
        c.execute("UPDATE approvals SET status='denied', decided_at=?, decided_by=?"
                  " WHERE id=? AND status='pending'", (_now(), by, aid))
        if c.execute("SELECT changes()").fetchone()[0] == 0:
            return {"ok": False, "status": "concurrent",
                    "error": "并发裁决窗口（他方先落）"}
        audit("approval_decision", {"id": aid, "decision": "denied"},
              sid=row["sid"])
        return {"ok": True, "status": "denied"}


def _expired(row) -> bool:
    try:
        created = datetime.fromisoformat(row["created_at"]).timestamp()
    except ValueError:
        return True
    return time.time() - created > (row["ttl_s"] or DEFAULT_TTL_S)


def sweep_expired() -> int:
    """过期清扫（三轮修）：pending 超 TTL 的审批批量置 expired。

    生产逆向实证：23 行 pending 全部超 TTL（最老 12 天）——过期原本纯
    惰性（decide/consume 触发时才翻），会话结束/重启后无人再碰=永久
    pending 僵尸，审批列表被死行占据。scheduler.tick 每轮顺带调（一条
    UPDATE 很便宜）；顺带补 decided_at（原三处 UPDATE 只有 decide 带——
    P8 台账时间轴残缺的根因）。"""
    try:
        with _conn() as c:
            _ensure(c)
            rows = c.execute(
                "SELECT id, created_at, ttl_s FROM approvals "
                "WHERE status='pending'").fetchall()
            # TTL 判定要 iso 解析——Python 侧过滤（挑真过期的）
            ids = [r["id"] for r in rows if _expired(r)]
            if not ids:
                return 0
            c.executemany(
                "UPDATE approvals SET status='expired', decided_at="
                "COALESCE(decided_at, ?) WHERE id=? AND status='pending'",
                [(_now(), i) for i in ids])
            return len(ids)
    except sqlite3.Error:
        return 0                        # 清扫失败不炸调用方（下轮再试）


def status(aid: int) -> dict:
    with _conn() as c:
        _ensure(c)
        row = c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
        if row is None:
            raise LookupError(f"approval {aid} 不存在")
        return {"id": row["id"], "sid": row["sid"], "action_type": row["action_type"],
                "summary": row["summary"], "status": row["status"]}


def consume(sid: str, action_type: str, params: dict,
            confirm_code: str) -> dict:
    """执行前验证：按 (sid, action_type, params_hash) 找最新 approved 未消费，
    码 hash 比对 + single-use。全过 → executed 并放行执行。"""
    ph = _params_hash(params)
    with _conn() as c:
        _ensure(c)
        c.execute("BEGIN IMMEDIATE")            # 三轮修：SELECT→UPDATE 同写
        # 事务——两 agent 并发带码消费时第二方 SELECT 见 executed 走拒
        # 绝分支（原 deferred：两方都命中 approved，UPDATE 盲写互踩=
        # 双付费/双发信）
        row = c.execute(
            "SELECT * FROM approvals WHERE sid=? AND action_type=? AND params_hash=?"
            " AND status='approved' AND executed_at IS NULL"
            " ORDER BY id DESC LIMIT 1", (sid, action_type, ph)).fetchone()
        if row is None:
            return {"ok": False, "error": "无匹配的已批准请求（未批准/参数不符/"
                                          "已消费/已过期）"}
        if _expired(row):
            c.execute("UPDATE approvals SET status='expired' WHERE id=?",
                      (row["id"],))
            return {"ok": False, "error": "批准已超时（fail-closed）"}
        if not confirm_code or not row["confirm_code_hash"] or \
                hashlib.sha256(confirm_code.encode()).hexdigest() != row["confirm_code_hash"]:
            audit("approval_decision",
                  {"id": row["id"], "decision": "confirm_code_mismatch"}, sid=sid)
            return {"ok": False, "error": "确认码不符"}
        c.execute("UPDATE approvals SET status='executed', executed_at=?"
                  " WHERE id=? AND status='approved' AND executed_at IS NULL",
                  (_now(), row["id"]))
        if c.execute("SELECT changes()").fetchone()[0] == 0:
            return {"ok": False, "error": "并发消费（已执行）"}
    audit("approval_decision",
          {"id": row["id"], "decision": "executed", "action_type": action_type},
          sid=sid)
    return {"ok": True, "id": row["id"]}


def pending_egress_id(sid: str, host: str) -> int | None:
    """该会话对某域是否有 pending 的 egress 审批（弹卡去重——同一域
    连续被拦只挂一张卡，不刷屏）。host 级匹配（ttl 等参数差异不算新卡）。

    顺手惰性过期：超 TTL 的卡翻 expired 再继续匹配（否则挂起轮询会
    对一张永远不再有人裁决的卡空等满额）。"""
    with _conn() as c:
        _ensure(c)
        rows = c.execute(
            "SELECT id, params_json, created_at, ttl_s FROM approvals WHERE"
            " sid=? AND action_type='egress' AND status='pending'",
            (sid,)).fetchall()
        out: int | None = None
        for r in rows:
            if _expired(r):
                c.execute("UPDATE approvals SET status='expired' WHERE id=?",
                          (r["id"],))
                continue
            if out is not None:
                continue
            try:
                if json.loads(r["params_json"]).get("host") == host:
                    out = r["id"]
            except (TypeError, ValueError):
                continue
    return out


def list_items(sid: str | None = None, limit: int = 200) -> list[dict]:
    """全态审批清单（P8 动作台账：pending/approved/denied 全收）。"""
    with _conn() as c:
        _ensure(c)
        q = ("SELECT id, sid, turn_id, action_type, summary, status,"
             " created_at, decided_at FROM approvals")
        args: list = []
        if sid:
            q += " WHERE sid=?"
            args.append(sid)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        return [dict(r) for r in c.execute(q, args)]


def list_pending(sid: str | None = None) -> list[dict]:
    with _conn() as c:
        _ensure(c)
        q = ("SELECT id, sid, action_type, summary, agent_note, status,"
             " created_at, ttl_s, params_json FROM approvals")
        args: list = []
        if sid:
            q += " WHERE sid=? AND status IN ('pending','approved')"
            args.append(sid)
        q += " ORDER BY id DESC LIMIT 50"
        rows = [dict(r) for r in c.execute(q, args)]
    # P3-7 审批三要素 enrich：params（动作参数摘要）/ justification
    # （P0-4 规则文案）/ turn_changes（本 turn 文件改动——P3-1 result
    # 事件 diffs；无 diff 降级文件清单语义由 UI 呈现）
    changes = _latest_turn_changes(sid) if sid else None
    for r in rows:
        try:
            params = json.loads(r.pop("params_json") or "{}")
        except ValueError:
            params = {}
        r["params"] = params
        r["justification"] = str(params.get("justification") or "")
        if sid:
            r["turn_changes"] = changes
    return rows


def _latest_turn_changes(sid: str) -> list[dict] | None:
    """会话最近一个 turn 的文件改动（transcript result 事件 diffs，P3-1）。

    None=无 transcript/无 diffs（UI 降级「本 turn 无文件改动」）。
    """
    from ..engines.loadn import loadn_home
    p = loadn_home() / "sessions" / sid / "transcript.jsonl"
    try:
        lines = p.read_text(encoding="utf-8",
                            errors="replace").splitlines()[-400:]
    except OSError:
        return None
    for ln in reversed(lines):                    # 尾部反向：最新 turn 先见
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if ev.get("type") == "result":
            diffs = (ev.get("payload") or {}).get("diffs")
            return diffs or None
    return None
