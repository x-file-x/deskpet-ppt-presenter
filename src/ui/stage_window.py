"""StageWindow：幻灯片舞台（方案 §3.1 路线 A：自建渲染窗）。

无边框、可拖动、可缩放、可全屏，16:9 letterbox。宠物与气泡是**独立置顶窗口**
浮在它上面，所以这里不需要任何子控件承载宠物，坐标也不会互相污染。

窗口操作：
    单击画面      下一页（演示时的鼠标翻页；键盘 → 仍是「下一段」）
    拖拽画面      移动窗口
    拖四条边/四角  缩放
    双击顶部区域   最大化 / 还原
    F11 或 F      全屏 / 退出全屏
    M             最大化 / 还原
    Esc           全屏或最大化时先还原，否则退出讲解
"""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from infra import paths
from ui.fonts import ui_font

EDGE = 7  # 边缘缩放热区
MIN_W, MIN_H = 640, 400
TITLE_DRAG_H = 34  # 顶部拖动/双击区高度


class StageWindow(QWidget):
    command = Signal(str)  # next / prev / toggle / replay / close / auto
    clicked = Signal()     # 幻灯片上「单击」（不是拖动）：换成下一页
    wheel = Signal(int)    # 滚轮：+1 下一页 / -1 上一页（§13.63）
    resized = Signal(int, int)
    moved = Signal(int, int)

    CONTROLS_H = 46

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(MIN_W, MIN_H)

        self._pixmap: QPixmap | None = None
        self._placeholder = "把 PPT 拖到桌宠身上"
        self._page_text = ""
        self._hint = ""
        self._highlight: QRect | None = None
        self.highlight_enabled = True
        self.auto_play = True
        self._drag_offset: QPoint | None = None
        # 单击 vs 拖动：按下时先当「可能的单击」，移动超过系统拖拽阈值就取消
        self._click_candidate = False
        self._press_global = QPoint()
        # 「点一下把窗口激活」不该顺手翻页：用户想放大窗口时点第一下就翻页过（§13.61）
        self._activated_at = 0.0
        self._wheel_at = 0.0
        self._resize_edges = 0
        self._resize_origin = QRect()
        self._resize_press = QPoint()

        self.resize(1280, 720)

    # ------------------------------------------------------------ 内容
    def set_slide(self, image_path: str, index: int, total: int, title: str = "") -> None:
        self._pixmap = None
        if image_path:
            path = paths.resolve(image_path)
            if isinstance(path, Path) and path.exists():
                pix = QPixmap(str(path))
                if not pix.isNull():
                    self._pixmap = pix
        self._page_text = f"{index} / {total}" if total else ""
        self._placeholder = "这一页没有渲染图（检查是否装了 PowerPoint / LibreOffice）"
        self._hint = title
        self.update()

    def set_highlight(self, rect: QRect | None) -> None:
        self._highlight = rect
        self.update()

    def set_auto_play(self, enabled: bool) -> None:
        self.auto_play = enabled
        self.update()

    def set_loading(self, text: str) -> None:
        self._pixmap = None
        self._placeholder = text
        self._page_text = ""
        self.update()

    # ------------------------------------------------------------ 绘制
    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#101418"))

        if self._pixmap is not None:
            target = self._fit_rect()
            p.setRenderHint(QPainter.SmoothPixmapTransform, True)
            p.drawPixmap(target, self._pixmap)

            if self.highlight_enabled and self._highlight and self._highlight.isValid():
                pen = QPen(QColor(255, 176, 59, 220), 2, Qt.DashLine)
                p.setPen(pen)
                p.setBrush(QColor(255, 176, 59, 26))
                p.drawRoundedRect(self._highlight.adjusted(-4, -4, 4, 4), 8, 8)
        else:
            p.setPen(QColor("#8FA3B5"))
            p.setFont(ui_font(17))
            p.drawText(
                self.rect().adjusted(40, 40, -40, -40), Qt.AlignCenter | Qt.TextWordWrap, self._placeholder
            )

        self._paint_controls(p)

    def viewport(self) -> QRect:
        """控制条以上的可用区域，幻灯片和宠物都只在这里活动。"""
        return QRect(0, 0, self.width(), max(1, self.height() - self.CONTROLS_H))

    def _fit_rect(self) -> QRect:
        if not self._pixmap:
            return QRect()
        view = self.viewport()
        pw, ph = self._pixmap.width(), self._pixmap.height()
        scale = min(view.width() / pw, view.height() / ph)
        w, h = int(pw * scale), int(ph * scale)
        return QRect(
            view.x() + (view.width() - w) // 2,
            view.y() + (view.height() - h) // 2,
            w,
            h,
        )

    def content_rect(self) -> QRect:
        """幻灯片实际显示区域（引擎算坐标用的就是这块）。"""
        if self._pixmap is not None:
            return self._fit_rect()
        # 还没图时按 16:9 letterbox 估一个，避免首帧坐标抖动
        view = self.viewport()
        w = view.width()
        h = int(w * 9 / 16)
        if h > view.height():
            h = view.height()
            w = int(h * 16 / 9)
        return QRect(view.x() + (view.width() - w) // 2, view.y() + (view.height() - h) // 2, w, h)

    def _paint_controls(self, p: QPainter) -> None:
        bar = QRect(0, self.height() - self.CONTROLS_H, self.width(), self.CONTROLS_H)
        p.fillRect(bar, QColor(18, 24, 30, 200))

        tips = "单击/滚轮 翻页    空格 开始/暂停    → 下一段    ← 上一段    R 重讲    A 自动播放    F11 全屏    Esc 退出"
        p.setPen(QColor("#C9D6E2"))
        p.setFont(ui_font(12))
        p.drawText(bar.adjusted(16, 0, -150, 0), Qt.AlignVCenter | Qt.AlignLeft, tips)

        # 自动播放状态：开=绿灯，关=灰灯
        dot = QColor("#6FD08C") if self.auto_play else QColor("#7A8794")
        p.setBrush(dot)
        p.setPen(Qt.NoPen)
        label = "自动播放 开" if self.auto_play else "自动播放 关"
        text_w = 96
        dot_x = bar.right() - text_w - 8
        p.drawEllipse(QPoint(dot_x, bar.center().y()), 4, 4)
        p.setPen(QColor("#C9D6E2"))
        p.drawText(QRect(dot_x + 10, bar.y(), text_w, bar.height()), Qt.AlignVCenter, label)

        if self._page_text:
            p.setPen(QColor("#F0F4F8"))
            p.setFont(ui_font(13, bold=True))
            p.drawText(bar.adjusted(16, 0, -16, 0), Qt.AlignVCenter | Qt.AlignRight, self._page_text)

    # ------------------------------------------------------------ 窗口状态
    @property
    def is_fullscreen(self) -> bool:
        return self.isFullScreen()

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()
        self.setFocus(Qt.OtherFocusReason)
        self._emit_resized()

    def show_fullscreen(self) -> None:
        """开讲入口用：直接进全屏。

        注意判 `isVisible()`：`hide()` 之后 `isFullScreen()` 仍可能返回 True，
        只看全屏状态会「以为已经显示了」，结果什么都不弹。
        """
        if not (self.isVisible() and self.isFullScreen()):
            self.showFullScreen()
        self.raise_()
        self.setFocus(Qt.OtherFocusReason)
        self._emit_resized()

    def toggle_maximized(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        elif self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self.setFocus(Qt.OtherFocusReason)
        self._emit_resized()

    def _emit_resized(self) -> None:
        self.resized.emit(self.width(), self.height())

    # ------------------------------------------------------------ 交互
    def showEvent(self, event):
        super().showEvent(event)
        self.setFocus(Qt.OtherFocusReason)
        self._emit_resized()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._emit_resized()

    def moveEvent(self, event):
        super().moveEvent(event)
        self.moved.emit(self.x(), self.y())

    def keyPressEvent(self, event):
        key = event.key()
        # 带 Ctrl/Alt/Win 的组合一律不当控制键：那些是全局功能的（PTT 等），
        # 以前 Ctrl+Alt+Space 会同时触发「暂停讲解」——只在舞台有焦点时中招，
        # 排查很久（§13.49）。Shift 保留给正常输入（本窗口没有 Shift 绑定）。
        if event.modifiers() & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            super().keyPressEvent(event)
            return
        if key == Qt.Key_Space:
            self.command.emit("toggle")
        elif key in (Qt.Key_Right, Qt.Key_Down, Qt.Key_PageDown):
            self.command.emit("next")
        elif key in (Qt.Key_Left, Qt.Key_Up, Qt.Key_PageUp):
            self.command.emit("prev")
        elif key == Qt.Key_R:
            self.command.emit("replay")
        elif key == Qt.Key_A:
            self.command.emit("auto")
        elif key in (Qt.Key_F11, Qt.Key_F):
            self.toggle_fullscreen()
        elif key == Qt.Key_M:
            self.toggle_maximized()
        elif key == Qt.Key_Escape:
            if self.isFullScreen() or self.isMaximized():
                self.showNormal()
                self._emit_resized()
            else:
                self.command.emit("close")
        else:
            super().keyPressEvent(event)

    # ------------------------------------------------------------ 缩放/拖动
    def _edge_at(self, pos: QPoint) -> int:
        if self.isFullScreen() or self.isMaximized():
            return 0
        x, y = pos.x(), pos.y()
        e = 0
        if x <= EDGE:
            e |= 1
        if x >= self.width() - EDGE:
            e |= 2
        if y <= EDGE:
            e |= 4
        if y >= self.height() - EDGE:
            e |= 8
        return e

    @staticmethod
    def _cursor_for(edges: int):
        if edges in (1 | 4, 2 | 8):
            return Qt.SizeFDiagCursor
        if edges in (2 | 4, 1 | 8):
            return Qt.SizeBDiagCursor
        if edges & 3:
            return Qt.SizeHorCursor
        if edges & 12:
            return Qt.SizeVerCursor
        return Qt.ArrowCursor

    def changeEvent(self, event):
        """记下窗口刚被激活的时刻：那一下点击只用来「切到前台」，不当翻页。"""
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self._activated_at = time.monotonic()
        super().changeEvent(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        pos = event.position().toPoint()
        self._click_candidate = False   # 每次按下一律先重置，避免上一次的残留
        edges = self._edge_at(pos)
        if edges:
            self._resize_edges = edges
            self._resize_origin = self.geometry()
            self._resize_press = event.globalPosition().toPoint()
            return
        if pos.y() < self.height() - self.CONTROLS_H:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            # 顶部 34px 是拖动/双击最大化区（全屏时没有这个概念），其余区域单击 = 下一页
            self._press_global = event.globalPosition().toPoint()
            just_activated = (time.monotonic() - self._activated_at) < 0.25
            self._click_candidate = (
                not just_activated and (self.isFullScreen() or pos.y() > TITLE_DRAG_H)
            )

    def wheelEvent(self, event):
        """滚轮翻页。触控板会连发（一次滑动几十个事件），这里按 120ms 节流。"""
        delta = event.angleDelta().y()
        if not delta:
            return
        now = time.monotonic()
        if now - self._wheel_at < 0.12:
            return
        self._wheel_at = now
        self.wheel.emit(1 if delta < 0 else -1)   # 向下滚 = 下一页

    def mouseMoveEvent(self, event):
        if self._resize_edges:
            self._do_resize(event.globalPosition().toPoint())
            return
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            if (event.globalPosition().toPoint() - self._press_global).manhattanLength() > QApplication.startDragDistance():
                self._click_candidate = False   # 动了就算拖动，别在松手时翻页
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            return
        edges = self._edge_at(event.position().toPoint())
        # 内容区给个手型，提示「这里可以点」；边缘仍是缩放光标
        self.setCursor(Qt.PointingHandCursor if edges == 0 else self._cursor_for(edges))

    def mouseReleaseEvent(self, event):
        if self._resize_edges:
            self._resize_edges = 0
            self._emit_resized()
            self.moved.emit(self.x(), self.y())
            return
        if self._drag_offset is not None:
            self._drag_offset = None
            clicked = self._click_candidate
            self._click_candidate = False
            self.moved.emit(self.x(), self.y())
            if clicked:
                self.clicked.emit()

    def _do_resize(self, global_pos: QPoint) -> None:
        dx = global_pos.x() - self._resize_press.x()
        dy = global_pos.y() - self._resize_press.y()
        rect = QRect(self._resize_origin)

        if self._resize_edges & 1:
            rect.setLeft(min(rect.left() + dx, rect.right() - MIN_W))
        if self._resize_edges & 2:
            rect.setRight(max(rect.right() + dx, rect.left() + MIN_W))
        if self._resize_edges & 4:
            rect.setTop(min(rect.top() + dy, rect.bottom() - MIN_H))
        if self._resize_edges & 8:
            rect.setBottom(max(rect.bottom() + dy, rect.top() + MIN_H))

        self.setGeometry(rect)

    def mouseDoubleClickEvent(self, event):
        # 全屏时不再「双击退出全屏」：那和「单击翻页」会打架（双击第一下就翻页了）。
        # 退出全屏还有 Esc / F11，不差这一下。
        if not self.isFullScreen() and event.position().y() <= TITLE_DRAG_H:
            self.toggle_maximized()

    def center_on_screen(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        if self.isFullScreen() or self.isMaximized():
            return
        geo = screen.availableGeometry()
        self.resize(
            max(MIN_W, min(1280, int(geo.width() * 0.86))),
            max(MIN_H, min(720, int(geo.height() * 0.86))),
        )
        self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)
