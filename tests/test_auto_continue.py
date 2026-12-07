"""自动续跑（rev18 开关；v0.7.88 判定主体=轻量模型）：turn done 后由小模型读
本轮回复判断「agent 是否应当自行继续」，判继续才投续跑消息。loadn fake 旋钮
（.fake/todos、.fake/reply）搭场景；判定器一律打桩（真模型见 test_autocont）。

对赌：
  ① PATCH auto_continue roundtrip（0↔1）
  ② 链式续跑：开关开 + 判定恒继续 → 原始 turn done → 自动续跑 ×AUTO_CONT_MAX
     → 停（turns=1+MAX；消息带【自动续跑 N/MAX】+ 判定理由 + next 指令；
     kv 计数=MAX；判定器拿到任务原文/回复尾部/清单未完成项/连续次数）
  ③ 关开关：同场景不续，且判定器根本不被调用
  ④ 判定「停」（如回复在等用户确认）：只 1 turn
  ⑤ 手动消息清零计数：续 1 次后用户接管 → 计数重开
  ⑥ 判定期间用户发消息 → 不续（用户接管，护栏）
  ⑦ 空回复轮：不调判定器
  ⑧ 跨 turn：at.todos 空时回落 kv todos:{sid} 快照，作为未完成项证据
  ⑨ 逐字重复护栏：续跑后原样重发上一轮回复 → 判定前直接停，不调模型
"""
from __future__ import annotations

import json as _json
import time
from types import SimpleNamespace

import pytest

from loadn_webui import db as db_mod
from loadn_webui.config import CONFIG
from loadn_webui.integrations import autocont

GO = autocont.Verdict(True, "以「接下来将」收尾", "完成剩余部分后给出结论")
STOP = autocont.Verdict(False, "在等用户确认方案", "")


@pytest.fixture()
def loadn_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG.engines, "default", "loadn")
    home = tmp_path / "loadn_home"
    home.mkdir()
    monkeypatch.setenv("LOADN_HOME", str(home))
    monkeypatch.setenv("LOADN_PROVIDER", "fake")
    return home


def _fake_dir(ws_root, sid, **knobs):
    fake = ws_root / sid / ".fake"
    fake.mkdir(parents=True, exist_ok=True)
    for name, content in knobs.items():
        (fake / name).write_text(content if isinstance(content, str) else "")
    return fake


def _judge(monkeypatch, verdicts, calls: list[dict] | None = None, on_call=None,
          verbatim_guard: bool = False):
    """判定器打桩：verdicts 逐次弹出（列表）或恒定（单个）；记录每次调用的证据。
    fake 引擎每轮回同一句，默认关掉「逐字重复」确定性护栏（那些用例测的是上限/
    清零/接管路径）；verbatim_guard=True 保留真护栏（专测用例）。"""
    calls = calls if calls is not None else []
    seq = list(verdicts) if isinstance(verdicts, list) else None
    if not verbatim_guard:
        monkeypatch.setattr(autocont, "is_verbatim_repeat", lambda reply, prev: False)

    async def _j(**kw):
        calls.append(kw)
        if on_call is not None:
            await on_call()
        return seq.pop(0) if seq is not None else verdicts
    monkeypatch.setattr(autocont, "judge", _j)
    return calls


def _wait_turns(sid: str, n: int, timeout_s: float = 30) -> list:
    """轮询 DB 直到该会话 turn 数 ≥n 且全部终态。"""
    t0 = time.monotonic()
    rows: list = []
    while time.monotonic() - t0 < timeout_s:
        with db_mod.conn() as c:
            rows = c.execute(
                "SELECT id,status FROM turns WHERE session_id=? ORDER BY id",
                (sid,)).fetchall()
        if len(rows) >= n and all(r["status"] in ("done", "error", "stopped")
                                  for r in rows):
            return rows
        time.sleep(0.3)
    return rows


def _turn_count(sid: str) -> int:
    with db_mod.conn() as c:
        return c.execute("SELECT count(*) FROM turns WHERE session_id=?",
                         (sid,)).fetchone()[0]


def _user_texts(sid: str) -> list[str]:
    with db_mod.conn() as c:
        return [r["content"] for r in c.execute(
            "SELECT content FROM messages WHERE session_id=? AND role='user' "
            "ORDER BY id", (sid,)).fetchall()]


async def _open(client, sid: str):
    r = await client.patch(f"/api/sessions/{sid}", json={"auto_continue": 1})
    assert r.status_code == 200


