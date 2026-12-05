"""辅助演讲的纯逻辑：指令解析 + 时间/进度提醒。

这一层刻意不依赖 Qt / 引擎，所以测试里全是普通数据 + 显式时间戳，
不 sleep、不碰 COM。
"""
from __future__ import annotations

import pytest

from core import assist


DECK = {"slide_count": 10, "slides": [{"index": i} for i in range(1, 11)]}


def _session(**kw) -> assist.Session:
    return assist.Session(DECK, None, started_at=1000.0, **kw)


# ---------------------------------------------------------------- 指令解析
@pytest.mark.parametrize(
    "text,kind,seconds",
    [
        ("本次演讲只有5分钟", "budget", 300),
        ("只有五分钟", "budget", 300),
        ("限时 10 分钟", "budget", 600),
        ("一共半小时", "budget", 1800),
        ("给我二十分钟", "budget", 1200),
        ("只剩3分钟", "remaining", 180),
        ("还有 90 秒", "remaining", 90),
    ],
)
def test_parse_time_instructions(text, kind, seconds):
    ins = assist.parse_instruction(text)
    assert ins is not None, text
    assert ins.kind == kind
    assert ins.seconds == pytest.approx(seconds, rel=0.01)


def test_parse_cancel():
    for text in ("不限时", "取消限时", "不用计时", "随便讲"):
        ins = assist.parse_instruction(text)
        assert ins is not None and ins.kind == "cancel"


def test_parse_per_page_pace():
    ins = assist.parse_instruction("每页两分钟")
    assert ins is not None and ins.kind == "pace" and ins.seconds == 120


@pytest.mark.parametrize(
    "text",
    [
        "这页的 Q 是什么",            # 普通提问，不能吞
        "这个 1.8% 是怎么算的",
        "第三页有 3 个要点吧",
        "为什么要分渠道看",
        "",
        "帮我讲个笑话",
    ],
)
def test_parse_ignores_normal_questions(text):
    assert assist.parse_instruction(text) is None


def test_parse_rejects_absurd_durations():
    assert assist.parse_instruction("只有 5 秒") is None      # 太短
    assert assist.parse_instruction("限时 20 小时") is None    # 太长


def test_supplement_and_page_commands():
    assert assist.is_supplement_request("补充一下")
    assert assist.is_supplement_request("这页能再补两句吗")
    assert not assist.is_supplement_request("这页的公式是什么意思")
    assert assist.parse_page_command("下一页") == "next"
    assert assist.parse_page_command("上一页") == "prev"
    assert assist.parse_page_command("这个怎么理解") is None


# ---------------------------------------------------------------- 提醒规则（§13.62）
# 用户报过：13 页的片子讲到第 4 页（前面是目录/开场，本来就快），却收到
# 「讲得比计划快，这会儿才到第 4 页」。所以规则改成：
#   讲完的页数 > 一半之前，**不做任何快慢判断**；之后才按时间预期算页数差。
def _deck(n: int) -> dict:
    return {"slide_count": n, "slides": [{"index": i} for i in range(1, n + 1)]}


def test_no_budget_no_time_cue():
    s = _session()
    for t in range(0, 3600, 60):
        assert s.tick(1000.0 + t) is None


def test_no_reminder_at_all_in_first_half():
    """13 页讲到第 4 页：2 分钟翻 3 页属于正常，快慢/时间都不许出声。"""
    s = assist.Session(_deck(13), None, started_at=1000.0)
    s.set_budget(minutes=10, now=1000.0)
    assert s.go_page(4, now=1000.0 + 120) is None
    for t in range(0, 320, 20):           # 含时间过半的 300s
        assert s.tick(1000.0 + t) is None, t


def test_first_half_still_reports_real_deadline():
    """前半段不做判断，但「真的到点」必须说——那是事实，不是快慢。"""
    s = assist.Session(_deck(13), None, started_at=1000.0)
    s.set_budget(seconds=180, now=1000.0)
    s.go_page(3, now=1000.0 + 60)
    assert s.tick(1000.0 + 170) is None            # 还差 10 秒也不预警
    cue = s.tick(1000.0 + 181)
    assert cue and cue.kind == "overtime" and "时间到了" in cue.text


def test_pace_cue_when_behind_after_half():
    """后半段：第 7/10 页、时间已用 90% → 按时间该到第 9 页，落后 2 页才提醒。"""
    s = _session()
    s.set_budget(minutes=10, now=1000.0)
    cue = s.go_page(7, now=1000.0 + 540)
    assert cue is not None and cue.kind == "pace"
    assert "按时间该到第 9 页" in cue.text
    assert "还剩" in cue.text and "页" in cue.text
    assert cue.urgent


def test_pace_cue_when_ahead_after_half():
    s = _session()
    s.set_budget(minutes=10, now=1000.0)
    cue = s.go_page(8, now=1000.0 + 180)           # 3 分钟就到第 8 页：超前 4 页
    assert cue is not None and "挺快" in cue.text
    assert "才" not in cue.text                     # 「这会儿才到第 N 页」这种说法不再出现


def test_pace_cue_respects_cooldown():
    s = _session()
    s.set_budget(minutes=10, now=1000.0)
    assert s.go_page(7, now=1000.0 + 540) is not None
    assert s.go_page(6, now=1000.0 + 545) is None   # 90 秒内不再念（哪怕落后更多）
    assert s.go_page(7, now=1000.0 + 640) is not None


