"""自定义 subagent（.claude/agents/*.md）：加载合并 / TaskTool 动态 enum / model。"""
from __future__ import annotations

import json
from pathlib import Path

import tests.helpers as H
from loadn.constants import AGENT_NAME_POOL
from loadn.core.agent_defs import load_agent_defs
from loadn.core.subagent import GENERAL_TOOLS, SUBAGENT_TYPES, SubagentManager, TaskTool


def _agent_md(path: Path, body: str, *, name: str = "", tools: str = "",
              model: str = "", description: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = ["---"]
    if name:
        fm.append(f"name: {name}")
    if description:
        fm.append(f"description: {description}")
    if tools:
        fm.append(f"tools: {tools}")
    if model:
        fm.append(f"model: {model}")
    fm.append("---")
    if len(fm) > 2:      # 有字段才写 frontmatter 块
        path.write_text("\n".join(fm) + "\n" + body)
    else:
        path.write_text(body)


def test_load_agent_defs_frontmatter_forms(tmp_path: Path):
    _agent_md(tmp_path / ".claude" / "agents" / "reviewer.md",
              "你是代码评审员。", name="reviewer",
              tools="Read, Grep, Glob", description="评审代码")
    _agent_md(tmp_path / ".claude" / "agents" / "writer.md",
              "你是文档写手。", name="writer", tools="[Read, Write]",
              model="glm-5.3-flash")
    _agent_md(tmp_path / ".claude" / "agents" / "default-tools.md",
              "缺省工具面。")     # 无 frontmatter：name=文件名、tools 缺省
    defs = load_agent_defs(tmp_path, home=tmp_path / "no-home")
    assert set(defs) == {"reviewer", "writer", "default-tools"}
    assert defs["reviewer"]["tools"] == ["Read", "Grep", "Glob"]
    assert defs["writer"]["tools"] == ["Read", "Write"]
    assert defs["writer"]["model"] == "glm-5.3-flash"
    assert defs["default-tools"]["tools"] is None       # task() 兜底 GENERAL_TOOLS
    assert defs["default-tools"]["system_add"] == "缺省工具面。"


def test_load_agent_defs_project_overrides_home(tmp_path: Path):
    home = tmp_path / "hh"
    _agent_md(home / "agents" / "deployer.md", "全局部署员。", name="deployer")
    _agent_md(tmp_path / ".claude" / "agents" / "deployer.md",
              "项目部署员。", name="deployer", tools="Bash")
    defs = load_agent_defs(tmp_path, home=home)
    assert defs["deployer"]["system_add"] == "项目部署员。"


def test_load_agent_defs_tolerates_garbled_file(tmp_path: Path):
    """乱码文件不炸：errors=replace 读入、name 回落文件名。"""
    d = tmp_path / ".claude" / "agents"
    d.mkdir(parents=True)
    (d / "broken.md").write_bytes(b"\xff\xfe\x00bad")
    (d / "good.md").write_text("---\nname: good\n---\n好的。")
    defs = load_agent_defs(tmp_path, home=tmp_path / "none")
    assert defs["good"]["system_add"] == "好的。"
    assert "broken" in defs   # 容错加载：回落文件名，不阻断其他定义


class _Registry:
    """SubagentManager 需要的最小 registry 面（对齐 test_subagent_streamjson）。"""

    def __init__(self, tools):
        self._tools = tools

    def get(self, name):
        return self._tools.get(name)


def _mk_mgr(tmp_path: Path, extra: dict | None = None, model_factory=None,
            provider=None) -> SubagentManager:
    return SubagentManager(
        registry=_Registry({"Echo": H.EchoTool()}),
        provider_factory=lambda: provider or H.ScriptedProvider([]),
        cwd=tmp_path, session_id="sess", home=tmp_path,
        extra_types=extra, model_provider_factory=model_factory)


async def test_tasktool_enum_includes_custom(tmp_path: Path):
    _agent_md(tmp_path / ".claude" / "agents" / "reviewer.md",
              "评审员。", name="reviewer", tools="Read")
    mgr = _mk_mgr(tmp_path, extra=load_agent_defs(tmp_path, home=tmp_path / "none"))
    tool = TaskTool(mgr)
    assert "reviewer" in tool.input_schema["properties"]["subagent_type"]["enum"]
    assert "general" in tool.input_schema["properties"]["subagent_type"]["enum"]
    # DW-7：召唤闭环——自定义类型带职责描述（def description）而非裸名
    assert "数字员工/自定义（按职责选人）：" in \
        tool.input_schema["properties"]["subagent_type"]["description"]
    assert "reviewer" in \
        tool.input_schema["properties"]["subagent_type"]["description"]


async def test_custom_type_dispatch_and_tools(tmp_path: Path):
    """自定义类型生效：tools 白名单收窄 + 正常派发。"""
    _agent_md(tmp_path / ".claude" / "agents" / "peeker.md",
              "只许回声。", name="peeker", tools="Echo")
    mgr = _mk_mgr(tmp_path,
                  extra=load_agent_defs(tmp_path, home=tmp_path / "n"),
                  provider=H.ScriptedProvider([H.text_round("peek 完成")]))
    out = await mgr.task("干个活", subagent_type="peeker", description="peek")
    assert out.startswith("peek 完成")
    assert mgr.types["peeker"]["tools"] == ["Echo"]
    assert mgr.types["general"]["tools"] == GENERAL_TOOLS


async def test_custom_type_model_factory(tmp_path: Path):
    """frontmatter 带 model → model_provider_factory 收到该模型。"""
    _agent_md(tmp_path / ".claude" / "agents" / "fast.md",
              "快枪手。", name="fast", model="glm-5.3-flash")
    seen: list[str] = []
    mgr = _mk_mgr(tmp_path,
                  extra=load_agent_defs(tmp_path, home=tmp_path / "n"),
                  model_factory=lambda m: (seen.append(m)
                                           or H.ScriptedProvider([])))
    await mgr.task("快跑", subagent_type="fast")
    assert seen == ["glm-5.3-flash"]


def test_subagent_model_alias_resolution(tmp_path, monkeypatch):
    """frontmatter `model:` 认 Claude Code 档位别名（loadn/model_tiers.py）。

    未映射别名 / inherit / 空 → 主模型——此前 "haiku" 会被原样当模型名发给网关
    （400 模型不存在）。
    """
    from loadn import model_tiers
    from loadn.core.build import _subagent_model
    fake_home = tmp_path / "fakehome-alias"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "lh-alias"))
    (tmp_path / "lh-alias").mkdir()
    for v in ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
              "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_MODEL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "glm-5.4")
    model_tiers.reset_cache()
    assert _subagent_model("haiku", "main-x") == "glm-5.4"
    assert _subagent_model("opus", "main-x") == "main-x"        # 未映射 → 主模型
    assert _subagent_model("inherit", "main-x") == "main-x"
    assert _subagent_model("", "main-x") == "main-x"
    assert _subagent_model("glm-5.3-flash", "main-x") == "glm-5.3-flash"


