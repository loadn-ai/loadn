"""SubagentManager（工程详设 §4.7）：Task 工具 → 独立 AgentCore 实例池。

上下文隔离是它存在的全部意义：子代理独立 transcript/独立压缩，主上下文
只进 final text（≤TASK_OUTPUT_MAX_CHARS）。默认工具集不含 Task（禁递归）；
信号量并发 SUBAGENT_CONCURRENCY。用途型 subagent_type：
  general（默认子集）| explore（只读扇出搜索）| plan（架构设计）
+ 自定义类型（.claude/agents/*.md 经 agent_defs.load_agent_defs 注入
extra_types，项目级同名覆盖内建；frontmatter 可带 tools/model）。
planner（core/plan.py）仍只产内建三类型——自定义类型不经并行拆分调度。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from loadn import loadn_home
from loadn.constants import AGENT_NAME_POOL, SUBAGENT_CONCURRENCY, TASK_OUTPUT_MAX_CHARS
from loadn.core.loop import AgentCore, LoopSettings
from loadn.tools.base import Tool, ToolContext, ToolError

# 子代理思考低频转发（2026-10-12）：thinking 不再全吞——聚合成块、
# 时间/字数双阈值节流外发，收尾兜底冲刷。主控端看到的是「子N 思考中…
# 已 N 字」折叠卡（每块 ≤SUB_THINK_BLOCK_CAP 字，cum 为该子代理累计），
# 完整思考在 Agent 视角（agentFilter）下按归属展开——既保留过程感，
# 又不重蹈「多子代理交错糊成一团」的覆辙。
SUB_THINK_FLUSH_S = 20.0        # 距上次冲刷 ≥20s
SUB_THINK_FLUSH_CHARS = 4000    # 或缓冲累计 ≥4000 字
SUB_THINK_BLOCK_CAP = 8000      # 单块截断上限（cum 仍按全量计）

# 子代理文字转发（2026-10-13）：text 不再整体吞掉。实况归因：子代理全程
# 只有 thinking+tool_use 转发、TextBlock 按「噪声」丢弃（final text 只靠
# 收尾 Task 结果卡回传），长任务运行期主控端零文字反馈，用户看到的就是
# 「子代理没有文字输出」。修复：assistant 轮里的 TextBlock 即时外发
# subagent_text 事件（无节流——文字是交付物本体，不同于思考的噪声面），
# 单块截断 SUB_TEXT_BLOCK_CAP；宿主渲染成带「子N」归属的文字卡，收尾
# Task 结果卡照旧（官方回传，双通道不冲突）。
SUB_TEXT_BLOCK_CAP = 8000       # 单块截断上限

SUBAGENT_PROMPT = """你是被派来独立完成一项子任务的 agent。纪律：
- 你的最终回复就是给派发方的全部交付物——只返回最终结果原文（结论/清单/
  路径/数据），不寒暄、不解释过程、不附工作日志。
- 结果要自包含：派发方看不到你的中间过程，需要的证据（文件路径、行号、
  数字）必须写进最终回复。
- 完成即收束；无法完成时返回「阻塞：<原因>」一行。
- 工具面里没有 Skill 工具时不要尝试加载技能（上下文里的技能索引仅供
  参考）；需要其方法论就用 Read 读对应 SKILL.md，或在阻塞说明里写明。
