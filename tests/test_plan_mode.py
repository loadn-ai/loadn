"""规划模式（rev22，Claude Code plan mode 的平台化）：
  PLAN-1 触发：sessions.plan_mode 开关（默认关）+ 新任务判定（todos 在场
      /30 分钟内有活动 → 续聊不触发；未裁决计划在场 → 修订再进 plan 轮）
  PLAN-2 计划卡：plan 轮 done 收割 ```plan JSON 块 → kv plan:{sid} + SSE；
      GET /plan 读卡；POST /plan/decide approve → 步骤转 todos+投执行 turn，
      abort → 清账；修订=直接发新消息（不走 decide）
  防环：approve 后 todos 在场 → 执行轮不会被再拦进 plan 阶段
默认档取舍：rev22 默认关 → 2026-11-23 复盘反转为自动（新会话取
CONFIG.plan.default_mode；测试树 conftest 显式关，见 engine 模块注释）。
"""
import asyncio
import json

import pytest_asyncio

from loadn_webui import db as db_mod
from loadn_webui.engine import (
    _PLAN_PROMPT_TMPL,
    Engine,
    _parse_plan_block,
    _plan_auto_needs,
    _plan_round_prompt,
    _plan_should_trigger,
)


@pytest_asyncio.fixture()
async def eng():
    e = Engine()
    yield e
    for t in list(e._workers.values()):
        t.cancel()
    for at in list(e.active.values()):
        at.stop.stop()


async def _wait_turn_done(sid: str, min_turns: int = 1, timeout_s: float = 25):
    t0 = asyncio.get_running_loop().time()
    rows = []
    while asyncio.get_running_loop().time() - t0 < timeout_s:
        await asyncio.sleep(0.15)
        with db_mod.conn() as c:
            rows = c.execute(
                "SELECT * FROM turns WHERE session_id=? ORDER BY id",
                (sid,)).fetchall()
        if (len(rows) >= min_turns
                and not any(r["status"] in ("queued", "running") for r in rows)):
            return rows
    raise TimeoutError(f"turn 未终态（{len(rows)}）")


async def _wait_plan_card(sid: str, timeout_s: float = 15.0) -> dict:
    """等计划卡落 kv。注意：turn 终态先于收割写库（_maybe_harvest_plan 在
    _finish 尾部）——不能拿 _wait_turn_done 当收割已完成信号（同批跑时偶发
    红的根因：终态一出现就断言 kv，收割还没来得及写）。"""
    t0 = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() - t0 < timeout_s:
        with db_mod.conn() as c:
            raw = db_mod.kv_get(c, f"plan:{sid}")
        if raw:
            return json.loads(raw)
        await asyncio.sleep(0.1)
    raise TimeoutError("计划卡未落 kv（plan 轮未进或未收割）")


async def _mk_session(client, title="规划"):
    r = await client.post("/api/sessions", json={"title": title})
    sid = r.json()["session"]["id"]
    return sid


# ---------------------------------------------------------------- 纯函数层
def test_parse_plan_block_ok():
    c = '前置说明文字\n```plan\n{"goal": "查A并写报告", "steps": ["搜资料", "写报告"],\n "files": ["artifacts/r.md"], "risks": ["来源不可靠→交叉验证"], "questions": ["报告语言？"]}\n```'
    p = _parse_plan_block(c)
    assert p["goal"] == "查A并写报告"
    assert p["steps"] == ["搜资料", "写报告"]
    assert p["questions"] == [{"q": "报告语言？", "options": [], "default": None}]


def test_parse_plan_block_tolerant():
    """无块/坏 JSON/非 dict → None；字段缺省补空。"""
    assert _parse_plan_block("没有计划块") is None
    assert _parse_plan_block("```plan\n{bad json}\n```") is None
    p = _parse_plan_block('```plan\n{"goal": "g"}\n```')
    assert p == {"goal": "g", "steps": [], "files": [], "risks": [], "questions": []}


