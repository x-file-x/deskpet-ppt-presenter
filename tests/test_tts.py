"""TTS 单测：缓存键、命中不联网、失败兜底、空输入。

全部脱网：edge / SAPI 都被 monkeypatch 掉，测试不依赖网络和语音引擎。
"""
from __future__ import annotations

from infra import tts


def _fake_edge(text, voice, rate, pitch, out_path):
    out_path.write_bytes(b"x" * 12000)  # 按 6000 B/s 约 2 秒
    return 2000, [tts.Sentence(text, 0, 1200), tts.Sentence("后半句", 1200, 2000)]


def _fake_sapi(text, voice, rate, out_path):
    out_path.write_bytes(b"RIFF")
    return 1500, []


def test_cache_key_depends_on_text_voice_rate_pitch():
    base = tts.cache_key("这一页讲选频网络", "zh-CN-XiaoxiaoNeural", "+8%", "+0Hz")
    assert base != tts.cache_key("这一页讲选频网络。", "zh-CN-XiaoxiaoNeural", "+8%", "+0Hz")
    assert base != tts.cache_key("这一页讲选频网络", "zh-CN-XiaoyiNeural", "+8%", "+0Hz")
    assert base != tts.cache_key("这一页讲选频网络", "zh-CN-XiaoxiaoNeural", "+0%", "+0Hz")
    # 音高必须进键：同一句换个 pitch 是另一个声音，不能读到旧音频
    assert base != tts.cache_key("这一页讲选频网络", "zh-CN-XiaoxiaoNeural", "+8%", "+15Hz")
    # 同一个输入必须稳定（否则缓存永远不命中）
    assert base == tts.cache_key("这一页讲选频网络", "zh-CN-XiaoxiaoNeural", "+8%", "+0Hz")


def test_empty_text_returns_none(data_root):
    assert tts.synthesize("") is None
    assert tts.synthesize("   ") is None


def test_second_call_hits_cache_without_network(data_root, monkeypatch):
    calls = []

    def counting(text, voice, rate, pitch, out_path):
        calls.append((text, voice, pitch))
        return _fake_edge(text, voice, rate, pitch, out_path)

    monkeypatch.setattr(tts, "_edge_speak", counting)
    monkeypatch.setattr(tts, "sapi_available", lambda: False)

    first = tts.synthesize("品质因子 Q 越高选择性越好")
    second = tts.synthesize("品质因子 Q 越高选择性越好")

    assert first is not None and second is not None
    assert len(calls) == 1, "第二次必须命中缓存，不能再合成"
    assert calls[0][0] == "品质因子 Q 越高选择性越好"
    # 合成线程拿到的必须是配置里的音色 + 音高（改过默认值后这条会拦住「忘了接线」）
    assert calls[0][1] == tts.DEFAULT_VOICE
    assert calls[0][2] == tts.DEFAULT_PITCH
    assert calls[0][0] == "品质因子 Q 越高选择性越好"
    # 合成线程拿到的必须是配置里的音色 + 音高（改过默认值后这条会拦住「忘了接线」）
    assert calls[0][1] == tts.DEFAULT_VOICE
    assert calls[0][2] == tts.DEFAULT_PITCH
    assert first.cached is False
    assert second.cached is True
    assert second.duration_ms == 2000
    assert len(second.sentences) == 2
    assert second.sentences[-1].end_ms == 2000


def test_falls_back_to_sapi_when_edge_fails(data_root, monkeypatch):
    def boom(*_a, **_k):
        raise tts.TTSError("网络断了")

    monkeypatch.setattr(tts, "_edge_speak", boom)
    monkeypatch.setattr(tts, "sapi_available", lambda: True)
    monkeypatch.setattr(tts, "_sapi_speak", _fake_sapi)

    speech = tts.synthesize("这句话要走兜底")
    assert speech is not None
    assert speech.backend == "sapi"
    assert speech.duration_ms == 1500
    assert speech.sentences == []


def test_returns_none_when_everything_fails(data_root, monkeypatch):
    def boom(*_a, **_k):
        raise tts.TTSError("网络断了")

    monkeypatch.setattr(tts, "_edge_speak", boom)
    monkeypatch.setattr(tts, "sapi_available", lambda: False)

    # 关键：不抛异常，让上层能安静降级成纯文字
    assert tts.synthesize("全挂了") is None


def test_broken_cache_file_is_discarded(data_root, monkeypatch):
    """缓存里只有音频、没有元数据 -> 当未命中，重新合成并覆盖。"""
    monkeypatch.setattr(tts, "_edge_speak", _fake_edge)
    monkeypatch.setattr(tts, "sapi_available", lambda: False)

    key = tts.cache_key("讲稿一段话", tts.DEFAULT_VOICE, tts.DEFAULT_RATE)
    (tts.cache_dir() / f"{key}.mp3").write_bytes(b"orphan")
    speech = tts.synthesize("讲稿一段话")
    assert speech is not None
    assert speech.cached is False, "缺元数据的缓存不能当命中"


def test_precache_counts_successes(data_root, monkeypatch):
    monkeypatch.setattr(tts, "_edge_speak", _fake_edge)
    monkeypatch.setattr(tts, "sapi_available", lambda: False)
    assert tts.precache(["第一段", "第二段", "第三段"]) == 3


def test_default_voice_is_childlike():
    """角色是女童声：默认音色必须是晓伊这类少女/卡通声线，且带升调。"""
    assert tts.DEFAULT_VOICE.endswith("XiaoyiNeural"), tts.DEFAULT_VOICE
    assert tts.DEFAULT_PITCH.startswith("+"), tts.DEFAULT_PITCH