def test_tight_time_only_after_half():
    """剩 1 分钟、还有 4 页：后半段说「后面得快一点」，前半段不出声。"""
    early = _session()
    early.set_budget(seconds=240, now=1000.0)
    early.go_page(3, now=1000.0 + 180)              # 前半段，剩 60 秒
    assert early.tick(1000.0 + 181) is None
    assert early.tick(1000.0 + 241).kind == "overtime"

    late = _session()
    late.set_budget(seconds=240, now=1000.0)
    late.go_page(7, now=1000.0 + 180)               # 后半段，剩 60 秒、4 页
    cue = late.tick(1000.0 + 181)
    assert cue and "还有 4 页" in cue.text and "快一点" in cue.text
    assert cue.urgent


def test_deadline_cue_and_overtime_cap():
    s = _session()
    s.set_budget(minutes=5, now=1000.0)
    s.go_page(10, now=1000.0 + 240)                 # 最后一页，不会触发「时间不够分」
    cue = s.tick(1000.0 + 301)
    assert cue and cue.kind == "overtime" and "时间到了" in cue.text
    assert s.tick(1000.0 + 330) is None             # 刚超时，不重复催
    cue = s.tick(1000.0 + 300 + assist.OVERTIME_EVERY_S + 1)
    assert cue and "已经超了" in cue.text

    fired, t = 2, 1000.0 + 300
    for _ in range(10):
        t += assist.OVERTIME_EVERY_S + 1
        fired += 1 if s.tick(t) else 0
    assert fired == assist.OVERTIME_MAX


def test_overtime_has_urgent_flag():
    s = _session()
    s.set_budget(seconds=60, now=1000.0)
    s.tick(1000.0 + 31)
    cue = s.tick(1000.0 + 61)
    assert cue and cue.kind == "overtime" and cue.urgent


def test_cancel_budget_stops_cues():
    s = _session()
    s.set_budget(minutes=1, now=1000.0)
    s.cancel_budget()
    for t in range(0, 600, 30):
        assert s.tick(1000.0 + t) is None
    assert s.remaining(1000.0 + 100) is None


def test_keep_remaining_keeps_elapsed():
    s = _session()
    # 已经讲了 4 分钟，用户说「只剩 1 分钟」
    assert s.go_page(5, now=1000.0 + 240) is None    # 前半段：不出声
    s.keep_remaining(60, now=1000.0 + 240)
    assert s.budget_s == pytest.approx(300)
    assert s.remaining(1000.0 + 240) == pytest.approx(60)
    assert s.tick(1000.0 + 300) is not None          # 到点了有提醒


def test_expected_page_midway():
    s = _session()
    s.set_budget(minutes=10, now=1000.0)
    assert s.expected_page(1000.0) == 1
    # 一半时间：10 页的理想进度是 5.5 页，取整到 5 就行（±2 页才提醒，差一页无所谓）
    assert s.expected_page(1000.0 + 300) == 5
    assert s.expected_page(1000.0 + 9000) == 10  # 超时也不会越界


def test_go_page_clamps_and_counts_done():
    s = _session()
    s.go_page(4, now=1001.0)
    assert s.page == 4 and s.pages_done == 3
    s.go_page(99, now=1002.0)
    assert s.page == 10
    s.go_page(-5, now=1003.0)
    assert s.page == 1


def test_stats_shape():
    s = _session()
    s.set_budget(minutes=5, now=1000.0)
    st = s.stats(1000.0 + 60)
    assert st["page"] == 1 and st["total"] == 10
    assert st["remaining_s"] == pytest.approx(240)
    assert st["expected_page"] == 3


# ---------------------------------------------------------------- 翻页指令抗 ASR 噪声（§13.57）
# 这些句子来自 2026-11-15 的真实识别日志（logs/app.log）——不是编的。
NEXT_CASES = [
    "下一页",
    "PPT 翻到下一页。",
    "放到下一耶。",          # 实测误识别
    "帮我翻到下一页吧",
    "再翻一页",
    "往下翻",
    "往后翻一页",
    "老板，翻页",
    "next page",
]
PREV_CASES = [
    "上一页",
    "翻回上一页",
    "往前翻",
    "back",
]


def test_page_command_next_survives_asr_errors():
    for text in NEXT_CASES:
        assert assist.parse_page_command(text) == "next", text


def test_page_command_prev_survives_asr_errors():
    for text in PREV_CASES:
        assert assist.parse_page_command(text) == "prev", text


def test_page_question_is_not_a_command():
    for text in ("下一页讲什么", "怎么翻页", "这页的重点是什么", "下一页在哪"):
        assert assist.parse_page_command(text) is None, text


def test_negative_sentence_does_not_flip():
    """「先别翻页」是叫你停，不是叫你翻——反着听会现场翻错页。"""
    for text in ("先别翻页", "不要翻页", "别翻下一页", "不用翻"):
        assert assist.parse_page_command(text) is None, text


def test_declarative_sentence_about_page_is_not_a_command():
    """「下一页是目录」是在描述，不是让你翻——现场翻错页的代价很高。"""
    for text in ("下一页是目录", "这是上一页", "下一页是一张组织架构图"):
        assert assist.parse_page_command(text) is None, text


def test_page_command_rejects_long_sentences():
    """长句里出现「下一页」不算命令（可能是在讨论内容）。"""
    assert assist.parse_page_command(
        "刚才那一页讲完了我们看下一页的内容之前先回顾一下第三页的公式"
    ) is None
