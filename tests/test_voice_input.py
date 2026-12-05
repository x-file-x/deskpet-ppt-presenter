from __future__ import annotations

import pytest

from ui.voice_input import (
    DEFAULT_PTT,
    PttKey,
    MicRecorder,
    PTTHotkey,
    mic_available,
    parse_ptt_key,
    ptt_pressed_now,
)


# ------------------------------------------------------------ 快捷键解析（§13.49）
def test_parse_default_is_ctrl_alt_d():
    """默认键是 Ctrl+Alt+D —— 不是 Space（会和 PPT 放映/舞台控制/输入法打架）。"""
    key = parse_ptt_key(DEFAULT_PTT)
    assert (key.ctrl, key.alt, key.shift, key.win) == (True, True, False, False)
    assert key.vk == 0x44  # D
    assert key.label == "Ctrl+Alt+D"


def test_default_ptt_is_not_space():
    """回归护栏：任何把默认键改回 space 的改动都必须先过这一关。"""
    assert parse_ptt_key(DEFAULT_PTT).vk != 0x20
    assert "space" not in DEFAULT_PTT


def test_parse_tolerates_spacing_and_case():
    a = parse_ptt_key("  Ctrl + Alt + V ")
    b = parse_ptt_key("ctrl+alt+v")
    assert a == b and a.vk == 0x56


def test_parse_single_key_f9():
    key = parse_ptt_key("f9")
    assert key.vk == 0x78  # F9
    assert not (key.ctrl or key.alt or key.shift or key.win)


def test_parse_with_shift():
    key = parse_ptt_key("ctrl+shift+f8")
    assert key.shift and key.ctrl and not key.alt
    assert key.vk == 0x77


def test_parse_unknown_falls_back_to_default():
    """配置写错不许让功能静默：回退默认键。"""
    assert parse_ptt_key("ctrl+alt+bogus") == parse_ptt_key(DEFAULT_PTT)
    assert parse_ptt_key("banana") == parse_ptt_key(DEFAULT_PTT)


def test_parse_missing_main_key_falls_back():
    """只写修饰键（ctrl+alt）没有主键 -> 回退默认。"""
    assert parse_ptt_key("ctrl+alt") == parse_ptt_key(DEFAULT_PTT)


def test_parse_empty_falls_back_quietly():
    assert parse_ptt_key("") == parse_ptt_key(DEFAULT_PTT)
    assert parse_ptt_key(None) == parse_ptt_key(DEFAULT_PTT)


# ------------------------------------------------------------ 按住判定
def test_ptt_pressed_now_requires_all_parts(monkeypatch):
    """主键+要求的修饰键全按才算按住；少一个都不行。"""
    import ui.voice_input as vi

    held: set[int] = set()
    monkeypatch.setattr(vi, "key_down", lambda vk: vk in held)
    spec = parse_ptt_key("ctrl+alt+d")

    held = {0x44}  # 只有 D
    assert not ptt_pressed_now(spec)
    held = {0x11, 0x44}  # Ctrl+D，缺 Alt
    assert not ptt_pressed_now(spec)
    held = {0x11, 0x12, 0x44}  # Ctrl+Alt+D
    assert ptt_pressed_now(spec)
    held = {0x11, 0x12}  # 松了 D
    assert not ptt_pressed_now(spec)


def test_single_key_spec_needs_no_modifier(monkeypatch):
    import ui.voice_input as vi

    held = {0x78}  # 只有 F9
    monkeypatch.setattr(vi, "key_down", lambda vk: vk in held)
    assert ptt_pressed_now(parse_ptt_key("f9"))


# ------------------------------------------------------------ 状态机
def test_hotkey_poll_transitions():
    """模拟轮询：按住 -> pressed 一次；松开 -> released 一次。"""
    hk = PTTHotkey("ctrl+alt+d")
    events = []
    hk.pressed.connect(lambda: events.append("press"))
    hk.released.connect(lambda: events.append("release"))

    for down in (True, True, False):
        if down and not hk._down:
            hk._down = True
            hk.pressed.emit()
        elif not down and hk._down:
            hk._down = False
            hk.released.emit()
    assert events == ["press", "release"]


def test_hotkey_disable_while_down_emits_release():
    """正按着的时候关开关：必须补一个 released，别让录音挂死。"""
    hk = PTTHotkey()
    events = []
    hk.released.connect(lambda: events.append("release"))
    hk._down = True
    hk.set_enabled(False)
    assert events == ["release"]
    assert hk._down is False


def test_set_spec_while_down_releases():
    hk = PTTHotkey("ctrl+alt+d")
    events = []
    hk.released.connect(lambda: events.append("release"))
    hk._down = True
    hk.set_spec("ctrl+alt+v")
    assert events == ["release"] and hk.spec.vk == 0x56


# ------------------------------------------------------------ 真麦克风（有设备才跑）
@pytest.mark.skipif(not mic_available(), reason="没有录音设备")
def test_mic_recorder_short_capture():
    rec = MicRecorder()
    assert rec.start()
    import time

    time.sleep(0.4)
    pcm = rec.stop()
    assert rec.recording is False
    assert len(pcm) >= 0.3 * 2 * 16000 * 0.5  # 至少半秒的一半
    assert rec.duration_ms >= 300
    # 没在录音时 stop 安全返回空
    assert rec.stop() == b""
