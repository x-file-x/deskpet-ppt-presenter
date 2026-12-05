from __future__ import annotations

import numpy as np
import pytest

from infra import stt
from infra.stt import STTResult, Transcriber, pcm_to_float


# ------------------------------------------------------------ 纯逻辑
def test_pcm_to_float_range_and_shape():
    pcm = np.array([0, 32767, -32768], dtype=np.int16).tobytes()
    out = pcm_to_float(pcm)
    assert out.dtype == np.float32
    assert out.shape == (3,)
    assert abs(out[1] - 1.0) < 1e-3
    assert abs(out[2] + 1.0) < 1e-3
    assert out[0] == 0.0


def test_transcribe_empty_input_returns_none():
    tr = Transcriber()
    assert tr.transcribe(b"") is None  # 没数据


def test_transcribe_without_model_returns_none():
    """没 warmup 就调 transcribe：安静返回 None，不许炸。"""
    tr = Transcriber()
    pcm = np.zeros(16000, dtype=np.int16).tobytes()
    assert tr.transcribe(pcm) is None


def test_min_chars_filter(monkeypatch):
    """VAD 残段翻出的“嗯”这种 1 字噪声不该传给对话。"""
    tr = Transcriber()
    calls = {}

    class FakeSeg:
        def __init__(self, t):
            self.text = t

    class FakeModel:
        def transcribe(self, audio, **kw):
            calls["prompt"] = kw.get("initial_prompt")
            calls["lang"] = kw.get("language")
            return iter([FakeSeg("嗯")]), None  # 1 字 -> 过滤

    tr._model = FakeModel()
    pcm = np.zeros(32000, dtype=np.int16).tobytes()  # 2s
    assert tr.transcribe(pcm) is None

    tr._model = FakeModel()
    # 换成 3 个字：放行
    class FakeSeg3(FakeSeg):
        pass

    class FakeModel3:
        def transcribe(self, audio, **kw):
            return iter([FakeSeg3("三个字")]), None

    tr._model = FakeModel3()
    r = tr.transcribe(pcm)
    assert r is not None and r.text == "三个字"
    assert r.duration_ms == 2000


def test_language_and_prompt_are_zh(monkeypatch):
    tr = Transcriber()
    kw_seen = {}

    class FakeSeg:
        text = "这是普通话。"

    def fake_transcribe(audio, **kw):
        kw_seen.update(kw)
        return iter([FakeSeg()]), None

    tr._model = type("M", (), {"transcribe": staticmethod(fake_transcribe)})()
    pcm = np.zeros(16000, dtype=np.int16).tobytes()
    r = tr.transcribe(pcm)
    assert r is not None
    assert kw_seen["language"] == "zh"
    assert stt.SIMP_PROMPT in kw_seen["initial_prompt"]


def test_failed_load_marks_unavailable(monkeypatch):
    """模型加载失败后别反复试：available() 变 False，warmup 快速返回 False。"""
    tr = Transcriber()
    monkeypatch.setattr(tr, "_local_path", lambda: None)
    monkeypatch.setattr(tr, "_download", lambda: None)
    assert tr.warmup() is False
    assert tr.available() is False
    # 第二次 warmup 也不许再试下载
    assert tr.warmup() is False


def test_local_path_detects_local_dir(monkeypatch, tmp_path):
    (tmp_path / "faster-whisper-small").mkdir()
    (tmp_path / "faster-whisper-small" / "model.bin").write_bytes(b"x")
    monkeypatch.setattr(stt, "models_dir", lambda: tmp_path)
    tr = Transcriber("small")
    assert tr._local_path() == str(tmp_path / "faster-whisper-small")


def test_local_path_detects_hf_cache_layout(monkeypatch, tmp_path):
    snap = tmp_path / "models--Systran--faster-whisper-tiny" / "snapshots" / "abc"
    snap.mkdir(parents=True)
    (snap / "model.bin").write_bytes(b"x")
    monkeypatch.setattr(stt, "models_dir", lambda: tmp_path)
    tr = Transcriber("tiny")
    assert tr._local_path() == str(snap)


# ------------------------------------------------------------ 真模型（有模型才跑）
def _tiny_ready() -> bool:
    tr = Transcriber("tiny")
    return tr._local_path() is not None


@pytest.mark.skipif(not _tiny_ready(), reason="tiny 模型未下载")
def test_transcribe_real_tiny_sine_returns_none_or_text():
    """1 秒 440Hz 正弦波：要么被 VAD 全滤掉（None），要么出文本——都不能炸。"""
    import math
    import struct

    sr = 16000
    frames = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / sr)))
        for i in range(sr)
    )
    tr = Transcriber("tiny")
    assert tr.warmup()
    r = tr.transcribe(frames)
    assert r is None or isinstance(r, STTResult)


# ------------------------------------------------------------ 音频规整与二次识别（§13.57）
def test_prepare_audio_normalizes_quiet_speech():
    """小声说话要放大；直流分量要清掉；不能削顶。"""
    t = np.arange(1600)
    quiet = (0.02 * np.sin(2 * np.pi * 440 * t / 16000) + 0.3).astype(np.float32)
    out = stt.prepare_audio(quiet)
    assert abs(float(out.mean())) < 1e-3          # 直流被清掉
    assert float(np.abs(out).max()) > 0.05        # 确实放大了
    assert float(np.abs(out).max()) <= 0.99       # 没有削顶


