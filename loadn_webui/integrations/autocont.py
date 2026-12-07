"""自动续跑判定（v0.7.88）：turn done 后由轻量模型读「本轮回复」判断任务是否
还需要继续——替代 rev18 的清单规则循环。

旧形式为什么不行：判定主体是 todo 清单（未完成项>0 就续、否则看用户连催
「继续」≥2 次才接管）。模型把清单全标 completed 后任务没完也断；清单挂着
未完成项时，哪怕回复在等用户确认/批准/补充材料也照续——每轮一句「继续执行
任务清单」，直到 25 次上限。用户原话：「形式太 der，应该有一个轻量模型根据
每次回复后的文本自动判断是否需要继续，而不是写一个循环」。

新形式：判定主体=轻量模型（复用 titlegen 的小模型通道），读用户任务、本轮
回复尾部、清单未完成项、平台验收结果、连续续跑次数，输出
{continue, reason, next}。硬护栏只有**否决权**（不是判定主体）：连续上限、
空回复、模型未配置/超时/输出不合规——一律停：宁可让用户说一句「继续」，
不让平台烧钱空转。reason 进续跑消息，用户看得到「为什么继续」。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import titlegen

TIMEOUT_S = 15
_MAX_REPLY_CHARS = 6000       # 回复尾部（结尾最能说明「做完了没」）
_MAX_PREV_CHARS = 1200       # 上一轮回复尾部（判「重复=无进展」用）
_MAX_TASK_CHARS = 1500
FALLBACK_NEXT = "继续推进当前任务直到全部完成后收束输出。"

_SYSTEM = (
    "你是任务平台的「续跑判定器」。给你：用户当前的任务请求、助手这一轮回复的尾部、"
    "（如有）上一轮自动续跑后助手的回复尾部、任务清单的未完成项、平台验收结果、"
    "已连续自动续跑的次数。"
    "只回答一个问题：这一轮结束后，agent 是否应当**自行继续**接着干？\n"
    "判继续（continue=true）：回复明确只完成了一部分（「先到这里」「第一部分完成」「接下来将…」）"
    "且剩余工作是 agent 自己能做的；以中间步骤收尾、没有最终交付或结论；"
    "清单仍有未完成项且回复没有在等用户；平台验收失败或「自述完成但无产物变更」而回复未处理；"
    "只给了计划/盘点而没有开始执行，且清单有未完成项。\n"
    "判停止（continue=false）：已给出最终交付、结论或汇报；在向用户提问或等待确认、批准、选择、补充材料；"
    "用户的请求是问答、寒暄、翻译、解释或一次性小任务，回答已覆盖所问即为完成"
    "（不要因为「还能展开」就判继续）；回复称因权限或外部条件受阻需要用户处理；"
    "本轮回复与上一轮回复基本相同（重复同样的计划/盘点/结论而没有新产出）=无实质进展。\n"
    "拿不准时判停止。\n"
    "只输出一行 JSON，不要解释、不要 markdown 代码块："
    "{\"continue\": true 或 false, \"reason\": \"不超过 40 字的中文理由\", "
    "\"next\": \"continue 为 true 时给 agent 的一句继续指令（中文，指明接着做什么，不超过 120 字）；否则为空字符串\"}"
)


@dataclass(frozen=True)
class Verdict:
    cont: bool
    reason: str
    next: str


def _clip(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n]


def build_prompt(*, task: str, reply: str, pending: list[str], verify_note: str,
                 n: int, max_n: int, prev_reply: str = "") -> str:
    todo = "、".join(f"「{_clip(t, 40)}」" for t in pending[:12]) or "（无清单）"
    more = f" 等 {len(pending)} 项" if len(pending) > 12 else ""
    prev = (f"【上一轮自动续跑后助手的回复（尾部；本轮若与之基本相同=无进展）】\n"
            f"{prev_reply.strip()[-_MAX_PREV_CHARS:]}\n\n" if prev_reply.strip() else "")
    reply_tail = reply.strip()[-_MAX_REPLY_CHARS:]
    return (
        f"【用户当前任务】\n{_clip(task, _MAX_TASK_CHARS) or '（无）'}\n\n"
        f"【已连续自动续跑次数】{n} / {max_n}\n\n"
        f"{prev}"
        f"【任务清单未完成项】{todo}{more}\n\n"
        f"【平台验收】{verify_note or '无'}\n\n"
        f"【助手本轮回复（尾部，最多 {_MAX_REPLY_CHARS} 字）】\n{reply_tail}")


_OBJ_RE = re.compile(r"\{.*\}", re.S)
_BOOL_RE = re.compile(r'"?continue"?\s*[:：]\s*"?(true|false|yes|no)"?', re.I)


def parse(raw: str) -> Verdict:
    """模型输出 → Verdict。宽松解析（```json 包裹/前后闲话）；拿不到明确的
    continue=true 一律视为停（输出不合规=不可信）。"""
    text = (raw or "").strip()
    obj: dict = {}
    m = _OBJ_RE.search(text)
    if m:
        try:
            loaded = json.loads(m.group(0))
            obj = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            obj = {}
    cont = False
    if "continue" in obj:
        cont = obj.get("continue") is True
    else:
        b = _BOOL_RE.search(text)
        cont = bool(b and b.group(1).lower() in ("true", "yes"))
    reason = _clip(str(obj.get("reason") or ""), 60)
    nxt = _clip(str(obj.get("next") or "").replace("\n", " "), 160)
    if cont and not nxt:
        nxt = FALLBACK_NEXT
    return Verdict(bool(cont), reason, nxt if cont else "")


def is_verbatim_repeat(reply: str, prev_reply: str) -> bool:
    """确定性护栏（零模型成本）：本轮回复尾部与上一轮续跑后的回复尾部逐字
    相同=零进展，不必花一次判定调用。换说法的重复仍交给模型判。"""
    return bool(prev_reply.strip()) and reply.strip()[-_MAX_PREV_CHARS:] == prev_reply.strip()


async def judge(*, task: str, reply: str, pending: list[str], verify_note: str,
                n: int, max_n: int, prev_reply: str = "") -> Verdict:
    """轻量模型判定。不抛异常：通道未配置/请求失败/超时/输出不合规 → 停
    （reason 写明原因，调用方记日志）。prev_reply=上一轮续跑后的回复尾部
    （判「重复=无进展」；首轮续跑为空）。"""
    if not titlegen.available():
        return Verdict(False, "判定模型未配置（titlegen.enabled/api_key）", "")
    try:
        raw = await titlegen.chat(_SYSTEM, build_prompt(
            task=task, reply=reply, pending=pending, verify_note=verify_note,
            n=n, max_n=max_n, prev_reply=prev_reply),
            max_tokens=200, timeout=TIMEOUT_S, temperature=0.1)
    except Exception as e:  # noqa: BLE001 —— 判定失败=停，不炸收尾
        return Verdict(False, f"判定模型调用失败：{_clip(str(e), 50)}", "")
    v = parse(raw)
    if not v.cont and "reason" not in (raw or "") and "continue" not in (raw or ""):
        return Verdict(False, f"判定输出不合规：{_clip(raw, 50)}", "")
    return v
