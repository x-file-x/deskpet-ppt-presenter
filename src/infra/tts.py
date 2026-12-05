"""TTS：文字转语音，带磁盘缓存、句级时间戳、后端兜底。

三条设计约束（改之前先看）：

1. **永不抛"致命"异常**：合成失败返回 None 由上层降级成纯文字，不阻断讲解。
   语音是增强，不是主链路 —— 没声音的讲解仍然完整可看。
2. **默认后端 edge-tts（免费、无 key、音质好），失败立刻切 Windows SAPI**。
   实测中文只有 `SentenceBoundary`（句级，不是词级），但首尾相接、
   误差 <0.05s，足够让气泡跟住声音（见 docs/语音与对话功能方案.md §3.1）。
3. **缓存键只看「会改变声音的东西」**：text + voice + rate + pitch。改人设 → 文本变 → 键变，
   不用手动清缓存；换音色/调音高也不会读到旧的。

本模块**不 import Qt**，可以在后台线程里跑，也能脱网单测。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from infra import log, paths

log = log.get("tts")

# 默认音色：晓伊（女声·活泼·Cartoon，声线本来就在少女区），再升 15Hz 到女童区。
# 实测同一句话的中位 F0（40ms 自相关，静音跳过）：
#   晓晓 +0Hz  250Hz   ← 原来的成年女声
#   晓伊 +0Hz  296Hz   ← 换声线
#   晓伊 +15Hz 326Hz   ← 现在用的（女童 ~300–380Hz，再高就发尖、像变声器）
# 备选：zh-CN-XiaoxiaoNeural 成年女声 / zh-CN-XiaomoNeural 温柔女声 / zh-CN-YunxiaNeural 男童
DEFAULT_VOICE = "zh-CN-XiaoyiNeural"
DEFAULT_RATE = "+8%"  # 讲稿节奏偏快一点，不然一面 PPT 听着拖
# 音高偏移（edge 的 prosody pitch）。**必须进缓存键**：同一句话换个 pitch 是另一个声音，
# 不进键就会读到上一次的旧音频（听起来「改了没生效」）。
DEFAULT_PITCH = "+15Hz"

# edge 是 32kbps 左右的 mp3；没有句边界时用它估算时长（只影响气泡速度，不影响声音）
_BYTES_PER_SEC = 6000.0


@dataclass
class Sentence:
    """一句在音频里的位置（相对开口时刻，毫秒）。"""

    text: str
    start_ms: int
    end_ms: int


@dataclass
class Speech:
    """一段合成结果。"""

    path: Path
    duration_ms: int
    sentences: list[Sentence] = field(default_factory=list)
    voice: str = DEFAULT_VOICE
    backend: str = "edge"
    cached: bool = False

    @property
    def has_timing(self) -> bool:
        return bool(self.sentences)


class TTSError(RuntimeError):
    pass


# ---------------------------------------------------------------- 断网退避与兜底音色
# edge 合成失败后不要每次都重试：断网时每句都要等 1~2 秒超时，预合成 59 段会拖成
# 两分钟（2026-11-16 02:02 实测）。连续失败若干次就先冷却一段时间。
EDGE_FAILS_BEFORE_COOLDOWN = 2
EDGE_COOLDOWN_S = 120.0

_edge_fails = 0
_edge_down_until = 0.0


def reset_edge_state() -> None:
    """清掉 edge 失败计数与冷却（换网、用户手动重试、测试用）。"""
    global _edge_fails, _edge_down_until
    _edge_fails = 0
    _edge_down_until = 0.0


def edge_cooling() -> bool:
    """断网冷却中？冷却期间直接走兜底，别一句一句等超时。"""
    return time.monotonic() < _edge_down_until


def _edge_succeeded() -> None:
    global _edge_fails, _edge_down_until
    _edge_fails = 0
    _edge_down_until = 0.0


def _edge_failed() -> None:
    global _edge_fails, _edge_down_until
    _edge_fails += 1
    if _edge_fails >= EDGE_FAILS_BEFORE_COOLDOWN:
        _edge_down_until = time.monotonic() + EDGE_COOLDOWN_S


# ---------------------------------------------------------------- 缓存
def cache_key(text: str, voice: str, rate: str, pitch: str = DEFAULT_PITCH) -> str:
    """缓存键 = 文本 + 会改变声音的三个参数。少一个都会读到别的音色。"""
    raw = f"{voice}|{rate}|{pitch}|{text}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def cache_dir() -> Path:
    """data/cache/tts（和 deck 缓存同级，跟着数据根走/便携）。"""
    root = paths.cache_dir() / "tts"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_atomic(path: Path, data: bytes) -> None:
    """先写临时文件再 rename：合成到一半断电不会留下半个坏文件。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _read_meta(meta_path: Path) -> dict | None:
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _speech_from_cache(key: str, backend: str = "edge") -> Speech | None:
    """命中缓存返回 Speech；坏文件当未命中（顺手删掉）。

    扩展名看元数据里的 backend：SAPI 兜底存的是 wav，不能按 mp3 去找。
    """
    meta_path = cache_dir() / f"{key}.json"
    meta = _read_meta(meta_path)
    if not meta:
        return None
    ext = "wav" if meta.get("backend") == "sapi" else "mp3"
    audio = cache_dir() / f"{key}.{ext}"
    if not audio.exists():
        return None
    sentences = [Sentence(**s) for s in meta.get("sentences", [])]
    return Speech(
        path=audio,
        duration_ms=int(meta.get("duration_ms") or 0),
        sentences=sentences,
        voice=meta.get("voice", DEFAULT_VOICE),
        backend=meta.get("backend", backend),
        cached=True,
    )


