"""按住说话（PTT）：麦克风录音 + 全局热键轮询。

两个组件，都不依赖主窗口焦点：

**MicRecorder** —— QAudioSource 推模式录 16kHz/单声道/Int16，
`start()` 后数据进 QBuffer，`stop()` 返回 pcm bytes 交给 `infra.stt`。
采样参数是 whisper 的原生格式，**不做任何转码**（绕过 PyAV 的前提）。

**PTTHotkey** —— `RegisterHotKey` 只能收"按下"事件、拿不到"松开"，
做不了按住说话；低级键盘钩子（WH_KEYBOARD_LL）能做但崩一次会拖累全局键盘。
所以用最土的办法：**50ms QTimer 轮询 `GetAsyncKeyState`**——20 行代码、
零钩子、崩了也只是自己不响应。代价是松开后最多 50ms 才停录音，无所谓。

**默认键 `Ctrl+Alt+D`，不是 `Ctrl+Alt+Space`**（2026-11-14 改）：
Space 被太多地方占用 —— PowerPoint/WPS 放映是"下一页"、我们的舞台窗口是
"开始/暂停讲解"、中文输入法里 Ctrl+Space 切全半角。而且组合键里的 Space
**照样会透传给前台窗口**（我们只监听不拦截），于是"按住说话"会顺带翻页
或暂停讲解。换成 D（Dialogue）后，放映页、舞台窗口、输入法都没绑定，
透传也无害。`voice.ptt_key` 可改，见 `parse_ptt_key`。
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass

from PySide6.QtCore import QBuffer, QIODevice, QObject, QTimer, Signal
from PySide6.QtMultimedia import QAudioFormat, QAudioSource, QMediaDevices

from infra import log

log = log.get("voice-input")

SAMPLE_RATE = 16000

# Windows 虚拟键码（ctypes 直接用，不引 win32api）
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_LWIN = 0x5B
VK_RWIN = 0x5C

# 主键名 -> VK
_MAIN_KEYS = {
    "space": 0x20,
    "enter": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "`": 0xC0,
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},  # a-z -> 0x41..
    **{str(d): 0x30 + d for d in range(10)},  # 0-9
    **{f"f{i}": 0x6F + i for i in range(1, 13)},  # f1..f12 -> 0x70..
}

DEFAULT_PTT = "ctrl+alt+d"

# 托盘菜单里的预设：默认那个排第一
PRESETS = (
    ("ctrl+alt+d", "Ctrl+Alt+D（默认）"),
    ("ctrl+alt+v", "Ctrl+Alt+V"),
    ("ctrl+alt+q", "Ctrl+Alt+Q"),
    ("f9", "F9（单键）"),
)


@dataclass(frozen=True)
class PttKey:
    """一个 PTT 组合：主键 VK + 修饰键集合。"""

    vk: int
    ctrl: bool = False
    alt: bool = False
    shift: bool = False
    win: bool = False

    @property
    def label(self) -> str:
        """托盘/日志里显示用：Ctrl+Alt+D。"""
        parts = []
        if self.ctrl:
            parts.append("Ctrl")
        if self.alt:
            parts.append("Alt")
        if self.shift:
            parts.append("Shift")
        if self.win:
            parts.append("Win")
        name = next((k for k, v in _MAIN_KEYS.items() if v == self.vk), "?")
        parts.append(name.upper() if len(name) == 1 else name.capitalize())
        return "+".join(parts)


# 默认键的解析结果缓存：parse_ptt_key 回退时用，避免递归
_DEFAULT_KEY = PttKey(_MAIN_KEYS["d"], ctrl=True, alt=True)


def parse_ptt_key(spec: str | None) -> PttKey:
    """`"ctrl+alt+d"` -> PttKey。宽松解析（大小写/空格都容忍）。

    非法或缺少主键一律回退默认 —— 配置写错不该让功能彻底静默，
    但要在日志里留痕（启动时打一行生效键）。
    """
    raw = (spec or "").strip().lower().replace(" ", "")
    ctrl = alt = shift = win = False
    vk: int | None = None
    bad: str | None = None
    for token in (raw.split("+") if raw else []):
        if not token:
            continue
        if token in ("ctrl", "control"):
            ctrl = True
        elif token in ("alt", "option"):
            alt = True
        elif token == "shift":
            shift = True
        elif token in ("win", "meta", "super", "cmd"):
            win = True
        elif token in _MAIN_KEYS and vk is None:
            vk = _MAIN_KEYS[token]
        else:
            bad = token
            break
    if bad is not None:
        log.warning("PTT 快捷键 %r 里有无法识别的键 %r，回退 %s", spec, bad, DEFAULT_PTT)
        return _DEFAULT_KEY
    if vk is None:
        if raw:  # 空配置不吵人（用户就是没写）
            log.warning("PTT 快捷键 %r 缺少主键，回退 %s", spec, DEFAULT_PTT)
        return _DEFAULT_KEY
    return PttKey(vk, ctrl=ctrl, alt=alt, shift=shift, win=win)


def key_down(vk: int) -> bool:
    """AsyncKeyState 的最高位 = 当下按着。轮询场景用它就够。"""
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
    except Exception:  # 非 Windows / 权限受限
        return False


def ptt_pressed_now(spec: PttKey) -> bool:
    """当前键盘状态下是否处于 PTT 按住中。拆出来是为了能脱网单测。"""
    if not key_down(spec.vk):
        return False
    if spec.ctrl and not key_down(VK_CONTROL):
        return False
    if spec.alt and not key_down(VK_MENU):
        return False
    if spec.shift and not key_down(VK_SHIFT):
        return False
    if spec.win and not (key_down(VK_LWIN) or key_down(VK_RWIN)):
        return False
    return True


class MicRecorder(QObject):
    """按下开始录、松开停。一次只有一段，重复 start 会先丢弃上一段。"""

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._source: QAudioSource | None = None
        self._buffer: QBuffer | None = None
        self._started_ms: float = 0.0

    @property
    def recording(self) -> bool:
        return self._source is not None

    def start(self) -> bool:
        if self.recording:
            self.discard()
        dev = QMediaDevices.defaultAudioInput()
        if dev.isNull():
            log.warning("没有可用的麦克风")
            return False
        fmt = QAudioFormat()
        fmt.setSampleRate(SAMPLE_RATE)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.Int16)
        if not fmt.isValid():
            log.warning("16k/mono/Int16 不被设备支持")
            return False
        self._buffer = QBuffer()
        self._buffer.open(QIODevice.WriteOnly)
        self._source = QAudioSource(dev, fmt)
        self._source.start(self._buffer)
        import time

        self._started_ms = time.perf_counter() * 1000
        return True

    def stop(self) -> bytes:
        """结束录音并返回 pcm。没在录音返回 b\"\"。"""
        if not self.recording:
            return b""
        import time

        self._duration_ms = int(time.perf_counter() * 1000 - self._started_ms)
        self._source.stop()
        self._source.deleteLater()
        self._source = None
        self._buffer.close()
        data = bytes(self._buffer.data())
        self._buffer.deleteLater()
        self._buffer = None
        return data

    def discard(self) -> None:
        self.stop()

    @property
    def duration_ms(self) -> int:
        return getattr(self, "_duration_ms", 0)


