"""E2 对抗用例（§8）：审计账本防篡改——断链定位 + 整库重算被锚点暴露。

三条攻击路径全覆盖：
1. 单行篡改内容 → 逐行重算定位行号
2. 删行 → prev_hash 断链
3. 整库重算重写（攻击者把链算得天衣无缝）→ 外置锚点比对暴露
"""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.coverage("sec.e2")]

import sqlite3
import stat
from datetime import UTC

import pytest

from loadn_webui.security import audit as audit_mod


def _t() -> str:
    """当前月分表名（测试写库的真实表）。"""
    from datetime import datetime
    return "audit_events_" + datetime.now(UTC).strftime("%Y%m")


@pytest.fixture()
def fresh_audit(tmp_path, monkeypatch):
    """独立账本（临时 var）+ 重置模块级缓存态。"""
    monkeypatch.setenv("LOADN_WEBUI_HOME", str(tmp_path))
    monkeypatch.setattr(audit_mod, "_initialized", False)
    monkeypatch.setattr(audit_mod, "_last_anchor_day", "")
    from loadn_webui.config import PATHS
    monkeypatch.setitem(PATHS, "var", tmp_path / "var")
    for i in range(5):
        audit_mod.audit("permission_decision",
                        {"action": "allow", "i": i, "subject": f"cmd{i}"})
    yield tmp_path


def test_e2_chain_healthy_and_anchored(fresh_audit):
    assert audit_mod.verify() == []
    assert len(audit_mod.anchors()) >= 1            # 写入即锚点（当日首写）
    f = fresh_audit / "var" / "audit_heads"
    for p in f.glob("*.txt"):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_e2_single_row_tamper_located(fresh_audit):
    db = fresh_audit / "var" / "audit.db"
    c = sqlite3.connect(db)
    c.execute(f"UPDATE {_t()} SET detail_json='{{\"i\":99,\"hacked\":true}}' "
              "WHERE id=3")
    c.commit(); c.close()
    problems = audit_mod.verify()
    assert any("行 3" in p and "hash 不符" in p for p in problems)


def test_e2_row_deletion_breaks_chain(fresh_audit):
    db = fresh_audit / "var" / "audit.db"
    c = sqlite3.connect(db)
    c.execute(f"DELETE FROM {_t()} WHERE id=3")
    c.commit(); c.close()
    problems = audit_mod.verify()
    assert any("断链" in p for p in problems)


def test_e2_full_rechain_exposed_by_anchor(fresh_audit):
    """整库重算攻击：链内部完美，但锚点时刻的链头从账本消失。"""
    db = fresh_audit / "var" / "audit.db"
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    rows = list(c.execute(f"SELECT * FROM {_t()} ORDER BY id"))
    # 攻击：篡改行 2 内容并把整链重算得天衣无缝
    rows[1] = dict(rows[1])
    rows[1]["detail_json"] = '{"i": 2, "evil": true}'
    prev = audit_mod.GENESIS
    for r in rows:
        h = audit_mod._row_hash(prev, audit_mod._canonical(
            r["ts"], r["sid"], r["turn_id"], r["type"], r["detail_json"]))
        c.execute(f"UPDATE {_t()} SET prev_hash=?, hash=? WHERE id=?",
                  (prev, h, r["id"]))
        prev = h
    c.commit(); c.close()
    problems = audit_mod.verify()
    assert any("锚点" in p for p in problems), (
        "整库重算必须被外置锚点暴露——这是纯哈希链防不住的攻击面")


def test_e2_cross_table_chain(tmp_path, monkeypatch):
    """跨表链：主表历史 + 月表新写——链尾必须取 ts 最新（分表初版生产 bug
    的回归锁：旧法逐表循环恒取主表旧尾，月表 prev 全错）。"""
    import sqlite3 as _sq
    monkeypatch.setenv("LOADN_WEBUI_HOME", str(tmp_path))
    monkeypatch.setattr(audit_mod, "_initialized", False)
    monkeypatch.setattr(audit_mod, "_last_anchor_day", "")
    from loadn_webui.config import PATHS
    monkeypatch.setitem(PATHS, "var", tmp_path / "var")

    # 主表造 3 行历史（直写主表模拟 W6.1 前旧数据）
    (tmp_path / "var").mkdir(parents=True, exist_ok=True)
    c = _sq.connect(tmp_path / "var" / "audit.db")
    c.executescript(audit_mod._DDL.format(t="audit_events"))
    import hashlib as _hl
    import json as _js
    prev = audit_mod.GENESIS
    for i in range(3):
        ts = f"2026-09-0{i+1}T00:00:00+00:00"
        det = _js.dumps({"i": i})
        canon = _js.dumps({"ts": ts, "sid": None, "turn_id": None,
                           "type": "anomaly", "detail": {"i": i}},
                          ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        h = _hl.sha256((prev + "|" + canon).encode()).hexdigest()
        c.execute("INSERT INTO audit_events (ts,sid,turn_id,type,detail_json,"
                  "prev_hash,hash) VALUES (?,?,?,?,?,?,?)",
                  (ts, None, None, "anomaly", det, prev, h))
        prev = h
    c.commit(); c.close()

    # 分表写入 2 条新事件
    audit_mod.audit("anomaly", {"i": 10})
    audit_mod.audit("anomaly", {"i": 11})
    problems = audit_mod.verify()
    assert problems == [], f"跨表链断裂: {problems[:3]}"


def test_r3_concurrent_audit_chain_intact(monkeypatch, tmp_path):
    """三轮修对赌：8 线程并发 audit —— 链不分叉（原 SELECT 链尾与 INSERT
    之间无写锁：生产审计库实证 3 处两行 prev_hash 相同=分叉，verify 永久
    报警）。"""
    import concurrent.futures
    import threading

    from loadn_webui.security import audit as am
    barrier = threading.Barrier(8)

    def fire(i):
        barrier.wait(timeout=5)              # 8 方同时冲链尾
        am.audit("permission_decision", {"action": f"r3-{i}", "i": i})

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(fire, range(8)))
    problems = am.verify()
    assert problems == [], problems          # 链全连续（无分叉）