def _save_meta(key: str, speech: Speech) -> None:
    payload = {
        "duration_ms": speech.duration_ms,
        "voice": speech.voice,
        "backend": speech.backend,
        "sentences": [
            {"text": s.text, "start_ms": s.start_ms, "end_ms": s.end_ms} for s in speech.sentences
        ],
        "created": int(time.time()),
    }
    _write_atomic(cache_dir() / f"{key}.json", json.dumps(payload, ensure_ascii=False).encode("utf-8"))


# ---------------------------------------------------------------- edge
def _edge_speak(
    text: str, voice: str, rate: str, pitch: str, out_path: Path
) -> tuple[int, list[Sentence]]:
    """调 edge-tts，返回 (时长ms, 句边界)。异常由调用方转成兜底。"""
    import edge_tts  # 延迟导入：没装这个包时整个模块仍可 import（走 SAPI）

    async def _run() -> tuple[bytes, list[Sentence]]:
        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
        audio = bytearray()
        sentences: list[Sentence] = []
        async for chunk in comm.stream():
            kind = chunk.get("type")
            if kind == "audio":
                audio.extend(chunk["data"])
            elif kind in ("SentenceBoundary", "WordBoundary"):
                # offset/duration 单位是 100ns（ticks）
                start = int(chunk["offset"]) // 10_000
                dur = int(chunk["duration"]) // 10_000
                sentences.append(Sentence(text=chunk.get("text", ""), start_ms=start, end_ms=start + dur))
        return bytes(audio), sentences

    audio, sentences = asyncio.run(_run())
    if not audio:
        raise TTSError("edge 返回空音频")
    _write_atomic(out_path, audio)
    if sentences:
        duration = sentences[-1].end_ms
    else:
        # 没有边界（极短文本/纯符号）：按码率估，只影响气泡推进速度
        duration = int(len(audio) / _BYTES_PER_SEC * 1000)
    return max(duration, 300), sentences


# ---------------------------------------------------------------- SAPI 兜底
def sapi_available() -> bool:
    try:
        import win32com.client  # noqa: F401

        return win32com.client.Dispatch("SAPI.SpVoice") is not None
    except Exception:  # 没装 pywin32 / 无语音引擎
        return False


