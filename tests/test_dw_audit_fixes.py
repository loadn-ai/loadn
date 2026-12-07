"""数字员工审计修复对赌（2026-12-08 artifacts/digital-workers-design-audit.md）。

P0：①_gc_pool 有 retired 行时死循环（此前 recruit 路由同步调用它→整个 webui
冻结）②子代理会话 id 跨轮碰撞（test_subagent_custom 已改按前缀定位）。
P1：③改名留幽灵 def ④重名/非法 status→500 ⑤保留名劫持内建类型 ⑥临时工人设
不注入/used_at 永不写/随机非 FIFO ⑦技能绑定不可执行（子代理无 Skill 工具）。
P2：⑧tools 无效名静默丢弃 ⑨绑定技能缺失时限制消失 ⑩frontmatter 无转义 ⑪duty
截断 80 ⑫·N 任务记录漏计 ⑬def 不在备份内（test_backup 另加）。
"""
from __future__ import annotations

import json
import sqlite3
import uuid

import pytest

import tests.helpers as H
from loadn.util import parse_frontmatter


def _fresh_db(tmp_path):
    from loadn_webui.db import SCHEMA
    c = sqlite3.connect(tmp_path / "org.db")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


def _pool_rows(c, n=3, prefix="工"):
    for i in range(n):
        c.execute("INSERT INTO temp_pool(name, mbti, traits, brief, state, created_at)"
                  " VALUES(?,?,?,?, 'idle', ?)",
                  (f"{prefix}{i}", "ISTJ", "较真,沉稳", "召集要求X",
                   f"2026-01-{i + 1:02d}T00:00:00+00:00"))


# ---------------------------------------------------------------- P0-① _gc_pool
def test_gc_pool_returns_when_retired_rows_exist(tmp_path):
    """>>> 35 idle + 1 retired，cap=32：必须返回且只淘汰 idle（此前死循环）。"""
    from loadn_webui import org as org_mod
    c = _fresh_db(tmp_path)
    _pool_rows(c, n=35, prefix="w")
    c.execute("INSERT INTO temp_pool(name, state, created_at) VALUES('old','retired','x')")
    c.commit()
    org_mod._gc_pool(c, cap=32)              # 死循环会让用例挂死（CI 超时）
    idle = c.execute("SELECT COUNT(*) FROM temp_pool WHERE state='idle'").fetchone()[0]
    retired = c.execute("SELECT COUNT(*) FROM temp_pool WHERE state='retired'").fetchone()[0]
    assert idle == 32 and retired == 4, (idle, retired)
    # 淘汰的是创建最早的 idle（LRU：从未出勤按 created_at）
    gone = {r["name"] for r in c.execute(
        "SELECT name FROM temp_pool WHERE state='retired' AND name != 'old'")}
    assert gone == {"w0", "w1", "w2"}


def test_gc_pool_all_busy_no_victim(tmp_path):
    """>>> 全是 busy（无可淘汰）也必须返回，不动 busy。"""
    from loadn_webui import org as org_mod
    c = _fresh_db(tmp_path)
    _pool_rows(c, n=33, prefix="b")
    c.execute("UPDATE temp_pool SET state='busy'")
    c.commit()
    org_mod._gc_pool(c, cap=32)
    assert c.execute("SELECT COUNT(*) FROM temp_pool WHERE state='busy'").fetchone()[0] == 33


# ---------------------------------------------------------------- P1-⑥ 临时工：FIFO + 档案
def test_temp_pool_fifo_and_persona(tmp_path):
    """>>> 池按文件序 FIFO 取名（最久未出勤在前）；档案进人设；·N 后缀可查。"""
    from loadn.core.subagent import SubagentManager
    home = tmp_path / "h"
    home.mkdir()
    (home / "temp_pool.json").write_text(json.dumps({
        "names": ["林拾意", "江眠舟"],
        "profiles": {"林拾意": {"mbti": "ESFJ", "traits": "热心,健谈",
                               "brief": "懂数据合规的法务助理"}}}, ensure_ascii=False),
        encoding="utf-8")
    mgr = SubagentManager(registry=None, provider_factory=None,
                          cwd=tmp_path, session_id="s", home=home)
    assert mgr._pick_name() == "林拾意", "FIFO：文件序第一个"
    assert mgr._pick_name() == "江眠舟"
    assert mgr._pick_name() not in ("林拾意", "江眠舟"), "池用尽回落默认名库"
    persona = mgr._temp_persona("林拾意")
    assert "ESFJ" in persona and "热心" in persona and "懂数据合规的法务助理" in persona
    assert "临时工" in mgr._temp_persona("林拾意·3"), "·N 后缀按基名查档案"
    assert mgr._temp_persona("陌生人") == ""
    # 旧格式（无 profiles）兼容
    (home / "temp_pool.json").write_text('{"names": ["甲"]}', encoding="utf-8")
    mgr2 = SubagentManager(registry=None, provider_factory=None,
                           cwd=tmp_path, session_id="s", home=home)
    assert mgr2._temp_pool() == (["甲"], {})


