"""舞台鼠标翻页（§13.59）：单击幻灯片 = 下一页，拖动不算。

为什么要单独测「拖动不算」：舞台一直是**按住画面拖窗口**的，
如果松手就翻页，用户每挪一次窗口就会翻一页。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent, QWheelEvent
from PySide6.QtWidgets import QApplication

from ui.stage_window import StageWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def stage(qapp):
    win = StageWindow()
    events: list[str] = []
    win.clicked.connect(lambda: events.append("clicked"))
    win.wheel.connect(lambda d: events.append(f"wheel{d}"))
    win.command.connect(events.append)
    win._events = events
    yield win
    win.close()


def _send(win, kind, x, y, buttons, gx=None, gy=None):
    local = QPointF(x, y)
    glob = QPointF(x if gx is None else gx, y if gy is None else gy)
    event = QMouseEvent(kind, local, glob, Qt.LeftButton, buttons, Qt.NoModifier)
    if kind == QEvent.MouseButtonPress:
        win.mousePressEvent(event)
    elif kind == QEvent.MouseMove:
        win.mouseMoveEvent(event)
    else:
        win.mouseReleaseEvent(event)


def test_click_on_slide_requests_next(stage):
    _send(stage, QEvent.MouseButtonPress, 300, 300, Qt.LeftButton)
    _send(stage, QEvent.MouseButtonRelease, 300, 300, Qt.NoButton)
    assert stage._events == ["clicked"]


def test_drag_does_not_request_next(stage):
    """按住拖窗口（超过系统拖拽阈值）松手：只移动，不翻页。"""
    _send(stage, QEvent.MouseButtonPress, 300, 300, Qt.LeftButton)
    _send(stage, QEvent.MouseMove, 380, 360, Qt.LeftButton, gx=380, gy=360)
    _send(stage, QEvent.MouseButtonRelease, 380, 360, Qt.NoButton)
    assert stage._events == [], "拖窗口不该顺手翻页"


def test_click_on_control_bar_does_not_flip(stage):
    """底部状态条不是幻灯片，点它不翻页。"""
    y = stage.height() - 10
    _send(stage, QEvent.MouseButtonPress, 200, y, Qt.LeftButton)
    _send(stage, QEvent.MouseButtonRelease, 200, y, Qt.NoButton)
    assert stage._events == []


def test_click_on_title_strip_does_not_flip(stage):
    """窗口化时顶部 34px 是拖动/双击最大化区，别抢它的单击。"""
    _send(stage, QEvent.MouseButtonPress, 300, 10, Qt.LeftButton)
    _send(stage, QEvent.MouseButtonRelease, 300, 10, Qt.NoButton)
    assert stage._events == []


def test_keyboard_still_works(stage):
    """键盘翻页必须原样保留（→ 发 next，← 发 prev）。"""
    from PySide6.QtGui import QKeyEvent

    stage.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Right, Qt.NoModifier))
    stage.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Left, Qt.NoModifier))
    assert stage._events == ["next", "prev"]


def test_click_that_just_activated_window_does_not_flip(stage):
    """点第一下只是把窗口切到前台，不该顺手翻页（辅助模式里要放大窗口踩过，§13.61）。"""
    import time

    stage._activated_at = time.monotonic()
    _send(stage, QEvent.MouseButtonPress, 300, 300, Qt.LeftButton)
    _send(stage, QEvent.MouseButtonRelease, 300, 300, Qt.NoButton)
    assert stage._events == []

    stage._activated_at = time.monotonic() - 1.0
    _send(stage, QEvent.MouseButtonPress, 300, 300, Qt.LeftButton)
    _send(stage, QEvent.MouseButtonRelease, 300, 300, Qt.NoButton)
    assert stage._events == ["clicked"]


def _wheel(win, dy, x=300, y=300):
    ev = QWheelEvent(
        QPointF(x, y), QPointF(x, y), QPoint(0, 0), QPoint(0, dy),
        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
    )
    win.wheelEvent(ev)


def test_wheel_down_next_up_prev(stage):
    """滚轮翻页（§13.63）：向下滚 = 下一页，向上滚 = 上一页。"""
    stage._wheel_at = 0
    _wheel(stage, -120)
    assert stage._events == ["wheel1"]
    stage._wheel_at = 0
    _wheel(stage, 120)
    assert stage._events == ["wheel1", "wheel-1"]


def test_wheel_is_throttled(stage):
    """触控板一次滑动会连发几十个事件，不能一路翻到底。"""
    stage._wheel_at = 0
    _wheel(stage, -120)
    _wheel(stage, -120)
    _wheel(stage, -120)
    assert stage._events == ["wheel1"]


def _wheel(win, dy, x=300, y=300):
    ev = QWheelEvent(
        QPointF(x, y), QPointF(x, y), QPoint(0, 0), QPoint(0, dy),
        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
    )
    win.wheelEvent(ev)


def test_wheel_down_next_up_prev(stage):
    """滚轮翻页（§13.63）：向下滚 = 下一页，向上滚 = 上一页。"""
    stage._wheel_at = 0
    _wheel(stage, -120)
    assert stage._events == ["wheel1"]
    stage._wheel_at = 0
    _wheel(stage, 120)
    assert stage._events == ["wheel1", "wheel-1"]


def test_wheel_is_throttled(stage):
    """触控板一次滑动会连发几十个事件，不能一路翻到底。"""
    stage._wheel_at = 0
    _wheel(stage, -120)
    _wheel(stage, -120)
    _wheel(stage, -120)
    assert stage._events == ["wheel1"]