def test_parse_plan_block_questions_v2():
    """questions v2（选项批）：dict 问题归一为 {q, options, default}；
    别名键（question/choices/默认）接住；default 下标/选项原文/前缀都认；
    越界/坏类型→None；超过 5 个按收割上限截断（与提示词「最多 5 个」同源）。"""
    c = ('```plan\n{"goal": "g", "questions": ['
         '{"q": "存储用哪个？", "options": ["SQLite（零配置）", "Postgres（要装服务）"], "default": 0}, '
         '{"question": "部署到哪？", "choices": ["本机", "云上"], "默认": "云上"}, '
         '{"prompt": "目标库库名？", "options": ["主库", "备库"], "default": "备库"}, '
         '{"q": "越界下标", "options": ["A"], "default": 5}, '
         '{"q": "坏默认类型", "options": ["A"], "default": true}, '
         '"第 6 个被截断", '
         '{"q": "第 7 个也被截断"}]}\n```')
    p = _parse_plan_block(c)
    qs = p["questions"]
    assert qs[0] == {"q": "存储用哪个？", "options": ["SQLite（零配置）", "Postgres（要装服务）"], "default": 0}
    assert qs[1] == {"q": "部署到哪？", "options": ["本机", "云上"], "default": 1}   # 默认=选项原文
    assert qs[2] == {"q": "目标库库名？", "options": ["主库", "备库"], "default": 1}  # default=选项原文
    assert qs[3]["default"] is None and qs[4]["default"] is None                    # 越界/坏类型
    assert len(qs) == 5                                                             # 收割上限 5


def test_parse_plan_block_questions_plain_and_broken():
    """旧格式纯字符串兼容 + 无 q 的残缺项剔除。"""
    p = _parse_plan_block('```plan\n{"questions": ["纯文本开放问题", {"options": ["没有问题文本"]}]}\n```')
    assert p["questions"] == [{"q": "纯文本开放问题", "options": [], "default": None}]


def test_plan_prompt_mentions_options():
    """规划提示词要求 questions 给选项+标默认（选项批的提示侧纪律）。"""
    from loadn_webui.engine import _PLAN_PROMPT_TMPL
    assert '"questions"' in _PLAN_PROMPT_TMPL and '"options"' in _PLAN_PROMPT_TMPL
    assert '"default"' in _PLAN_PROMPT_TMPL and "下标" in _PLAN_PROMPT_TMPL
    assert "开放问题要给选项" in _PLAN_PROMPT_TMPL


def test_should_trigger_matrix(client):
    """触发判定矩阵：计划在场=修订触发；todos 在场=不触发；近期活动=不触发。"""
    import asyncio as aio
    async def run():
        r = aio.get_event_loop()
    with db_mod.conn() as c:
        sid = "plan-trig-test"
        c.execute("INSERT OR IGNORE INTO sessions(id, title) VALUES(?, 't')", (sid,))
        db_mod.kv_del(c, f"plan:{sid}")
        db_mod.kv_del(c, f"todos:{sid}")
        c.execute("DELETE FROM turns WHERE session_id=?", (sid,))
        # 全空 + 无历史 turn → 新任务触发
        assert _plan_should_trigger(c, sid) is True
        # todos 在场（任务进行中）→ 不触发
        db_mod.kv_set(c, f"todos:{sid}", json.dumps(
            [{"subject": "s", "status": "pending"}]))
        assert _plan_should_trigger(c, sid) is False
        db_mod.kv_del(c, f"todos:{sid}")
        # 30 分钟内有终态 turn → 不触发（续聊）
        from loadn_webui.util import iso
        tid = db_mod.create_turn(c, session_id=sid, status="done",
                                 finished_at=iso())
        assert _plan_should_trigger(c, sid) is False
        # 未裁决计划在场 → 触发（新消息=修订）
        db_mod.kv_set(c, f"plan:{sid}", json.dumps({"goal": "g"}))
        assert _plan_should_trigger(c, sid) is True
        db_mod.kv_del(c, f"plan:{sid}")
        c.execute("DELETE FROM turns WHERE session_id=?", (sid,))
    # 占位：测试树 sync 路由下 client 不进入 event loop 也能跑纯函数面
    del run