async def test_auto_continue_patch_roundtrip(client, loadn_engine):
    r = await client.post("/api/sessions", json={"title": "ac 开关"})
    sid = r.json()["session"]["id"]
    r = await client.patch(f"/api/sessions/{sid}", json={"auto_continue": 1})
    assert r.status_code == 200
    d = (await client.get(f"/api/sessions/{sid}")).json()
    assert d["auto_continue"] == 1
    await client.patch(f"/api/sessions/{sid}", json={"auto_continue": 0})
    d = (await client.get(f"/api/sessions/{sid}")).json()
    assert not d["auto_continue"]


async def test_auto_continue_chain(client, ws_root, loadn_engine, monkeypatch):
    """>>> 开关开 + 判定恒继续 → 连续续跑到上限 2 次停（1+2 turns）；判定器
    拿到的证据齐全；续跑消息带标记+理由+next 指令。"""
    from loadn_webui import engine as engine_mod
    monkeypatch.setattr(engine_mod, "AUTO_CONT_MAX", 2)
    calls = _judge(monkeypatch, GO)
    r = await client.post("/api/sessions", json={"title": "ac 链"})
    sid = r.json()["session"]["id"]
    await _open(client, sid)
    _fake_dir(ws_root, sid, todos="", reply="第一部分完成，接下来将写第二部分。")

    await client.post(f"/api/sessions/{sid}/messages", json={"text": "列清单并执行"})
    rows = _wait_turns(sid, 3)
    assert len(rows) == 3, f"应 1 原始+2 续跑，实得 {len(rows)}"
    assert all(r["status"] == "done" for r in rows)
    time.sleep(2)
    assert _turn_count(sid) == 3, "达上限后必须停"
    with db_mod.conn() as c:
        assert db_mod.kv_get(c, f"autocont:{sid}") == "2"
    texts = _user_texts(sid)
    cont = [t for t in texts if "【自动续跑" in t]
    assert len(cont) == 2
    assert "【自动续跑 1/2】" in cont[0] and "【自动续跑 2/2】" in cont[1]
    assert "（判定：以「接下来将」收尾）" in cont[0] and GO.next in cont[0]
    # 判定器证据：任务原文=用户消息；回复=本轮文本；清单未完成项；连续次数递增
    assert len(calls) >= 2
    assert calls[0]["task"] == "列清单并执行"
    assert "接下来将写第二部分" in calls[0]["reply"]
    assert any("检索来源" == p for p in calls[0]["pending"]), calls[0]["pending"]
    assert (calls[0]["n"], calls[0]["max_n"]) == (0, 2)
    assert (calls[1]["n"], calls[1]["max_n"]) == (1, 2)
    assert calls[0]["verify_note"] == "无"
    assert calls[0]["prev_reply"] == ""                           # 首轮无上一轮
    assert "接下来将写第二部分" in calls[1]["prev_reply"]          # 第 2 次判定带上一轮回复对比


async def test_auto_continue_off_by_default(client, ws_root, loadn_engine, monkeypatch):
    """>>> 默认关：同场景（判定恒继续）只 1 个 turn，且判定器根本不被调用。"""
    calls = _judge(monkeypatch, GO)
    r = await client.post("/api/sessions", json={"title": "ac 默认关"})
    sid = r.json()["session"]["id"]
    _fake_dir(ws_root, sid, todos="", reply="第一部分完成，接下来将继续。")
    await client.post(f"/api/sessions/{sid}/messages", json={"text": "列清单"})
    rows = _wait_turns(sid, 1)
    time.sleep(2)
    assert len(rows) == 1 and _turn_count(sid) == 1, "未开开关绝不能自动续"
    assert not calls, "开关关时不应调用判定模型（不花钱）"


async def test_auto_continue_stops_when_judge_says_no(client, ws_root, loadn_engine, monkeypatch):
    """>>> 清单挂着未完成项、但回复在等用户确认 → 判定停 → 不续（旧规则循环
    在此场景会照续）。"""
    calls = _judge(monkeypatch, STOP)
    r = await client.post("/api/sessions", json={"title": "ac 判定停"})
    sid = r.json()["session"]["id"]
    await _open(client, sid)
    _fake_dir(ws_root, sid, todos="", reply="方案 A/B 请确认选哪个？")
    await client.post(f"/api/sessions/{sid}/messages", json={"text": "出方案"})
    _wait_turns(sid, 1)
    time.sleep(2)
    assert _turn_count(sid) == 1
    assert not [t for t in _user_texts(sid) if "【自动续跑" in t]
    assert len(calls) == 1 and "方案 A/B" in calls[0]["reply"]


