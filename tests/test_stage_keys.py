"""舞台窗口的键盘约定（§13.49）。

重点：**带 Ctrl/Alt/Win 的组合一律不当控制键** —— Ctrl+Alt+Space 这类是全局
功能（PTT 等）的，以前会被舞台当成「开始/暂停讲解」，只在舞台有焦点时中招。
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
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
    win.command.connect(events.append)
    win._events = events  # 挂上去方便断言
    yield win
    win.close()


def _press(win: StageWindow, key, mods=Qt.NoModifier) -> None:
    event = QKeyEvent(QKeyEvent.KeyPress, key, mods)
    win.keyPressEvent(event)


def test_plain_space_toggles(stage):
    """裸 Space 仍然要能开始/暂停——这是舞台的主控制键。"""
    _press(stage, Qt.Key_Space)
    assert stage._events == ["toggle"]


def test_ctrl_alt_space_is_ignored(stage):
    """Ctrl+Alt+Space 是给 PTT 的，舞台不许顺手把讲解暂停掉。"""
    _press(stage, Qt.Key_Space, Qt.ControlModifier | Qt.AltModifier)
    assert stage._events == []


def test_ctrl_space_is_ignored(stage):
    """Ctrl+Space（输入法全半角）同样不该触发讲解控制。"""
    _press(stage, Qt.Key_Space, Qt.ControlModifier)
    assert stage._events == []


def test_alt_arrow_is_ignored(stage):
    """Alt+方向键在 Windows 是系统菜单/历史导航，舞台不该抢。"""
    _press(stage, Qt.Key_Right, Qt.AltModifier)
    assert stage._events == []


def test_shift_does_not_block_normal_keys(stage):
    """Shift 不拦：本窗口没有 Shift 绑定，保留正常输入习惯。"""
    _press(stage, Qt.Key_Right, Qt.ShiftModifier)
    assert stage._events == ["next"]