# ---------------------------------------------------------------- API 面
async def test_plan_mode_switch_roundtrip(client):
    r = await client.patch("/api/sessions/nonexistent-session-x", json={})
    assert r.status_code == 404
    sid = await _mk_session(client)
    r = await client.patch(f"/api/sessions/{sid}", json={"plan_mode": True})
    assert r.status_code == 200
    with db_mod.conn() as c:
        assert db_mod.get_session(c, sid)["plan_mode"] == 1
    await client.patch(f"/api/sessions/{sid}", json={"plan_mode": False})
    with db_mod.conn() as c:
        assert db_mod.get_session(c, sid)["plan_mode"] == 0


async def test_decide_approve_injects_todos_and_exec(client, eng):
    """approve：计划步骤转 todos（TodoWrite 同构）+ 执行 turn 投递（消息带
    批准头与步骤）；abort 清账；无计划 404；action 校验。"""
    sid = await _mk_session(client)
    plan = {"goal": "查A", "steps": ["第一步", "第二步"], "files": ["a.md"],
            "risks": [], "questions": [], "task": "帮我查A", "turn_id": 1,
            "revision": 1}
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"plan:{sid}", json.dumps(plan, ensure_ascii=False))
    r = await client.get(f"/api/sessions/{sid}/plan")
    assert r.json()["plan"]["goal"] == "查A"
    # action 校验
    r = await client.post(f"/api/sessions/{sid}/plan/decide",
                          json={"action": "revise"})
    assert r.status_code == 400
    # approve → todos + 执行 turn
    r = await client.post(f"/api/sessions/{sid}/plan/decide",
                          json={"action": "approve"})
    assert r.status_code == 200 and r.json()["exec_turn"]
    with db_mod.conn() as c:
        todos = json.loads(db_mod.kv_get(c, f"todos:{sid}"))
        assert [t["subject"] for t in todos] == ["第一步", "第二步"]
        assert all(t["status"] == "pending" for t in todos)
        assert db_mod.kv_get(c, f"plan:{sid}") is None      # 账清
        msg = c.execute(
            "SELECT content FROM messages WHERE session_id=? AND role='user'"
            " ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        assert "已获用户批准" in msg["content"] and "第二步" in msg["content"]
        # 防环：todos 在场 → 执行轮不会进 plan 阶段
        assert _plan_should_trigger(c, sid) is False
    await _wait_turn_done(sid)


async def test_decide_abort_and_404(client, eng):
    sid = await _mk_session(client)
    r = await client.post(f"/api/sessions/{sid}/plan/decide",
                          json={"action": "approve"})
    assert r.status_code == 404                                   # 无计划
    plan = {"goal": "g", "steps": [], "task": "t", "turn_id": 1, "revision": 1}
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"plan:{sid}", json.dumps(plan, ensure_ascii=False))
    r = await client.post(f"/api/sessions/{sid}/plan/decide",
                          json={"action": "abort"})
    assert r.status_code == 200
    with db_mod.conn() as c:
        assert db_mod.kv_get(c, f"plan:{sid}") is None
        assert db_mod.kv_get(c, f"todos:{sid}") is None           # 不投执行


