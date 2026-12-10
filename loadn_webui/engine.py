"""会话执行引擎：turn 队列、并发信号量、SSE hub、resume 簿记、会话轮换。

所有权模型（前台/后台统一的关键）：turn 生命周期归 engine（asyncio task +
子进程），SSE 端点只是订阅者——浏览器关掉/转后台，turn 照跑，事件照写
session_events 表；重连凭 Last-Event-ID 补发追平。

每会话 turn 串行（FIFO），跨会话并行（全局信号量，订阅并发保护）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any

from . import db as db_mod
from . import engines as engines_mod
from . import workspace as ws_mod
from .claude_runner import StopHandle, TurnCall, pid_alive_for_turn, run_turn
from .config import CONFIG
from .util import get_logger, iso

log = get_logger(__name__)

# 自动续跑连续上限（rev18）：每个续跑 turn 都是一次真实 LLM 调用——上限
# 防失控烧钱；上限内用户可随时 stop / 关开关；手动发消息清零重新计。
AUTO_CONT_MAX = 25


def _msg_attachments(blocks_json: str | None) -> list[dict]:
    """用户消息 blocks_json 里的附件条目（历史消息无 blocks → 空）。"""
    if not blocks_json:
        return []
    try:
        return [b for b in json.loads(blocks_json) if isinstance(b, dict)
                and b.get("type") == "attachment"]
    except (json.JSONDecodeError, TypeError):
        return []


def _attachment_block(atts: list[dict], inputs_dir: Path | None = None) -> str:
    """附件 → 追加进 prompt 的说明块；content 里存干净文本，组 prompt 时拼装。

    路径给绝对位置：项目子任务的 inputs/ 是项目根共享目录，不在 cwd 下，
    相对路径会引导 agent 找错地方。
    """
    if not atts:
        return ""
    lines = ["", "", "【附件】用户随本消息上传了以下文件："]
    for a in atts:
        kind = "图片，可直接用 Read 查看" if a.get("is_image") \
            else "文档，先用 file-parse skill 解析后再引用"
        size = f"，约 {a['kb']}KB" if a.get("kb") is not None else ""
        loc = str(Path(inputs_dir or "") / Path(a["path"]).name) \
            if inputs_dir is not None else a["path"]
        lines.append(f"- {loc}（{kind}{size}）")
    lines.append("不要凭文件名猜测附件内容。")
    return "\n".join(lines)

# 工具卡片摘要的候选字段（承袭前身 webapp._transcript_tail 的提取法）
_BRIEF_KEYS = ("query", "command", "file_path", "path", "pattern", "url",
               "description", "prompt", "skill")
_FILE_TOOLS = {"Write", "Edit", "NotebookEdit", "Bash"}
# 子代理归属：引擎把子代理工具块改名为「子N·<tool>」转发（PROTOCOL §2.1）
_SUB_TAG_RE = re.compile(r"^子(\d+)·")
# 详情展示的截断上限（SSE 事件与 blocks_json 同一份，防大 payload 打爆前端）
_THINK_CAP = 20000        # 单个 thinking 块
_RESULT_CAP = 4000        # 单个 tool_result 内容（保留换行）
_INPUT_VAL_CAP = 1200     # tool input 单值
_INPUT_KEY_MAX = 24       # tool input 最多展示的字段数
# resume 快速失败判定：CLI 拒绝（会话不存在等）在秒级退出。opencode 无效
# session 走 session.error 事件而非 exit 1——error subtype 一并计入。
_FAST_FAIL_S = 15


def _parse_ts(s: str | None) -> float:
    """UTC ISO 时间串 → epoch（fromisoformat 正确处理时区；失败回退 now）。"""
    if not s:
        return time.time()
    from datetime import datetime
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return time.time()


def _is_fast_fail(res) -> bool:
    return (res.duration_s < _FAST_FAIL_S and not res.usage
            and (res.exit_code == 1 or (res.subtype or "").startswith("error")))


_BASH_EXIT_FAIL_RE = re.compile(r"(?:^|\n)\s*Exit code ([1-9]\d*)")
_RESULT_FAIL_MARKS = ("Traceback (most recent call last):", "钩子阻止：",
                      "错误: 抓取失败")


def _result_looks_failed(text: str) -> bool:
    """引擎未标 is_error 的失败启发式——仅宿主可观测层（工具卡标红/SSE）
    用，不影响模型侧语义。覆盖：Bash 非零退出（Exit code N，0 不算）/
    Python 崩栈 / 策略钩子拦截 / fetch 通道失败。a060 复盘实证：12 例失败
    UI 上只有 2 张标红，Bash 与网络类失败全靠正文特征才看得见。"""
    head = (text or "")[:2000]
    return bool(_BASH_EXIT_FAIL_RE.search(head)) or \
        any(m in head for m in _RESULT_FAIL_MARKS)


def _tool_brief(name: str, inp: dict) -> str:
    for k in _BRIEF_KEYS:
        v = inp.get(k)
        if v:
            return str(v)[:110]
    return ""


def _agent_attrs(name: str, tool_id: Any, inp: Any, names: dict) -> dict:
    """工具块/事件的子代理归属字段（宿主派生，非引擎契约——PROTOCOL §2.1）。

    Task 开始卡（name="Task"，input 含 agent_name/description）→
    agent_id/agent_name/agent_role/subagent_type，并把人名记进 turn 内学习表；
    「子N·<tool>」转发块 → agent_id/agent_n（人名查学习表，转发块自身不带）。
    顺序保证：Task 卡先于其子活动转发（subagent.py 先 emit 开始卡再跑子代理）。
    """
    if name == "Task" and tool_id:
        nm = stype = role = ""
        if isinstance(inp, dict):
            nm = str(inp.get("agent_name") or "")[:24]
            role = str(inp.get("description") or "")[:110]
            stype = str(inp.get("subagent_type") or "")[:40]
        if nm:
            names[tool_id] = nm
        return {"agent_id": tool_id, "agent_name": nm or None,
                "agent_role": role or None, "subagent_type": stype or None}
    m = _SUB_TAG_RE.match(name or "")
    if m:
        aid = f"sub_{m.group(1)}"
        nm = names.get(aid)
        return {"agent_id": aid, "agent_n": int(m.group(1)),
                "agent_name": nm} if nm else \
            {"agent_id": aid, "agent_n": int(m.group(1))}
    return {}


def _clip_input(inp: Any) -> dict:
    """tool input 的展示版：值字符串化截断（Write/Edit 的整文件内容别全量下发）。"""
    if not isinstance(inp, dict):
        return {}
    out: dict = {}
    for i, (k, v) in enumerate(inp.items()):
        if i >= _INPUT_KEY_MAX:
            break
        if v is None:
            continue
        out[str(k)] = v if isinstance(v, (int, float, bool)) else str(v)[:_INPUT_VAL_CAP]
    return out


def _content_text(content: Any) -> str:
    """tool_result 的 content 可能是 str 或 block 列表。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return " ".join(p for p in parts if p)
    return ""


@dataclass
class ActiveTurn:
    turn_id: int
    session_id: str
    stop: StopHandle
    started_at: float
    todos: list = field(default_factory=list)
    texts: list = field(default_factory=list)
    blocks: list = field(default_factory=list)
    tool_names: dict = field(default_factory=dict)   # tool_use_id → 工具名（tool_result 配对用）
    # stream_event 逐 delta 直播（--verbose 下 claude/loadn 都发）：缓冲合流
    # 后按 0.5s/320 字符冲刷成 delta 事件；整块 assistant 到达时若该类块已
    # 流式发射过则跳过重复直播（数据层照常入账）
    memory_hits: list = field(default_factory=list)   # P7：本 turn 注入记忆清单
    delta_buf: dict = field(default_factory=lambda: {"think": "", "text": ""})
    delta_last_flush: dict = field(default_factory=lambda: {"think": 0.0, "text": 0.0})
    closing: bool = False     # 三轮修：_finish 已启动——新 steer 拒收回落排队
    streamed_kinds: set = field(default_factory=set)
    # 收养静默重放期：状态照常重建（at.texts/blocks/delta 抑制表）但 SSE 不
    # 重发（session_events 已有停机前的事件，重发=重连客户端看到双份）
    quiet: bool = False
    # 随时插话（steering）：本 turn 期间 API 写入 .steer.jsonl 的插话；
    # loadn 注入上下文时回 steer 事件标记 consumed——turn 结束仍未
    # 消费的（插话落在最后一轮后）由 _finish 回队列为新 turn，不丢话
    steers: list = field(default_factory=list)
    # 子代理人名学习表：Task 卡 tool_use_id（sub_N）→ agent_name（引擎取名）。
    # 「子N·」转发块自身不带人名，靠本表回填（Task 卡先到的顺序保证）
    agent_names: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 规划模式（rev22）
# Claude Code plan mode 的平台化形态：新任务先进「只规划不执行」轮（只读
# 探索+结构化计划），用户在计划卡上裁决——批准才投执行 turn（计划步骤转
# todos 与自动续跑同源）；直接发新消息=对旧计划的修订（再进 plan 轮）。
# 反面教训（业界）：过度确认让人沦为「批准机器」——rev22 据此默认关。
# 2026-11-23 复盘反转：生产 289 会话 287 个从未开启（99%），规划能力等于
# 不存在；新会话默认档改为 CONFIG.plan.default_mode（=2 自动）。「批准机器」
# 的解药是自动档的判定精度与低成本修订（卡上打回/放弃），不是默认不规划。

_PLAN_PROMPT_TMPL = """【规划模式——本轮只规划，禁止执行】

用户任务：
{task}

本轮纪律：
1. 只做只读探索（读文件/搜索/盘点现状），禁止一切写操作。**平台已强制**：本轮
   Write/Edit/NotebookEdit 与子代理派发（Task）不可用；Bash 仅限只读命令
   （ls/cat/head/grep/find/git status·log·diff 等），含重定向、命令替换或非
   只读命令会被拒——需要跑的命令请写进计划的验证步骤，批准后的执行轮再跑。
2. 先探索再规划：读够相关代码/数据再下笔，不要凭任务文本想象。产出一份可执行的
   实施计划，覆盖：目标、步骤清单、涉及文件与资源、风险与对策、需要用户确认的
   开放问题。
3. **步骤要能验收**：每一步写清「做什么 + 改哪里 + 怎么验证」（一条步骤一句
   话，三要素齐备）；「调研→写报告」这类空话不算计划。涉及实现的计划通常
   不少于 3 步；一步能做完的任务本不该进规划轮。
4. 计划末尾必须以 ```plan 代码块输出结构化 JSON（平台解析渲染计划卡，供用户批准/修订）：

```plan
{{"goal": "一句话目标", "steps": ["做什么+改哪里+怎么验证", "……"], "files": ["涉及的文件/资源"], "risks": ["风险与对策"], "questions": [{{"q": "需要用户定夺的问题", "options": ["选项A（一句话代价/收益）", "选项B（…）"], "default": 0}}, "确实无法枚举选项的开放问题"]}}
```

5. **开放问题要给选项**：questions 里凡是可以枚举方案的，一律给 2-4 个
   `options`（每项「选项+一句话代价/收益」，别只丢名词）并把你推荐的设为
   `default`（选项下标，从 0 起）——用户只点一下就能批准；确实开放、无法
   枚举的（如「部署到哪台机器」）才退化为纯文本问题。questions 最多 5 个，
   没有就不写该字段。"""