def test_pool_file_profiles_lru_and_mark_used(tmp_path, monkeypatch):
    """>>> 池文件带 profiles；出勤回写 used_at/turn_id 后按 LRU 重排；retired 不复活。"""
    from loadn_webui import org as org_mod
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "home"))
    c = _fresh_db(tmp_path)
    _pool_rows(c, n=3, prefix="t")           # t0 t1 t2（创建序）
    c.commit()
    org_mod._write_pool_file(c)
    data = json.loads((tmp_path / "home" / "temp_pool.json").read_text(encoding="utf-8"))
    assert data["names"] == ["t0", "t1", "t2"]
    assert data["profiles"]["t1"]["mbti"] == "ISTJ" and data["profiles"]["t1"]["brief"] == "召集要求X"
    # t0 出勤（容忍 ·N 后缀）→ 排到最后；turn_id 落库
    assert org_mod.mark_temp_used(c, "t0·2", 777) is True
    row = c.execute("SELECT used_at, turn_id FROM temp_pool WHERE name='t0'").fetchone()
    assert row["used_at"] and row["turn_id"] == "777"
    data = json.loads((tmp_path / "home" / "temp_pool.json").read_text(encoding="utf-8"))
    assert data["names"] == ["t1", "t2", "t0"], "LRU：刚出勤的殿后"
    # 非池名/已退役：no-op
    assert org_mod.mark_temp_used(c, "不存在", 1) is False
    c.execute("UPDATE temp_pool SET state='retired' WHERE name='t1'")
    assert org_mod.mark_temp_used(c, "t1", 2) is False
    assert c.execute("SELECT used_at FROM temp_pool WHERE name='t1'").fetchone()[0] is None


# ---------------------------------------------------------------- P1-⑦ 技能绑定可执行
async def test_bound_skill_gets_restricted_skill_tool(tmp_path, monkeypatch):
    """>>> 绑定了技能的员工：子代理工具面注入 Skill，enum 只含绑定集；
    技能面块带 SKILL.md 路径；绑定但缺失的技能 fail-closed 列出。"""
    from loadn.core import subagent as sub_mod
    from loadn.core.subagent import SubagentManager
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "home"))
    for name in ("alpha", "beta"):
        sk = tmp_path / ".claude" / "skills" / name
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} 技能\n---\n正文", encoding="utf-8")
    captured: dict = {}
    real_core = sub_mod.AgentCore

    def _capture(*, tools, **kw):
        captured["tools"] = tools
        return real_core(tools=tools, **kw)

    monkeypatch.setattr(sub_mod, "AgentCore", _capture)
    mgr = SubagentManager(
        registry=type("R", (), {"get": staticmethod(lambda n: None)})(),
        provider_factory=lambda: H.ScriptedProvider([H.text_round("ok"), H.text_round("ok")]),
        cwd=tmp_path, session_id="s", home=tmp_path / "home",
        extra_types={"绑定员": {"tools": None, "system_add": "你是绑定员。",
                             "model": None, "description": "",
                             "skills": ["alpha", "no-such"], "resources": None,
                             "memory": None},
                     "普通人": {"tools": None, "system_add": "x", "model": None,
                             "description": "", "skills": None, "resources": None,
                             "memory": None}})
    bind = mgr._bind_blocks(mgr.types["绑定员"])
    assert "alpha：alpha 技能" in bind
    assert str(tmp_path / ".claude" / "skills" / "alpha" / "SKILL.md") in bind
    assert "command=alpha" in bind
    assert "以下绑定技能在当前环境未安装、不可用：no-such" in bind, "缺失技能 fail-closed"
    assert "beta" not in bind, "未绑定技能不进面"
    await mgr.task("干活", subagent_type="绑定员")
    skill = captured["tools"].get("Skill")
    assert skill is not None, "绑定员工必须有 Skill 工具"
    assert skill.input_schema["properties"]["command"]["enum"] == ["alpha"], "只开放绑定集"
    # 无绑定的普通类型：不注入 Skill
    await mgr.task("干活", subagent_type="普通人")
    assert "Skill" not in captured["tools"]