async def test_decide_answers_options_and_defaults(client, eng):
    """提问答复（选项批）：用户答复优先；未答复但标了默认 → 自动应用默认项；
    无默认的开放问题回落「按计划执行」平台裁决；旧 kv 纯字符串问题兼容。"""
    sid = await _mk_session(client)
    plan = {"goal": "g", "steps": ["做"], "files": [], "risks": [],
            "questions": [
                {"q": "存储用哪个？", "options": ["SQLite", "Postgres"], "default": 0},
                {"q": "库名？", "options": ["主库", "备库"], "default": None},
                "部署到哪台机器？"],
            "task": "搭服务", "turn_id": 1, "revision": 1}
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"plan:{sid}", json.dumps(plan, ensure_ascii=False))
    r = await client.post(f"/api/sessions/{sid}/plan/decide",
                          json={"action": "approve",
                                "answers": ["Postgres", "", ""]})   # 只答第一题
    assert r.status_code == 200
    with db_mod.conn() as c:
        msg = c.execute(
            "SELECT content FROM messages WHERE session_id=? AND role='user'"
            " ORDER BY id DESC LIMIT 1", (sid,)).fetchone()["content"]
    assert "问：存储用哪个？\n答：Postgres" in msg                  # 用户答复原样
    assert "问：库名？\n答：（应用计划默认项）" not in msg            # 无默认不瞎填
    assert "问：库名？" not in msg                                  # 落平台裁决行
    assert "其余问题未特别答复" in msg and "库名？；部署到哪台机器？" in msg
    await _wait_turn_done(sid)

    sid2 = await _mk_session(client)
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"plan:{sid2}", json.dumps(plan, ensure_ascii=False))
    r = await client.post(f"/api/sessions/{sid2}/plan/decide",
                          json={"action": "approve"})               # 全不答
    assert r.status_code == 200
    with db_mod.conn() as c:
        msg = c.execute(
            "SELECT content FROM messages WHERE session_id=? AND role='user'"
            " ORDER BY id DESC LIMIT 1", (sid2,)).fetchone()["content"]
    assert "问：存储用哪个？\n答：SQLite（应用计划默认项）" in msg     # 默认项自动应用
    assert "问：库名？" not in msg                                  # 无默认 → 平台裁决
    assert "部署到哪台机器？" in msg
    await _wait_turn_done(sid2)

    sid3 = await _mk_session(client)                               # 旧 kv 纯字符串
    legacy = {"goal": "g", "steps": [], "files": [], "risks": [],
              "questions": ["旧格式问题？"], "task": "t", "turn_id": 1, "revision": 1}
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"plan:{sid3}", json.dumps(legacy, ensure_ascii=False))
    r = await client.post(f"/api/sessions/{sid3}/plan/decide",
                          json={"action": "approve", "answers": {"旧格式问题？": "自定义答"}})
    assert r.status_code == 200
    with db_mod.conn() as c:
        msg = c.execute(
            "SELECT content FROM messages WHERE session_id=? AND role='user'"
            " ORDER BY id DESC LIMIT 1", (sid3,)).fetchone()["content"]
    assert "问：旧格式问题？\n答：自定义答" in msg
    await _wait_turn_done(sid3)