async def test_auto_continue_manual_reset(client, ws_root, loadn_engine, monkeypatch):
    """>>> 手动消息清零计数：续 1 次后用户接管 → 计数重开（再次出现 1/2 标记）。"""
    from loadn_webui import engine as engine_mod
    monkeypatch.setattr(engine_mod, "AUTO_CONT_MAX", 2)
    _judge(monkeypatch, GO)
    r = await client.post("/api/sessions", json={"title": "ac 接管"})
    sid = r.json()["session"]["id"]
    await _open(client, sid)
    _fake_dir(ws_root, sid, todos="", reply="第一部分完成，接下来将继续。")

    await client.post(f"/api/sessions/{sid}/messages", json={"text": "开工"})
    rows = _wait_turns(sid, 2)                       # 原始+自动续 1（1/2 标记已落）
    assert len(rows) >= 2
    await client.post(f"/api/sessions/{sid}/messages", json={"text": "我来处理：换个思路重做"})
    t0 = time.monotonic()
    last_n = -1
    while time.monotonic() - t0 < 40:
        n = _turn_count(sid)
        with db_mod.conn() as c:
            rows = c.execute(
                "SELECT id,status FROM turns WHERE session_id=? ORDER BY id",
                (sid,)).fetchall()
        if n == last_n and all(r["status"] in ("done", "error", "stopped") for r in rows):
            time.sleep(4)
            if _turn_count(sid) == n:
                break
        last_n = n
        time.sleep(0.5)
    marks = [m for m in _user_texts(sid) if "【自动续跑 1/2】" in m]
    assert len(marks) >= 2, f"清零重计实证失败（1/2 标记应≥2 次）: {_user_texts(sid)}"
    assert _turn_count(sid) >= 4, "接管后应有新链（手动 turn+续跑）"


async def test_auto_continue_user_takes_over_during_judge(client, ws_root, loadn_engine, monkeypatch):
    """>>> 护栏：判定期间（模型调用 1-3s 的窗口）用户发了消息 → 用户接管，
    不投续跑（否则用户说「停，先改需求」后还会被一句「继续…」顶上来）。
    模拟方式=判定器被调时直接把用户消息落库（submit 里 add_message 早于
    turn 启动，护栏读的就是「最近一条真人消息 id 变了」；在判定器里真发
    API 请求会撞上测试 client 的事件循环，不可用）。"""
    r = await client.post("/api/sessions", json={"title": "ac 判定中接管"})
    sid = r.json()["session"]["id"]
    await _open(client, sid)
    _fake_dir(ws_root, sid, reply="第一部分完成，接下来将继续。")

    fired: list[int] = []

    async def _user_interjects():
        fired.append(1)
        if len(fired) == 1:                       # 只在首个 turn 的判定里插话
            with db_mod.conn() as c:
                db_mod.add_message(c, session_id=sid, role="user",
                                   content="停一下，先改需求")
    _judge(monkeypatch, GO, on_call=_user_interjects)   # 判定器说继续——护栏要能否决
    await client.post(f"/api/sessions/{sid}/messages", json={"text": "开工"})
    _wait_turns(sid, 1)
    time.sleep(3)
    assert _turn_count(sid) == 1, f"用户已接管，不该有续跑 turn: {_turn_count(sid)}"
    assert not [t for t in _user_texts(sid) if "【自动续跑" in t]
    assert fired, "判定器应被调用过（护栏才有意义）"
    with db_mod.conn() as c:
        assert db_mod.kv_get(c, f"autocont:{sid}") is None, "被否决的续跑不计数"


async def test_auto_continue_empty_reply_skips_judge(client, ws_root, loadn_engine, monkeypatch):
    """>>> 空回复轮（纯工具/值守）：没有可判定的文本，不调判定器、不续。"""
    calls = _judge(monkeypatch, GO)
    r = await client.post("/api/sessions", json={"title": "ac 空回复"})
    sid = r.json()["session"]["id"]
    await _open(client, sid)
    _fake_dir(ws_root, sid, reply="")
    await client.post(f"/api/sessions/{sid}/messages", json={"text": "开工"})
    _wait_turns(sid, 1)
    time.sleep(2)
    assert _turn_count(sid) == 1 and not calls


