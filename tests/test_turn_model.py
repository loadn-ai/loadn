"""会话/规划轮的模型档位（2026-12 档位批）：

- engine._turn_model：显式选模 > 规划轮用 opus 档（plan.model_tier）> 引擎默认；
  别名解析成具体模型，未映射别名沿用原值
- 规划段设置：PUT /api/settings/plan（default_mode + model_tier），解析结果如实显示
- 端到端：假引擎收到的 --model（规划轮=opus 档；会话属性面板填别名=解析后的模型）
"""
from __future__ import annotations

import asyncio
import json

import pytest

from loadn import model_tiers as mt
from loadn_webui import settings_admin
from loadn_webui.config import CONFIG
from loadn_webui.engine import _turn_model

_TIER_VARS = ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
              "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_MODEL",
              "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_BASE_URL",
              "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "lh"))
    (tmp_path / "lh").mkdir()
    for v in _TIER_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(CONFIG.plan, "model_tier", "strong")
    for obj in (CONFIG.claude, CONFIG.engines.claude, CONFIG.engines.loadn,
                CONFIG.engines.opencode):
        monkeypatch.setattr(obj, "model", None)
    mt.reset_cache()
    yield
    mt.reset_cache()


def _map_tiers(monkeypatch, **kv):
    names = {"sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL", "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
             "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL", "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL"}
    for k, v in kv.items():
        monkeypatch.setenv(names[k], v)


# ---------------------------------------------------------------- _turn_model
def test_turn_model_matrix(monkeypatch):
    # 档位全未映射：规划轮也拿不到 → None（引擎/CLI 默认）
    assert _turn_model("claude", None, False) is None
    assert _turn_model("claude", None, True) is None
    _map_tiers(monkeypatch, opus="o-model", sonnet="s-model[1m]", haiku="h-model")
    # 普通轮无显式选模 → 不带 --model；规划轮 → opus 档
    assert _turn_model("claude", None, False) is None
    assert _turn_model("claude", None, True) == "o-model"
    assert _turn_model("loadn", None, True) == "o-model"
    # 显式选模永远优先（规划轮也不改）：别名解析、具体模型名原样
    assert _turn_model("claude", "haiku", True) == "h-model"
    assert _turn_model("claude", "glm-9[1m]", True) == "glm-9[1m]"
    assert _turn_model("claude", " haiku ", False) == "h-model"
    # 显式未映射别名 → 沿用原值（claude CLI 自己认；loadn 引擎会给明确报错）
    assert _turn_model("claude", "fable", False) == "fable"
    # 关掉规划轮档位
    monkeypatch.setattr(CONFIG.plan, "model_tier", "")
    assert _turn_model("claude", None, True) is None
    monkeypatch.setattr(CONFIG.plan, "model_tier", "off")
    assert _turn_model("claude", None, True) is None
    # 引擎默认（claude.model 认别名）；规划轮仍用 opus 档
    monkeypatch.setattr(CONFIG.plan, "model_tier", "strong")
    monkeypatch.setattr(CONFIG.claude, "model", "sonnet")
    assert _turn_model("claude", None, False) == "s-model[1m]"
    assert _turn_model("claude", None, True) == "o-model"
    # engines.<e>.model：按引擎名取，认别名
    monkeypatch.setattr(CONFIG.claude, "model", None)
    monkeypatch.setattr(CONFIG.engines.loadn, "model", "fast")
    assert _turn_model("loadn", None, False) == "h-model"
    assert _turn_model("claude", None, False) is None
    # 档位也可填具体模型名
    monkeypatch.setattr(CONFIG.plan, "model_tier", "glm-x")
    assert _turn_model("claude", None, True) == "glm-x"


# ---------------------------------------------------------------- 规划段设置
def test_put_plan_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_admin, "_conf_path", lambda: tmp_path / "config.yaml")
    # put_plan 会 setattr 全局 CONFIG.plan——先登记旧值，用例结束自动还原
    monkeypatch.setattr(CONFIG.plan, "default_mode", CONFIG.plan.default_mode)
    monkeypatch.setattr(CONFIG.plan, "model_tier", CONFIG.plan.model_tier)
    out = settings_admin.put_plan({"model_tier": "opus", "default_mode": 1})
    assert out["plan"]["model_tier"] == "opus" and out["plan"]["default_mode"] == 1
    assert out["plan"]["model_tier_resolved"] is None            # 未映射如实显示
    assert "strong" in out["plan"]["aliases"]
    _map_tiers(monkeypatch, opus="o-model")
    assert settings_admin.get_settings()["plan"]["model_tier_resolved"] == "o-model"
    out = settings_admin.put_plan({"model_tier": "off"})
    assert out["plan"]["model_tier"] == "" and out["plan"]["model_tier_resolved"] is None
    import yaml
    assert yaml.safe_load((tmp_path / "config.yaml").read_text())["plan"]["model_tier"] == ""
    with pytest.raises(ValueError):
        settings_admin.put_plan({"default_mode": 5})
    with pytest.raises(ValueError):
        settings_admin.put_plan({"model_tier": "a b"})