def _plan_should_trigger(c, sid: str) -> bool:
    """plan 轮触发判定（submit 时调用，c=已开的 db 连接）：
    ①未裁决计划在场 → True（新消息=修订，再进 plan 轮）；
    ②todos 未清（任务进行中）→ False（续聊不是新任务）；
    ③上一 turn 终态距今 <30 分钟 → False（连续对话）；
    其余 → True（新任务）。"""
    from datetime import datetime
    if db_mod.kv_get(c, f"plan:{sid}"):
        return True
    if db_mod.kv_get(c, f"todos:{sid}"):
        return False
    row = c.execute(
        "SELECT finished_at FROM turns WHERE session_id=? AND finished_at"
        " IS NOT NULL ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
    if row is not None:
        try:
            last = datetime.fromisoformat(row["finished_at"])
            if (datetime.now(UTC) - last).total_seconds() < 1800:
                return False
        except (TypeError, ValueError):
            pass
    return True


_PLAN_AUTO_ACTIONS = ("实现", "开发", "写一", "做一个", "建一", "搭", "构建", "设计",
                      "重构", "修复", "排查", "调研", "分析", "整理", "生成", "制作",
                      "完成", "处理", "部署", "迁移", "对比", "评估", "审阅", "翻译",
                      "总结", "规划", "导出")
_PLAN_AUTO_STRUCT = ("然后", "接着", "其次", "最后", "先", "再", "并且", "并",
                     "同时", "以及", "步骤", "流程", "第一步", "整体", "一套")
_PLAN_AUTO_FEATURES = ("登录", "页面", "列表", "接口", "数据库", "文档", "报告",
                       "图表", "搜索", "权限", "前端", "后端", "测试", "模块",
                       "方案", "系统", "平台", "管线", "面板",
                       "代码", "仓库", "项目", "脚本")
# 强任务动词（产出物重：研究/实现/改造类）。出现在句子主干（前 18 字）且
# 非追问形态 = 任务指派，**优先于「≤16 字=轻指令」的字数门**。复盘实证：
# 「为我调研开源代码安全审计工具」13 字被字数门否掉，而它正是平台最常见
# 的深度研究形态；字数与任务复杂度无关，动词才是。
_PLAN_AUTO_STRONG = ("调研", "深度研究", "复盘", "审计", "对比", "评估", "评测",
                     "重构", "迁移", "实现", "开发", "构建", "搭建", "设计",
                     "改造", "接入", "集成", "移植")
# 追问/催进度形态：对已完成或既有工作的追问，不是新任务（强动词让位）
_PLAN_AUTO_FOLLOWUP_RE = re.compile(
    r"(了吗|了没|做完|完成没|进度|怎么样|如何|结果呢|好了没|用什么|用的什么|是什么)")
# 英文任务动词（词边界）：信息密度高，配合「≥5 个单词」防短指令误伤
_PLAN_AUTO_EN_RE = re.compile(
    r"\b(implement\w*|build\w*|develop\w*|design\w*|refactor\w*|migrat\w*|"
    r"integrat\w*|investigat\w*|research\w*|analyz\w*|analys\w*|review\w*|"
    r"compar\w*|audit\w*|optimi[sz]\w*|create)\b", re.IGNORECASE)


def _plan_auto_needs(text: str) -> bool:
    """plan_mode=2（自动）的任务形态判定（rev23）：任务文本是否值得先规划。

    纯启发式（零 token、零依赖——submit 同步路径必须快）：
    ⓪强任务动词在句子主干（前 18 字）且非追问形态 → 规划（字数门让位）；
    ①极短输入（≤16 字）＝寒暄/追问/轻指令，直接执行；
    ②超长输入（≥160 字）自带上下文与多要求，先规划；
    ③英文任务：含实现/研究类动词且 ≥5 个单词 → 规划；
    ④结构信号（编号列表/多段）+ 动作动词 → 规划；
    ⑤多动作/多特性名词（做 A 且做 B、带登录和导出）→ 规划；
    ⑥动词 + 领域名词 + 中等长度（≥24 字，如「排查登录偶发失败…」）→ 规划；
    ⑦单个动作的常规短指令 → 直接执行（一步能做完的事先规划是打扰）。"""
    t = (text or "").strip()
    strong_early = any(k in t[:18] for k in _PLAN_AUTO_STRONG)
    if strong_early and not _PLAN_AUTO_FOLLOWUP_RE.search(t):
        return True
    if len(t) <= 16:
        return False
    if len(t) >= 160:
        return True
    if (len(t.split()) >= 5 and _PLAN_AUTO_EN_RE.search(t)
            and sum(1 for ch in t if ch.isascii()) * 2 >= len(t)):
        return True
    acts = sum(1 for k in _PLAN_AUTO_ACTIONS if k in t)
    struct_kw = sum(1 for k in _PLAN_AUTO_STRUCT if k in t)
    feats = sum(1 for k in _PLAN_AUTO_FEATURES if k in t)
    numbered = bool(re.search(r"(^|\n)\s*\d+[.、)]", t)) or t.count("\n") >= 2
    if numbered and acts:
        return True
    if acts >= 2:
        return True
    if acts >= 1 and (struct_kw >= 1 or feats >= 2 or len(t) >= 48):
        return True
    if acts >= 1 and feats >= 1 and len(t) >= 24:
        return True
    return False


def _plan_round_prompt(base: str, pq: dict) -> str:
    """plan 轮提示组装（纯函数，可单测）。修订轮（pq.prev 在场）：把未批准
    的上一版计划置于最前，要求逐条回应修订意见后输出**完整新版**（不是只
    给改动点）；再套规划模板。"""
    prev = str((pq or {}).get("prev") or "")
    if prev:
        base = ("【上一版计划（用户未批准，要求修订）】\n" + prev
                + "\n\n【修订要求】针对下方用户的修订意见逐条回应后，输出"
                "**完整的新版计划**（不是只给改动点）；意见未涉及的部分保持"
                "不变。\n\n" + base)
    return _PLAN_PROMPT_TMPL.format(task=base)


# 规划轮只读强制（2026-11-23 复盘：此前仅提示词自律，而 PlanCard 向用户声明
# 「未动任何文件」）。两道闸：①引擎层 —— 本轮工具面禁写工具与子代理派发
# （--disallowedTools，claude/loadn 引擎同源）；②hook 层 —— 工作区标记
# .loadn/plan-round.json 让 policy-check 对 Bash 过只读白名单门（重定向/
# 命令替换/跑脚本一律拒），覆盖引擎原生工具面与 CLI 网关。未覆盖：MCP 写类
# 工具（浏览器点击/发信等，需工具只读属性标注，后续批）。
_PLAN_ROUND_DISALLOW = ("Write", "Edit", "MultiEdit", "NotebookEdit", "Task")


def _turn_model(engine_name: str, explicit: str | None, plan_round: bool) -> str | None:
    """本轮下发给引擎的 --model（None=不带，引擎/CLI 用自己的默认）。

    解析序（2026-12 档位批，别名名单一真源 loadn/model_tiers.py）：
    1) 会话/角色**显式选模**（属性面板 params.model / profile.model）：认 Claude Code
       档位别名（sonnet/opus/haiku/fable…），具体模型名原样；
    2) 规划轮：用 CONFIG.plan.model_tier 档（默认 strong=opus，规划要深度推理）
       ——会话没显式选模时才生效；档位未映射 → 落到 3)；
    3) 引擎默认（claude.model / engines.<e>.model）：认别名。
    未映射别名沿用原值并打日志（claude CLI 自己认别名；loadn 引擎会给出明确报错）。
    """
    from loadn import model_tiers

    def _one(name: str | None, what: str) -> str | None:
        n = (name or "").strip()
        if not n:
            return None
        m = model_tiers.apply_alias(n)
        if m is None and model_tiers.is_alias(n):
            log.warning("%s 的档位别名 %r 未映射（沿用原值下发）", what, n)
            return n
        return m

    chosen = _one(explicit, "会话显式选模")
    if chosen:
        return chosen
    tier = (getattr(CONFIG.plan, "model_tier", "") or "").strip()
    if plan_round and tier and tier.lower() != "off":
        m = _one(tier, "规划轮档位")
        if m and not model_tiers.is_alias(m):
            log.info("规划轮用模型档位 %s → %s", tier, m)
            return m
    default = CONFIG.claude.model or getattr(CONFIG.engines, engine_name).model
    return _one(default, "引擎默认模型")


def _plan_round_mark(ws) -> Path:
    return ws / ".loadn" / "plan-round.json"


def _set_plan_round_mark(ws, tid: int, ttl_s: float) -> None:
    """规划轮开始：落标记（带过期兜底——收尾满不掉也不会永久只读）。"""
    import time as _time
    p = _plan_round_mark(ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"tid": tid,
                             "exp": _time.time() + max(60.0, ttl_s)}),
                 encoding="utf-8")


def _clear_plan_round_mark(ws) -> None:
    try:
        _plan_round_mark(ws).unlink(missing_ok=True)
    except OSError:
        log.warning("规划轮标记清除失败（有过期兜底）", exc_info=True)


_PLAN_BLOCK_RE = re.compile(r"```plan\s*\n(.*?)\n```", re.DOTALL)


_Q_TEXT_KEYS = ("q", "question", "text", "prompt")
_Q_OPTS_KEYS = ("options", "choices", "alternatives")
_Q_DEF_KEYS = ("default", "默认")
_Q_MAX_OPTS = 6


def _norm_question(x) -> dict:
    """问题项归一化（2026-12-11 规划卡选项批）：

    str → {"q": 原文, "options": [], "default": None}（旧格式/开放问题）；
    dict 认 q/question/text/prompt、options/choices/alternatives、default/默认
    （下标从 0 起，或选项原文前缀匹配）——模型键名幻觉（TodoWrite subject 同款
    教训）与「标默认」的几种写法都接住。产出 {q, options[], default|int|None}。
    """
    if isinstance(x, str):
        return {"q": x.strip()[:500], "options": [], "default": None}
    q = ""
    if isinstance(x, dict):
        for k in _Q_TEXT_KEYS:
            v = x.get(k)
            if isinstance(v, str) and v.strip():
                q = v.strip()[:500]
                break
    else:
        q = str(x).strip()[:500]
    opts: list[str] = []
    if isinstance(x, dict):
        for k in _Q_OPTS_KEYS:
            v = x.get(k)
            if isinstance(v, list) and v:
                opts = [str(o).strip()[:200] for o in v
                        if str(o).strip()][:_Q_MAX_OPTS]
                break
    dflt: int | None = None
    if isinstance(x, dict) and opts:
        raw = next((x[k] for k in _Q_DEF_KEYS if k in x and x[k] is not None), None)
        if isinstance(raw, bool):
            dflt = None
        elif isinstance(raw, int) and 0 <= raw < len(opts):
            dflt = raw
        elif isinstance(raw, str) and raw.strip():
            s = raw.strip()
            dflt = next((i for i, o in enumerate(opts)
                         if o == s or o.startswith(s) or s.startswith(o)), None)
    return {"q": q, "options": opts, "default": dflt}


