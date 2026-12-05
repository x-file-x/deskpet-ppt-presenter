"""对话气泡 -> 讲稿气泡的接管（§13.51）。

问题的本质：`say()` 发的临时气泡（对话回答/提示）和讲解布局不是一个坐标系。
讲稿接管时如果沿用对话框的几何，就会出现「文字消失 / 脱离人物 / 高度不够被截」。

`should_rebuild_bubble` 是那次决策的纯函数版本，这组测试保证：
- 临时气泡**永远**重建（不管同页不同页、能不能复用）
- 正常讲稿段之间仍然能做到「同页原地换字」（不闪）
"""

from __future__ import annotations

from ui.app import should_rebuild_bubble


def _decide(**kw):
    base = dict(visible=True, say_active=False, same_slide=True, clamped=False, can_reuse=True)
    base.update(kw)
    return should_rebuild_bubble(**base)


def test_temp_bubble_always_rebuilds():
    """对话回答显示中 -> 讲稿接管：必须重建（位置/高度/定时器都要重来）。"""
    assert _decide(say_active=True) is True
    # 哪怕尺寸“看起来够用”也不许复用
    assert _decide(say_active=True, can_reuse=True) is True
    assert _decide(say_active=True, same_slide=False, can_reuse=True) is True


def test_same_slide_keeps_position_without_rebuild():
    """同一页、没被屏幕夹过：原地换字，避免每段闪一下（§13.45 的行为要保住）。"""
    assert _decide() is False


def test_new_slide_reuses_size_when_possible():
    """换页但几何相近：可以复用，省一次 setGeometry 的闪。"""
    assert _decide(same_slide=False, can_reuse=True) is False


def test_new_slide_rebuilds_when_size_differs():
    assert _decide(same_slide=False, can_reuse=False) is True


def test_clamped_bubble_rebuilds():
    """角色走到屏幕边、气泡被夹过：相对位置已经保不住，下次开口重排。"""
    assert _decide(clamped=True, can_reuse=False) is True


def test_invisible_bubble_rebuilds():
    assert _decide(visible=False, can_reuse=False) is True


# ---------------------------------------------------------------- 空文本防护（§13.52）
import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication

from ui.bubble_window import BubbleWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def bubble(qapp):
    w = BubbleWindow()
    yield w
    w.close()


def test_update_text_ignores_empty(bubble):
    """空串不许把气泡清成空框——真正收起来走 hide_bubble()。

    这是「说着说着字没了」的最后一道闸：上游任何路径误发空文本，
    气泡都保留上一帧，不会出现「框在、字没有」（§13.52）。
    """
    bubble.show_text("这一页讲的是选频网络。", QRect(0, 0, 300, 100), QPoint(150, 110))
    before = bubble.visible_text()
    assert before
    bubble.update_text("")
    assert bubble.visible_text() == before
    bubble.update_text("   ")
    assert bubble.visible_text() == before


def test_show_text_ignores_empty(bubble):
    """空段不该建立一个空壳气泡。"""
    bubble.show_text("", QRect(0, 0, 300, 100), QPoint(150, 110))
    assert not bubble.isVisible()
    assert bubble.text() == ""


# ---------------------------------------------------------------- 窗口被搬走后文字跑出去（§13.53）
def test_drifted_tracks_window_move(bubble):
    """刚排完版不算漂；窗口被角色带走之后必须报漂。"""
    bubble.show_text("这一页讲的是选频网络。", QRect(100, 200, 300, 100), QPoint(250, 310))
    assert bubble.drifted is False
    bubble.move(100 + 180, 200 - 40)  # 角色走位：窗口被整体搬走
    assert bubble.drifted is True


def test_label_stays_inside_after_window_move(bubble):
    """**用户截图那个 bug**：窗口被搬走后再换字，文字必须还在框里。

    旧实现用 `_body`（上次排版的全局矩形）减窗口位置算 label 坐标，窗口一动
    label 就整体偏出去 —— 框还在、字没了，`visible_text()` 却仍然非空，
    所以看门狗也抓不到（§13.53）。
    """
    bubble.show_text("这一页讲的是选频网络。", QRect(100, 200, 300, 100), QPoint(250, 310))
    bubble.move(280, 160)                       # 走了 180,-40
    bubble.update_text("品质因子越高，选择性越好。")
    assert bubble.text_visible_ratio() > 0.95


def test_center_label_follows_current_geometry(bubble):
    """`_center_label` 只认窗口几何：哪怕 `_body` 被写坏，文字也不许跑出去。"""
    bubble.show_text("这一页讲的是选频网络。", QRect(100, 200, 300, 100), QPoint(250, 310))
    bubble._body = QRect(9999, 9999, 300, 100)  # 人为制造「脏」的排版框
    bubble.update_text("换个字")
    assert bubble.text_visible_ratio() > 0.95


def test_refit_grows_height_keeping_position(bubble):
    """同页换段：位置不许动，但高度要跟上长句，否则下半截被裁。"""
    bubble.show_text("短句。", QRect(100, 200, 300, 60), QPoint(250, 310))
    x, y, short_h = bubble.x(), bubble.y(), bubble.height()
    long_text = "这一页讲的是选频网络，品质因子越高选择性越好，但带宽会变窄。" * 2
    assert bubble.refit(long_text, visible=long_text) is True
    assert (bubble.x(), bubble.y()) == (x, y)      # 位置锁住
    assert bubble.height() > short_h               # 高度长了
    assert bubble.text_visible_ratio() > 0.95


def test_refit_is_noop_when_text_fits(bubble):
    bubble.show_text("这一页讲的是选频网络。", QRect(100, 200, 300, 100), QPoint(250, 310))
    assert bubble.refit("品质因子越高越好。") is False


def test_should_rebuild_when_window_drifted():
    """同页锁位期间角色走位 → 锁的位置已经不是布局位置，必须重建。"""
    assert _decide(drifted=True) is True
    assert _decide(drifted=False) is False