async def test_decide_invalidates_queued_plan_round(client, eng):
    """裁决作废排队中的规划轮（2026-12-11「按钮无法点击」批）：planq 指向的 queued
    turn → stopped（否则开跑时 planq 已删，会被当普通轮执行原始消息——用户贴的
    卡片文字/修订意见被当任务跑）；running 的规划轮不打断（其收割因 planq 已删
    自然作废）。此前前端 disabled={busy} 挡住了这条路，按钮放开后必须后端兜底。"""
    plan = {"goal": "g", "steps": ["做"], "files": [], "risks": [], "questions": [],
            "task": "t", "turn_id": 1, "revision": 1}
    # ① 排队中的规划轮 → stopped
    sid = await _mk_session(client)
    with db_mod.conn() as c:
        qtid = db_mod.create_turn(c, session_id=sid, status="queued", mode="foreground")
        db_mod.kv_set(c, f"planq:{sid}", json.dumps({"tid": qtid, "task": "贴的卡片文字"}))
        db_mod.kv_set(c, f"plan:{sid}", json.dumps(plan, ensure_ascii=False))
    stopped_evt = asyncio.Event()
    from loadn_webui.engine import ENGINE  # 路由用的全局实例（eng fixture 是独立实例）
    unsub = ENGINE.subscribe(sid)

    async def _watch():
        while True:
            _, typ, data = await unsub.get()
            if typ == "turn_stopped" and data.get("turn_id") == qtid:
                stopped_evt.set(); return
    watcher = asyncio.create_task(_watch())
    r = await client.post(f"/api/sessions/{sid}/plan/decide", json={"action": "approve"})
    assert r.status_code == 200
    with db_mod.conn() as c:
        assert db_mod.get_turn(c, qtid)["status"] == "stopped"      # 不会被当普通轮跑
        assert db_mod.kv_get(c, f"planq:{sid}") is None
    await asyncio.wait_for(stopped_evt.wait(), 5)                   # 前端能收到 stopped 刷新
    watcher.cancel(); ENGINE.unsubscribe(sid, unsub)
    await _wait_turn_done(sid)                                      # 只剩批准的执行轮

    # ② running 的规划轮不打断，但 planq 清掉 → 其收割作废
    sid2 = await _mk_session(client)
    with db_mod.conn() as c:
        rtid = db_mod.create_turn(c, session_id=sid2, status="running", mode="foreground")
        db_mod.kv_set(c, f"planq:{sid2}", json.dumps({"tid": rtid, "task": "修订意见"}))
        db_mod.kv_set(c, f"plan:{sid2}", json.dumps(plan, ensure_ascii=False))
    r = await client.post(f"/api/sessions/{sid2}/plan/decide", json={"action": "abort"})
    assert r.status_code == 200
    with db_mod.conn() as c:
        assert db_mod.get_turn(c, rtid)["status"] == "running"      # 不打断
        assert db_mod.kv_get(c, f"planq:{sid2}") is None            # 收割必作废
        db_mod.update_turn(c, rtid, status="done")                  # 测试收尾
    # abort 不投执行轮；无残留
    await _wait_turn_done(sid2, min_turns=1)


async def test_harvest_plan_block_and_fallback(client, eng):
    """收割：plan 块解析落 kv+SSE；无块 fallback 卡（raw 摘要可见不静默丢）。"""
    sid = await _mk_session(client)
    e = eng
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"planq:{sid}", json.dumps({"tid": 99, "task": "查B"}))
    published = []
    e.publish = lambda *a, **k: published.append(a)               # 打桩 SSE
    e._maybe_harvest_plan(sid, 99,
                          '说明\n```plan\n{"goal": "查B", "steps": ["s1"]}\n```')
    with db_mod.conn() as c:
        plan = json.loads(db_mod.kv_get(c, f"plan:{sid}"))
        assert plan["goal"] == "查B" and plan["steps"] == ["s1"]
        assert plan["task"] == "查B" and plan["turn_id"] == 99
        assert plan["revision"] == 1
        assert db_mod.kv_get(c, f"planq:{sid}") is None           # 标记清
    assert published and published[0][1] == "plan"
    # 无块 → fallback（须重置 planq 标记——收割即清是设计语义）
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"planq:{sid}", json.dumps({"tid": 100, "task": "查B"}))
    e._maybe_harvest_plan(sid, 100, "模型没守约只有散文")
    with db_mod.conn() as c:
        plan2 = json.loads(db_mod.kv_get(c, f"plan:{sid}"))
        assert "未产出结构化计划" in plan2["goal"] and plan2["raw"]
        assert plan2["revision"] == 2                             # 轮次递增
    # 非 plan 轮（无标记）→ 零动作
    e._maybe_harvest_plan(sid, 999, "```plan\n{}\n```")
    with db_mod.conn() as c:
        assert json.loads(db_mod.kv_get(c, f"plan:{sid}"))["turn_id"] == 100


# ------------------------------------------- no_plan：平台通知不参与规划判定

