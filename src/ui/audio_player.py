"""音频播放：把 tts.Speech 交给系统声卡，并支持「说到一半被打断」。

为什么放在 `ui/` 而不是 `infra/`：`infra` 目前一行 Qt 都没有（llm/config/cache
都能脱网单测），这条边界值得保住。凡是碰 QMediaPlayer 的东西都归 ui。

三个必须做对的地方：
1. **打断要快**：`stop()` 之后立刻 `setSource(QUrl())`，否则下一段会先闪一下旧音频。
2. **失败不抛**：没声卡/格式不支持时发 `failed` 信号，让上层退回纯文字气泡。
3. **播放完成只发一次**：QMediaPlayer 的 `mediaStatusChanged` 会在 EndOfMedia 后
   重复报 LoadedMedia（实测），所以用一个 `_finished_emitted` 闸住。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer

from infra import log

log = log.get("audio")


def audio_available() -> bool:
    """有没有可用的输出设备。没有就把「语音朗读」整体禁用，别让用户点了没反应。"""
    try:
        return not QMediaDevices.defaultAudioOutput().isNull()
    except Exception:  # QtMultimedia 后端没打包进来时，连 QMediaDevices 都会炸
        return False


def audio_device_name() -> str:
    try:
        dev = QMediaDevices.defaultAudioOutput()
        return "" if dev.isNull() else dev.description()
    except Exception:
        return ""


class AudioPlayer(QObject):
    """单实例播放器：同一时刻只放一段，新的一段自动顶掉旧的。"""

    finished = Signal()
    failed = Signal(str)

    def __init__(self, volume: float = 1.0, parent=None):
        super().__init__(parent)
        self._player = QMediaPlayer(self)
        self._output = QAudioOutput(self)
        self._output.setVolume(max(0.0, min(1.0, volume)))
        self._player.setAudioOutput(self._output)
        self._player.mediaStatusChanged.connect(self._on_status)
        self._player.errorOccurred.connect(self._on_error)
        self._finished_emitted = False
        self._stopping = False

    # ------------------------------------------------------------ 控制
    def play(self, path: Path | str) -> bool:
        """开始播放。返回 False 表示这一声放不出来（调用方降级）。"""
        if not audio_available():
            self.failed.emit("没有可用的音频输出设备")
            return False
        self._finished_emitted = False
        self._stopping = False
        self._player.setSource(QUrl.fromLocalFile(str(path)))
        self._player.play()
        return True

    def stop(self) -> None:
        """立刻安静。清 source 是为了不让下一段先闪一下残留音频。"""
        self._stopping = True
        self._player.stop()
        self._player.setSource(QUrl())

    def set_volume(self, value: float) -> None:
        self._output.setVolume(max(0.0, min(1.0, float(value))))

    @property
    def playing(self) -> bool:
        return self._player.playbackState() == QMediaPlayer.PlayingState

    @property
    def position_ms(self) -> int:
        return int(self._player.position())

    # ------------------------------------------------------------ 信号
    def _on_status(self, status) -> None:
        if status == QMediaPlayer.EndOfMedia and not self._finished_emitted:
            self._finished_emitted = True
            if not self._stopping:
                self.finished.emit()

    def _on_error(self, _error, message: str) -> None:
        if self._stopping:
            return  # stop() 触发的 error 不算真失败
        log.warning("播放失败：%s", message)
        if not self._finished_emitted:
            self._finished_emitted = True
            self.failed.emit(message or "播放失败")