class PTTHotkey(QObject):
    """按住配置的键说话。轮询实现，pressed/released 各发一次。"""

    pressed = Signal()
    released = Signal()

    POLL_MS = 50

    def __init__(self, spec: str = DEFAULT_PTT, parent: QObject | None = None):
        super().__init__(parent)
        self._timer = QTimer(self)
        self._timer.setInterval(self.POLL_MS)
        self._timer.timeout.connect(self._poll)
        self._down = False  # PTT 是否已处于按住中（防重复触发）
        self.enabled = False  # 托盘开关联动；关着时不轮询
        self.spec = parse_ptt_key(spec)

    @property
    def label(self) -> str:
        return self.spec.label

    def set_spec(self, spec: str) -> None:
        """换键。正按着旧键时先补一个 released，避免录音挂死。"""
        if self._down:
            self._down = False
            self.released.emit()
        self.spec = parse_ptt_key(spec)
        log.info("PTT 快捷键：%s", self.spec.label)

    def set_enabled(self, on: bool) -> None:
        self.enabled = on
        if not on and self._down:
            # 关开关时正按着：当成松开处理，别让录音挂死
            self._down = False
            self.released.emit()
        if on:
            self._timer.start()
        else:
            self._timer.stop()

    def _poll(self) -> None:
        now = ptt_pressed_now(self.spec)
        if now and not self._down:
            self._down = True
            self.pressed.emit()
        elif not now and self._down:
            self._down = False
            self.released.emit()


def mic_available() -> bool:
    try:
        return not QMediaDevices.defaultAudioInput().isNull()
    except Exception:
        return False


if sys.platform != "win32":  # pragma: no cover
    # GetAsyncKeyState 在非 Windows 无意义：键全为"没按"，PTT 静默不触发
    pass