def _sapi_speak(text: str, voice: str, rate: str, out_path: Path) -> tuple[int, list[Sentence]]:
    """Windows 内置语音。音色机械，只用来兜底「别哑巴」。

    **注意 pitch 在这里不生效**：SAPI 用系统默认音色，edge 挂了就听不到女童声。
    听到「突然变大人」先查网络 / 日志里有没有 `edge 合成失败`，别怀疑配置没改。
    """
    import win32com.client

    stream = win32com.client.Dispatch("SAPI.SpFileStream")
    fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
    fmt.Type = 22  # SAFT22kHz16BitMono
    stream.Format = fmt
    stream.Open(str(out_path), 3)  # 3 = SSFMCreateForWrite
    try:
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        speaker.AudioOutputStream = stream
        speaker.Speak(text)
    finally:
        stream.Close()
    duration = _wav_duration_ms(out_path)
    return duration, []


def _wav_duration_ms(path: Path) -> int:
    """标准库 wave 读时长，不用额外依赖。"""
    import wave

    try:
        with wave.open(str(path), "rb") as w:
            frames = w.getnframes()
            rate = w.getframerate() or 24000
            return int(frames / rate * 1000)
    except Exception as exc:
        log.warning("读 wav 时长失败：%s", exc)
        return 0


# ---------------------------------------------------------------- 对外入口
def peek_cache(
    text: str,
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_RATE,
    pitch: str = DEFAULT_PITCH,
) -> Speech | None:
    """只查缓存、绝不联网。命中就返回，不命中返回 None。

    给 UI 线程用：讲稿段落切换必须在**一帧内**决定「这一段有没有声音」。
    走 `synthesize()` 的话未命中时会卡 2 秒 —— 那一段的走路/气泡全僵住。
    """
    text = (text or "").strip()
    if not text:
        return None
    return _speech_from_cache(cache_key(text, voice, rate, pitch), "edge")


def synthesize(
    text: str,
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_RATE,
    allow_network: bool = True,
    pitch: str = DEFAULT_PITCH,
) -> Speech | None:
    """合成一段话。命中缓存直接返回；全部失败返回 None（调用方降级成纯文字）。

    同步接口：在后台线程里调，别在 UI 线程等网络。
    """
    text = (text or "").strip()
    if not text:
        return None

    key = cache_key(text, voice, rate, pitch)
    hit = _speech_from_cache(key, "edge")
    # **只有 edge 的结果才算命中。** SAPI 兜底存的是同一个键，但音色是系统成年音，
    # 和角色的女童声完全不是一个人；以前这里直接 return，断网一次就永久变声（§13.65）。
    if hit is not None and hit.backend != "sapi":
        return hit
    degraded = hit            # 兜底的先留着，能升级就升级

    if allow_network and not edge_cooling():
        audio_path = cache_dir() / f"{key}.mp3"
        try:
            duration, sentences = _edge_speak(text, voice, rate, pitch, audio_path)
            speech = Speech(audio_path, duration, sentences, voice, "edge")
            _save_meta(key, speech)
            (cache_dir() / f"{key}.wav").unlink(missing_ok=True)  # 清掉旧的兜底音频
            _edge_succeeded()
            return speech
        except Exception as exc:
            # 网络断/限流/协议变：都往兜底走，不让讲解静音
            log.warning("edge 合成失败，尝试 SAPI：%s", exc)
            audio_path.unlink(missing_ok=True)
            _edge_failed()

    if degraded is not None:
        return degraded       # 已经有兜底音频，不要再合一遍

    if sapi_available():
        wav_path = cache_dir() / f"{key}.wav"
        try:
            duration, _ = _sapi_speak(text, voice, rate, wav_path)
            speech = Speech(wav_path, duration or 3000, [], "sapi", "sapi")
            _save_meta(key, speech)
            return speech
        except Exception as exc:
            log.error("SAPI 也失败：%s", exc)
            wav_path.unlink(missing_ok=True)

    return None


def precache(
    texts: list[str],
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_RATE,
    pitch: str = DEFAULT_PITCH,
) -> int:
    """预合成（导入完成时在后台跑）。返回成功段数，异常一律吞掉。"""
    done = 0
    for text in texts:
        try:
            if synthesize(text, voice, rate, pitch=pitch):
                done += 1
        except Exception as exc:  # 预合成是尽力而为，不能影响导入
            log.warning("预合成失败：%s", exc)
    return done


def cache_size_mb() -> float:
    total = sum(p.stat().st_size for p in cache_dir().glob("*") if p.is_file())
    return round(total / 1024 / 1024, 1)
