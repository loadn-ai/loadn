"""rev25：规划默认自动——UI 规划按钮去掉后，存量 plan_mode=0（关）一次性归 2；
新库列默认 2；所有建会话入口（Web/调度/webhook/渠道）汇聚点显式写默认档。"""
from __future__ import annotations

import sqlite3

from loadn_webui import db as db_mod


def test_rev25_plan_mode_migration_is_one_shot(tmp_path):
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    c.executescript(db_mod.SCHEMA)
    for i, pm in enumerate((0, 1, 2, None)):          # 旧库形态：关/一律/自动/NULL
        c.execute("INSERT INTO sessions(id, title, plan_mode) VALUES(?,?,?)",
                  (f"s{i}", f"t{i}", pm))
    c.execute("INSERT OR REPLACE INTO kv(key, value) VALUES('schema_rev','24')")
    c.commit()
    db_mod._migrate(c)
    c.commit()
    modes = {r["id"]: r["plan_mode"] for r in c.execute("SELECT id, plan_mode FROM sessions")}
    assert modes == {"s0": 2, "s1": 1, "s2": 2, "s3": 2}, modes   # 关→自动；一律保留
    assert db_mod.kv_get(c, "plan_mode_rev25") == "1"
    # 一次性：之后用户经 API/CLI 显式设回 0，_migrate（每进程首连都跑）不再改写
    c.execute("UPDATE sessions SET plan_mode=0 WHERE id='s0'")
    c.commit()
    db_mod._migrate(c)
    c.commit()
    assert c.execute("SELECT plan_mode FROM sessions WHERE id='s0'").fetchone()[0] == 0
    # 新库列默认 2（不带 plan_mode 的 INSERT——如外部工具直接写库）
    c.execute("INSERT INTO sessions(id, title) VALUES('s9','n')")
    c.commit()
    assert c.execute("SELECT plan_mode FROM sessions WHERE id='s9'").fetchone()[0] == 2
    c.close()


async def test_create_session_defaults_to_plan_default_mode(client, monkeypatch):
    """建会话汇聚点写 CONFIG.plan.default_mode：Web POST 与非 Web 入口（调度/
    webhook/渠道都走 ws_mod.create_session）同档；body.plan_mode 显式值仍优先。"""
    from loadn_webui import workspace as ws_mod
    from loadn_webui.config import CONFIG
    monkeypatch.setattr(CONFIG.plan, "default_mode", 2)
    r = await client.post("/api/sessions", json={"title": "默认自动规划"})
    sid = r.json()["session"]["id"]
    assert r.json()["session"]["plan_mode"] == 2
    r = await client.post("/api/sessions", json={"title": "显式关", "plan_mode": 0})
    assert r.json()["session"]["plan_mode"] == 0                 # API/CLI 仍可显式设档
    from loadn_webui import profile as profile_mod
    prof = profile_mod.get("assistant")
    sid2, _ = ws_mod.create_session("非 Web 入口", prof, None, None)
    with db_mod.conn() as c:
        assert db_mod.get_session(c, sid2)["plan_mode"] == 2
    assert sid and sid2