"""

# 各用途的工具面（全部无 Task——禁递归）
GENERAL_TOOLS = ["Bash", "Read", "Write", "Edit", "Grep", "Glob",
                 "WebFetch", "WebSearch", "TodoWrite"]
EXPLORE_TOOLS = ["Read", "Grep", "Glob", "Bash", "WebFetch"]   # Bash 只读用法靠提示约束
PLAN_TOOLS = ["Read", "Grep", "Glob", "WebFetch"]

SUBAGENT_TYPES = {
    "general": {"tools": GENERAL_TOOLS,
                "system_add": "你是通用子代理，动手完成子任务并返回结果。"},
    "explore": {"tools": EXPLORE_TOOLS,
                "system_add": "你是只读探索子代理：扇出搜索、快速定位，只返回"
                              "结论与出处（文件:行号），不修改任何文件。"},
    "plan": {"tools": PLAN_TOOLS,
             "system_add": "你是架构设计子代理：产出实施计划（步骤/文件/风险），"
                           "只读调研，不修改任何文件。"},
}


class SubagentManager:
    def __init__(self, *, registry, provider_factory, cwd: Path,
                 session_id: str, home: Path | None = None,
                 extra_types: dict | None = None,
                 model_provider_factory=None) -> None:
        # registry：loadn.tools.ToolRegistry（拿工具实例）
        # provider_factory：() -> Provider（子代理独立 provider 连接）
        # extra_types：自定义类型（.claude/agents/*.md，项目级覆盖同名内建）
        # model_provider_factory：(model: str) -> Provider（frontmatter 带
        #   model 的自定义类型用；None = 回落 provider_factory）
        self.registry = registry
        self.provider_factory = provider_factory
        self.cwd = Path(cwd)
        self.session_id = session_id
        self.home = home
        self.types = {**SUBAGENT_TYPES, **(extra_types or {})}
        # 自定义类型键集（org 数字员工 def 等）：点名派发时人卡合一的判据
        self.custom_types = set(extra_types or {})
        self.model_provider_factory = model_provider_factory
        self._sem = asyncio.Semaphore(SUBAGENT_CONCURRENCY)
        self._n = 0
        self._used_names: set[str] = set()
        # DW-11：agent defs 目录指纹（脏检查基准；extra_types 即装配时快照，
        # 首次构造只记指纹不重载，之后仅目录真变化才 refresh_types）
        self._defs_sig: tuple | None = self._defs_signature()

    # ---------------- DW-11：员工名单热更新 ----------------
    def _defs_signature(self) -> tuple:
        """agent def 目录指纹（文件路径+mtime）：未变零重载。"""
        from loadn import loadn_home
        from loadn.core import trust
        bases = [(self.home or loadn_home()) / "agents",
                 Path.home() / ".claude" / "agents"]
        try:
            if trust.gate(self.cwd)[0]:
                bases += [self.cwd / ".loadn" / "agents",
                          self.cwd / ".agent" / "agents",
                          self.cwd / ".claude" / "agents"]
        except Exception:                       # noqa: BLE001 指纹失败=每次重载（安全侧）
            pass
        sig: list[tuple[str, int]] = []
        for b in bases:
            try:
                for f in sorted(b.glob("*.md")):
                    sig.append((str(f), f.stat().st_mtime_ns))
            except OSError:
                continue
        return tuple(sig)

    def refresh_types(self, *, force: bool = False) -> bool:
        """数字员工热更新：agent defs 目录变化时重载类型表。

        存量会话的可派名单原先在装配时快照（__init__ 的 extra_types），
        之后新增的 org 员工对旧会话不可见（DW-11 复盘：@新员工 派不动，
        只能新开会话）。本方法由 TaskTool.input_schema 访问与 task()
        入口按指纹脏检查调用——员工 def 落盘后，下一轮工具面枚举/下一次
        点名派发即可见，无需重启会话。"""
        sig = self._defs_signature()
        if not force and sig == self._defs_sig:
            return False
        from loadn import loadn_home
        from loadn.core.agent_defs import load_agent_defs
        defs = load_agent_defs(self.cwd, (self.home or loadn_home()) / "agents")
        self.types = {**SUBAGENT_TYPES, **defs}
        self.custom_types = set(defs)
        self._defs_sig = sig
        return True

    def _pick_name(self, forced: str | None = None) -> str:
        """子代理取名：forced（点名员工名）优先直用；否则临时工池优先
        （temp_pool.json 按文件序 FIFO——webui 单写者按最久未出勤重排），
        池空回落 AGENT_NAME_POOL 确定性轮转；同回合撞名追加「·N」。

        池文件由 webui recruit/retire/出勤回写全量重写（单写者），引擎侧
        只读零竞态。此前是 random.sample 随机取样（设计稿写的是 FIFO，
        且 used_at 从未被写——两头都不成立）。"""
        if forced:
            name = forced if forced not in self._used_names \
                else f"{forced}·{self._n}"
            self._used_names.add(name)
            return name
        base = None
        pool, _profiles = self._temp_pool()
        for cand in pool:                   # FIFO：文件序=最久未出勤优先
            if cand not in self._used_names:
                base = cand
                break
        if base is None:
            base = AGENT_NAME_POOL[(self._n - 1) % len(AGENT_NAME_POOL)]
        name = base if base not in self._used_names else f"{base}·{self._n}"
        self._used_names.add(name)
        return name

    def _temp_pool(self) -> tuple[list[str], dict[str, dict]]:
        """读 $LOADN_HOME/temp_pool.json → (names, profiles)。

        profiles={name: {mbti, traits, brief}}（旧格式无 profiles → 空）；
        缺文件/坏 JSON=空池，静默回落。"""
        import json as _json
        try:
            raw = (self.home or loadn_home()).joinpath(
                "temp_pool.json").read_text(encoding="utf-8")
            data = _json.loads(raw)
            names = data.get("names")
            names = [str(n)[:32] for n in names if str(n).strip()] \
                if isinstance(names, list) else []
            prof = data.get("profiles")
            profiles = ({str(k): v for k, v in prof.items() if isinstance(v, dict)}
                        if isinstance(prof, dict) else {})
            return names, profiles
        except (OSError, ValueError, AttributeError):
            return [], {}

    def _temp_pool_names(self) -> list[str]:
        return self._temp_pool()[0]

    def _temp_persona(self, name: str) -> str:
        """临时工人设块：池档案（mbti/traits/brief）→ system_add 前置。

        此前池工只有名字进 Task 卡、档案从不进提示——「召集要求：懂数据
        合规的法务助理」对子代理行为零影响（2026-12-08 审计 #5）。"""
        base = name
        if "·" in name and name.rsplit("·", 1)[1].isdigit():
            base = name.rsplit("·", 1)[0]
        p = self._temp_pool()[1].get(base)
        if not p:
            return ""
        head = f"你是{name}，本次任务的临时工。"
        if p.get("mbti"):
            head += f"性格：{p['mbti']}"
            head += f"（{p['traits']}）。" if p.get("traits") else "。"
        parts = [head]
        if p.get("brief"):
            parts.append(f"召集时的人物要求：{str(p['brief'])[:200]}")
        parts.append("工作要求：按上述性格与要求行事；结论要专业、可执行。")
        return "\n\n".join(parts)

    def _discover(self) -> dict:
        try:
            from loadn.core.skills import discover_skills
            return discover_skills(self.cwd)
        except Exception:                       # noqa: BLE001 发现失败=无绑定面
            return {}

    def _bound_skills(self, conf: dict) -> dict:
        """绑定技能 ∩ 当前 cwd 可发现技能 → {name: SkillInfo}（受限 Skill
        工具的开放集）。"""
        sk = conf.get("skills") or []
        if not sk:
            return {}
        found = self._discover()
        return {n: found[n] for n in sk if n in found}

    def _bind_blocks(self, conf: dict) -> str:
        """DW-7 能力绑定块（skills/resources/memory → system_add 前置）。

        软边界声明：subagent 与主会话同 cwd 同进程——技能目录与资源 env
        物理上仍全量可见，本块以职责面声明约束模型行为（硬边界=独立
        workspace，backlog）。任一块为空即整块不注入（零开销）。
        技能面 fail-closed：绑定了但在当前环境找不到的技能也列出（标明
        不可用）——此前找不到就整块消失，限制静默失效（审计 #9）。"""
        blocks: list[str] = []
        sk = conf.get("skills")
        if sk:
            found = self._discover()
            rows = [f"- {found[n].name}：{str(found[n].description)[:120]}"
                    f"（SKILL.md：{found[n].path}；调 Skill 工具 command={n}"
                    f" 加载正文）"
                    for n in sk if n in found]
            missing = [str(n) for n in sk if n not in found]
            if rows or missing:
                lines: list[str] = []
                if rows:
                    lines.append("## 你的技能面（只可用下列技能）")
                    lines += rows
                    lines.append("未列出的技能不属于你的职责范围，请勿调用。")
                if missing:
                    lines.append("以下绑定技能在当前环境未安装、不可用："
                                 + "、".join(missing)
                                 + "——需要它们的任务请返回「阻塞：技能未安装」，"
                                   "不要用其他方式绕过。")
                blocks.append("\n".join(lines))
        rs = conf.get("resources")
        if rs:
            rows = []
            for item in rs:
                name, _, envs = str(item).partition(":")
                env_list = [e for e in envs.split("+") if e.strip()]
                if name.strip() and env_list:
                    rows.append(f"- {name}：环境变量 " + "、".join(env_list))
            if rows:
                blocks.append("## 你的资源面（职责内服务，值在环境变量中自取）\n"
                              + "\n".join(rows)
                              + "\n未列出的服务不属于你的职责范围。")
        mem = conf.get("memory")
        if mem:
            try:
                from loadn import memorystore as _ms
                d = _ms.domain_dir_by_key(f"e:{mem}")
                es = _ms.entries_of(d) if d else []
            except Exception:                       # noqa: BLE001 存储缺失=无记忆
                es = []
            rows = [f"- {str(e.get('summary') or '')[:120]}" for e in es[-12:]]
            rows = [r for r in rows if r.strip() != "-"]
            if rows:
                blocks.append("## 岗位长期记忆（历次工作沉淀，延续既定惯例）\n"
                              + "\n".join(rows))
        return "\n\n".join(blocks)


    async def task(self, prompt: str, subagent_type: str = "general",
                   description: str = "", emit=None) -> str:
        """跑一个子代理。emit 非空时外发 claude 形 Task 卡片事件（开始/结束）
        ——宿主 UI 渲染成工具卡，并行扇出期不再黑屏（2026-09-18：调研任务拆
        3 子代理跑 7 分钟零反馈的实况归因）。"""
        conf = self.types.get(subagent_type, self.types["general"])
        # DW-11 兜底：enum 旧但点名了新落盘的员工（同轮内 def 刚写入）——
        # task 入口再脏检查一次，命中即派，不回落 general 静默错人。
        if subagent_type not in self.types and self.refresh_types():
            conf = self.types.get(subagent_type, self.types["general"])
        from loadn.core.session import SessionManager

        async with self._sem:
            self._n += 1
            # 子会话 id 必须每次派发唯一：manager 每轮重建、_n 每轮从 1 起，
            # 此前 <sid>-sub<N> 跨轮碰撞——SessionManager.create 对同一
            # transcript 追加 init 并复用文件，replay_messages 又不以 init
            # 为界，新子代理继承同父会话此前所有 sub_N 的对话（生产 686 个
            # 子会话目录 223 个被重复 init，最多 17 个不同任务交错；审计 #2）。
            import uuid as _uuid
            sub_sid = f"{self.session_id}-sub{self._n}-{_uuid.uuid4().hex[:8]}"
            card_id = f"sub_{self._n}"
            # 人卡合一（DW 点名派发修复）：subagent_type 命中自定义类型
            # （org 数字员工 def）时 agent_name 用员工名——此前恒池取临时工
            # 名（生产实证 9b71：点名郑明衡/林知夏，卡片显示陈沐阳——员工
            # persona/system_add 已生效但名字是临时工的，人格分裂）；池取名
            # 只服务内建类型/未点名 general 派发。
            agent_name = self._pick_name(
                forced=subagent_type if subagent_type in self.custom_types
                else None)
            if emit is not None:
                # 形状纪律：主 emit 是 StreamJsonEmitter——message 必须是
                # Message 对象、块必须带 to_dict()（裸 dict 会 AttributeError
                # 崩 turn，2026-09-18 比赛调研 6 连崩的实况归因）
                from loadn.types import Message as _Msg
                from loadn.types import ToolUseBlock as _TUB
                await _fire_event(emit, {"type": "assistant", "message": _Msg(
                    role="assistant",
                    content=[_TUB(id=card_id, name="Task",
                                   input={"prompt": prompt[:300],
                                          "subagent_type": subagent_type,
                                          "description": description,
                                          "agent_name": agent_name})])})
            session = SessionManager.create(
                self.cwd, title=description or sub_sid, home=self.home,
                parent_id=self.session_id, session_id=sub_sid)
            # 自定义类型可带 tools=None（缺省通用面）/model（独立 provider）
            tool_names = conf.get("tools") or GENERAL_TOOLS
            tools = {name: self.registry.get(name) for name in tool_names
                     if self.registry.get(name) is not None}
            # DW-7 技能绑定可执行化（审计 #4）：子代理默认没有 Skill 工具
            # （context.TOOL_NOTES），绑定了技能的员工此前只拿到一段「技能
            # 面」文字却无法加载正文（李白/ui-redesign 39 次派单都做不到）。
            # 带绑定的员工开放**受限** Skill 工具——enum 只含绑定集；显式
            # tools 里写了 Skill 且无绑定 → 仍按注册表（无则无）。
            bound_skills = self._bound_skills(conf)
            if bound_skills:
                from loadn.tools.skill import SkillTool
                tools["Skill"] = SkillTool(bound_skills)
            # 模型工厂只要在就交给它裁决（含 frontmatter 未写 model 的情形）——工厂侧
            # （build._subagent_model）决定「全局子代理档 CLAUDE_CODE_SUBAGENT_MODEL >
            # 主模型」；此前 `model and …` 的门让未写 model 的子代理永远走主模型，
            # 设了全局子代理档对 loadn 引擎无效。
            model = conf.get("model")
            provider = (self.model_provider_factory(model)
                        if self.model_provider_factory is not None
                        else self.provider_factory())
            core = AgentCore(
                provider=provider, tools=tools, session=session,
                cwd=self.cwd,
                settings=LoopSettings(max_turns=50, no_compact=False),
                ctx=ToolContext(cwd=self.cwd))
            # 用途 system 附加（ContextAssembler 的宪法之上）；DW-7
            # 能力绑定块（技能面/资源面/岗位记忆）置于用途之前；临时工
            # （非点名员工）再前置池档案人设（mbti/traits/brief）
            extra = conf["system_add"]
            persona = ("" if subagent_type in self.custom_types
                       else self._temp_persona(agent_name))
            for block in (self._bind_blocks(conf), persona):
                if block:
                    extra = block + "\n\n" + extra
            core.assembler = _PatchedAssembler(core.assembler, extra)

            # 归属转发：把子代理的工具活动（tool_use/tool_result）打上
            # 「子N·」标签转发到主 emit——用户能看到每个子任务在干什么、
            # 干到哪一步。thinking 低频聚合转发（SUB_THINK_* 阈值）；
            # text 即时转发 subagent_text（2026-10-13：此前按「噪声」整体
            # 丢弃，运行期零文字反馈；final text 仍由收尾结果卡官方回传）。
            # 注意形状：主 emit 是 StreamJsonEmitter，assistant 分支要求
            # message.content 是带 to_dict() 的块对象（ToolUseBlock）
            fwd_emit = None
            if emit is not None:
                from loadn.types import Message as _Msg
                from loadn.types import TextBlock as _TXB
                from loadn.types import ThinkingBlock as _TB
                from loadn.types import ToolUseBlock as _TUB
                tag = f"子{self._n}"
                sub_n = self._n
                think_buf: list[str] = []   # 聚合缓冲
                think_len = 0               # 缓冲字数（避免反复 join 计长）
                think_total = 0             # 累计字数（「已 N 字」显示）
                last_flush = time.monotonic()

                async def _flush_think() -> None:
                    nonlocal last_flush, think_len
                    buf = "".join(think_buf)
                    think_buf.clear()
                    think_len = 0
                    if not buf:
                        return
                    last_flush = time.monotonic()
                    await _fire_event(emit, {
                        "type": "subagent_thinking", "n": sub_n,
                        "text": buf[:SUB_THINK_BLOCK_CAP],
                        "cum": think_total})

                async def fwd_emit(ev: dict) -> None:
                    nonlocal think_total, think_len
                    t = ev.get("type")
                    if t == "assistant":
                        for b in ev["message"].content:
                            if isinstance(b, _TUB):
                                await _fire_event(emit, {
                                    "type": "assistant",
                                    "message": _Msg(
                                        role="assistant",
                                        content=[_TUB(id=b.id,
                                                      name=f"{tag}·{b.name}",
                                                      input=b.input)])})
                            elif isinstance(b, _TB):
                                think_buf.append(b.thinking)
                                think_len += len(b.thinking)
                                think_total += len(b.thinking)
                                if (think_len >= SUB_THINK_FLUSH_CHARS
                                        or time.monotonic() - last_flush
                                        >= SUB_THINK_FLUSH_S):
                                    await _flush_think()
                            elif isinstance(b, _TXB) and (b.text or "").strip():
                                await _fire_event(emit, {
                                    "type": "subagent_text", "n": sub_n,
                                    "text": b.text[:SUB_TEXT_BLOCK_CAP]})
                    elif t == "tool_result":
                        await _fire_event(emit, {
                            "type": "tool_result",
                            "block": ev["block"],
                            "name": f"{tag}·{ev.get('name') or '?'}"})

            summary = await core.run_turn(prompt, emit=fwd_emit,
                                          stream_events=False)
            if fwd_emit is not None:
                await _flush_think()   # 收尾冲刷：残留尾巴不丢
        text = summary.text or ""
        if summary.subtype != "success":
            err = f"｜{summary.error}" if summary.error else ""
            text = f"（子代理未正常结束：{summary.subtype}{err}）\n{text}"
        if len(text) > TASK_OUTPUT_MAX_CHARS:
            text = text[:TASK_OUTPUT_MAX_CHARS] + "…[截断]"
        if emit is not None:
            # 结果卡走 tool_result 事件形状（StreamJsonEmitter 无 "user"
            # 分支——裸 user 事件会被静默丢弃，宿主永远看不到结果卡）
            from loadn.types import ToolResultBlock as _TRB
            await _fire_event(emit, {
                "type": "tool_result",
                "block": _TRB(tool_use_id=card_id, content=text[:2000],
                              is_error=summary.subtype != "success"),
                "name": "Task"})
        return text

    async def gather(self, subtasks: list, emit=None) -> list[str]:
        """并行扇出一组子任务（TaskPlanner 调度入口；信号量内部限流）。

        subtasks 是 core.plan.SubTask 列表。单个子代理失败不拖垮整批
        （task() 内部已把失败转成带标注的文本返回）。emit 透传给各子任务
        外发 Task 卡片事件。
        """
        import asyncio as _aio

        # P2-4：扇出统一登记注册表（取消传播=cancel asyncio task）
        reg = getattr(self, "task_registry", None)
        if reg is None:
            return list(await _aio.gather(
                *(self.task(st.prompt, subagent_type=st.subagent_type,
                            description=st.prompt[:60], emit=emit)
                  for st in subtasks)))
        tasks = [_aio.create_task(self.task(
            st.prompt, subagent_type=st.subagent_type,
            description=st.prompt[:60], emit=emit)) for st in subtasks]
        ids = [reg.register("subagent", st.prompt[:60], cancel_handle=t)
               for t, st in zip(tasks, subtasks)]
        try:
            return list(await _aio.gather(*tasks))
        finally:
            for i in ids:
                reg.unregister(i)