async def test_submit_no_plan_skips_planning(client, eng):
    """对赌（2026-11-23）：平台通知（审批码注回/定时唤醒）带 no_plan 投递时，
    即使会话开「一律规划」档（mode=1，本应免任务形态判定直接进 plan 轮）
    也不进——否则默认「自动」档上线后，带对账包装的唤醒消息（≥160 字）
    必进 plan 轮，值守/巡检会话被规划轮劫持。"""
    sid = await _mk_session(client)
    await client.patch(f"/api/sessions/{sid}", json={"plan_mode": 1})
    text = "实现登录页面并搭建数据库"
    await eng.submit(sid, text, mode="background", no_plan=True)
    with db_mod.conn() as c:
        assert db_mod.kv_get(c, f"planq:{sid}") is None      # 未进 plan 轮
    await _wait_turn_done(sid)
    # 对照组：同会话同文本不带 no_plan → 进 plan 轮（回拨 finished_at 过资格门）
    with db_mod.conn() as c:
        db_mod.kv_del(c, f"todos:{sid}")
        c.execute("UPDATE turns SET finished_at='2000-01-01T00:00:00+00:00'"
                  " WHERE session_id=?", (sid,))
    await eng.submit(sid, text, mode="background")
    with db_mod.conn() as c:
        assert db_mod.kv_get(c, f"planq:{sid}") is not None  # 进了 plan 轮
    await _wait_turn_done(sid, min_turns=2)


# ------------------------------------- 新会话默认档（CONFIG.plan.default_mode）

async def test_new_session_default_plan_mode(client, monkeypatch):
    """新会话规划档取 CONFIG.plan.default_mode（测试树 conftest 关=0；生产
    2=自动——2026-11-23 反转 rev22「默认关」：生产 99% 会话从未开启）。
    body.plan_mode 可显式指定（bool 兼容旧前端）；坏值 400 且不留半成品会话。"""
    from loadn_webui.config import CONFIG
    sid0 = await _mk_session(client, "默认档=测试树关")
    with db_mod.conn() as c:
        assert db_mod.get_session(c, sid0)["plan_mode"] == 0
    monkeypatch.setattr(CONFIG.plan, "default_mode", 2)
    sid2 = await _mk_session(client, "默认档=自动")
    with db_mod.conn() as c:
        assert db_mod.get_session(c, sid2)["plan_mode"] == 2
    for v, want in ((0, 0), (2, 2), (True, 1), (False, 0)):
        r = await client.post("/api/sessions",
                              json={"title": f"显式{v!r}", "plan_mode": v})
        with db_mod.conn() as c:
            assert db_mod.get_session(c, r.json()["session"]["id"])["plan_mode"] == want
    for bad in (7, "auto", [1]):
        r = await client.post("/api/sessions",
                              json={"title": "坏值档", "plan_mode": bad})
        assert r.status_code == 400
    with db_mod.conn() as c:
        assert c.execute("SELECT count(*) FROM sessions WHERE title='坏值档'"
                         ).fetchone()[0] == 0            # 校验前置：无半成品会话


async def test_auto_mode_first_message_plans_only_when_worth_it(client, monkeypatch):
    """默认档=自动 时首条消息即参与判定：复杂任务首轮进 plan 轮并出计划卡；
    轻量消息直接执行。"""
    from loadn_webui.config import CONFIG
    monkeypatch.setattr(CONFIG.plan, "default_mode", 2)
    r = await client.post("/api/sessions", json={
        "title": "自动档复杂首消息",
        "first_message": "实现登录页面并搭建数据库，然后写测试"})
    sid = r.json()["session"]["id"]
    await _wait_turn_done(sid)
    assert (await _wait_plan_card(sid))["goal"]           # 进过 plan 轮并收割
    with db_mod.conn() as c:
        assert db_mod.get_session(c, sid)["plan_mode"] == 2
    r = await client.post("/api/sessions", json={
        "title": "自动档轻量首消息", "first_message": "在吗"})
    sid2 = r.json()["session"]["id"]
    await _wait_turn_done(sid2)
    with db_mod.conn() as c:
        assert db_mod.kv_get(c, f"plan:{sid2}") is None        # 轻量直接执行