def test_subagent_unset_model_follows_global_subagent_default(tmp_path, monkeypatch):
    """未写 model 的子代理跟全局子代理档 CLAUDE_CODE_SUBAGENT_MODEL（Claude Code 同款）。

    此前 loadn 引擎子代理未写 model 一律落主模型，设了该变量对 loadn 无效——
    「主线 5.4 / 子代理 Flash」只能逐个 agent 写 model。
    """
    from loadn import model_tiers
    from loadn.core.build import _subagent_model
    fake_home = tmp_path / "fakehome-subdefault"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "lh-subdefault"))
    (tmp_path / "lh-subdefault").mkdir()
    for v in ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
              "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_MODEL",
              "CLAUDE_CODE_SUBAGENT_MODEL"):
        monkeypatch.delenv(v, raising=False)
    model_tiers.reset_cache()

    assert _subagent_model("", "main-x") == "main-x"             # 未设 → 主模型
    assert _subagent_model(None, "main-x") == "main-x"
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "glm-5.3-flash")
    assert _subagent_model("", "main-x") == "glm-5.3-flash"       # 全局子代理档生效
    assert _subagent_model(None, "main-x") == "glm-5.3-flash"
    assert _subagent_model("inherit", "main-x") == "main-x"      # 显式 inherit 仍是主模型
    assert _subagent_model("glm-5.4", "main-x") == "glm-5.4"    # 显式具体名压过全局档
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "h-model")
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "haiku")    # 全局档填别名也认
    assert _subagent_model("", "main-x") == "h-model"
    assert _subagent_model("opus", "main-x") == "main-x"         # 未映射别名仍回落主模型
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "inherit")
    assert _subagent_model("", "main-x") == "main-x"             # inherit → 主模型
    # 自有 config.json tiers.subagent 压过环境变量
    (tmp_path / "lh-subdefault" / "config.json").write_text(
        '{"tiers": {"subagent": "own-sub"}}', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "glm-5.3-flash")
    assert _subagent_model("", "main-x") == "own-sub"


