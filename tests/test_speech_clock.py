"""节奏时钟单测：文字时钟保持原样、音频时钟贴着句边界、长度永远对齐。

「长度对齐」是最容易出事的点：`bisect` 拿 schedule 去数已显示字数，
两者长度差一个就会少字或多字。
"""
from __future__ import annotations

from dataclasses import dataclass

from core.speech_clock import AudioClock, SilentClock, TextClock


@dataclass
class SentenceStub:
    """audio 边界的轻量替身；不引 infra.tts，保持纯逻辑测试。"""

    text: str
    start_ms: int
    end_ms: int


def test_text_clock_matches_legacy_algorithm():
    """默认时钟必须和加语音之前逐值一致（关掉语音 = 行为不变）。"""
    text = "这一页讲转化率，Q3 是 2.1%。"
    got = TextClock(rate_chars_per_sec=12).schedule(text)

    # 旧实现（原 presenter_engine._reveal_schedule）原地复刻
    step = 1000.0 / 12
    t = 150.0
    want = []
    for ch in text:
        want.append(t)
        t += step
        if ch in "，、；：,;:":
            t += 120.0
        elif ch in "。！？!?":
            t += 300.0
        elif ch in "—…":
            t += 200.0
    assert got == want


def test_text_clock_length_always_matches_text():
    for text in ("", "短", "带标点，停顿一下。", "a b c 123"):
        assert len(TextClock().schedule(text)) == len(text)


def test_audio_clock_maps_sentences_to_their_span():
    text = "第一句话。第二句更长一点。"
    sentences = [
        SentenceStub("第一句话。", 100, 1100),
        SentenceStub("第二句更长一点。", 1100, 3100),
    ]
    times = AudioClock(sentences, 3100).schedule(text)

    assert len(times) == len(text)
    # 第一句首字在 100ms、句内均分；第二句首字在 1100ms
    assert times[0] == 100
    assert times[text.index("第", 1)] == 1100
    assert times[-1] < 3100
    # 单调不减：否则气泡会「跳字」
    assert all(b >= a for a, b in zip(times, times[1:]))


def test_audio_clock_falls_back_to_linear_when_text_mismatch():
    """句子文本和原文对不上（换了标点）时退回线性，不能乱跳。"""
    text = "原文是这样。"
    times = AudioClock([SentenceStub("完全不同的句子。", 0, 2000)], 2000).schedule(text)
    assert len(times) == len(text)
    assert times == sorted(times)
    assert times[0] == 0 and times[-1] < 2000


def test_audio_clock_without_sentences_is_linear():
    times = AudioClock([], 4000).schedule("没有句边界的一段话")
    assert len(times) == 9
    assert times[0] == 0
    assert times[-1] < 4000


def test_silent_clock_reveals_everything_at_once():
    assert SilentClock().schedule("立刻出现") == [0.0] * 4
    assert SilentClock().schedule("") == []


def test_audio_clock_covers_every_char():
    """句间可能有没归属的字符（省略号/补充标点），也必须给个时刻。"""
    text = "第一句……第二句。"
    sentences = [SentenceStub("第一句", 0, 800), SentenceStub("第二句。", 900, 1800)]
    times = AudioClock(sentences, 1800).schedule(text)
    assert len(times) == len(text)
    assert all(t >= 0 for t in times)
    assert all(b >= a for a, b in zip(times, times[1:]))