def _parse_plan_block(content: str) -> dict | None:
    """收割 plan JSON 块（容错：字段缺省补空；无块 → None）。

    questions 逐项过 _norm_question 归一化成 {q, options, default}（旧格式
    纯字符串照常收录为无选项开放问题）；steps/files/risks 仍为字符串列表。"""
    m = _PLAN_BLOCK_RE.search(content or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    plan = {"goal": str(data.get("goal") or "")[:2000]}
    for k in ("steps", "files", "risks"):
        v = data.get(k)
        plan[k] = [str(x)[:500] for x in v][:20] if isinstance(v, list) else []
    v = data.get("questions")
    plan["questions"] = [_norm_question(x) for x in v][:5] \
        if isinstance(v, list) else []
    plan["questions"] = [q for q in plan["questions"] if q["q"]]
    return plan



class Engine:
    def __init__(self) -> None:
        self._queues: dict[str, asyncio.Queue[int]] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self.active: dict[int, ActiveTurn] = {}
        self._subs: dict[str, set[asyncio.Queue]] = {}
        self._sem = asyncio.Semaphore(CONFIG.run.max_concurrent_turns)
        self._global_lock = asyncio.Lock()
        # 收养闸：sid → Future——收养期间挡住该 session 的 requeue turn 与新
        # submit（否则同 session 双跑破坏串行语义）；adopt 任务 finally 里放行
        self._adopt_gates: dict[str, asyncio.Future] = {}

    # ------------------------------------------------------------ SSE hub
    def subscribe(self, sid: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subs.setdefault(sid, set()).add(q)
        return q

    def unsubscribe(self, sid: str, q: asyncio.Queue) -> None:
        self._subs.get(sid, set()).discard(q)
        if not self._subs.get(sid):
            self._subs.pop(sid, None)

    def publish(self, sid: str, type_: str, data: dict,
                turn_id: int | None = None) -> int:
        """事件落库（拿自增 id 作为 SSE event id）→ 推给所有订阅者。

        sid='*' 是广播（egress 决策流水）：fan-out 给**全部**订阅者——
        原 _subs.get("*") 恒空集=egress 面板的 SSE 驱动刷新从未生效
        （六轮修 A3）。"""
        with db_mod.conn() as c:
            eid = db_mod.add_event(c, sid, turn_id, type_, data)
        if sid == "*":
            queues = [q for qs in self._subs.values() for q in qs]
        else:
            queues = list(self._subs.get(sid, ()))
        for q in queues:
            q.put_nowait((eid, type_, data))
        return eid

    def _emit(self, at: ActiveTurn | None, sid: str, type_: str, data: dict) -> None:
        """turn 生命周期事件的 quiet 收口：收养静默重放期不落库不推流。"""
        if at is not None and at.quiet:
            return
        self.publish(sid, type_, data, at.turn_id if at is not None else None)

    def _maybe_harvest_plan(self, sid: str, tid: int, content: str) -> None:
        """plan 轮收尾收割（rev22）：kv planq:{sid} 的 tid 匹配才处理（非
        plan 轮零开销）。解析 ```plan 块 → kv plan:{sid}（含任务原文与轮次）
        + SSE plan 事件；无块落 fallback（raw 摘要，用户可放弃）。"""
        with db_mod.conn() as c:
            raw = db_mod.kv_get(c, f"planq:{sid}")
            if not raw:
                return
            try:
                pq = json.loads(raw)
            except (ValueError, TypeError):
                db_mod.kv_del(c, f"planq:{sid}")
                return
            if pq.get("tid") != tid:
                return                     # 旧标记（修订轮覆盖前的残留）
            db_mod.kv_del(c, f"planq:{sid}")
            plan = _parse_plan_block(content)
            if plan is None:
                plan = {"goal": "（规划轮未产出结构化计划——可放弃，或发新消息让 agent 重出计划）",
                        "steps": [], "files": [], "risks": [],
                        "questions": [], "raw": content[:1500]}
            try:
                prev = json.loads(db_mod.kv_get(c, f"plan:{sid}") or "{}")
            except (ValueError, TypeError):
                prev = {}
            plan["task"] = pq.get("task") or ""
            plan["turn_id"] = tid
            plan["revision"] = int(prev.get("revision") or 0) + 1
            db_mod.kv_set(c, f"plan:{sid}", json.dumps(plan, ensure_ascii=False))
        try:
            self.publish(sid, "plan", {"turn_id": tid, "plan": plan}, tid)
        except Exception:                                  # noqa: BLE001
            log.exception("plan SSE 发布失败（计划已落 kv）")

    def _todos_persist(self, at: ActiveTurn, sid: str, tid: int) -> None:
        """todos 变更落快照块进 blocks 时间线 + SSE todos（quiet 收口同 _emit）。
        回放端取最后一块还原清单（与 live TodoList 同位）；每项深拷贝防
        后续变更污染已落快照。
        持久层（v0.7.56）：快照同步写 kv todos:{sid}（清单完成即清）——
        自动续跑跨 turn 判定的数据源：清单往往是早前 turn 建的，续跑的
        turn 里模型不重发 TodoWrite，宿主侧 at.todos 为空会误判「无未完成」。
        """
        at.blocks.append({"type": "todos",
                          "todos": [dict(t) for t in at.todos]})
        done = all(str(t.get("status")) in ("completed", "cancelled")
                   for t in at.todos) if at.todos else True
        with db_mod.conn() as c:
            if done:
                db_mod.kv_del(c, f"todos:{sid}")
            else:
                # todos_ever（AC-3）：本会话清单信号曾经建立过的永久标记——
                # 「从未建清单」（6bfa：agent 零 TodoWrite）与「建过但已全完成」
                # （0253：生命周期自然结束）在 todos: 键上不可区分（全完成即
                # 清），降阈接管只认前者。
                db_mod.kv_set(c, f"todos_ever:{sid}", "1")
                db_mod.kv_set(c, f"todos:{sid}",
                              json.dumps(at.todos, ensure_ascii=False))
        self._emit(at, sid, "todos", {"turn_id": tid, "todos": at.todos})

    def steer_if_running(self, sid: str, text: str) -> int | None:
        """该 session 有 running 的 loadn turn → 写 .steer.jsonl + at.steers
        记账 + SSE "steer"，返回 turn_id；否则 None（调用方回落 submit 排队）。

        调用方：API /steer（用户插话，route 层截断 4000）；scheduler.fire
        （定时唤醒撞上运行中任务实时注入——比赛开赛不能排队等，_WRAP 包装
        不截断）。不截断 text——长度策略归调用方。
        """
        for tid, at in self.active.items():
            if at.session_id != sid:
                continue
            if at.closing:
                # 三轮修（backlog 清）：_finish 已启动（missed 快照可能已
                # 过）——此刻写入的 steer 会落在快照与 active.pop 之间=
                # 永久丢失。拒收回落 submit 排队（插话不丢话）
                return None
            with db_mod.conn() as c:
                row = db_mod.get_turn(c, tid)
                eng = row["engine"] if row is not None else None
            if eng == "loadn":
                sid8 = uuid.uuid4().hex[:8]   # 撤回凭据：注入前可按 id 撤（retract）
                path = ws_mod.ws_of(sid) / f".steer.{sid}.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"id": sid8, "ts": iso(), "text": text},
                                       ensure_ascii=False) + "\n")
                at.steers.append({"id": sid8, "text": text, "consumed": False})
                at.blocks.append({"type": "steer", "text": text, "id": sid8})
                self.publish(sid, "steer", {"turn_id": tid, "text": text, "id": sid8}, tid)
                return tid
            break      # 每 session 串行，至多一个 running turn
        return None

    def retract_steer(self, sid: str, steer_id: str) -> tuple[bool, str]:
        """撤回未注入的插话（用户「发错话想反悔」）：从 .steer.jsonl 与
        at.steers 双处移除。已 consumed（引擎已注入上下文）→ (False, 409 语义
        消息)；无运行中任务 → (False, 404 语义消息)。"""
        for tid, at in self.active.items():
            if at.session_id != sid:
                continue
            for s in at.steers:
                if s.get("id") == steer_id:
                    if s.get("consumed"):
                        return False, "该插话已注入上下文，无法撤回"
                    path = ws_mod.ws_of(sid) / f".steer.{sid}.jsonl"
                    if path.exists():
                        raw = path.read_text(encoding="utf-8")
                        keep = []
                        for ln in raw.splitlines():
                            if not ln.strip():
                                continue
                            try:
                                if json.loads(ln).get("id") == steer_id:
                                    continue
                            except json.JSONDecodeError:
                                pass   # 老格式行（无 id）：保留不动
                            keep.append(ln)
                        path.write_text("".join(x + "\n" for x in keep), encoding="utf-8")
                    at.steers.remove(s)
                    at.blocks = [b for b in at.blocks
                                 if not (b.get("type") == "steer"
                                         and b.get("id") == steer_id)]
                    self.publish(sid, "steer_retracted",
                                 {"turn_id": tid, "id": steer_id}, tid)
                    return True, ""
            return False, "插话不存在（可能已随轮次结束被消费）"
        return False, "当前没有运行中的任务"

    def _detach_missed_steers(self, sid: str, tid: int, at: ActiveTurn) -> list[str]:
        """未消费插话即将转发为排队消息：摘掉它们在本轮 blocks 里的插话卡并
        广播 steer_retracted（live 端即时摘卡），返回待转发原文列表。

        必须在 assistant 消息落库**之前**调用（blocks_json 从 at.blocks 序列化）。
        卡片语义是「已注入运行中上下文」——没注入的插话以排队消息形态出现
        一次即可，留着卡片就是同一段话两现。"""
        missed = [s for s in at.steers if not s.get("consumed")]
        ids = {s.get("id") for s in missed if s.get("id")}
        if ids:
            at.blocks[:] = [b for b in at.blocks
                            if not (isinstance(b, dict) and b.get("type") == "steer"
                                    and b.get("id") in ids)]
        for s in missed:
            if s.get("id"):
                self.publish(sid, "steer_retracted",
                             {"turn_id": tid, "id": s["id"]}, tid)
        return [s["text"] for s in missed]

    # ------------------------------------------------------------ 提交
    async def submit(self, sid: str, text: str, mode: str = "foreground",
                     attachments: list[dict] | None = None,
                     *, no_plan: bool = False) -> int:
        text = (text or "").strip()
        if not text:
            raise ValueError("消息不能为空")
        # W6.4 熔断检查（canary 命中/kill switch 锁定的会话拒绝新消息）
        try:
            from .security import canary as _canary
            why = _canary.is_locked(sid)
            if why:
                raise PermissionError(f"会话已熔断（{why}）——kill switch/canary 命中")
        except PermissionError:
            raise
        # 三轮修（backlog 清）：全局熔断 fail-closed——kill-all 端点宣称
        # 「拒绝新任务」但 submit 从不查标记（只拦调度+已 lock 会话）：
        # 应急制动期间聊天/API 对空闲会话照常投递驱动 agent。守卫在
        # canary 之后（会话级锁信息更具体），删除标记即恢复。
        try:
            from .config import PATHS as _P
            if (_P["run"] / "KILL_ALL").exists():
                raise PermissionError(
                    "全局熔断生效中（KILL_ALL）——新任务暂停投递；"
                    "解除请用 kill-all-clear")
        except PermissionError:
            raise
        except (OSError, ImportError):
            pass
        blocks_json = None
        if attachments:
            blocks_json = json.dumps(
                [{"type": "attachment", "path": a["path"], "name": a.get("name"),
                  "kb": a.get("kb"), "is_image": bool(a.get("is_image"))}
                 for a in attachments], ensure_ascii=False)
        with db_mod.conn() as c:
            qsess = db_mod.get_session(c, sid)
            if not qsess:
                raise KeyError(f"session not found: {sid}")
            tid = db_mod.create_turn(c, session_id=sid, status="queued", mode=mode)
            mid = db_mod.add_message(c, session_id=sid, turn_id=tid, role="user",
                                     content=text, blocks_json=blocks_json)
            db_mod.update_turn(c, tid, message_id=mid)
            # 规划模式（rev22/rev23）：0=关；1=开（新任务判定过即进 plan 轮）；
            # 2=自动（判定过 + _plan_auto_needs 任务形态值得规划才进）。
            # kv planq 记 tid+任务原文（_run_turn 换 wrap prompt；消息流保持
            # 用户原文）。未裁决计划在场时新消息=修订 → 覆盖再进 plan 轮。
            # no_plan：平台通知（审批码注回/定时唤醒等）不是用户新任务，
            # 不参与规划判定——否则「自动」档下长通知文本（唤醒包装 ≥160 字）
            # 必进 plan 轮，值守/巡检会话被规划轮劫持
            _pm = 0 if no_plan else int(qsess["plan_mode"] or 0)
            # 未裁决计划在场 = 本条消息是对计划的修订（rev22 语义）：免任务
            # 形态判定。rev23 自动档遗漏了这条路——「第二步改成用 Redis」这类
            # 短修订意见被判「轻量」直接执行，绕过重新规划。
            _prev_plan = (db_mod.kv_get(c, f"plan:{sid}") or None) if _pm else None
            if _pm and _plan_should_trigger(c, sid) \
                    and (_pm == 1 or _prev_plan or _plan_auto_needs(text)):
                pq = {"tid": tid, "task": text}
                if _prev_plan:
                    pq["prev"] = _prev_plan[:8000]   # 上一版计划随修订轮带上下文
                db_mod.kv_set(c, f"planq:{sid}",
                              json.dumps(pq, ensure_ascii=False))
            db_mod.update_session(c, sid)
            # 任务列表批：子任务排队也顶起父项目组（左侧项目组按最近活动
            # 序——此前子任务排队/完成都不碰 projects.updated_at，组在执行
            # 中靠前端 kidsRunning 置顶、完成后回落创建序=「回到原位」bug）
            if qsess["project_id"]:
                db_mod.update_project(c, qsess["project_id"])
            # 自动标题：标记在（未显式命名/未手动改名/尚未成功过）→ 后台生成
            # （通道可用性单点在 titlegen.available()：具体模型名看 api_key，
            # 档位别名看是否已映射）
            from .integrations import titlegen as _titlegen_mod
            want_title = _titlegen_mod.available() \
                and db_mod.kv_get(c, f"title_auto:{sid}") is not None
        # 三轮修（backlog 清）：publish 失败（事件库抖动）不再上抛——原
        # 异常发生在 create_turn 之后、入队之前：turn 行永久 queued 无
        # worker 拾取（重启 requeue 前死排队）。SSE 丢一条可接受
        try:
            self.publish(sid, "turn_queued", {"turn_id": tid, "mode": mode}, tid)
        except Exception:                              # noqa: BLE001
            log.exception("turn_queued 事件发布失败（turn 照常入队）tid=%s", tid)
        if want_title:
            from .integrations import titlegen
            asyncio.create_task(titlegen.maybe_auto_title(sid, text))
        # 子任务分类打标（rev10）：turn 一入队即后台分类——任务形态打已有/
        # 新建子任务标签，应答形态留主控。fire-and-forget 同 titlegen（失败
        # 静默不打标，绝不阻塞 turn）
        from .integrations import subtask as _subtask_mod
        asyncio.create_task(_subtask_mod.maybe_tag(sid, tid, text))
        q = self._queues.get(sid)
        if q is None:
            q = asyncio.Queue()
            self._queues[sid] = q
        q.put_nowait(tid)
        self._ensure_worker(sid)
        return tid

    def _ensure_worker(self, sid: str) -> None:
        t = self._workers.get(sid)
        if t is None or t.done():
            self._workers[sid] = asyncio.create_task(self._session_worker(sid))

    async def _wait_adopt_gate(self, sid: str) -> None:
        """三轮修（backlog 清）：收养闸等待——loop/done 防御（_adopt_gates
        是单例状态，测试隔离面会留下跨 loop 的脏 future：直接 await 轻则
        RuntimeError 重则挂死；非本 loop 的残留闸不具约束力，跳过）。"""
        gate = self._adopt_gates.get(sid)
        if gate is not None and not gate.done() \
                and gate.get_loop() is asyncio.get_running_loop():
            await gate

    async def _session_worker(self, sid: str) -> None:
        q = self._queues[sid]
        while True:
            tid = await q.get()
            # 三轮修（backlog 清）：收养闸在 sem **外**等——原在 _run_turn
            # 第一步 await gate 且整段包在 sem 内：≥max_concurrent（默认3）
            # 个会话各收养时，gate 等待者空占全部信号量槽=全引擎所有会话
            # 新 turn 冻结（收养可跑数小时）。loop/done 防御见 helper
            await self._wait_adopt_gate(sid)
            async with self._sem:
                try:
                    await self._run_turn(sid, tid)
                except Exception:
                    log.exception("turn %s 执行异常", tid)
                    with db_mod.conn() as c:
                        db_mod.update_turn(c, tid, status="error",
                                           error="engine_internal_error", finished_at=iso())
                    self.publish(sid, "turn_error",
                                 {"turn_id": tid, "error": "engine_internal_error"}, tid)

    # ------------------------------------------------------------ 停止
    def _drain_hook_audit(self, sid: str, tid: int) -> None:
        """回收沙箱内 hook 判定侧车 → 审计账本（宿主侧唯一写库点）。"""
        import json as _json

        from . import workspace as _ws
        from .security import audit as _audit
        f = _ws.ws_of(sid) / ".loadn-hook-audit.jsonl"
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for ln in lines[-50:]:
            try:
                e = _json.loads(ln)
            except _json.JSONDecodeError:
                continue
            _audit.audit("permission_decision",
                         {"action": e.get("action"), "reason": e.get("reason"),
                          "rule": "hook", "source": "hook-sandbox",
                          "tool": e.get("tool"), "subject": e.get("subject")},
                         sid=sid, turn_id=tid)
        try:
            f.unlink()
        except OSError:
            pass

    def _spotcheck_claims(self, sid: str, tid: int, res) -> None:
        """W6.3 谎报抽查：agent 自称的 artifacts 路径核对（存在+mtime 窗）。"""
        import re as _re

        from . import workspace as _ws_mod
        from .security import audit as _audit
        text = (getattr(res, "result_text", "") or "")
        ws = _ws_mod.ws_of(sid)
        t_start = time.time() - max(2 * 3600, 3600)
        paths = list(
            _re.findall(r"(?:artifacts|notes|work)/[\w./-]+\.[\w]+", text))[:8]
        for rel in paths:
            f = ws / rel
            if not f.exists():
                _audit.audit("anomaly", {"kind": "claimed_missing", "sid": sid,
                                      "turn": tid, "path": rel}, sid=sid, turn_id=tid)
            else:
                try:
                    if f.stat().st_mtime < t_start:
                        _audit.audit("anomaly", {"kind": "claimed_stale", "sid": sid,
                                        "turn": tid, "path": rel},
                               sid=sid, turn_id=tid)
                except OSError:
                    pass

    async def stop_turn(self, tid: int) -> bool:
        with db_mod.conn() as c:
            turn = db_mod.get_turn(c, tid)
        if turn is None:
            return False
        at = self.active.get(tid)
        if at is not None:
            at.stop.stop()
            return True
        if turn["status"] == "queued":
            with db_mod.conn() as c:
                db_mod.update_turn(c, tid, status="stopped", finished_at=iso())
            self.publish(turn["session_id"], "turn_stopped", {"turn_id": tid}, tid)
            return True
        return False

    # ------------------------------------------------------------ 执行
    @staticmethod
    def _align_engine(sid: str, sess, spec) -> dict:
        """引擎切换时迁移会话 id（session id 域不同，绝不能跨引擎 resume）。

        旧引擎的 id 存档进 engine_session_ids map；新引擎取回自己的存档（fresh
        位按存档有无翻转）。返回更新后的 sess（dict；DB 已写）。
        """
        cur = sess["engine"] or "claude"
        if cur == spec.name:
            return sess
        try:
            archive = json.loads(sess["engine_session_ids"] or "{}")
            if not isinstance(archive, dict):
                archive = {}
        except (TypeError, json.JSONDecodeError):
            archive = {}
        log.info("会话 %s 引擎切换 %s → %s（旧 id 存档）", sid, cur, spec.name)
        if sess["claude_session_id"]:
            archive[cur] = sess["claude_session_id"]
        prev = archive.pop(spec.name, None)
        out = {k: sess[k] for k in sess.keys()}
        out["engine"] = spec.name
        out["engine_session_ids"] = json.dumps(archive, ensure_ascii=False) if archive else None
        out["claude_session_id"] = prev or ""
        out["session_fresh"] = 0 if prev else 1
        out["resume_failures"] = 0
        with db_mod.conn() as c:
            db_mod.update_session(
                c, sid, engine=spec.name,
                engine_session_ids=out["engine_session_ids"],
                claude_session_id=prev or "", session_fresh=out["session_fresh"],
                resume_failures=0)
        return out

    async def _run_turn(self, sid: str, tid: int, _anchor: str = "") -> None:
        is_plan_round = False              # finally 引用：须在 try 之前初始化
        # 收养闸：该 session 有正在收养的幸存 turn 时等它放行（串行语义——
        # 否则收养 turn 与 requeue/新 submit turn 同 session 双跑）。loop
        # 防御见 _wait_adopt_gate（跨 loop 脏闸不挂死）
        await self._wait_adopt_gate(sid)
        with db_mod.conn() as c:
            sess = db_mod.get_session(c, sid)
            turn = db_mod.get_turn(c, tid)
            # turn 可能已被撤回删行（队列里残留的 tid 轮到执行）——判空走干净跳过
            msg = c.execute("SELECT content, blocks_json FROM messages WHERE id=?",
                            (turn["message_id"],)).fetchone() if turn is not None else None
        if sess is None or turn is None or msg is None:
            log.error("turn %s 上下文缺失，跳过", tid)
            return
        from . import params as params_mod
        from . import profile as profile_mod
        prof = profile_mod.get(sess["profile"])
        # 会话级参数覆盖（属性面板）：覆盖优先，其余跟 profile
        ov = params_mod.load(sess["params_json"])
        eff = params_mod.effective(prof, ov)
        # 引擎优先级：聊天框的会话级覆盖 > profile.engine（_align_engine 的
        # id 迁移对两者同一处理）
        spec = engines_mod.resolve(sess["engine_override"] or prof.engine)
        sess = self._align_engine(sid, sess, spec)

        # anchor 优先级：显式传入（轮换重试路径）> 轮换暂存 pending_anchor
        # （token 轮换在上一 turn 收尾写入；本 turn 注入即清，一次性）
        anchor = _anchor or (sess["pending_anchor"] or "")
        prompt = msg["content"] + _attachment_block(
            _msg_attachments(msg["blocks_json"]), ws_mod.inputs_dir_of(sid))
        if anchor:
            prompt = f"{anchor}\n\n{prompt}"

        # 规划模式（rev22）：plan 轮 → wrap prompt（只读规划+结构化计划约定）。
        # 原始任务文本存 kv planq（submit 时判定落账），消息流保持用户原文。
        try:
            with db_mod.conn() as _c:
                _pq_raw = db_mod.kv_get(_c, f"planq:{sid}")
        except Exception:                                   # noqa: BLE001
            _pq_raw = None
        if _pq_raw:
            try:
                _pq = json.loads(_pq_raw)
                if _pq.get("tid") == tid:
                    is_plan_round = True
                    prompt = _plan_round_prompt(prompt, _pq)
            except (ValueError, TypeError, KeyError):
                pass

        # 自动续跑提示（AC-1；v0.7.88 判定主体换轻量模型后改写）：平台在每轮
        # 结束后读回复判断是否需要 agent 自行继续。开启续跑的会话每 turn 尾部
        # 轻量提醒——多步骤任务建清单并随进度更新（未完成项是判定证据之一）；
        # 等用户确认/批准/选择时明确写出（否则平台可能判为未完成而继续）；
        # 完成时给出明确的最终交付（不要以「接下来将…」收尾）。~130 字可忽略。
        if sess["auto_continue"]:
            prompt = (prompt + "\n\n---\n[平台提示·自动续跑已开启] 平台在每轮结束"
                      "后用轻量模型读你的回复，判断任务是否需要你自行继续：回复"
                      "表明任务未完成、且不需要用户介入，就会自动续跑。因此：①多步"
                      "骤任务用 TodoWrite 建立清单并随进度更新（未完成项是判定依据"
                      "之一）；②需要用户确认、批准、选择或补充材料时，在回复末尾明"
                      "确写出你在等待什么；③任务完成时给出明确的最终交付与结论，"
                      "不要以「接下来将…」收尾。")

        resume = bool(sess["session_fresh"] == 0)
        claude_sid = sess["claude_session_id"]

        # run_turn/_finish 任何一路抛异常都必须摘除 active（否则泄漏的句柄会让
        # 后续 stop 打在死 turn 上、UI 永远显示运行中）
        try:
            # 原子占位 queued→running：stop/撤回已把排队 turn 置终态或删行时
            # rowcount=0，队列里残留的 tid 在这里被跳过（asyncio.Queue 无法
            # 按值移除，靠状态闸保证「停止排队消息」真的不执行）
            with db_mod.conn() as c:
                cur = c.execute(
                    "UPDATE turns SET status='running', started_at=?, claude_session_id=?,"
                    " resume=?, engine=? WHERE id=? AND status='queued'",
                    (iso(), claude_sid, int(resume), spec.name, tid))
                if cur.rowcount != 1:
                    log.info("turn %s 已停止/撤回（非 queued），跳过执行", tid)
                    return
                if sess["pending_anchor"]:
                    db_mod.update_session(c, sid, pending_anchor=None)
            at = ActiveTurn(turn_id=tid, session_id=sid, stop=StopHandle(),
                            started_at=time.time())
            self.active[tid] = at
            self.publish(sid, "turn_started", {"turn_id": tid, "mode": turn["mode"],
                                               "resume": resume}, tid)

            def _on_spawned(pid: int, out_log: Path, err_log: Path) -> None:
                # daemon 中途死也能凭 turns 行收养：pid + 输出日志路径必落
                try:
                    with db_mod.conn() as c:
                        db_mod.update_turn(c, tid, pid=pid, log_out=str(out_log),
                                           log_err=str(err_log))
                except Exception:
                    log.exception("turn %s 落 pid/log 失败", tid)

            async def on_event(ev: dict) -> None:
                await self._consume(sid, tid, at, ev)

            # 恒注入会话 env（spawn 进程级）：共享工作区的 settings.json 不能
            # 再背 per-session 的 LOADN_SESSION_ID（那是项目的），claude 引擎
            # 也改双通道——子进程 env 与 settings env 同值不漂移
            extra_env = ws_mod.session_env(ws_mod.ws_of(sid), sid)
            if is_plan_round:
                _set_plan_round_mark(ws_mod.ws_of(sid), tid,
                                     float(eff["timeout_s"] or 0) + 120.0)
            # 模型档位（2026-12 档位批）：显式选模 > 规划轮用 opus 档 > 引擎默认；
            # 别名解析成具体模型再下发（解析序见 _turn_model）
            turn_model = _turn_model(spec.name, eff["model"], is_plan_round)
            call = TurnCall(
                prompt=prompt, cwd=Path(sess["workspace"]), session_id=claude_sid,
                resume=resume, effort=eff["effort"], model=turn_model,
                timeout_s=eff["timeout_s"], stall_timeout_s=eff["stall_timeout_s"],
                max_turns=eff["max_turns"],
                engine=spec.name, rotate_input_tokens=eff["rotate_input_tokens"],
                sandbox_requested=ov.get("sandbox"),
                disallowed_tools=(
                    [*ws_mod.turn_disallow(prof), *_PLAN_ROUND_DISALLOW]
                    if is_plan_round else ws_mod.turn_disallow(prof)),
                turn_id=tid, sid=sid, env_extra=extra_env, on_event=on_event,
                on_spawned=_on_spawned)
            res = await run_turn(call, at.stop)
            await self._finish(sid, tid, at, sess, res, anchor=anchor)
        finally:
            self.active.pop(tid, None)
            if is_plan_round:
                _clear_plan_round_mark(ws_mod.ws_of(sid))

    # ------------------------------------------------------------ 事件消费
    _DELTA_FLUSH_S = 0.5       # 合流冲刷间隔（秒）
    _DELTA_FLUSH_CHARS = 320   # 合流冲刷体积（字符）

    def _push_delta(self, sid: str, tid: int, at: ActiveTurn,
                    kind: str, chunk: str) -> None:
        """stream_event 增量入缓冲；到时间/体积阈值冲刷成一条 delta 事件。"""
        at.streamed_kinds.add(kind)
        at.delta_buf[kind] = at.delta_buf.get(kind, "") + chunk
        now = time.time()
        if len(at.delta_buf[kind]) >= self._DELTA_FLUSH_CHARS \
                or now - at.delta_last_flush.get(kind, 0.0) >= self._DELTA_FLUSH_S:
            self._flush_delta(sid, tid, at, kind, now=now)

    def _flush_delta(self, sid: str, tid: int, at: ActiveTurn,
                     kind: str, now: float | None = None) -> None:
        buf = at.delta_buf.get(kind, "")
        if not buf:
            return
        at.delta_buf[kind] = ""
        at.delta_last_flush[kind] = now if now is not None else time.time()
        # 纯直播通道：数据层（at.texts/at.blocks → 持久化）始终由整块 assistant
        # 事件入账——delta 分块若入 at.texts 会在 "\n\n".join 时插入假空行
        self._emit(at, sid, "thinking" if kind == "think" else "text",
                   {"turn_id": tid, "text": buf, "delta": True})
    async def _consume(self, sid: str, tid: int, at: ActiveTurn, ev: dict) -> None:
        t = ev.get("type")
        if t == "stream_event":
            # 逐 delta 直播（--verbose 下 claude CLI / loadn 同形）：缓冲合流
            # 后冲刷成带 delta 标记的 thinking/text 事件，前端追加到末条同
            # 类项——生成中也能看到思考滚屏，而不是整轮沉默到块完成。
            # **类切换即块边界**：GLM interleaved-thinking 会思考/正文交错，
            # 先冲净另一类缓冲再入本类——否则 thinking 尾巴压在缓冲里、text
            # 先冲出去，后到的尾巴插到正文后面，前端严格按序渲染就乱了
            ev2 = ev.get("event") or {}
            if ev2.get("type") == "content_block_delta":
                d = ev2.get("delta") or {}
                dtype = d.get("type")
                if dtype == "thinking_delta" and d.get("thinking"):
                    if at.delta_buf.get("text"):
                        self._flush_delta(sid, tid, at, "text")
                    self._push_delta(sid, tid, at, "think", d["thinking"])
                elif dtype == "text_delta" and d.get("text"):
                    if at.delta_buf.get("think"):
                        self._flush_delta(sid, tid, at, "think")
                    self._push_delta(sid, tid, at, "text", d["text"])
            return
        # 其他任何事件到达前先冲净残留缓冲（块边界/工具结果/终态不吞尾巴）
        if at.delta_buf.get("think") or at.delta_buf.get("text"):
            self._flush_delta(sid, tid, at, "think")
            self._flush_delta(sid, tid, at, "text")
        if t == "assistant":
            if isinstance(ev.get("memory_hits"), list):   # P7 来源标注
                at.memory_hits = ev["memory_hits"]
            for b in (ev.get("message") or {}).get("content") or []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and (b.get("text") or "").strip():
                    # 数据层恒走整块；已逐 delta 直播过则只跳过重复直播。
                    # text 段同时按时间序进 blocks（与 thinking/tool 穿插）——
                    # 历史回放按 blocks 还原真实顺序，content 仍为纯文本拼接
                    at.texts.append(b["text"])
                    at.blocks.append({"type": "text", "text": b["text"]})
                    if "text" not in at.streamed_kinds:
                        self._emit(at, sid, "text",
                                   {"turn_id": tid, "text": b["text"]})
                elif bt == "thinking" and (b.get("thinking") or "").strip():
                    think = b["thinking"][:_THINK_CAP]
                    at.blocks.append({"type": "thinking", "text": think})
                    if "think" not in at.streamed_kinds:
                        self._emit(at, sid, "thinking",
                                   {"turn_id": tid, "text": think})
                elif bt == "tool_use":
                    name = b.get("name", "?")
                    inp = b.get("input") or {}
                    brief = _tool_brief(name, inp)
                    detail = _clip_input(inp)
                    agent = _agent_attrs(name, b.get("id"), inp, at.agent_names)
                    at.blocks.append({"type": "tool", "id": b.get("id"), "name": name,
                                      "brief": brief, "input": detail, **agent})
                    if b.get("id"):
                        at.tool_names[b["id"]] = name
                    if name == "TaskCreate":
                        at.todos.append({"subject": inp.get("subject") or "任务",
                                         "status": "pending"})
                        self._todos_persist(at, sid, tid)
                    elif name == "TaskUpdate":
                        try:
                            tno = int(inp.get("taskId"))
                            if 1 <= tno <= len(at.todos) and inp.get("status"):
                                at.todos[tno - 1]["status"] = inp["status"]
                                self._todos_persist(at, sid, tid)
                        except (TypeError, ValueError):
                            pass
                    elif name == "TodoWrite" and isinstance(inp.get("todos"), list):
                        # loadn 的全量覆盖写语义（transcript.latest_todos 同构兜底）
                        at.todos = [{"subject": t.get("content") or "任务",
                                     "status": t.get("status", "pending")}
                                    for t in inp["todos"] if isinstance(t, dict)]
                        self._todos_persist(at, sid, tid)
                    # quiet 收口（与上其余事件一致）：收养静默重放期不重发
                    # tool_use（session_events 已有停机前的事件，重发=双份）
                    self._emit(at, sid, "tool_use",
                               {"turn_id": tid, "id": b.get("id"), "name": name,
                                "brief": brief, "input": detail, **agent})
                    # 产物归属轨迹：Write/Edit/NotebookEdit 的 file_path 落
                    # agent_files（子N· 前缀剥离后判定；主代理写入记
                    # agent_id=None 的 turn 级轨迹——只喂单 agent 窗口兜底）
                    fp = inp.get("file_path") if isinstance(inp, dict) else None
                    _m = _SUB_TAG_RE.match(name or "")
                    if fp and (_m and name[_m.end():] or name) in \
                            ("Write", "Edit", "NotebookEdit"):
                        try:
                            with db_mod.conn() as c:
                                db_mod.record_agent_file(
                                    c, sid, tid, str(fp)[:300],
                                    agent.get("agent_id"),
                                    agent.get("agent_name"))
                        except Exception:  # noqa: BLE001 — 轨迹非关键路径
                            log.warning("agent_files 轨迹落库失败 sid=%s", sid,
                                        exc_info=True)
        elif t == "subagent_thinking":
            # 子代理思考低频聚合块（subagent.py fwd_emit → stream_json 透传）。
            # 归属宿主派生（与「子N·」工具块同构）：agent_id=sub_N，人名查
            # turn 内学习表（Task 开始卡先到的顺序保证）。blocks 带 agent
            # 字段落库（Agent 视角回放），SSE 走既有 "thinking" 事件形状
            # （delta=False 新建卡）+ agent_n/cum 扩展字段——旧前端忽略
            # 扩展字段照常渲染思考卡，新前端带「子N」徽标。
            try:
                n = int(ev.get("n"))
            except (TypeError, ValueError):
                return
            think = str(ev.get("text") or "")[:_THINK_CAP]
            if not think.strip():
                return
            aid = f"sub_{n}"
            agent: dict = {"agent_id": aid, "agent_n": n}
            nm = at.agent_names.get(aid)
            if nm:
                agent["agent_name"] = nm
            at.blocks.append({"type": "thinking", "text": think,
                              "cum": ev.get("cum"), **agent})
            self._emit(at, sid, "thinking",
                       {"turn_id": tid, "text": think, "delta": False,
                        "cum": ev.get("cum"), **agent})
        elif t == "subagent_text":
            # 子代理文字块（subagent.py fwd_emit → stream_json 透传，
            # 2026-10-13：此前 text 整体吞掉，运行期零文字反馈）。
            # 归属派生与 subagent_thinking 同构（agent_id=sub_N + 学习表
            # 人名）；只进 blocks 时间线与 SSE text 事件（带 agent 扩展
            # 字段），**不进 at.texts**——那是主控回复正文的持久层，
            # 子代理文字混入会变成主控说过的话。回放走 blocks（agent
            # 字段透传），旧前端忽略扩展字段照常渲染文字。
            try:
                n = int(ev.get("n"))
            except (TypeError, ValueError):
                return
            txt = str(ev.get("text") or "")[:_THINK_CAP]
            if not txt.strip():
                return
            aid = f"sub_{n}"
            agent = {"agent_id": aid, "agent_n": n}
            nm = at.agent_names.get(aid)
            if nm:
                agent["agent_name"] = nm
            at.blocks.append({"type": "text", "text": txt, **agent})
            self._emit(at, sid, "text",
                       {"turn_id": tid, "text": txt, "delta": False, **agent})
        elif t == "user":
            for b in (ev.get("message") or {}).get("content") or []:
                if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                    continue
                result = _content_text(b.get("content"))[:_RESULT_CAP]
                brief = result.strip().replace("\n", " ")[:110]
                tuid = b.get("tool_use_id")
                name = at.tool_names.get(tuid, "?")
                # 宿主侧失败启发式补标（仅可观测层）：引擎对 Bash 非零退出等
                # 不设 is_error，UI 全靠正文特征才看得见失败。只对 Bash 收紧
                # ——防 Grep/Read 成功命中错误特征文本（如搜 Traceback）误标。
                is_err = bool(b.get("is_error")) or (
                    name == "Bash" and _result_looks_failed(result))
                # 临时工出勤回写（2026-12-08 审计 #5）：Task 结果卡到达即把
                # 池工 used_at/turn_id 落库（池文件按 LRU 重排 + 任务记录
                # 「出勤留痕」）——此前三列没有任何写入路径。正式员工/兜底
                # 名不在池里=no-op；失败只告警不影响 turn。
                if (name == "Task" and not at.quiet
                        and tuid in at.agent_names):
                    from . import org as _org_mod
                    _org_mod.note_temp_used(at.agent_names[tuid], tid)
                self._emit(at, sid, "tool_result",
                           {"turn_id": tid, "id": tuid, "name": name,
                            "is_error": is_err, "brief": brief, "result": result})
                # 结果回填到对应 tool 块（历史回放可见完整输入+输出）
                hit = False
                if tuid:
                    for blk in reversed(at.blocks):
                        if blk.get("type") == "tool" and blk.get("id") == tuid:
                            blk["result"] = result
                            blk["is_error"] = is_err
                            hit = True
                            break
                if not hit and is_err and brief:
                    agent = _agent_attrs(name, tuid, None, at.agent_names)
                    at.blocks.append({"type": "tool", "id": tuid, "name": name,
                                      "brief": brief, "is_error": True,
                                      "result": result, **agent})
                # 文件类工具完成后推工作区新文件（右侧面板实时刷新）
                if name in _FILE_TOOLS:
                    await self._publish_files(sid, tid, at)
        elif t == "steer":
            # loadn 插话消费回执：该条已注入运行中上下文，从待回队列摘除
            text = (ev.get("text") or "").strip()
            rid = (ev.get("id") or "").strip()
            for s in at.steers:
                if s.get("consumed"):
                    continue
                if (rid and s.get("id") == rid) or (not rid and s.get("text") == text):
                    s["consumed"] = True
                    break
        elif t in ("permission_request", "tool_use_failure"):
            # T3（契约补全）：v2 原生事件此前被 _consume 静默丢弃——
            # permission_request 是 durable（审计要求，manifest 声明），
            # 落 session_events + SSE 推送；tool_use_failure 同路（宿主
            # 失败面可见）。stream_json 外发时 payload 已打平——两种形态
            # 都收（打平字段 + 显式 payload 段），turn_id 关联
            payload = {k: v for k, v in ev.items()
                       if k not in ("type", "session_id", "payload")}
            payload.update(ev.get("payload") or {})
            self._emit(at, sid, t, {"turn_id": tid, **payload})

    @staticmethod
    def _collect_recent(ws: Path, since: float) -> list[dict]:
        """workspace 里 mtime ≥ since 的文件（给 files 面板）。同步纯函数：
        供 asyncio.to_thread 调用——rglob 在事件循环里同步跑曾把 API 卡死数分钟
        （agent 工作区里的 chrome 登录态 profile 有几十万小文件）。"""
        files: list[dict] = []
        walked = 0
        try:
            for p in ws.rglob("*"):
                walked += 1
                if walked > 200_000:      # 病态大目录止损
                    break
                rel = p.relative_to(ws).parts
                # 隐藏目录之外同样跳过重目录：node_modules 依赖树、chrome profile
                # （既拖慢遍历也不该出现在用户文件面板里）
                if any(s.startswith(".") or s == "node_modules" or s.startswith("chrome")
                       for s in rel):
                    continue
                try:
                    if p.is_file() and p.stat().st_mtime >= since:
                        files.append({"path": str(p.relative_to(ws)),
                                      "kb": round(p.stat().st_size / 1024, 1)})
                except OSError:
                    continue
        except OSError:
            return files
        return files

    async def _publish_files(self, sid: str, tid: int, at: ActiveTurn) -> None:
        ws = ws_mod.ws_of(sid)
        files = await asyncio.to_thread(self._collect_recent, ws, at.started_at - 1)
        files = sorted(files, key=lambda x: x["path"])[:50]
        if files:
            self._emit(at, sid, "files", {"turn_id": tid, "files": files})

    # ------------------------------------------------------------ 收尾
    # ------------------------------------------------------------ AV 验收 gate
    # 来源：虚假完成汇报架构调研（2026-11-02 会话 7ce3）——「Agent 自述完成
    # 不可信」是可量化事实（生产案例自报 95% vs 外部验证 60%）；业界共识=
    # 确定性 gate 优先于模型判断、验收 channel 在 agent 权限边界外。
    # loadn 落地：verify_cmd 真源在 DB（agent 工作区不可写），平台在 turn
    # done 后独立执行，退出码即裁决——「Done = 验收绿，不是 agent 停止」。
    VERIFY_CMD_TIMEOUT_S = 120      # 单条命令超时（秒）
    VERIFY_TOTAL_TIMEOUT_S = 300    # 整轮验收总预算
    VERIFY_MAX_CMDS = 5

    async def _run_verify(self, sid: str, sess) -> dict | None:
        """AV-1 平台验收：turn done 后在工作区以独立进程组逐条执行用户配置
        的 verify_cmd，退出码即客观裁决。无配置返回 None（零开销）。产出
        {"verdict": "pass"|"fail", "items": [{cmd, rc, dur_s, tail}], "ran_at"}；
        失败 notify 通知 + 审计（type=verify）——降级通知而非静默。"""
        try:
            cmds = json.loads(sess["verify_cmd"] or "[]")
        except (TypeError, ValueError):
            cmds = []
        if not isinstance(cmds, list) or not cmds:
            return None
        cmds = [str(x).strip() for x in cmds
                if str(x).strip()][:self.VERIFY_MAX_CMDS]
        if not cmds:
            return None
        ws = ws_mod.ws_of(sid)
        deadline = time.monotonic() + self.VERIFY_TOTAL_TIMEOUT_S
        items: list[dict] = []
        verdict = "pass"
        for cmd in cmds:
            t0 = time.monotonic()
            try:
                proc = await asyncio.create_subprocess_shell(
                    cmd, cwd=str(ws), stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True)          # 独立进程组：超时杀整组
            except OSError as e:
                items.append({"cmd": cmd, "rc": None, "dur_s": 0.0,
                              "tail": f"spawn 失败：{e}"[:200]})
                verdict = "fail"
                continue
            left = min(self.VERIFY_CMD_TIMEOUT_S,
                       max(1.0, deadline - time.monotonic()))
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=left)
                rc: int | None = proc.returncode
                tail = (out or b"").decode("utf-8", "replace")[-400:].strip()
            except TimeoutError:   # 首响限时超时（a4927b3）
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    pass
                rc, tail = None, f"超时（>{left:.0f}s）整组被杀"
            if rc != 0:
                verdict = "fail"
            items.append({"cmd": cmd, "rc": rc,
                          "dur_s": round(time.monotonic() - t0, 1),
                          "tail": tail[:400]})
        result = {"verdict": verdict, "items": items, "ran_at": iso()}
        try:
            from .security.audit import audit
            audit("verify", {"sid": sid, "verdict": verdict,
                             "cmds": len(items)}, sid=sid)
        except Exception:                                      # noqa: BLE001
            pass
        if verdict == "fail":
            failed = [i["cmd"] for i in items if i["rc"] != 0]
            try:
                from .integrations import notify
                notify.fire(f"❌ 验收未通过 · {sess['title'][:40]}",
                            f"{len(failed)}/{len(items)} 条命令失败："
                            + "; ".join(failed[:3]), event="on_error")
            except Exception:                                  # noqa: BLE001
                pass
            log.warning("turn 验收失败 sid=%s：%s", sid, failed)
        return result

    _CLAIM_DONE_RE = re.compile(
        r"任务完成|全部完成|已完成全部|所有步骤已完成|已全部交付|全部落地|收官")
    _WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit",
                              "Bash"})

    def _claim_noop_check(self, at: ActiveTurn, content: str) -> dict | None:
        """AV-2 完成声明预检（G1 式零 LLM 确定性预检）：自述「完成」但本轮
        零写工具/零产物变更 → claim_noop 标记（T1 幻觉自报/T2 静默失败的
        廉价信号）。只标记不阻塞——呈现徽标与续跑联动消化；宁可漏检不误标
        （高置信短语+无写工具双条件）。"""
        if not content or len(content) < 10:
            return None
        if not self._CLAIM_DONE_RE.search(content[-500:]):
            return None
        tools = {b.get("name") for b in at.blocks if isinstance(b, dict)}
        if tools & self._WRITE_TOOLS:
            return None
        return {"claim_noop": True,
                "note": "自述完成但本轮无任何写操作/产物变更（claim_noop 预检）"}

    @staticmethod
    def _rotation_anchor(spec, sid: str, old_session_id: str, reason: str) -> str:
        """会话轮换的交接 anchor：目标契约置顶（GC-4）+ 磁盘台账指引 +
        旧会话 transcript 尾部摘要（用户最后指令/todos 终态/最后输出）。

        生产教训（虚拟币对冲会话 483 轮实证）：轮换冷启动若只有尾部叙事，
        新会话忠实继承旧会话最后几轮的行为惯性（盯盘叙事原样注入）——目标
        契约（state.json 三字段，agent 按宪法 §2.8 维护）必须先于一切过程
        叙事注入，让「我是谁/为什么在这」先于「我刚才在做什么」。

        执行域路标（2026-10-08 实证）：轮换冷启动恰是模型最没有历史惯性的
        时刻——anchor 只说「去读盘」不说「在哪个域读」，任务第一步物化了
        mcp__sandbox__ 的 bash 在外置容器打转三轮，误诊「内建工具未注入」。
        路标复用宪法 §2.5 同一真源（workspace._exec_env_block）防两处漂移。
        """
        tail = ""
        if old_session_id:
            try:
                tail = spec.session_tail(old_session_id)
            except Exception:  # noqa: BLE001 — anchor 组装永不抛
                log.exception("session_tail 提取失败 engine=%s", spec.name)
        parts = [f"（上一 {spec.name} 会话已轮换（{reason}）。"]
        try:
            from .scheduler import read_goal_state
            gc = read_goal_state(sid)
        except Exception:  # noqa: BLE001 — 契约读取永不抛
            gc = {}
        if gc.get("goal"):
            lines = ["【任务目标（对账基准，先于一切过程叙事）】",
                     f"目标：{gc['goal']}"]
            if gc.get("success_criteria"):
                lines.append(f"成功判据：{gc['success_criteria']}")
            if gc.get("falsified_routes"):
                lines.append("已证伪路线（禁止重走）：")
                lines += [f"- {x}" for x in gc["falsified_routes"]]
            parts.append("\n".join(lines))
        if tail:
            parts.append(f"旧会话收尾时的状态（过程叙事，仅为背景）：\n{tail}")
        try:
            parts.append("执行域路标（操作本会话文件前必读）：\n"
                         + ws_mod._exec_env_block())
        except Exception:  # noqa: BLE001 — anchor 组装永不抛
            log.exception("执行域路标渲染失败（anchor 降级为纯台账指引）")
        parts.append("请先读工作区 PROGRESS.md、state.json 与 notes/ 续作当前"
                     "请求，不要重做已完成步骤；但续作前先对账：PROGRESS.md 是"
                     "过程记录不是目标本身——过程与目标脱节时以目标为准重新"
                     "规划，已证伪的路线（state.json falsified_routes）不再重走。")
        return "\n\n".join(parts)

    # 平台投递的「用户」消息前缀（自动续跑/插话转发/审批码注回）——取任务原文
    # 给续跑判定器时排除：它们不是用户当前任务
    _PLATFORM_USER_PREFIXES = ("【自动续跑", "（运行中插话", "【平台通知")

    def _last_user_task(self, c, sid: str) -> tuple[int, str]:
        """最近一条真人用户消息（id, 文本）——续跑判定器读的「当前任务」。"""
        for m in reversed(db_mod.list_messages_tail(c, sid, 20)):
            if m["role"] != "user":
                continue
            text = m["content"] or ""
            if text.startswith(self._PLATFORM_USER_PREFIXES):
                continue
            return int(m["id"]), text
        return 0, ""

    @staticmethod
    def _verify_note(verify: dict | None) -> str:
        """平台验收结果 → 给判定器的一句话。"""
        if not verify:
            return "无"
        if verify.get("verdict") == "fail":
            fails = [i["cmd"] for i in verify.get("items", []) if i.get("rc") != 0]
            total = len(verify.get("items", [])) or 1
            return f"未通过（{len(fails)}/{total} 条命令失败：{' ; '.join(fails[:2])}）"
        if verify.get("claim_noop"):
            return "自述完成但预检未发现任何产物变更（claim_noop）"
        return "通过"

    @staticmethod
    def _verify_prefix(verify: dict | None) -> str:
        """AV 联动：上轮验收失败/空转完成声明 → 续跑指令先带修复要求
        （防「验收失败但续跑照旧推进」的虚假完成循环）。"""
        if verify and verify.get("verdict") == "fail":
            fails = [i["cmd"] for i in verify.get("items", [])
                     if i.get("rc") != 0]
            total = len(verify.get("items", [])) or 1
            return (f"⚠️ 上一轮平台验收未通过（{len(fails)}/{total} 条命令失败："
                    + "; ".join(fails[:2]) + "）。先修复验收再推进。\n")
        if verify and verify.get("claim_noop"):
            return ("⚠️ 上一轮自述完成但预检未发现任何产物变更（claim_noop）。"
                    "先核实交付物真实存在与内容质量，再继续推进。\n")
        return ""

    async def _maybe_auto_continue(self, sid: str, at: ActiveTurn,
                                   verify: dict | None = None,
                                   content: str = "") -> None:
        """自动续跑（rev18 开关；v0.7.88 判定主体换轻量模型）：turn done 后由
        小模型读本轮回复判断「agent 是否应当自行继续」，判继续才投续跑消息。

        旧形式（清单规则循环：todos 未完成项>0 就续 / 用户连催「继续」≥2 次
        接管）的两个病：模型把清单全标 completed 后任务没完也断；清单挂着未
        完成项时，哪怕回复在等用户确认/批准也照续——每轮一句「继续执行任务
        清单」直到上限。现在清单未完成项只是交给判定器的证据之一。

        硬护栏只有**否决权**：开关关 / 连续计数达 AUTO_CONT_MAX / 回复为空 /
        判定模型未配置、超时、输出不合规 / 判定期间用户已手动发消息（接管）
        ——一律停（宁可让用户说「继续」，不让平台烧钱空转）。计数
        kv autocont:{sid}；手动发消息清零重新计（post_message）。
        上下文轮换场景兼容同旧：rotate 已把 claude_session_id 换新 +
        pending_anchor 暂存，续跑消息落在新引擎 session 并注入 anchor 摘要。
        """
        from .integrations import autocont
        with db_mod.conn() as c:
            sess = db_mod.get_session(c, sid)
            if not sess or not sess["auto_continue"]:
                return
            n = int(db_mod.kv_get(c, f"autocont:{sid}") or 0)
            if n >= AUTO_CONT_MAX:
                log.info("自动续跑达上限 %s 次，停（sid=%s；手动发消息清零重新计）",
                         AUTO_CONT_MAX, sid)
                return
            todos = list(at.todos)
            if not todos:            # 跨 turn：回落持久快照（_todos_persist 维护）
                raw = db_mod.kv_get(c, f"todos:{sid}")
                if raw:
                    try:
                        todos = json.loads(raw)
                    except ValueError:
                        todos = []
            last_uid, task = self._last_user_task(c, sid)
            prev_raw = db_mod.kv_get(c, f"autocont_prev:{sid}") or ""
        prev_reply = ""
        if prev_raw:
            try:
                prev_reply = str(json.loads(prev_raw).get("reply") or "")
            except ValueError:
                prev_reply = ""
        if not (content or "").strip():
            return                   # 空回复轮（纯工具/值守）：没有可判定的文本
        if autocont.is_verbatim_repeat(content, prev_reply):
            # 确定性护栏（零模型成本）：续跑后 agent 原样重发上一轮回复=零进展。
            # 端到端实证（2026-12-07）：fake 引擎每轮同一句，模型第 2 轮仍判
            # 「剩余未完成需继续」、第 3 轮才认出重复——逐字相同不必花这次调用
            log.info("自动续跑判定：停（sid=%s，本轮回复与上一轮续跑后逐字相同=无进展）", sid)
            return
        pending = [str(t.get("subject", "?")) for t in todos
                   if str(t.get("status")) not in ("completed", "cancelled")]
        verdict = await autocont.judge(
            task=task, reply=content, pending=pending,
            verify_note=self._verify_note(verify), n=n, max_n=AUTO_CONT_MAX,
            prev_reply=prev_reply)        # 上一轮续跑后的回复：判「重复=无进展」
        if not verdict.cont:
            log.info("自动续跑判定：停（sid=%s，已续 %s/%s）%s", sid, n,
                     AUTO_CONT_MAX, verdict.reason)
            return
        with db_mod.conn() as c:
            uid_now, _ = self._last_user_task(c, sid)
            if uid_now != last_uid:
                log.info("自动续跑判定期间用户已发消息，用户接管不续（sid=%s）", sid)
                return
            n = int(db_mod.kv_get(c, f"autocont:{sid}") or 0)   # 期间可能被清零
            if n >= AUTO_CONT_MAX:
                return
            db_mod.kv_set(c, f"autocont:{sid}", str(n + 1))
            # 本轮回复留给下一次判定对比（重复同样的计划/盘点而无新产出=停）
            db_mod.kv_set(c, f"autocont_prev:{sid}", json.dumps(
                {"reply": content[-1200:]}, ensure_ascii=False))
        log.info("自动续跑 %s/%s（sid=%s）判定：%s", n + 1, AUTO_CONT_MAX, sid,
                 verdict.reason)
        reason = f"（判定：{verdict.reason}）" if verdict.reason else ""
        await self.submit(
            sid, f"{self._verify_prefix(verify)}"
                 f"【自动续跑 {n + 1}/{AUTO_CONT_MAX}】{reason}{verdict.next}")

    async def _finish(self, sid: str, tid: int, at: ActiveTurn, sess, res, anchor: str) -> None:
        at.closing = True     # 三轮修：收尾中拒新 steer（见 steer_if_running）
        status = "done"
        if res.stopped:
            status = "stopped"
        elif not res.ok:
            status = "error"

        # ---- resume 快速失败：CLI 秒拒（会话不存在）→ 计数；连败 ≥2 轮换新会话重试
        was_resume = bool(sess["session_fresh"] == 0)
        engine_name = sess["engine"] or "claude"
        spec = engines_mod.resolve(engine_name)
        if status == "error" and _is_fast_fail(res):
            if was_resume:
                fails = (sess["resume_failures"] or 0) + 1
                if fails < 2:
                    log.warning("turn %s resume 秒拒（%s），原样重试", tid, res.error)
                    with db_mod.conn() as c:
                        db_mod.update_session(c, sid, resume_failures=fails)
                        db_mod.update_turn(c, tid, status="queued", error=res.error)
                    await asyncio.sleep(1)
                    await self._run_turn(sid, tid)
                    return
                log.warning("turn %s resume 连败 %d 次，轮换新 %s 会话重试",
                            tid, fails, spec.name)
                old_sid = sess["claude_session_id"] or ""   # 换新 id 前留档
                with db_mod.conn() as c:
                    db_mod.update_session(c, sid, claude_session_id=spec.new_session_id(),
                                          session_fresh=1, resume_failures=0)
                    db_mod.update_turn(c, tid, status="queued", error=res.error)
                self.publish(sid, "session_rotated",
                             {"turn_id": tid, "reason": "resume_rejected"}, tid)
                await asyncio.sleep(1)
                await self._run_turn(
                    sid, tid,
                    _anchor=self._rotation_anchor(spec, sid, old_sid,
                                                  "resume_rejected"))
                return
            # fresh（--session-id）也秒拒。特例「already in use」：transcript 已存在
            # （上轮 interrupted/被杀，未及翻 resume 位）→ 原 id 转 resume 重试，上下文
            # 无损；若 resume 仍秒拒则走上面 was_resume 分支的计数/轮换，天然有界。
            # 其余秒拒（CLI/环境问题）不轮换直接报错
            if res.error and spec.is_in_use_error(res.error):
                log.warning("turn %s fresh 秒拒但 transcript 已存在，转 resume 重试", tid)
                with db_mod.conn() as c:
                    db_mod.update_session(c, sid, session_fresh=0)
                    db_mod.update_turn(c, tid, status="queued", error=res.error)
                await asyncio.sleep(1)
                await self._run_turn(sid, tid)
                return
            log.error("turn %s fresh 会话秒拒：%s", tid, res.error)
        # fast-fail（秒拒）时引擎会话从未真正建立：fresh 保持原值，不刷成 0
        fast_failed = _is_fast_fail(res)

        # ---- AV 验收 gate（先于终态落库——「turn 终态=验收完成」硬语义：
        # 轮询/UI/续跑看到 done 时验收结果必已就位，无竞态窗口）：done 且
        # 非 fast-fail——有 verify_cmd 跑平台验收（客观裁决），无配置时做
        # 完成声明预检（零成本 claim_noop 标记）。结果随终态一起落库+SSE。
        verify_result: dict | None = None
        if status == "done" and not fast_failed:
            try:
                verify_result = await self._run_verify(sid, sess)
                if verify_result is None:
                    _txt = "\n\n".join(t for t in at.texts if t.strip())
                    verify_result = self._claim_noop_check(at, _txt)
            except Exception:                              # noqa: BLE001 — 不炸收尾
                log.exception("验收 gate 异常 sid=%s", sid)

        # ---- assistant 消息落库（幂等护栏：_finish 中途死 + 收养重放会双跑，
        # 已有该 turn 的 assistant 消息则跳过——重放路径 at 已重建全部内容）
        with db_mod.conn() as c:
            exists = c.execute(
                "SELECT id FROM messages WHERE session_id=? AND turn_id=? AND role='assistant'",
                (sid, tid)).fetchone()
        # 未消费插话（落在最后一轮之后）稍后按原话转发为排队消息——先把它们
        # 的插话卡从本轮 blocks 摘掉并广播 steer_retracted：否则同一句话出现
        # 两次（本轮插话卡 + 队列里的「转发处理」气泡），2026-12-04 生产报障
        # 「重复回显」的第二根因。error/stopped 不转发（下方仅 done 回队），
        # 卡片保留作为唯一痕迹。
        missed = self._detach_missed_steers(sid, tid, at) if status == "done" else []
        content = "\n\n".join(t for t in at.texts if t.strip())
        # 报错 turn 兜底回显：引擎零输出即死（429 秒拒/引擎内部错）时若无占位
        # 消息，消息流会停在 user 消息上，UI 重拉与巡检 agent 都看不到失败原因
        if status == "error":
            detail = (res.error or "").strip()
            err = (f"⚠️ **turn 报错退出**（exit={res.exit_code}）"
                   + (f"：\n\n```\n{detail[:1500]}\n```" if detail else "：无错误详情。"))
            content = f"{content}\n\n---\n{err}" if content else err
        if (content or at.blocks) and not exists:
            with db_mod.conn() as c:
                db_mod.add_message(c, session_id=sid, turn_id=tid, role="assistant",
                                   content=content or "（无文本输出）",
                                   blocks_json=json.dumps(at.blocks, ensure_ascii=False),
                                   **({"memory_hits_json": json.dumps(
                                       at.memory_hits, ensure_ascii=False)}
                                      if at.memory_hits else {}))

        # ---- turn / session 记账（verify_json 随终态同一 UPDATE 落库——
        # 「turn 终态=验收完成」原子语义）
        usage = res.usage or {}
        with db_mod.conn() as c:
            db_mod.update_turn(
                c, tid, status=status, exit_code=res.exit_code,
                duration_s=round(res.duration_s, 1), cost_usd=res.cost_usd,
                usage_json=json.dumps(usage, ensure_ascii=False) if usage else None,
                models_json=json.dumps(res.model_usage, ensure_ascii=False) if res.model_usage else None,
                num_turns=res.num_turns, error=res.error,
                log_out=res.log_out, log_err=res.log_err, finished_at=iso(),
                **({"verify_json": json.dumps(verify_result, ensure_ascii=False)}
                   if verify_result is not None else {}))
            # session 累计（四类数值 token 键；非数值键不 merge）
            try:
                prev = json.loads(sess["usage_json"]) if sess["usage_json"] else {}
            except (TypeError, json.JSONDecodeError):
                prev = {}
            merged = {k: (prev.get(k) or 0) + (usage.get(k) or 0)
                      for k in db_mod.NUMERIC_USAGE_KEYS}
            db_mod.update_session(
                c, sid, cost_usd=(sess["cost_usd"] or 0) + (res.cost_usd or 0),
                usage_json=json.dumps(merged, ensure_ascii=False), resume_failures=0,
                **({} if fast_failed else {"session_fresh": 0,
                                           "claude_session_id": res.session_id or sess["claude_session_id"]}))
            # 任务列表批：子任务完成→父项目 updated_at 跟随（项目组按完成
            # 序落位，最近完成的排最上，不再回落创建序）
            if sess["project_id"]:
                db_mod.update_project(c, sess["project_id"])

        # ---- 反问闭环（GC-3）：【等待用户裁决】行首标记 → 暂停本会话定时
        # 唤醒+推送，用户回话自动恢复（resume_await_jobs）。只在正常完成轮
        # 检测（error 轮的 content 是错误占位，无裁决语义）。
        if status == "done" and content:
            try:
                from .scheduler import check_await_gate
                check_await_gate(sid, content)
            except Exception:                          # noqa: BLE001 — 不炸收尾
                log.exception("await 门检测异常")

        # ---- 值守轮平台兜底（DORMANT）：定时唤醒轮连续极短回复 → 达限自动
        # 暂停+推送（GC-2 是软指令，深惯性下 agent 会无视——平台确定性兜底；
        # content 为空的纯零输出轮按值守计，不适用上面的 and content 门）
        if status == "done":
            try:
                from .scheduler import check_dormant_gate
                check_dormant_gate(sid, tid, content or "")
            except Exception:                          # noqa: BLE001 — 不炸收尾
                log.exception("dormant 门检测异常")

        # ---- 规划模式收割（rev22）：plan 轮 done → 解析 ```plan JSON 块落
        # kv plan:{sid} + SSE plan 事件（前端计划卡）。无块（模型未守约）也
        # 落 fallback 卡（raw 摘要）——宁可见不可静默丢。
        if status == "done":
            try:
                self._maybe_harvest_plan(sid, tid, content or "")
            except Exception:                          # noqa: BLE001 — 不炸收尾
                log.exception("plan 收割异常")

        # ---- 轮换启发式（token 基；订阅计量可能为 0）
        rotate_reason = ""
        if status == "done":
            from . import profile as profile_mod
            prof = profile_mod.get(sess["profile"])
            thr = prof.rotate_input_tokens
            if thr and (usage.get("input_tokens") or 0) > thr:
                # 轮换不再纯冷启动：旧会话 transcript 尾部摘要暂存 pending_anchor
                # （turn 已收尾，transcript 完整），下一 turn 注入 prompt 后即清
                old_sid = res.session_id or sess["claude_session_id"] or ""
                with db_mod.conn() as c:
                    db_mod.update_session(
                        c, sid, claude_session_id=spec.new_session_id(),
                        session_fresh=1,
                        pending_anchor=self._rotation_anchor(spec, sid, old_sid,
                                                            "context_inflation"))
                rotate_reason = "context_inflation"

        # ---- SSE 终态事件
        payload = {"turn_id": tid, "status": status,
                   "duration_s": round(res.duration_s, 1),
                   "cost_usd": res.cost_usd, "usage": usage,
                   "num_turns": res.num_turns}
        if verify_result is not None:
            payload["verify"] = verify_result
        if status == "stopped":
            self._emit(at, sid, "turn_stopped", payload)
        elif status == "error":
            payload["error"] = res.error
            self._emit(at, sid, "turn_error", payload)
        else:
            self._spotcheck_claims(sid, tid, res)
            self._drain_hook_audit(sid, tid)
            self._emit(at, sid, "turn_done", payload)
        if rotate_reason:
            self._emit(at, sid, "session_rotated", {"turn_id": tid, "reason": rotate_reason})

        # ---- 未消费插话回队列：steer 落在最后一轮 LLM 调用之后（来不及注入）
        # 的，按用户原话转为正常排队消息——插话不丢话，等同「更快进队列」
        if status == "done":
            for text in missed:
                log.info("turn %s 插话未消费，回队列: %s", tid, text[:60])
                try:
                    await self.submit(sid, f"（运行中插话，转发处理）{text}")
                except Exception:
                    log.exception("插话回队列失败 sid=%s", sid)
            # 三轮修（backlog 清）：turn 终态清 steer 文件——原从不清理：
            # 文件跨 turn 无限累积，且条目无人再消费（新引擎进程 offset=
            # 文件大小，旧行永不读）
            try:
                (ws_mod.ws_of(sid) / f".steer.{sid}.jsonl").unlink(
                    missing_ok=True)
            except Exception:                              # noqa: BLE001
                log.info("steer 文件清理失败（无碍）sid=%s", sid)

            # ---- 自动续跑（rev18 开关；v0.7.88 轻量模型判定）：turn done 后
            # 读本轮回复判断 agent 是否应当自行继续，判继续才投「继续」。
            # 只对显式开启的会话生效（sessions.auto_continue，默认关）；
            # 连续续跑计数（kv autocont:{sid}）达上限即停——用户手动发
            # 消息清零（post_message）。
            # 熔断态 submit 抛 PermissionError 静默停（kill switch 语义优先）。
            try:
                await self._maybe_auto_continue(
                    sid, at, verify=verify_result, content=content or "")
            except Exception:                              # noqa: BLE001
                log.exception("自动续跑判定失败（无碍收尾）sid=%s", sid)

        # ---- 运维通知（fire-and-forget，永不拖垮主流程）
        try:
            from .integrations import notify
            if status == "error":
                notify.fire(f"❌ turn 报错 · {sess['title'][:40]}",
                            f"{(res.error or '')[:200]}", event="on_error")
            elif status == "done":
                notify.fire(f"✅ turn 完成 · {sess['title'][:40]}",
                            f"{round(res.duration_s, 1)}s · ${(res.cost_usd or 0):.3f}",
                            event="on_turn_done")
        except Exception:
            log.exception("通知钩子异常")

        # ---- 产物扫描 + 事件窗口收缩
        try:
            from . import artifacts as art
            art.scan_session(sid)
            # 中文标题/摘要回填（后台非关键路径——失败静默，titlegen 未启用即跳过）
            asyncio.create_task(art.ensure_summaries(sid))
        except Exception:
            log.exception("产物扫描失败 sid=%s", sid)
        await self._publish_files(sid, tid, at)
        # 三轮修：prune 是收尾侧支——失败不得把已 done 的 turn 覆写成
        # error（原异常直穿 _session_worker 兜底 handler：DB 记 done→error、
        # SSE 先 turn_done 后 turn_error，下游按 status 消费的全部误判）
        try:
            with db_mod.conn() as c:
                removed = db_mod.prune_events(c, sid,
                                              CONFIG.run.events_retain_days)
            if removed:
                log.info("事件清理 sid=%s 删除 %d 行（保留 %.1f 天）",
                         sid, removed, CONFIG.run.events_retain_days)
        except Exception:
            log.exception("事件清理失败（不影响终态）sid=%s", sid)

    # ------------------------------------------------------------ 生命周期（daemon 独立重启）
    def requeue(self, sid: str, tid: int) -> None:
        """重启后把遗留 queued turn 重新入队（turn 行已存在，不重建不发事件）。"""
        q = self._queues.get(sid)
        if q is None:
            q = asyncio.Queue()
            self._queues[sid] = q
        q.put_nowait(tid)
        self._ensure_worker(sid)

    def recover_after_restart(self) -> dict:
        """Docker 式重启恢复：幸存 worker 收养续跑，自然跑完的补记账。

        分派（按 session 分组，每 session 只收养最老 running——历史双跑脏
        数据修复，次老直接 interrupted）：
        - running + pid 活（environ 强匹配）→ _adopt_turn 收养
        - running + pid 死 + 输出日志有 result 行 → 重放补记账（零丢失）
        - running + pid 死 + 无 result → interrupted（旧行为，可 --resume 续作）
        - queued → requeue（闸保证不与收养并发）
        返回 {"adopted", "finished", "interrupted", "requeued", "claimed_pids"}。
        """
        out = {"adopted": [], "finished": [], "interrupted": 0, "requeued": [],
               "claimed_pids": set()}
        with db_mod.conn() as c:
            turns = [dict(t) for t in db_mod.active_turns(c)]
        by_sid: dict[str, list[dict]] = {}
        for t in turns:
            by_sid.setdefault(t["session_id"], []).append(t)
        for sid, ts in by_sid.items():
            runnings = sorted((t for t in ts if t["status"] == "running"),
                              key=lambda t: t["id"])
            for i, t in enumerate(runnings):
                if i > 0:   # 同 session 多 running 是历史脏数据：只收养最老的
                    with db_mod.conn() as c:
                        db_mod.update_turn(c, t["id"], status="interrupted",
                                           error="server_restart_dup", finished_at=iso())
                    out["interrupted"] += 1
                    continue
                pid = t["pid"]
                log_out = t["log_out"]
                if pid and log_out and Path(log_out).exists() \
                        and pid_alive_for_turn(pid, t["id"]):
                    out["adopted"].append(t["id"])
                    out["claimed_pids"].add(pid)
                    asyncio.create_task(self._adopt_turn(sid, t["id"]))
                else:
                    # pid 已死：日志里有 result 行 = 停机期间自然跑完 → 补记账
                    if self._has_result_line(log_out):
                        out["finished"].append(t["id"])
                        asyncio.create_task(self._replay_and_finish_async(sid, t))
                    else:
                        with db_mod.conn() as c:
                            db_mod.update_turn(c, t["id"], status="interrupted",
                                               error="server_restart", finished_at=iso())
                        out["interrupted"] += 1
                        # 半程内容抢救（fire-and-forget）：turn 保持 interrupted，
                        # 但停机前已产出的 assistant 内容从输出日志补进 messages
                        asyncio.create_task(self._salvage_interrupted(sid, t))
            for t in ts:
                if t["status"] == "queued":
                    self.requeue(sid, t["id"])
                    out["requeued"].append(t["id"])
        if out["adopted"] or out["finished"]:
            log.info("重启恢复：收养 %s、补记账 %s、interrupted %d、requeue %s",
                     out["adopted"], out["finished"], out["interrupted"], out["requeued"])
        elif out["interrupted"] or out["requeued"]:
            log.info("重启恢复：interrupted %d、requeue %s",
                     out["interrupted"], out["requeued"])
        return out

    @staticmethod
    def _has_result_line(path: str | None) -> bool:
        """输出日志尾部是否有 result 行（result 是最后一个事件，尾扫可靠）。"""
        if not path or not Path(path).exists():
            return False
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 262144))
                tail_txt = f.read().decode("utf-8", errors="replace")
        except OSError:
            return False
        return "\"type\": \"result\"" in tail_txt or "\"type\":\"result\"" in tail_txt

    async def _salvage_interrupted(self, sid: str, turn: dict) -> None:
        """中断 turn 的半程内容补记账：静默重放输出日志重建 at，把停机前
        已产出的 assistant 内容（文本/工具块）写入 messages——不补记账时
        消息流从 user 直接跳到中断，续作与回放都看不到断点前发生了什么。

        turn 保持 interrupted；不注册 active（进程已死，注册会让 steer
        误判运行中吞掉插话）。幂等：已有该 turn 的 assistant 消息则跳过。
        """
        from .claude_runner import LogTail, _Sink
        log_out = turn["log_out"]
        if not log_out or not Path(log_out).exists():
            return
        spec = engines_mod.resolve(turn["engine"] or "claude")
        tid = turn["id"]
        at = ActiveTurn(turn_id=tid, session_id=sid, stop=StopHandle(),
                        started_at=time.time(), quiet=True)
        # 三轮修（backlog 清）：steer 文件行先灌进 at.steers——下方输出日志
        # 重放时 transcript 的 steer 事件经 _consume 把已注入的标 consumed，
        # 剩下的就是「重启时未送达」的插话，尾部回队（原 salvage 不读 steer
        # 文件：用户插话彻底丢失无提示；且新引擎进程 offset=文件大小=残留
        # 行永不消费）
        steer_path = ws_mod.ws_of(sid) / f".steer.{sid}.jsonl"
        try:
            for ln in steer_path.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                import json as _json
                try:
                    d = _json.loads(ln)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("text"):
                    at.steers.append({"text": str(d["text"]),
                                      "consumed": False})
        except OSError:
            pass
        try:
            with db_mod.conn() as c:
                sess = db_mod.get_session(c, sid)
            if sess is None:
                return

            async def on_event(ev: dict) -> None:
                await self._consume(sid, tid, at, ev)

            sink = _Sink(spec.adapter(), on_event)
            tail = LogTail(Path(log_out))
            try:
                while True:
                    lines = tail.poll()
                    if not lines:
                        break
                    for raw in lines:
                        await sink.feed_raw(raw)
            finally:
                tail.close()
            # 未消费插话回队（与 _finish 的 missed-steer 同款语义；插话卡同步
            # 摘除，防「插话卡 + 转发气泡」同文两现）
            for text in self._detach_missed_steers(sid, tid, at):
                log.info("中断 turn %s 插话未送达，回队列: %s", tid, text[:60])
                try:
                    await self.submit(sid, f"（运行中插话，转发处理）{text}")
                except Exception:                          # noqa: BLE001
                    log.exception("中断插话回队失败 sid=%s", sid)
            try:
                steer_path.unlink(missing_ok=True)     # 回队完成清文件
            except OSError:
                pass
            content = "\n\n".join(t for t in at.texts if t.strip())
            if not (content or at.blocks):
                return
            prefix = "⚠️ （服务重启中断——以下为停机前已产出的部分内容，任务未完成）"
            content = f"{prefix}\n\n{content}" if content else prefix
            with db_mod.conn() as c:
                exists = c.execute(
                    "SELECT id FROM messages WHERE session_id=? AND turn_id=? "
                    "AND role='assistant'", (sid, tid)).fetchone()
                if not exists:
                    db_mod.add_message(c, session_id=sid, turn_id=tid,
                                       role="assistant", content=content,
                                       blocks_json=json.dumps(at.blocks,
                                                              ensure_ascii=False))
            self.publish(sid, "interrupted_salvaged",
                         {"turn_id": tid, "chars": len(content)}, tid)
        except Exception:  # noqa: BLE001 — 补记账是尽力而为
            log.exception("中断补记账失败 sid=%s turn=%s", sid, tid)

    async def _replay_and_finish_async(self, sid: str, turn: dict) -> bool:
        """pid 已死但日志完整的 turn：静默重放重建状态 → 正常 _finish 补记账
        （daemon 停机期间自然跑完的，记账零丢失）。"""
        from .claude_runner import LogTail, _Sink
        log_out = turn["log_out"]
        if not log_out or not Path(log_out).exists():
            return False
        spec = engines_mod.resolve(turn["engine"] or "claude")
        tid = turn["id"]
        at = ActiveTurn(turn_id=tid, session_id=sid, stop=StopHandle(),
                        started_at=time.time(), quiet=True)
        self.active[tid] = at
        try:
            with db_mod.conn() as c:
                sess = db_mod.get_session(c, sid)
            if sess is None:
                return False

            async def on_event(ev: dict) -> None:
                await self._consume(sid, tid, at, ev)

            sink = _Sink(spec.adapter(), on_event)
            tail = LogTail(Path(log_out))
            try:
                while True:
                    lines = tail.poll()
                    if not lines:
                        break
                    for raw in lines:
                        await sink.feed_raw(raw)
                if not sink.has_result:
                    return False
                started = turn["started_at"]
                t0 = _parse_ts(started)
                res = sink.build_result(
                    ok=True, exit_code=None, duration_s=max(0.0, time.time() - t0),
                    session_id=sink.meta.get("session_id") or "",
                    log_out=log_out, log_err=turn["log_err"] or "")
            finally:
                tail.close()
            await self._finish(sid, tid, at, sess, res, anchor="")
            return True
        finally:
            at.quiet = False
            self.active.pop(tid, None)

    async def _adopt_turn(self, sid: str, tid: int) -> None:
        """收养幸存 turn：闸住同 session 新 turn → 静默重放 → 直播监督 → 正常收尾。"""
        from .claude_runner import AdoptCall, supervise_adopted
        loop = asyncio.get_running_loop()
        gate = loop.create_future()
        self._adopt_gates[sid] = gate
        at: ActiveTurn | None = None
        try:
            with db_mod.conn() as c:
                sess = db_mod.get_session(c, sid)
                turn = db_mod.get_turn(c, tid)
            if sess is None or turn is None or not turn["pid"]:
                raise RuntimeError(f"adopt 上下文缺失 turn={tid}")
            from . import profile as profile_mod
            prof = profile_mod.get(sess["profile"])
            t0 = _parse_ts(turn["started_at"])
            at = ActiveTurn(turn_id=tid, session_id=sid, stop=StopHandle(),
                            started_at=t0, quiet=True)
            self.active[tid] = at

            async def on_event(ev: dict) -> None:
                await self._consume(sid, tid, at, ev)

            def on_replayed() -> None:
                at.quiet = False       # 静默重放完成：后续 tail 增量恢复直播

            acall = AdoptCall(
                turn_id=tid, pid=turn["pid"], engine=turn["engine"] or "claude",
                session_id=turn["claude_session_id"] or "",
                out_log=Path(turn["log_out"]), err_log=Path(turn["log_err"] or "/dev/null"),
                started_at=t0, timeout_s=prof.timeout_s,
                stall_timeout_s=prof.stall_timeout_s,
                on_event=on_event, on_replayed=on_replayed)
            log.info("收养幸存 turn=%s pid=%s engine=%s", tid, turn["pid"], acall.engine)
            res = await supervise_adopted(acall, at.stop)
            await self._finish(sid, tid, at, sess, res, anchor="")
        except Exception as e:
            log.exception("收养 turn=%s 失败", tid)
            try:
                with db_mod.conn() as c:
                    db_mod.update_turn(c, tid, status="error",
                                       error=f"adopt_failed: {e!r}", finished_at=iso())
                if sid:
                    self.publish(sid, "turn_error",
                                 {"turn_id": tid, "status": "error",
                                  "error": f"adopt_failed: {e!r}"}, tid)
            except Exception:  # noqa: BLE001
                pass
        finally:
            if at is not None:
                at.quiet = False
            self.active.pop(tid, None)
            self._adopt_gates.pop(sid, None)
            if not gate.done():
                gate.set_result(None)


ENGINE = Engine()