async def test_build_agent_resolves_agent_model_alias(tmp_path, monkeypatch):
    """build_agent 集成：agent 定义 `model: haiku` → 子代理 provider 拿到解析后的
    具体模型（不是别名串）。"""
    from loadn import model_tiers
    from loadn.core.build import build_agent
    fake_home = tmp_path / "fakehome-alias2"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "lh-alias2"))
    (tmp_path / "lh-alias2").mkdir()
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "glm-5.4")
    model_tiers.reset_cache()
    _agent_md(tmp_path / ".claude" / "agents" / "quick.md",
              "快枪手。", name="quick", model="haiku")
    seen: list = []

    def _fake_build_provider(c):
        seen.append(c.get("model"))
        return H.ScriptedProvider([H.text_round("ok")])

    monkeypatch.setattr("loadn.core.build.build_provider", _fake_build_provider)
    bundle = await build_agent(tmp_path, cfg={"provider": "fake", "model": "main-x"})
    out = await bundle.core.subagents.task("干活", subagent_type="quick")
    assert out.startswith("ok")
    assert "glm-5.4" in seen and "haiku" not in seen


async def test_build_agent_unset_model_uses_global_subagent_tier(tmp_path, monkeypatch):
    """build_agent 集成：未写 model 的内建类型（general）→ 子代理 provider 用全局子代理档。

    两处缺一不可：manager 不能以 `model and factory` 为门（否则未写 model 永远走主
    模型），工厂侧（_subagent_model）要在未写时查 CLAUDE_CODE_SUBAGENT_MODEL。
    """
    from loadn import model_tiers
    from loadn.core.build import build_agent
    fake_home = tmp_path / "fakehome-global-sub"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "lh-global-sub"))
    (tmp_path / "lh-global-sub").mkdir()
    for v in ("CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_MODEL"):
        monkeypatch.delenv(v, raising=False)
    model_tiers.reset_cache()
    seen: list = []

    def _fake_build_provider(c):
        seen.append(c.get("model"))
        return H.ScriptedProvider([H.text_round("ok")])

    monkeypatch.setattr("loadn.core.build.build_provider", _fake_build_provider)
    bundle = await build_agent(tmp_path, cfg={"provider": "fake", "model": "main-x"})
    out = await bundle.core.subagents.task("干活", subagent_type="general")
    assert out.startswith("ok")
    assert "main-x" in seen and "glm-5.3-flash" not in seen    # 未设全局档 → 主模型
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "glm-5.3-flash")
    seen.clear()
    out = await bundle.core.subagents.task("干活", subagent_type="general")
    assert out.startswith("ok")
    assert seen == ["glm-5.3-flash"]                          # 只重建子代理 provider，且用全局档


def test_builtin_types_still_default(tmp_path: Path):
    mgr = _mk_mgr(tmp_path)
    assert set(SUBAGENT_TYPES) <= set(mgr.types)


async def test_subagent_title_fallback_and_provider_choice(tmp_path: Path):
    """title=description or sub_sid 兜底链 + 无 model 的类型也交模型工厂裁决（收到 None）。

    此前 manager 以 `model and factory` 为门：未写 model 的子代理永远走 provider_factory
    （主模型），全局子代理档 CLAUDE_CODE_SUBAGENT_MODEL 对 loadn 引擎无效。
    """
    seen: list = []
    mgr = SubagentManager(
        registry=_Registry({"Echo": H.EchoTool()}),
        provider_factory=lambda: H.ScriptedProvider([H.text_round("ok")]),
        cwd=tmp_path, session_id="sess", home=tmp_path,
        model_provider_factory=lambda m: seen.append(m)
        or H.ScriptedProvider([H.text_round("ok")]))
    out = await mgr.task("干活A", description="调研")
    assert out.startswith("ok")
    assert seen == [None]              # general 无 model → 工厂仍被咨询（None=由工厂定）
    # 子会话 id 唯一化（2026-12-08 审计 #2）：<sid>-sub<N>-<8hex>，按前缀定位
    sub1 = next((tmp_path / "sessions").glob("sess-sub1-*")) / "transcript.jsonl"
    init = json.loads(sub1.read_text().splitlines()[0])
    assert init["payload"]["title"] == "调研"
    out2 = await mgr.task("干活B")   # 无 description → title 兜底 sub_sid
    assert out2.startswith("ok")
    sub2 = next((tmp_path / "sessions").glob("sess-sub2-*")) / "transcript.jsonl"
    init2 = json.loads(sub2.read_text().splitlines()[0])
    assert init2["payload"]["title"].startswith("sess-sub2-")
    assert sub1 != sub2 and len(list((tmp_path / "sessions").glob("sess-sub*"))) == 2