# ------------------------------------------- 自动档判定矩阵（2026-11-23 修正）

def test_auto_needs_matrix():
    """强任务动词在句子主干（前 18 字）优先于「≤16 字」字数门——复盘实证
    的生产漏判样本全部回收；追问形态与轻指令仍不触发；原规则项回归不丢。
    生产回归：近 30 天 69 条首任务通过率 57% → 76%，新增触发逐条为重任务。"""
    yes = [
        # 复盘实证漏判样本（生产首任务，原判定全漏）
        "为我调研开源代码安全审计工具",                  # 13 字：字数门让位
        "为我全面对比北京十七中赛洛城校区和哈尔滨阿城一中的教学质量，升学率等等",
        "给我深度调研一下这个东西值不值得买",             # 16 字
        "调用背调skill，为我全面深度调研微信号是woldywei的这个人，输出完整调研报告。",
        "为我全网详细调研 222.141.155.54 和 222.141.154.150 这两个IP",
        "为我认真分析 /data/code/quantseek/ 这块的代码，我将基于这个项目继续",
        # 原规则保留项
        "实现登录页面并搭建数据库，然后写测试",
        "1. 生成报告\n2. 导出 excel",
        "做一个带登录和图表导出功能的管理后台",
        "排查登录偶发失败的问题，需要先看日志再定位原因",
        "investigate why the login flow fails on safari",  # 英文 ≥5 词
        "实" * 160,
    ]
    no = [
        "", "在吗", "你好", "继续", "谢谢",
        "上次那个调研做完了吗",              # 强动词 + 追问形态 → 不触发
        "你调研用的什么工具",
        "把这段翻译成英文",                  # 单动作短指令
        "写个报告",
        "/data/code/grinpet 报错，为我修复",  # 短修复直接做
        "Fix the typo",                      # 英文 3 词
        "我要使用AI写小说，你给我看看性价比最高的模型，1亿token多少钱",
    ]
    for t in yes:
        assert _plan_auto_needs(t) is True, f"应触发: {t[:30]}"
    for t in no:
        assert _plan_auto_needs(t) is False, f"不应触发: {t[:30]}"


# ------------------------------------------- 修订轮：免判定 + 带上一版计划（打回）

def test_plan_round_prompt_pure():
    """规划轮提示组装：修订轮把未批准的上一版计划置顶并要求逐条回应后
    输出完整新版；非修订轮等于模板直套（回归不变）。"""
    base = "第二步改成用 Redis"
    plain = _plan_round_prompt(base, {"tid": 7, "task": base})
    assert plain == _PLAN_PROMPT_TMPL.format(task=base)
    rev = _plan_round_prompt(base, {"tid": 7, "task": base,
                                    "prev": '{"goal": "g1", "steps": ["用文件存"]}'})
    # 实际结构：模板头（标题+纪律）→「用户任务：」→ 上一版计划 → 修订要求 → 意见原文
    assert rev.index("【规划模式——本轮只规划，禁止执行】") \
        < rev.index("用户任务：") \
        < rev.index("【上一版计划（用户未批准，要求修订）】") \
        < rev.index("【修订要求】") < rev.rindex(base)
    assert "用文件存" in rev and "完整的新版计划" in rev and base in rev
    # prev 为空串/缺省/None 均按非修订轮处理
    assert _plan_round_prompt(base, {"prev": ""}) == plain
    assert _plan_round_prompt(base, {}) == plain
    assert _plan_round_prompt(base, None) == plain