async def test_put_plan_route(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings_admin, "_conf_path", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(CONFIG.plan, "model_tier", CONFIG.plan.model_tier)
    r = await client.put("/api/settings/plan", json={"model_tier": "strong"})
    assert r.status_code == 200 and r.json()["plan"]["model_tier"] == "strong"
    r = await client.put("/api/settings/plan", json={"model_tier": "a b"})
    assert r.status_code == 400


# ---------------------------------------------------------------- 端到端 argv
async def _run_one_turn(client, sid, text):
    r = await client.post(f"/api/sessions/{sid}/messages", json={"text": text})
    tid = r.json()["turn"]["id"]
    t0 = asyncio.get_event_loop().time()
    while asyncio.get_event_loop().time() - t0 < 30:
        await asyncio.sleep(0.2)
        turns = (await client.get(f"/api/sessions/{sid}")).json()["turns"]
        t = next((x for x in turns if x["id"] == tid), None)
        if t and t["status"] in ("done", "error", "stopped", "interrupted"):
            break
    assert t["status"] == "done", t.get("error")
    return tid


def _prepare_fake(ws_root, sid, reply="ok"):
    fake = ws_root / sid / ".fake"
    fake.mkdir(parents=True, exist_ok=True)
    (fake / "reply").write_text(reply)


async def _wait_plan_card(client, sid, timeout_s: float = 15.0) -> dict:
    """等计划卡落 kv（turn 终态先于收割写库——不能拿 turn done 当收割完成）。"""
    from loadn_webui import db as db_mod
    t0 = asyncio.get_event_loop().time()
    while asyncio.get_event_loop().time() - t0 < timeout_s:
        with db_mod.conn() as c:
            raw = db_mod.kv_get(c, f"plan:{sid}")
        if raw:
            return json.loads(raw)
        await asyncio.sleep(0.1)
    raise TimeoutError("计划卡未落 kv（plan 轮未进或未收割）")


async def _wait_turns_settled(client, sid, min_turns: int, timeout_s: float = 30.0):
    t0 = asyncio.get_event_loop().time()
    turns = []
    while asyncio.get_event_loop().time() - t0 < timeout_s:
        await asyncio.sleep(0.2)
        turns = (await client.get(f"/api/sessions/{sid}")).json()["turns"]
        if (len(turns) >= min_turns
                and all(t["status"] not in ("queued", "running") for t in turns)):
            return turns
    raise TimeoutError(f"turn 未全部终态（{len(turns)}）")


async def test_plan_round_argv_carries_tier_model(client, ws_root, fake_calls, monkeypatch):
    """规划轮（plan_mode=1 的首轮）下发的 --model 是 opus 档的具体模型。"""
    _map_tiers(monkeypatch, opus="o-model", sonnet="s-model[1m]")
    r = await client.post("/api/sessions", json={"title": "规划轮档位", "plan_mode": 1})
    sid = r.json()["session"]["id"]
    _prepare_fake(ws_root, sid, '```plan\n{"goal":"g","steps":["s"],"files":[],'
                               '"risks":[],"questions":[]}\n```')
    await _run_one_turn(client, sid, "做个方案：把备份改成每天三点上传")
    argv = fake_calls()[-1]["argv"]
    assert "--model" in argv and argv[argv.index("--model") + 1] == "o-model"
    # 批准后的执行轮（普通轮）：无显式选模 → 不带档位模型
    await _wait_plan_card(client, sid)
    r = await client.post(f"/api/sessions/{sid}/plan/decide", json={"action": "approve"})
    assert r.status_code == 200, r.text
    await _wait_turns_settled(client, sid, 2)
    argv2 = fake_calls()[-1]["argv"]
    assert "--model" not in argv2


async def test_session_alias_model_resolved_in_argv(client, ws_root, fake_calls, monkeypatch):
    """属性面板填档位别名（如 haiku）→ 下一 turn 的 --model 是解析后的具体模型。"""
    _map_tiers(monkeypatch, haiku="h-model")
    r = await client.post("/api/sessions", json={"title": "别名选模"})
    sid = r.json()["session"]["id"]
    _prepare_fake(ws_root, sid)
    r = await client.patch(f"/api/sessions/{sid}", json={"params": {"model": "haiku"}})
    assert r.status_code == 200
    await _run_one_turn(client, sid, "跑一轮")
    argv = fake_calls()[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "h-model"