def test_builtin_tool_names_mirror_registry():
    """>>> constants.BUILTIN_TOOL_NAMES 是注册表的静态镜像（webui 不得 import
    loadn.tools，靠本对赌防漂移）。"""
    from loadn.constants import BUILTIN_TOOL_NAMES
    from loadn.tools import ToolRegistry
    assert sorted(BUILTIN_TOOL_NAMES) == ToolRegistry.default(disallow=set()).names()


# ---------------------------------------------------------------- P1-③④⑤ 改名/校验/保留名
def test_rename_removes_old_def_and_migrates_mentions(tmp_path, monkeypatch):
    from loadn_webui import org as org_mod
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "home"))
    c = _fresh_db(tmp_path)
    org_mod.init_org(c)
    emp = c.execute("SELECT id FROM org_employees WHERE name='方维正'").fetchone()
    org_mod.bump_mention(c, "方维正")
    c.commit()
    org_mod.upsert_employee(c, {"name": "方正恒"}, emp["id"])
    c.commit()
    agents = tmp_path / "home" / "agents"
    assert not (agents / "方维正.md").exists(), "改名必须摘除旧名 def（幽灵员工）"
    assert (agents / "方正恒.md").exists()
    assert c.execute("SELECT cnt FROM org_mentions WHERE name='方正恒'").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM org_mentions WHERE name='方维正'").fetchone()[0] == 0
    # 删除新名员工：目录干净
    org_mod.delete_employee(c, emp["id"])
    assert not (agents / "方正恒.md").exists()
    assert not list(agents.glob("方*.md")), "不应残留任何方*def"


def test_upsert_employee_validation(tmp_path, monkeypatch):
    from loadn_webui import org as org_mod
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "home"))
    c = _fresh_db(tmp_path)
    org_mod.init_org(c)
    dept = c.execute("SELECT id FROM org_departments WHERE name='研发部'").fetchone()["id"]
    # 先建一个带空格的名，制造 def 文件名碰撞对象（"方 维正"→方_维正.md）
    org_mod.upsert_employee(c, {"name": "方 维正", "dept_id": dept})
    cases = [
        ({"name": "陈默", "dept_id": dept}, "已存在"),                 # 重名员工
        ({"name": "general", "dept_id": dept}, "内建"),                 # 保留名劫持内建类型
        ({"name": "plan", "dept_id": dept}, "内建"),
        ({"name": "新人", "dept_id": dept, "status": "fired"}, "status"),
        ({"name": "新人", "dept_id": dept, "mbti": "XYZ"}, "MBTI"),
        ({"name": "新人", "dept_id": 99999}, "部门不存在"),
        ({"name": "新人", "dept_id": dept, "tools": ["Skill", "mcp__x__y"]}, "工具不可用"),
        ({"name": "坏\n名", "dept_id": dept}, "换行"),
        ({"name": "方:维正", "dept_id": dept}, "文件名冲突"),             # _def_filename 碰撞
        ({"name": "   ", "dept_id": dept}, "必填"),
    ]
    for body, needle in cases:
        with pytest.raises(ValueError, match=needle):
            org_mod.upsert_employee(c, body)
    # 不存在的员工 id：报错而不是静默新建
    with pytest.raises(ValueError, match="不存在"):
        org_mod.upsert_employee(c, {"title": "x"}, 99999)
    # 合法：tools 逗号串（API 直传）解析为 JSON 列表并进 def
    e = org_mod.upsert_employee(c, {"name": "串工具", "dept_id": dept, "tools": "Bash, Read"})
    assert json.loads(e["tools"]) == ["Bash", "Read"]
    text = (tmp_path / "home" / "agents" / "串工具.md").read_text(encoding="utf-8")
    assert "tools: [Bash, Read]" in text
    c.commit()