async def test_auto_continue_verbatim_repeat_stops_without_model(client, ws_root, loadn_engine, monkeypatch):
    """>>> 确定性护栏：续跑后 agent 原样重发上一轮回复（fake 每轮同一句）→ 第 2 轮
    判定前直接停，不调模型。端到端实证：模型第 2 轮仍判「需继续」，逐字相同
    不必花这次调用；换说法的重复仍交给模型。"""
    calls = _judge(monkeypatch, GO, verbatim_guard=True)
    r = await client.post("/api/sessions", json={"title": "ac 逐字重复"})
    sid = r.json()["session"]["id"]
    await _open(client, sid)
    _fake_dir(ws_root, sid, reply="第一部分完成，接下来将继续。")
    await client.post(f"/api/sessions/{sid}/messages", json={"text": "开工"})
    _wait_turns(sid, 2)
    time.sleep(3)
    assert _turn_count(sid) == 2, f"原始+续 1 后逐字重复应停: {_turn_count(sid)}"
    assert len(calls) == 1, "第 2 轮不该调模型"
    assert autocont.is_verbatim_repeat("甲\n乙", "  甲\n乙 ")
    assert not autocont.is_verbatim_repeat("甲\n乙", "")
    assert not autocont.is_verbatim_repeat("甲\n乙", "甲\n乙\n丙")


async def test_auto_continue_cross_turn_kv_evidence(client, loadn_engine, monkeypatch):
    """>>> 跨 turn（v0.7.56）：清单是早前 turn 建的（kv todos:{sid} 快照在场），
    本 turn 模型不重发 TodoWrite（at.todos 空）——未完成项仍作为证据交给判定器。"""
    from loadn_webui import engine as engine_mod
    r = await client.post("/api/sessions", json={"title": "ac 跨turn"})
    sid = r.json()["session"]["id"]
    await _open(client, sid)
    with db_mod.conn() as c:
        db_mod.kv_set(c, f"todos:{sid}", _json.dumps(
            [{"subject": "回测实验 A", "status": "in_progress"},
             {"subject": "论文写作", "status": "pending"}], ensure_ascii=False))
    submitted: list[str] = []

    async def fake_submit(s, text, *a, **kw):
        submitted.append(text)
    monkeypatch.setattr(engine_mod.ENGINE, "submit", fake_submit)
    calls = _judge(monkeypatch, GO)
    at = SimpleNamespace(todos=[])               # 本 turn 未动清单
    await engine_mod.ENGINE._maybe_auto_continue(
        sid, at, content="回测实验 A 跑到一半，接下来补齐实验 B")
    assert len(submitted) == 1 and "【自动续跑 1/25】" in submitted[0]
    assert calls[0]["pending"] == ["回测实验 A", "论文写作"]
    assert calls[0]["task"] == "", "尚未有用户消息时任务原文为空（判定器拿到（无））"
    # 平台投递的消息不算「用户当前任务」（直接落库模拟：submit 已被桩替换）
    with db_mod.conn() as c:
        db_mod.add_message(c, session_id=sid, role="user", content="真实任务原文")
        db_mod.add_message(c, session_id=sid, role="user",
                           content="【平台通知·审批 #1 已批准】确认码 x")
        db_mod.kv_del(c, f"autocont:{sid}")
    calls.clear()
    await engine_mod.ENGINE._maybe_auto_continue(sid, at, content="继续中")
    assert calls[0]["task"] == "真实任务原文"


async def test_todos_persist_kv_lifecycle(client, loadn_engine):
    """>>> _todos_persist 持久层生命周期：未完成写 kv / 全完成清 kv。"""
    from loadn_webui import engine as engine_mod
    r = await client.post("/api/sessions", json={"title": "kv 生命周期"})
    sid = r.json()["session"]["id"]
    at = SimpleNamespace(
        todos=[{"subject": "任务一", "status": "in_progress"}],
        blocks=[], quiet=True)
    engine_mod.ENGINE._todos_persist(at, sid, 1)
    with db_mod.conn() as c:
        raw = db_mod.kv_get(c, f"todos:{sid}")
    assert raw and "任务一" in _json.loads(raw)[0]["subject"]

    at.todos = [{"subject": "任务一", "status": "completed"}]
    engine_mod.ENGINE._todos_persist(at, sid, 1)
    with db_mod.conn() as c:
        assert db_mod.kv_get(c, f"todos:{sid}") is None, "全完成必须清 kv"