def test_speech_keeps_pitch_in_cache_key(data_root, monkeypatch):
    """同一句话两个 pitch：各合成一次，互不命中（否则听起来「改了没生效」）。"""
    calls = []

    def counting(text, voice, rate, pitch, out_path):
        calls.append(pitch)
        return _fake_edge(text, voice, rate, pitch, out_path)

    monkeypatch.setattr(tts, "_edge_speak", counting)
    monkeypatch.setattr(tts, "sapi_available", lambda: False)

    a = tts.synthesize("同一句话", pitch="+0Hz")
    b = tts.synthesize("同一句话", pitch="+15Hz")
    again = tts.synthesize("同一句话", pitch="+15Hz")
    assert a and b and again
    assert calls == ["+0Hz", "+15Hz"]
    assert again.cached is True


def test_default_voice_is_childlike():
    """角色是女童声：默认音色必须是晓伊这类少女/卡通声线，且带升调。"""
    assert tts.DEFAULT_VOICE.endswith("XiaoyiNeural"), tts.DEFAULT_VOICE
    assert tts.DEFAULT_PITCH.startswith("+"), tts.DEFAULT_PITCH


def test_speech_keeps_pitch_in_cache_key(data_root, monkeypatch):
    """同一句话两个 pitch：各合成一次，互不命中（否则听起来「改了没生效」）。"""
    calls = []

    def counting(text, voice, rate, pitch, out_path):
        calls.append(pitch)
        return _fake_edge(text, voice, rate, pitch, out_path)

    monkeypatch.setattr(tts, "_edge_speak", counting)
    monkeypatch.setattr(tts, "sapi_available", lambda: False)

    a = tts.synthesize("同一句话", pitch="+0Hz")
    b = tts.synthesize("同一句话", pitch="+15Hz")
    again = tts.synthesize("同一句话", pitch="+15Hz")
    assert a and b and again
    assert calls == ["+0Hz", "+15Hz"]
    assert again.cached is True


# ------------------------------------------------------------ 兜底音色不能永久顶替（§13.65）
def _fake_sapi(text, voice, rate, out_path):
    out_path.write_bytes(b"RIFF" + b"0" * 2000)
    return 1500, []


def test_sapi_cache_is_marked_and_returned_when_offline(data_root, monkeypatch):
    """断网时用 SAPI 兜底、并且缓存起来（下次断网不用再合一遍）。"""
    monkeypatch.setattr(tts, "_edge_speak", lambda *a: (_ for _ in ()).throw(RuntimeError("断网")))
    monkeypatch.setattr(tts, "_sapi_speak", _fake_sapi)
    monkeypatch.setattr(tts, "sapi_available", lambda: True)

    speech = tts.synthesize("这一页讲选频网络")
    assert speech is not None and speech.backend == "sapi"
    again = tts.peek_cache("这一页讲选频网络")
    assert again is not None and again.backend == "sapi"


def test_cached_sapi_is_upgraded_once_network_returns(data_root, monkeypatch):
    """**这就是女童声消失的根因**：SAPI 缓存不能算命中，联网后必须换回 edge。"""
    monkeypatch.setattr(tts, "_edge_speak", lambda *a: (_ for _ in ()).throw(RuntimeError("断网")))
    monkeypatch.setattr(tts, "_sapi_speak", _fake_sapi)
    monkeypatch.setattr(tts, "sapi_available", lambda: True)
    assert tts.synthesize("品质因子越高选择性越好").backend == "sapi"

    # 网络恢复
    monkeypatch.setattr(tts, "_edge_speak", _fake_edge)
    tts.reset_edge_state()
    speech = tts.synthesize("品质因子越高选择性越好")
    assert speech is not None and speech.backend == "edge"
    assert tts.peek_cache("品质因子越高选择性越好").backend == "edge"
    # 旧的兜底音频要清掉，别占着磁盘
    key = tts.cache_key("品质因子越高选择性越好", tts.DEFAULT_VOICE, tts.DEFAULT_RATE, tts.DEFAULT_PITCH)
    assert not (tts.cache_dir() / f"{key}.wav").exists()


def test_offline_reuses_sapi_without_resynthesis(data_root, monkeypatch):
    """断网期间反复播放同一句：不该每句都重新合一遍 SAPI。"""
    calls = []

    def sapi(text, voice, rate, out_path):
        calls.append(text)
        return _fake_sapi(text, voice, rate, out_path)

    monkeypatch.setattr(tts, "_edge_speak", lambda *a: (_ for _ in ()).throw(RuntimeError("断网")))
    monkeypatch.setattr(tts, "_sapi_speak", sapi)
    monkeypatch.setattr(tts, "sapi_available", lambda: True)

    tts.synthesize("同一句兜底")
    tts.reset_edge_state()
    again = tts.synthesize("同一句兜底")
    assert again is not None and again.backend == "sapi"
    assert calls == ["同一句兜底"], "第二次应该直接复用缓存"


def test_repeated_edge_failures_enter_cooldown(data_root, monkeypatch):
    """连续失败两次就冷却，别让预合成 59 段每句都等超时。"""
    tried = []

    def boom(*a):
        tried.append(1)
        raise RuntimeError("断网")

    monkeypatch.setattr(tts, "_edge_speak", boom)
    monkeypatch.setattr(tts, "sapi_available", lambda: False)

    tts.synthesize("第一句")
    tts.synthesize("第二句")
    assert len(tried) == 2
    assert tts.edge_cooling() is True

    tts.synthesize("第三句")
    assert len(tried) == 2, "冷却期间不该再去试 edge"
