"""自动续跑判定器（v0.7.88）：turn done 后由轻量模型读回复判断是否继续——
输出解析的宽松与保守边界、模型不可用/失败即停、提示词拼装。"""
from __future__ import annotations

import pytest

from loadn_webui.integrations import autocont, titlegen


@pytest.fixture()
def chatty(monkeypatch):
    """通道可用 + chat 可替换；install(返回值或异常)。"""
    monkeypatch.setattr(titlegen, "available", lambda: True)
    calls: list[dict] = []

    def install(raw: str | Exception):
        async def _chat(system, user, **kw):
            calls.append({"system": system, "user": user, **kw})
            if isinstance(raw, Exception):
                raise raw
            return raw
        monkeypatch.setattr(titlegen, "chat", _chat)
    return install, calls


def test_parse_standard_and_wrapped():
    v = autocont.parse('{"continue": true, "reason": "只完成第一部分", "next": "继续写第二节"}')
    assert (v.cont, v.reason, v.next) == (True, "只完成第一部分", "继续写第二节")
    v = autocont.parse('好的，判断如下：\n```json\n{"continue": false, "reason": "已给最终结论", "next": ""}\n```\n以上。')
    assert v.cont is False and v.reason == "已给最终结论" and v.next == ""
    v = autocont.parse('{"continue": "false", "reason": "在等用户确认"}')
    assert v.cont is False
    v = autocont.parse('{"reason": "中间步骤收尾", "next": "跑完剩余用例"}')   # 缺 continue
    assert v.cont is False


def test_parse_continue_true_variants_and_fallback_next():
    assert autocont.parse('{"continue": "true", "next": "x"}').cont is False   # 字符串 true 不可信
    assert autocont.parse('{"continue": true}').cont is True
    assert autocont.parse('{"continue": true}').next == autocont.FALLBACK_NEXT
    long_reason, long_next = "理" * 200, "干" * 500 + "\\n换行"   # JSON 转义换行
    v = autocont.parse(f'{{"continue": true, "reason": "{long_reason}", "next": "{long_next}"}}')
    assert len(v.reason) == 60 and len(v.next) == 160 and "\n" not in v.next
    # 裸文本（无 JSON）：只有明确的 continue: true 才算继续
    assert autocont.parse("continue: true, 先做完剩下的").cont is True
    assert autocont.parse("我觉得应该继续").cont is False
    assert autocont.parse("").cont is False


def test_build_prompt_sections():
    p = autocont.build_prompt(task="写报告", reply="第一部分完成" + "。" * 9000,
                              pending=["第二节", "第三节"],
                              verify_note="未通过（1/2 条命令失败：pytest）", n=2, max_n=25)
    assert "【用户当前任务】\n写报告" in p
    assert "【已连续自动续跑次数】2 / 25" in p
    assert "「第二节」、「第三节」" in p
    assert "pytest" in p
    assert p.count("。") == 6000                        # 回复只取尾部 6000 字
    bare = autocont.build_prompt(task="", reply="x", pending=[], verify_note="", n=0, max_n=25)
    assert "（无清单）" in bare and "【用户当前任务】\n（无）" in bare and "【平台验收】无" in bare


async def test_judge_unavailable_stops(monkeypatch):
    monkeypatch.setattr(titlegen, "available", lambda: False)
    called: list[int] = []
    monkeypatch.setattr(titlegen, "chat", lambda *a, **k: called.append(1))
    v = await autocont.judge(task="t", reply="r", pending=[], verify_note="", n=0, max_n=25)
    assert v.cont is False and "未配置" in v.reason and not called


async def test_judge_passes_prompt_and_params(chatty):
    install, calls = chatty
    install('{"continue": true, "reason": "以「接下来将」收尾", "next": "完成第三节并给出结论"}')
    v = await autocont.judge(task="写报告", reply="第二节完成，接下来将写第三节", pending=["第三节"],
                             verify_note="无", n=1, max_n=25)
    assert v.cont is True and v.next == "完成第三节并给出结论"
    c = calls[0]
    assert c["max_tokens"] == 200 and c["timeout"] == autocont.TIMEOUT_S and c["temperature"] == 0.1
    assert "续跑判定器" in c["system"] and "接下来将写第三节" in c["user"] and "1 / 25" in c["user"]
    assert "上一轮自动续跑" not in c["user"]                      # 首轮无上一轮回复
    install('{"continue": false, "reason": "与上一轮相同"}')
    await autocont.judge(task="t", reply="重复的计划", pending=[], verify_note="", n=3, max_n=25,
                         prev_reply="重复的计划")
    assert "上一轮自动续跑后助手的回复" in calls[-1]["user"] and "重复的计划" in calls[-1]["user"]


async def test_judge_failure_or_garbage_stops(chatty):
    install, _calls = chatty
    install(RuntimeError("boom"))
    v = await autocont.judge(task="t", reply="r", pending=[], verify_note="", n=0, max_n=25)
    assert v.cont is False and "调用失败" in v.reason
    install("模型跑题了，没有给出判断")
    v = await autocont.judge(task="t", reply="r", pending=[], verify_note="", n=0, max_n=25)
    assert v.cont is False and "不合规" in v.reason
    install('{"continue": false, "reason": "在等用户选择方案"}')
    v = await autocont.judge(task="t", reply="r", pending=[], verify_note="", n=0, max_n=25)
    assert v.cont is False and v.reason == "在等用户选择方案"


def test_titlegen_available_reflects_config(monkeypatch):
    from loadn_webui.config import CONFIG
    for k, val in (("enabled", True), ("api_base", "https://x/api/v3"), ("model", "m"),
                   ("api_key", "")):
        monkeypatch.setattr(CONFIG.titlegen, k, val, raising=False)
    assert titlegen.available() is False
    monkeypatch.setattr(CONFIG.titlegen, "api_key", "k", raising=False)
    assert titlegen.available() is True