async def test_revision_round_skips_shape_check_and_carries_prev(client, eng):
    """对赌（rev23 自动档遗漏）：未裁决计划在场时，短修订意见本身会被判
    「轻量」，但必须进规划轮（否则意见被当普通消息直接执行，绕过重新
    规划）；且上一版计划随 planq 带入，收割后版本号递增。"""
    sid = await _mk_session(client)
    await client.patch(f"/api/sessions/{sid}", json={"plan_mode": 2})
    note = "第二步改成用 Redis"
    assert _plan_auto_needs(note) is False            # 对赌前提：单看文本不触发
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"plan:{sid}", json.dumps(
            {"goal": "做缓存", "steps": ["用文件存"], "files": [], "risks": [],
             "questions": [], "task": "做缓存", "turn_id": 1, "revision": 1},
            ensure_ascii=False))
    tid = await eng.submit(sid, note, mode="background")
    with db_mod.conn() as c:
        pq = json.loads(db_mod.kv_get(c, f"planq:{sid}"))     # 进了规划轮
        assert pq["tid"] == tid and "用文件存" in pq["prev"]
    await _wait_turn_done(sid)
    card = await _wait_plan_card(sid)
    assert card["revision"] == 2 and card["turn_id"] == tid


async def test_plan_round_enforces_readonly_end_to_end(client, eng):
    """规划轮只读强制（端到端，引擎层）：plan 轮的引擎启动参数带禁用写
    工具与子代理派发；普通轮不带；轮收尾后工作区只读标记已清。"""
    import os

    from loadn_webui import workspace as ws_mod
    from loadn_webui.engine import _PLAN_ROUND_DISALLOW, _plan_round_mark
    sid = await _mk_session(client)
    await client.patch(f"/api/sessions/{sid}", json={"plan_mode": 1})
    log_path = os.environ["LOADN_FAKE_LOG"]

    def _new_calls(start: int) -> list[list[str]]:
        """只读本用例开始后新增的引擎调用（fake 日志全局追加、跨用例共享——
        取全量最后一条可能拿到别的用例的调用）。"""
        with open(log_path, encoding="utf-8") as f:
            f.seek(start)
            return [json.loads(ln)["argv"] for ln in f if ln.strip()]

    def _disallowed(argv: list[str]) -> list[str]:
        return [argv[i + 1] for i, a in enumerate(argv[:-1])
                if a == "--disallowedTools"]

    def _size() -> int:
        return os.path.getsize(log_path) if os.path.exists(log_path) else 0

    note = "盘点一下登录模块"                  # 过「一律规划」档：必进 plan 轮
    start = _size()
    await eng.submit(sid, note, mode="background")
    await _wait_turn_done(sid)
    await _wait_plan_card(sid)
    ws = ws_mod.ws_of(sid)

    async def _wait_mark_cleared(timeout_s: float = 10.0) -> None:
        # 清标记在 _run_turn 的 finally（收割落卡之后还有收尾）——不能拿
        # 「计划卡已落」当清除信号，须轮询等待（同批跑时偶发红的根因）
        t0 = asyncio.get_running_loop().time()
        while asyncio.get_running_loop().time() - t0 < timeout_s:
            if not _plan_round_mark(ws).exists():
                return
            await asyncio.sleep(0.05)
        raise TimeoutError("规划轮只读标记未在收尾清除（有过期兜底但不应残留）")

    await _wait_mark_cleared()
    plan_call = next(a for a in _new_calls(start)
                     if "【规划模式——本轮只规划" in a[-1])
    dis = _disallowed(plan_call)
    for t in _PLAN_ROUND_DISALLOW:
        assert t in dis, f"plan 轮未禁用 {t}"
    # 对照：同会话关掉规划后的普通轮不带这些禁用项（不误伤）
    await client.patch(f"/api/sessions/{sid}", json={"plan_mode": 0})
    start2 = _size()
    await eng.submit(sid, note, mode="background")
    await _wait_turn_done(sid, min_turns=2)
    plain = next(a for a in _new_calls(start2) if a[-1] == note)
    plain_dis = _disallowed(plain)
    assert "Write" not in plain_dis and "Task" not in plain_dis