async def test_org_api_error_codes(client):
    """>>> 路由层：重名 409、非法 status/工具/保留名 400、不存在部门 404（此前 500/200）；
    改名经 API 旧 def 摘除。"""
    from loadn_webui import org as org_mod
    tag = uuid.uuid4().hex[:6]
    d = (await client.post("/api/org/departments", json={"name": f"审计部-{tag}"})).json()
    assert d["id"]
    e = (await client.post("/api/org/employees",
                           json={"name": f"甲-{tag}", "dept_id": d["id"]})).json()
    assert e["id"]
    r = await client.post("/api/org/employees", json={"name": f"甲-{tag}", "dept_id": d["id"]})
    assert r.status_code == 409, r.text
    r = await client.post("/api/org/departments", json={"name": f"审计部-{tag}"})
    assert r.status_code == 409
    r = await client.post("/api/org/employees",
                          json={"name": f"乙-{tag}", "dept_id": d["id"], "status": "fired"})
    assert r.status_code == 400
    r = await client.post("/api/org/employees",
                          json={"name": f"丙-{tag}", "dept_id": d["id"], "tools": ["Skill"]})
    assert r.status_code == 400 and "Skill" in r.text
    r = await client.post("/api/org/employees", json={"name": f"丁-{tag}", "dept_id": 99999})
    assert r.status_code == 404
    r = await client.post("/api/org/employees", json={"name": "explore", "dept_id": d["id"]})
    assert r.status_code == 400
    # 改名经 API：旧 def 摘除、新 def 落盘
    agents = org_mod._loadn_home() / "agents"
    assert (agents / f"甲-{tag}.md").exists()
    r = await client.patch(f"/api/org/employees/{e['id']}", json={"name": f"戊-{tag}"})
    assert r.status_code == 200, r.text
    assert not (agents / f"甲-{tag}.md").exists() and (agents / f"戊-{tag}.md").exists()
    await client.delete(f"/api/org/employees/{e['id']}")
    await client.delete(f"/api/org/departments/{d['id']}")


# ---------------------------------------------------------------- P2-⑩⑪ frontmatter 转义 + 160
def test_sync_def_sanitizes_frontmatter_and_duty_160(tmp_path, monkeypatch):
    from loadn_webui import org as org_mod
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "home"))
    c = _fresh_db(tmp_path)
    org_mod.init_org(c)
    dept = c.execute("SELECT id FROM org_departments WHERE name='法务部'").fetchone()["id"]
    # ① duty 160 截断（此前 80，与 _type_help 160 对齐）
    org_mod.upsert_employee(c, {"name": "长职责", "dept_id": dept, "duty": "职" * 300})
    meta, _ = parse_frontmatter(
        (tmp_path / "home" / "agents" / "长职责.md").read_text(encoding="utf-8"))
    assert "职" * 160 in meta["description"] and "职" * 161 not in meta["description"]
    # ② 换行/---/伪键 不得破坏 frontmatter
    org_mod.upsert_employee(c, {"name": "换行者", "dept_id": dept, "model": "glm\n-5",
                                "duty": "第一行\n---\nname: 伪造键\n正文",
                                "persona": "正文开始"})
    c.commit()
    text = (tmp_path / "home" / "agents" / "换行者.md").read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    assert meta["name"] == "换行者" and "伪造键" not in meta, "换行不得制造伪键"
    assert meta["model"] == "glm -5"
    assert "\n" not in meta["description"] and "name" in meta, "description 必须单行"
    assert body.startswith("你是换行者") and "正文开始" in body
    assert not (tmp_path / "home" / "agents" / "换行者.md.tmp").exists(), "原子写不留临时文件"


def test_type_help_truncation_160():
    from loadn.core.subagent import TaskTool
    long_desc = "甲" * 300
    help_ = TaskTool._type_help({"general": {}, "长职责": {"description": long_desc}})
    assert "甲" * 150 in help_ and "甲" * 158 not in help_


# ---------------------------------------------------------------- P2-⑫ ·N 任务记录
def test_list_tasks_strips_dup_suffix(tmp_path):
    from loadn_webui import org as org_mod
    c = _fresh_db(tmp_path)
    c.execute("INSERT INTO sessions(id, title, created_at) VALUES('s1','t','x')")
    c.execute("INSERT INTO turns(id, session_id, status) VALUES(5,'s1','done')")
    blocks = json.dumps([
        {"type": "tool", "id": "sub_1", "name": "Task", "agent_name": "陈沐阳",
         "subagent_type": "general"},
        {"type": "tool", "id": "sub_2", "name": "Task", "agent_name": "陈沐阳·2",
         "subagent_type": "general"},
        {"type": "tool", "id": "sub_3", "name": "Task", "agent_name": "陈沐阳乙",
         "subagent_type": "general"},
    ], ensure_ascii=False)
    c.execute("INSERT INTO messages(session_id, turn_id, role, blocks_json, created_at)"
              " VALUES('s1', 5, 'assistant', ?, 'x')", (blocks,))
    c.commit()
    out = org_mod.list_tasks_by_name(c, "陈沐阳")
    assert out["total"] == 2, "「·N」二次出勤要归到基名；「陈沐阳乙」不算"
