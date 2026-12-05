"""节奏时钟：决定「每个字什么时候出现」。

加语音之前，只有一个答案：按 `rate_chars_per_sec` 匀速吐字、标点加停顿。
加语音之后，「字什么时候该出现」变成**跟随音频**——这时候还按字数算，
声音念到第 8 个字、气泡才露到第 5 个，看起来就是声画不同步。

所以把「节奏」从 `presenter_engine` 里抽出来，做成可替换的三套实现：

| 时钟 | 用在哪 | 依据 |
|---|---|---|
| `TextClock` | 没开语音（默认） | 速率 + 标点停顿 |
| `AudioClock` | 开了语音 | TTS 的**句边界**（中文只有句级，见 tts.py 注释） |
| `SilentClock` | 语气很短的对话回答 | 一次性显示，不做打字机 |

**纯逻辑，不 import Qt，也不 import engine** —— engine 反过来依赖它，
`presenter_engine` 只是把 `_reveal_schedule()` 转交给当前时钟。
"""
from __future__ import annotations

from typing import Protocol

# 打字机的停顿（毫秒）。匀速吐字是「像机器」的最大来源：
# 43 字一段按 12 字/秒 3.6 秒念完，中间一次都不停，听起来就是播报。
# 这三个值只影响节奏，不改内容，也不改任何时长上限。
FIRST_CHAR_MS = 150.0   # 首字前先「想一下」
PAUSE_COMMA_MS = 120.0  # 逗号、顿号、冒号
PAUSE_SENT_MS = 300.0   # 句号、问号、叹号
PAUSE_DASH_MS = 200.0   # 破折号、省略号

_COMMA = "，、；：,;:"
_SENT = "。！？!?"
_DASH = "—…"


class SpeechClock(Protocol):
    def schedule(self, text: str) -> list[float]:
        """返回每个字**相对开口时刻**的毫秒偏移，长度与 text 一致。"""


class TextClock:
    """老行为：速率 + 标点停顿。

    刻意保持与 `presenter_engine._reveal_schedule` 原来的算法**逐行一致** ——
    关掉语音时用户不该感觉到任何变化。
    """

    def __init__(self, rate_chars_per_sec: float = 12.0):
        self.rate = float(rate_chars_per_sec) or 12.0

    def schedule(self, text: str) -> list[float]:
        step = 1000.0 / self.rate if self.rate > 0 else 1000.0
        t = FIRST_CHAR_MS
        out: list[float] = []
        for ch in text:
            out.append(t)
            t += step
            if ch in _COMMA:
                t += PAUSE_COMMA_MS
            elif ch in _SENT:
                t += PAUSE_SENT_MS
            elif ch in _DASH:
                t += PAUSE_DASH_MS
        return out


class AudioClock:
    """语音行为：按句边界对齐，句内按字数均分。

    `sentences` 来自 `infra.tts.Speech.sentences`（`(text, start_ms, end_ms)`）。
    中文 edge-tts 只给句级边界，所以句内只能均分 —— 实测句子首尾相接、误差
    <0.05s，人眼分辨不出句内那点偏差。

    sentence 文本对不上原文时（模型改了标点等）**退回线性**：宁可慢半拍，
    也不要出现「字跳着出现」。
    """

    def __init__(self, sentences: list, duration_ms: int = 0):
        self.sentences = sentences or []
        self.duration_ms = max(int(duration_ms or 0), 1)

    def schedule(self, text: str) -> list[float]:
        if not text:
            return []
        times = self._by_sentence(text)
        if times is None:
            return self._linear(text)
        return times

    def _by_sentence(self, text: str) -> list[float] | None:
        out: list[float] | None = None
        cursor = 0
        for s in self.sentences:
            seg_text = getattr(s, "text", "") or ""
            start = float(getattr(s, "start_ms", 0))
            end = float(getattr(s, "end_ms", start))
            if not seg_text:
                continue
            idx = text.find(seg_text, cursor)
            if idx < 0:
                return None  # 顺序错乱/找不到，交给线性兜底
            # 允许句间有没归属的字符（省略号、补充标点），它们在下面「贴最近」时补齐
            if out is None:
                out = [0.0] * len(text)
            span = max(end - start, 1.0)
            n = len(seg_text)
            for i in range(n):
                out[idx + i] = start + span * i / n
            cursor = idx + n
        if out is None:
            return None
        # 没被任何句子覆盖到的字（句间空白/补充标点）：贴到最近的已知时刻
        last = 0.0
        for i in range(len(out)):
            if out[i] <= last and i > 0:
                out[i] = last
            else:
                last = out[i]
        return out

    def _linear(self, text: str) -> list[float]:
        n = max(len(text), 1)
        return [self.duration_ms * i / n for i in range(len(text))]


class SilentClock:
    """一次性显示：所有字都在 0 时刻出现。

    用在「对话回答」上 —— 回答本来就短，慢慢打字反而不如直接出来 + 同时出声。
    """

    def schedule(self, text: str) -> list[float]:
        return [0.0] * len(text)


def clock_for_audio(sentences: list, duration_ms: int) -> AudioClock:
    """给 UI 层少写一行。没有边界时也能用（线性）。"""
    return AudioClock(sentences, duration_ms)