async def test_build_agent_wires_skill_and_agents(tmp_path, monkeypatch):
    """build_agent 集成：skills 非空注册 Skill 工具；.claude/agents 进 Task enum。"""
    from loadn.core.build import build_agent
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "hh"))
    (tmp_path / "hh").mkdir()
    _agent_md(tmp_path / ".claude" / "agents" / "reviewer.md",
              "评审员。", name="reviewer", tools="Read")
    skill = tmp_path / ".claude" / "skills" / "deploy"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: 部署\n---\n部署正文")
    bundle = await build_agent(tmp_path, cfg={"provider": "fake"})
    assert "Skill" in bundle.core.tools
    assert "deploy" in bundle.core.tools["Skill"].input_schema[
        "properties"]["command"]["enum"]
    assert "reviewer" in bundle.core.tools["Task"].input_schema[
        "properties"]["subagent_type"]["enum"]
    # system 索引改述：指引调 Skill 工具
    assert "调 Skill 工具" in bundle.core.assembler.build()


async def test_build_agent_no_skills_no_skill_tool(tmp_path, monkeypatch):
    from loadn.core.build import build_agent
    monkeypatch.setenv("LOADN_HOME", str(tmp_path / "hh2"))
    (tmp_path / "hh2").mkdir()
    # 隔离真实 ~/.claude/skills（用户全局 skill 共享特性会把它发现进来）
    fake_home = tmp_path / "fakehome2"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    bundle = await build_agent(tmp_path, cfg={"provider": "fake"})
    assert "Skill" not in bundle.core.tools


async def test_planner_gather_emits_task_cards(tmp_path):
    """并行扇出外发 Task 卡片事件（扇出期 UI 不再黑屏）。"""
    events = []
    mgr = _mk_mgr(tmp_path, provider=H.ScriptedProvider([H.text_round("子任务1结果")]))
    out = await mgr.gather(
        [type("ST", (), {"prompt": "调研比赛A", "subagent_type": "general"})()],
        emit=events.append)
    assert out and "子任务1结果" in out[0]
    kinds = [e["type"] for e in events]
    # 开始卡 + [subagent_text：子代理文字即时转发（2026-10-13 起，此前
    # 整体吞掉全程黑箱）] + 结果卡——首尾形状不变，中间文字可见
    assert kinds[0] == "assistant" and kinds[-1] == "tool_result"
    assert "subagent_text" in kinds, "子代理文字须即时外发"
    subtxt = next(e for e in events if e["type"] == "subagent_text")
    assert subtxt["text"] == "子任务1结果" and subtxt["n"] == 1
    msg = events[0]["message"]
    blocks = msg.content if hasattr(msg, "content") else msg["content"]
    card = blocks[0].to_dict() if hasattr(blocks[0], "to_dict") else blocks[0]
    assert card["type"] == "tool_use" and card["name"] == "Task"
    assert card["id"] == "sub_1" and "调研比赛A" in card["input"]["prompt"]
    # 自动人名：池内取值、随 Task input 外发（宿主 UI 拟人展示）；
    # 首个子代理取池首（确定性起点——轮转索引可复现）
    assert card["input"]["agent_name"] == AGENT_NAME_POOL[0]
    tres = next(e for e in events if e["type"] == "tool_result")
    res = tres["block"]
    assert res.tool_use_id == "sub_1" and tres["name"] == "Task"
    assert "子任务1结果" in res.content and not res.is_error


async def test_agent_names_unique_within_turn(tmp_path):
    """回合内取名互异；池轮转撞名时追加「·N」消歧。"""
    events = []
    mgr = _mk_mgr(tmp_path, provider=H.ScriptedProvider([H.text_round("完成")]))
    # 池仅 1 人：第 2 个子代理必然撞名 → 应得「<名>·2」
    monkey_pool = ("独眼龙",)
    import loadn.core.subagent as sub
    orig = sub.AGENT_NAME_POOL
    sub.AGENT_NAME_POOL = monkey_pool
    try:
        await mgr.gather(
            [type("ST", (), {"prompt": f"任务{i}", "subagent_type": "general"})()
             for i in range(3)],
            emit=events.append)
    finally:
        sub.AGENT_NAME_POOL = orig
    names = []
    for e in events:
        if e["type"] != "assistant":
            continue
        msg = e["message"]
        blocks = msg.content if hasattr(msg, "content") else msg["content"]
        b0 = blocks[0]
        card = b0.to_dict() if hasattr(b0, "to_dict") else b0
        names.append(card["input"]["agent_name"])
    assert names[0] == "独眼龙"
    assert len(set(names)) == 3           # 互异
    assert names[1] == "独眼龙·2" and names[2] == "独眼龙·3"