async def _fire_event(emit, ev: dict) -> None:
    """emit 兼容同步/异步回调（与 loop._fire 同语义，避免循环导入）。"""
    if emit is None:
        return
    r = emit(ev)
    if hasattr(r, "__await__"):
        await r


class _PatchedAssembler:
    """用途 system 附加的薄包装（explore/plan 的只读纪律）。"""

    def __init__(self, inner, extra: str) -> None:
        self._inner = inner
        self._extra = extra

    def build(self, **kw) -> str:
        return SUBAGENT_PROMPT.strip() + "\n\n" + self._extra + "\n\n---\n" \
            + self._inner.build(**kw)


class TaskTool(Tool):
    """Task 工具本体（由 AgentCore 装配时注册；tools/task.py 的占位不进注册表）。"""

    name = "Task"
    description = ("派子代理独立完成子任务（独立上下文，只回传最终结果）。"
                   "搜索/调研/方案设计优先用它，避免污染主上下文。")

    def __init__(self, manager: SubagentManager) -> None:
        self.manager = manager
        # DW-11：schema 动态化——enum 不再装配时快照，每次访问按指纹
        # 脏检查热刷新（新增 org 员工对存量会话下一轮即枚举可见）。

    @property
    def input_schema(self) -> dict:
        self.manager.refresh_types()
        types = self.manager.types
        return {
            "type": "object",
            "properties": {
                "prompt": {"type": "string",
                           "description": "子任务完整描述（自包含：目标/边界/交付物）"},
                "subagent_type": {
                    "type": "string", "enum": sorted(types),
                    "description": self._type_help(types)},
                "description": {"type": "string", "description": "3-5 词用途标签"},
            },
            "required": ["prompt"],
        }

    @staticmethod
    def _type_help(types: dict) -> str:
        base = ("general=通用 | explore=只读搜索 | plan=架构设计")
        custom = sorted(n for n in types if n not in SUBAGENT_TYPES)
        if custom:
            # DW-7 召唤闭环：带职责描述（def description 含「部门·头衔｜
            # 职责：…」）——模型按活找人，而非只给一串人名猜盲盒
            lines = []
            for n in custom:
                desc = " ".join(str((types.get(n) or {}).get("description")
                                     or "").split())
                if len(desc) > 160:                 # 与 org.sync_agent_def 的 duty[:160] 对齐
                    desc = desc[:157] + "..."
                lines.append(f"{n}={desc}" if desc else n)
            base += (" | 数字员工/自定义（按职责选人）：" + "；".join(lines)
                     + "。派单规则：任务涉及专业领域（法务/设计/数据/运营…）时"
                     "必须优先点名职责匹配的员工（subagent_type=该员工名）；"
                     "临时工仅作通用人力兜底——不点名时系统将随机指派临时工。")
        return base

    async def execute(self, args: dict, ctx: ToolContext) -> str:
        prompt = (args.get("prompt") or "").strip()
        if not prompt:
            raise ToolError("prompt 不能为空")
        # 单发 Task 也走归属转发：loop.run_turn 每轮把 emit 塞进 ctx.extras
        # （此前只有 plan 并行 gather 路径传 emit，单发 Task 子代理全程黑箱）
        return await self.manager.task(
            prompt, subagent_type=str(args.get("subagent_type") or "general"),
            description=str(args.get("description") or ""),
            emit=(ctx.extras.get("emit") if ctx is not None else None))