def test_prepare_audio_does_not_blow_up_silence():
    """纯静音不能因为归一化把底噪放大成噪声。"""
    silence = np.zeros(1600, dtype=np.float32)
    out = stt.prepare_audio(silence)
    assert float(np.abs(out).max()) == 0.0


def test_empty_first_pass_retries_without_vad():
    """短命令常被 VAD 吞掉：首轮空 -> 关 VAD 再认一遍，不能直接判「没听清」。"""
    seen = []

    class Seg:
        def __init__(self, t):
            self.text = t
            self.avg_logprob = -0.2

    class FakeModel:
        def transcribe(self, audio, **kw):
            seen.append(kw)
            if kw.get("vad_filter"):
                return iter([]), None          # 第一遍被 VAD 吞掉
            return iter([Seg("下一页")]), None  # 第二遍认出来

    tr = Transcriber()
    tr._model = FakeModel()
    pcm = (np.zeros(8000, dtype=np.int16)).tobytes()
    r = tr.transcribe(pcm)
    assert r is not None and r.text == "下一页"
    assert len(seen) == 2
    assert seen[0]["vad_filter"] is True and seen[1]["vad_filter"] is False


def test_domain_hotwords_are_sent():
    """领域词必须真的传给模型（这是「翻页 vs 翻译」的关键）。"""
    seen = {}

    class Seg:
        text = "下一页"
        avg_logprob = -0.1

    class FakeModel:
        def transcribe(self, audio, **kw):
            seen.update(kw)
            return iter([Seg()]), None

    tr = Transcriber()
    tr._model = FakeModel()
    tr.transcribe(np.zeros(16000, dtype=np.int16).tobytes())
    assert seen["beam_size"] >= 5
    assert seen["hotwords"] and "翻页" in seen["hotwords"]
    assert "下一页" in seen["initial_prompt"]
    assert seen["condition_on_previous_text"] is False


# ------------------------------------------------------------ 页面英文词当热词（§13.61）
def test_terms_from_page_include_english_proper_nouns():
    terms = stt.terms_from_text(
        "Neuro-sama 是 Twitch 上的 AI VTuber，用 GPT-4o 驱动；the of PPT 不算。"
    )
    assert "Neuro-sama" in terms
    assert "GPT-4o" in terms
    assert "Twitch" in terms
    low = {t.lower() for t in terms}
    assert not low & {"the", "of", "ppt"}


def test_build_hotwords_merges_and_dedupes():
    hot = stt.build_hotwords(["Neuro-sama", "neuro-sama", "Kurzgesagt"])
    assert hot.startswith("Neuro-sama Kurzgesagt")
    assert "翻页" in hot            # 基础命令词不能被页面词挤掉
    assert hot.count("Neuro-sama") == 1


def test_extra_hotwords_reach_the_model():
    """页面上的英文词必须真的进 hotwords 和 prompt，否则等于没加。"""
    seen = {}

    class Seg:
        text = "Neuro-sama 是谁"
        avg_logprob = -0.1

    class FakeModel:
        def transcribe(self, audio, **kw):
            seen.update(kw)
            return iter([Seg()]), None

    tr = stt.Transcriber()
    tr._model = FakeModel()
    tr.transcribe(np.zeros(16000, dtype=np.int16).tobytes(), extra_hotwords=["Neuro-sama"])
    assert "Neuro-sama" in seen["hotwords"]
    assert "Neuro-sama" in seen["initial_prompt"]


# ------------------------------------------------------------ 页面英文词当热词（§13.61）
def test_terms_from_page_include_english_proper_nouns():
    terms = stt.terms_from_text(
        "Neuro-sama 是 Twitch 上的 AI VTuber，用 GPT-4o 驱动；the of PPT 不算。"
    )
    assert "Neuro-sama" in terms
    assert "GPT-4o" in terms
    assert "Twitch" in terms
    low = {t.lower() for t in terms}
    assert not low & {"the", "of", "ppt"}


def test_build_hotwords_merges_and_dedupes():
    hot = stt.build_hotwords(["Neuro-sama", "neuro-sama", "Kurzgesagt"])
    assert hot.startswith("Neuro-sama Kurzgesagt")
    assert "翻页" in hot            # 基础命令词不能被页面词挤掉
    assert hot.count("Neuro-sama") == 1


def test_extra_hotwords_reach_the_model():
    """页面上的英文词必须真的进 hotwords 和 prompt，否则等于没加。"""
    seen = {}

    class Seg:
        text = "Neuro-sama 是谁"
        avg_logprob = -0.1

    class FakeModel:
        def transcribe(self, audio, **kw):
            seen.update(kw)
            return iter([Seg()]), None

    tr = stt.Transcriber()
    tr._model = FakeModel()
    tr.transcribe(np.zeros(16000, dtype=np.int16).tobytes(), extra_hotwords=["Neuro-sama"])
    assert "Neuro-sama" in seen["hotwords"]
    assert "Neuro-sama" in seen["initial_prompt"]
