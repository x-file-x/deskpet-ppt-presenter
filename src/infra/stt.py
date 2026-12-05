"""语音识别（STT）：本地 faster-whisper，不碰 Qt。

V2 的结论都来自实测（2026-11-09），三个坑写在这里防止后人重踩：

1. **PyAV 兼容**：faster-whisper 1.2.1 调 `av.open(..., metadata_errors=...)`，
   这个参数在 av 15+ 被移除，而 av<15 没有 Python 3.13 的 wheel —— 降级装不上。
   解法：**识别输入永远是 ndarry**，`decode_audio` 对 ndarray 直接返回、
   根本不走 av。我们录的是自己的 WAV，不需要任何解码器。
2. **模型下载**：HuggingFace 官方站在这台机器走代理会 502，默认改走
   hf-mirror.com 镜像；模型缓存 `data/models/`，加载时**传本地路径**——
   否则每次启动都会去官方站查 revision，离线/断代理都直接炸。
3. **简体输出**：whisper 中文默认可能吐繁体，用 initial_prompt 引导简体。

失败策略与 tts.py 一致：**永不抛致命异常**，识别不了就返回 None，
上层把这次输入当"没说话"处理，绝不能把桌面进程搞崩。
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from infra import log, paths

log = log.get("stt")

# 必须在 import huggingface_hub 之前设好（faster-whisper 内部会 import）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

DEFAULT_MODEL = "small"
# 首选提示词：实测能引导简体输出；不保证 100%，但比不提示强得多。
# 2026-11-15 又加了两样（§13.57）：
# - **领域词**：短命令没有上下文，whisper 很容易把「翻页」听成「翻译」；
#   把这些说法写进 prompt，等于先给它一篇文章的开头。
# - **hotwords**：faster-whisper 的偏置通道（走 sot_prev，与 prompt 独立），
#   实测能把「下一頁（繁体）」「这也讲什么」「帮我翻译」纠正回来。
SIMP_PROMPT = (
    "以下是普通话的句子。常用说法：下一页、上一页、翻页、这页讲什么、"
    "补充一下、只有五分钟。"
)
HOTWORDS = "翻页 下一页 上一页 这页讲什么 补充一下 限时"
# 识别结果里的常见噪声：太短的“嗯、啊”和纯标点不值得走一遍对话
MIN_CHARS = 2

# 页面上的英文/型号词必须能当热词用：用户念英文专有名词时，中文声学模型
# 会把它听成中文音译（实测「Neuro-sama」→「牛肉丧满」「油肉沙漠」）。
# 把这些词塞进 hotwords，实测第 4 句从「牛肉丧满」变回「Neuro-sama」（§13.61）。
_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*")
_HOTWORD_STOP = {
    "the", "and", "for", "with", "of", "to", "in", "on", "is", "are", "a", "an",
    "by", "at", "as", "or", "be", "from", "ppt", "pptx", "pdf",
}
MAX_HOTWORD_CHARS = 240   # whisper 的 prompt 有长度预算，超了会挤掉领域提示


def terms_from_text(text: str, limit: int = 10) -> list[str]:
    """从页面文字里挑出值得当热词的英文词（Neuro-sama、GPT-4o、COVID-19）。

    只收拉丁字母开头的词，去掉 the/of 这类虚词；保持出现顺序、去重。
    中文词不进这里（whisper 对中文的偏置更强，塞太多反而干扰）。
    """
    out: list[str] = []
    for m in _LATIN_RE.finditer(text or ""):
        term = m.group(0)
        if len(term) < 2 or term.lower() in _HOTWORD_STOP:
            continue
        if term not in out:
            out.append(term)
        if len(out) >= limit:
            break
    return out


def build_hotwords(extra=()) -> str:
    """基础命令词 + 调用方给的词（页面英文词 / 用户自定义词表），去重后截断。"""
    seen: set[str] = set()
    out: list[str] = []
    for term in list(extra) + HOTWORDS.split():
        term = (term or "").strip()
        if not term or term.lower() in seen:
            continue
        seen.add(term.lower())
        out.append(term)
    return " ".join(out)[:MAX_HOTWORD_CHARS]


def build_prompt(extra=()) -> str:
    """领域提示词 + 「可能出现的词」。后者对英文专有名词尤其有效。"""
    terms = [t for t in (extra or ()) if t]
    prompt = SIMP_PROMPT
    if terms:
        prompt += " 可能出现的词：" + "、".join(terms[:10]) + "。"
    return prompt


@dataclass
class STTResult:
    text: str
    duration_ms: int  # 音频时长
    elapsed_ms: int  # 识别耗时
    model: str
    logprob: float = 0.0  # 平均对数概率（越接近 0 越自信）；排查「听错」时看它


def models_dir() -> Path:
    """模型目录：data/models/（和 TTS 缓存一样走 cache_dir 的父级，即 data/）。

    坑：`data_root()` 是**项目根**，`data_root()/models` 会指到项目根下的 `models/`
    —— 和实际装好的 `data/models/` 是两个地方，
    结果启动预热时找不到已下载的模型、又去重复下载。
    """
    root = paths.cache_dir().parent / "models"
    root.mkdir(parents=True, exist_ok=True)
    return root


def pcm_to_float(pcm: bytes) -> "object":
    """int16 PCM -> float32 [-1, 1]（whisper 的输入格式）。延迟 import numpy，保持模块加载轻。"""
    import numpy as np

    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def prepare_audio(audio):
    """识别前的音频规整：去直流 + 按 RMS 补增益 + 防削顶。**只在这里做一次**。

    为什么有用：麦克风增益差别很大，说话小声时整段 RMS 可能只有 0.01，
    whisper 对整体电平是敏感的（实测同样的句子小声时错字明显更多）。

    做法：把 RMS 抬到 `TARGET_RMS`，**只放大不衰减**（大声的别压），
    增益封顶 20 倍（+26dB）——再高就是在放大底噪了；最后按峰值限幅防削顶。
    """
    import numpy as np

    TARGET_RMS = 0.12
    MAX_GAIN = 20.0

    x = np.asarray(audio, dtype=np.float32).copy()
    if x.size == 0:
        return x
    x -= float(x.mean())
    rms = float(np.sqrt((x * x).mean()))
    if rms < 1e-4:          # 纯静音：别把数值噪声放大成「说话」
        return np.zeros_like(x)
    gain = min(max(TARGET_RMS / rms, 1.0), MAX_GAIN)
    x *= gain
    peak = float(np.abs(x).max())
    if peak > 0.99:
        x *= 0.99 / peak
    return x


class Transcriber:
    """faster-whisper 封装：懒加载 + 本地路径 + ndarray 直进。

    用法::

        tr = Transcriber()          # 不下载、不加载
        tr.warmup()                 # 后台线程里调，几秒
        r = tr.transcribe(pcm)      # pcm: int16 bytes @16k mono
    """

    def __init__(self, model_size: str = DEFAULT_MODEL):
        self.model_size = model_size
        self._model = None
        self._failed = False  # 加载失败就别反复试（每次都要跑 5-20s 才知道挂了）
        self._busy = False  # 正在加载/下载（防两个线程同时 snapshot_download 撞车）

    # ------------------------------------------------------------ 模型
    def _local_path(self) -> str | None:
        """已下载的模型目录；没有就 None（需要下载）。"""
        name = "faster-whisper-" + self.model_size
        p = models_dir() / name
        if (p / "model.bin").exists():
            return str(p)
        # huggingface 缓存布局（tiny 当年就是这么下的）
        for snap in models_dir().glob(f"models--Systran--faster-whisper-{self.model_size}/snapshots/*"):
            if (snap / "model.bin").exists():
                return str(snap)
        return None

    def available(self) -> bool:
        return self._model is not None and not self._failed

    def warmup(self) -> bool:
        """加载模型（必要时先下载）。成功 True。

        失败分两种：**下载失败不记 _failed**（下次 warmup 还会再试，
        460MB 下载失败一次就永久放弃不合理）；**模型加载失败才记**
        （每次都要跑几秒才知道挂，反复试没意义）。
        """
        if self._model is not None:
            return True
        if self._failed or self._busy:
            return False
        self._busy = True
        try:
            from faster_whisper import WhisperModel

            path = self._local_path() or self._download()
            if not path:
                log.warning("STT 模型不在本地且下载失败，稍后可重试")
                return False
            t0 = time.perf_counter()
            self._model = WhisperModel(path, device="cpu", compute_type="int8")
            log.info("STT 模型 %s 加载 %.1fs", self.model_size, time.perf_counter() - t0)
            return True
        except Exception as exc:
            self._failed = True
            log.warning("STT 模型加载失败：%s", exc)
            return False
        finally:
            self._busy = False

    def _download(self) -> str | None:
        try:
            from huggingface_hub import snapshot_download

            t0 = time.perf_counter()
            p = snapshot_download(
                "Systran/faster-whisper-" + self.model_size,
                local_dir=models_dir() / ("faster-whisper-" + self.model_size),
            )
            log.info("STT 模型下载完成 %.0fs", time.perf_counter() - t0)
            return str(p)
        except Exception as exc:
            log.warning("STT 模型下载失败：%s", exc)
            return None

    # ------------------------------------------------------------ 识别
    # 第一遍：VAD + beam 5 + 领域提示 + hotwords。
    # 第二遍（只在第一遍**空结果**时）：关 VAD、放宽 no_speech —— 短命令
    # （「下一页」0.6 秒）经常被 VAD 或 no_speech 判成静音，第一遍直接吐空。
    _BASE = dict(
        language="zh",
        task="transcribe",
        beam_size=5,
        best_of=5,
        temperature=0.0,
        condition_on_previous_text=False,   # 单句识别，别让上一句污染
        initial_prompt=SIMP_PROMPT,
        hotwords=HOTWORDS,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=300, speech_pad_ms=200),
    )
    _RESCUE = dict(
        language="zh",
        task="transcribe",
        beam_size=5,
        temperature=0.0,
        condition_on_previous_text=False,
        initial_prompt=SIMP_PROMPT,
        hotwords=HOTWORDS,
        vad_filter=False,
        no_speech_threshold=0.95,
    )

    def _one(self, audio, params: dict) -> tuple[str, float]:
        segments, _info = self._model.transcribe(audio, **params)
        segs = list(segments)  # generator：不物化拿不到 avg_logprob
        text = "".join(s.text for s in segs).strip()
        logprob = min((float(getattr(s, "avg_logprob", 0.0)) for s in segs), default=0.0)
        return text, logprob

    def transcribe(
        self, pcm: bytes, sample_rate: int = 16000, extra_hotwords=None
    ) -> STTResult | None:
        """int16 单声道 PCM -> 文本。失败/空文本返回 None。

        `extra_hotwords`：这一句**现场**才知道的词（当前页的英文词、用户词表）。
        不给也能用，只是英文专有名词更容易被听成中文音译（§13.61）。
        """
        if not pcm or self._model is None:
            return None
        duration_ms = int(len(pcm) / 2 / sample_rate * 1000)
        audio = prepare_audio(pcm_to_float(pcm))
        hot = build_hotwords(extra_hotwords or ())
        prompt = build_prompt(extra_hotwords or ())
        t0 = time.perf_counter()
        try:
            text, logprob = self._one(
                audio, dict(self._BASE, hotwords=hot, initial_prompt=prompt)
            )
            if not text:
                # 短命令被 VAD 吞掉是常态：放宽再来一遍，别直接告诉用户「没听清」
                text, logprob = self._one(
                    audio, dict(self._RESCUE, hotwords=hot, initial_prompt=prompt)
                )
                if text:
                    log.info("首轮空结果，放宽 VAD 重识别成功：%s", text)
        except Exception as exc:
            log.warning("识别失败：%s", exc)
            return None
        elapsed = int((time.perf_counter() - t0) * 1000)
        if len(text) < MIN_CHARS:
            return None
        return STTResult(text=text, duration_ms=duration_ms, elapsed_ms=elapsed,
                         model=self.model_size, logprob=logprob)


def transcribe_wav(path: str | Path, model_size: str = DEFAULT_MODEL) -> STTResult | None:
    """便捷入口：读 wav 文件（16k mono int16）识别。测试/排查用。"""
    import wave

    with wave.open(str(path), "rb") as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1:
            raise ValueError("只支持 16k 单声道 wav（录音端已保证）")
        pcm = w.readframes(w.getnframes())
    tr = Transcriber(model_size)
    if not tr.warmup():
        return None
    return tr.transcribe(pcm)