async def test_subagent_activity_forwarded_with_tag(tmp_path):
    """子代理工具活动带「子N·」标签转发（归属可见）。"""
    events = []
    # 自定义 peeker 类型限定工具面 Echo（general 面没有测试专用 Echo 工具）
    _agent_md(tmp_path / ".claude" / "agents" / "peeker.md",
              "只许回声。", name="peeker", tools="Echo")
    prov = H.ScriptedProvider([H.tool_round("tu_x", "Echo", {"msg": "hi"}),
                               H.text_round("调研完成")])
    mgr = _mk_mgr(tmp_path, extra=load_agent_defs(tmp_path, home=tmp_path / "n"),
                  provider=prov)
    out = await mgr.task("查一下", subagent_type="peeker", emit=events.append)
    assert "调研完成" in out
    def _first_name(e):
        if e["type"] != "assistant":
            return e.get("name")
        msg = e["message"]
        blocks = msg.content if hasattr(msg, "content") else msg["content"]
        b0 = blocks[0]
        return b0.name if hasattr(b0, "name") else b0.get("name")

    names = [(e["type"], _first_name(e)) for e in events]
    assert ("assistant", "Task") in names                    # 开始卡
    assert ("assistant", "子1·Echo") in names                # 子代理工具卡（带标签）
    assert ("tool_result", "子1·Echo") in names              # 子代理工具结果（带标签）
    # task_result 块原样转发（tool_use_id 配对不变）
    tr = next(e for e in events if e["type"] == "tool_result" and e.get("name") == "子1·Echo")
    assert tr["block"].tool_use_id == "tu_x" and not tr["block"].is_error
    # 结束卡
    assert names[-1] == ("tool_result", "Task")   # 结束卡（emitter 支持形状）


def test_tasktool_enum_hot_reloads_new_agent(tmp_path: Path):
    """DW-11：manager 构建后落盘的员工 def，无需重建会话即可派。

    复盘背景：存量会话的可派名单原在装配时快照，新增 org 员工（如设计部
    李白）对旧会话不可见，用户只能新开会话。修复后 TaskTool.input_schema
    按目录指纹脏检查热刷新，task() 入口再兜底一次。"""
    mgr = _mk_mgr(tmp_path, extra={})
    tool = TaskTool(mgr)
    enum0 = tool.input_schema["properties"]["subagent_type"]["enum"]
    assert "libai" not in enum0
    # 落盘新员工 def（项目级 .loadn/agents——org CRUD 的同源目录）
    _agent_md(tmp_path / ".loadn" / "agents" / "libai.md",
              "你是李白，设计部 UI 重设计师。", name="libai",
              description="设计部·UI/UX 重设计师｜职责：页面重设计")
    enum1 = tool.input_schema["properties"]["subagent_type"]["enum"]
    assert "libai" in enum1                      # 下一轮工具面即枚举可见
    assert "设计部·UI/UX 重设计师" in \
        tool.input_schema["properties"]["subagent_type"]["description"]
    assert mgr.types["libai"]["system_add"] == "你是李白，设计部 UI 重设计师。"
    assert "libai" in mgr.custom_types
    # 指纹未变时零重载（脏检查短路）
    assert mgr.refresh_types() is False
    # 删除员工 def 后摘除（org 离职/禁用同步）
    (tmp_path / ".loadn" / "agents" / "libai.md").unlink()
    enum2 = tool.input_schema["properties"]["subagent_type"]["enum"]
    assert "libai" not in enum2


def test_manager_task_entry_refresh_accepts_new_agent(tmp_path: Path):
    """DW-11 task() 入口兜底：enum 尚旧但点名新员工，入口脏检查后命中即派。"""
    mgr = _mk_mgr(tmp_path, extra={})
    assert "libai" not in mgr.types
    _agent_md(tmp_path / ".loadn" / "agents" / "libai.md",
              "你是李白。", name="libai", tools="Read")
    # 不经 TaskTool.schema（模拟同轮内 def 刚写入、enum 未刷新），直接点名
    assert mgr.refresh_types() is True
    conf = mgr.types.get("libai")
    assert conf and conf["tools"] == ["Read"]
