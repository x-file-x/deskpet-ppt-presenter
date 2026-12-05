"""BubbleWindow：语言气泡（方案 §3.1）。

独立小窗，随内容自适应尺寸；尾巴指向宠物。
坐标一律由 PresenterEngine 给（全局坐标），这里只做绘制，不自己算位置。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QLabel, QWidget

from ui.fonts import ui_font

TAIL = 12  # 尾巴长度
PADDING = 14
RADIUS = 12

DEFAULT_KIND = "fact"

# 边框只有一种：实线、固定粗细，颜色在设置里换（托盘 →「气泡…」）。
#
# 早先版本按段落类型换边框（实线/虚线、三种颜色、两种粗细），结果每切一段
# 都要重画一遍边框 + 重设文字色，肉眼看到的是「文字卡一下」。
# 现在边框与类型解耦：换类型只换底色和左侧竖条，边框始终是同一支笔。
DEFAULT_BORDER = "#A0B4C8"
BORDER_WIDTH = 1.2
TEXT_COLOR = "#23303D"

# 三种段落 → 底色 + 左侧竖条。**不碰边框，也不碰尺寸**：
# 样式里没有任何影响布局的参数，换类型只要重绘一次。
#
# | kind    | 想说的事       | 底色 | 竖条 |
# |---------|---------------|------|------|
# | fact    | PPT 上写了什么 | 纯白 | 无（默认态不需要标记） |
# | insight | 我的判断       | 暖黄 | 琥珀 |
# | extra   | 外面查来的     | 淡蓝 | 蓝 |
# | chat    | 问答的回答     | 浅青灰 | 青（一眼看出「这不是稿子」） |
BUBBLE_STYLES: dict[str, dict] = {
    "fact": {
        "bg": (255, 255, 255),
        "accent": None,
    },
    "insight": {
        "bg": (255, 247, 228),
        "accent": (224, 160, 58),
    },
    "extra": {
        "bg": (242, 247, 254),
        "accent": (74, 125, 196),
    },
    # 对话回答：和三种讲稿类型都不撞色，因为它是「临场说的」而不是「写好的」
    "chat": {
        "bg": (242, 247, 246),
        "accent": (78, 156, 142),
    },
}


class BubbleWindow(QWidget):
    def __init__(
        self,
        font_scale: float = 1.0,
        opacity: float = 0.95,
        border_color: str | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
            | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        self._bg_opacity = opacity
        self._side = "top"
        self._anchor = QPoint(0, 0)
        # 上一次真正排版用的框（不含尾巴）。段与段之间靠它判断「要不要重排」。
        self._body: QRect | None = None
        # **布局**给的框（全局坐标）。`_body` 会跟着窗口移动，这个不动 ——
        # 两者一旦对不上，就说明窗口被外部搬走了（角色走动时就会，§13.53）。
        self._layout_body: QRect | None = None
        # 上一次排版用的**整段**文字。`_label` 里可能只有已打出的前半截，
        # 高度必须是按整段算出来的，否则打字机会把气泡越撑越大（§13.45）。
        self._full_text: str = ""
        # 当前段落类型：fact / insight / extra。老讲稿没有 kind 字段，落到 fact。
        self._kind = DEFAULT_KIND
        # 边框颜色来自设置（ui.bubble.border_color）。非法值退回默认，不抛异常。
        self._border = QColor(border_color or DEFAULT_BORDER)
        if not self._border.isValid():
            self._border = QColor(DEFAULT_BORDER)

        self._label = QLabel(self)
        self._label.setWordWrap(True)
        self._label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        # 文字色固定，**不随段落类型变** —— 换类型时改样式表会触发 QLabel 重排，
        # 段间切换就会看到文字卡一下。
        self._label.setStyleSheet(f"color:{TEXT_COLOR}; background:transparent;")
        self._label.setFont(ui_font(max(12, int(16 * font_scale))))

    # ------------------------------------------------------------ 对外
    def show_text(
        self,
        text: str,
        body: QRect,
        anchor: QPoint,
        kind: str = DEFAULT_KIND,
        visible: str | None = None,
    ) -> None:
        """建立/重排气泡。`text` 是整段（决定气泡大小），`visible` 是此刻该显示的部分。

        为什么要分开：讲稿进入一段时先发 `bubble_show`（带整段文字），紧接着第一帧
        `tick` 会把文字截成 1 个字做打字机效果 —— 如果 `show_text` 直接把整段 setText，
        用户会看到气泡「先闪一整句、再缩成一个字、再长回来」，读起来像被换掉了（§13.45）。
        几何仍按整段算，所以气泡大小不会随后续逐字增长而变。
        """
        self._apply_kind(kind)
        if not (text or "").strip():
            # 空文本不建立气泡：宁可不显示，也别给用户一个「框在、字没有」的空壳
            # （§13.52 —— 上游任何空段/空 payload 都会被这道闸拦住）
            return
        body = self._fit_body(body, text)
        self._side = self._decide_side(body, anchor)
        self._anchor = anchor

        # 窗口 = 气泡本体 + 尾巴。`paintEvent` 里本体是从 TAIL 开始画的
        # （见下面对 body 的定义），所以窗口必须比本体多出 12px，否则本体底部
        # 会被裁掉一条、文字也跟着往上顶（label y 变成负数）—— 这个 bug 早先一直在，
        # 只是 `_fit_body` 多留的 padding 把它盖住了，§13.45 顺手修掉。
        self.setGeometry(self._window_rect(body))
        # **放在 setGeometry 之后**：moveEvent 会按位移修正旧的 `_body`，
        # 这里再覆盖成新框，两者才不会串味。
        self._layout_body = QRect(body)
        self._body = QRect(body)

        local_body = body.translated(-self.geometry().topLeft())
        self._label.setGeometry(
            local_body.x() + PADDING,
            local_body.y() + PADDING * 0.7,
            local_body.width() - 2 * PADDING,
            local_body.height() - PADDING * 1.4,
        )
        self._label.setText(text if visible is None else visible)
        self._center_label()
        self._full_text = text
        if not self.isVisible():
            self.show()
        self.raise_()
        self.update()

    def _apply_kind(self, kind: str) -> bool:
        """切换段落类型。返回是否真的变了。

        **未知值一律当 fact**：老讲稿没有 kind 字段、以后新增的 kind 也走过这里，
        都不能让气泡变成一块没样式的东西。

        **只重绘，不碰 label**：早先在这里按类型换文字色（setStyleSheet），
        每换一次就触发一次 QLabel 重排，段间切换时文字会「卡」一下。
        """
        k = kind if kind in BUBBLE_STYLES else DEFAULT_KIND
        if k == self._kind:
            return False
        self._kind = k
        self.update()
        return True

    @property
    def kind(self) -> str:
        return self._kind

    def set_border_color(self, color: str) -> bool:
        """换边框颜色（设置里改完立刻生效）。非法值直接忽略，保持原色。"""
        c = QColor(color)
        if not c.isValid():
            return False
        self._border = c
        self.update()
        return True

    @property
    def border_color(self) -> str:
        return self._border.name()

    def can_reuse(self, body: QRect, anchor: QPoint, text: str, tol: int = 36) -> bool:
        """新的一段能不能「原地换字」而不重排。

        重排要走 setGeometry + raise_()，视觉上就是闪一下。同一页里连着讲的几段，
        位置和宽度本来就一样，重排纯属白闪。保守起见留两道闸：
        位置/宽度差超 36px 就重排；新文字比现在长出一截也重排（高度可能不够装）。
        """
        if not self.isVisible() or self._body is None:
            return False
        if abs(self._body.x() - body.x()) > tol or abs(self._body.y() - body.y()) > tol:
            return False
        if abs(self._body.width() - body.width()) > tol:
            return False
        if (self._anchor - anchor).manhattanLength() > tol * 2:
            return False
        # 比长度要用**整段**，不能用当前已打出的半截 —— 否则每段都会判「变长了」而重排
        if len(text) > len(self._full_text) + 8:
            return False
        return True

    def update_text(
        self, text: str | None = None, kind: str | None = None, full: str | None = None
    ) -> None:
        """原地换字/换样式，不重排。

        - `text=None`：文字不动（只换样式）
        - `text=""` / 纯空白：**忽略**（保留上一帧，不制造空框；要收起来用
          `hide_bubble()`）——§13.52
        - `full`：这一段排版用的整段文字，只在「原地换段」时传
        """
        changed = self._apply_kind(kind) if kind else False
        if full is not None:
            self._full_text = full
        if text is not None and text != self._label.text() and text.strip():
            # 空串/纯空白**不清空**：保留上一帧，别让气泡变成空框。
            # 真正需要清空走 hide_bubble()（§13.52）
            self._label.setText(text)
            # 文字长度变了要重新垂直居中：气泡高度固定（按整段算），
            # 但「现在这几个字」应该待在中间，而不是贴顶
            self._center_label()
            changed = True
        if changed:
            self.update()

    def set_anchor(self, anchor: QPoint) -> None:
        """角色被拖动时跟随：只换尾巴指向的点，不重新排版（重排会闪）。"""
        if anchor == self._anchor:
            return
        self._anchor = anchor
        self.update()

    def text(self) -> str:
        """**整段**文字（排版用）。当前已经打到哪，看 `visible_text()`。"""
        return self._full_text

    def visible_text(self) -> str:
        """气泡此刻实际显示出来的那截文字。"""
        return self._label.text()

    # ------------------------------------------------------------ 计算
    def _needed_height(self, text: str, width: float) -> int:
        """这段文字在给定宽度下需要多高（含内边距）。"""
        metrics = QFontMetrics(self._label.font())
        inner = max(1, int(max(140, width)) - 2 * PADDING)
        rect = metrics.boundingRect(
            QRect(0, 0, inner, 2000),
            Qt.TextWordWrap | Qt.TextExpandTabs,
            text,
        )
        return max(46, rect.height() + int(PADDING * 1.4) + 6)

    def _fit_body(self, body: QRect, text: str) -> QRect:
        """气泡可能被舞台边缘挤压，高度按实际排版回收。"""
        width = max(140, body.width())
        return QRect(body.x(), body.y(), width, self._needed_height(text, width))

    def _body_local(self) -> QRect:
        """本体在**当前窗口**里的本地矩形。

        和 `paintEvent` 用同一套映射 —— 窗口是唯一真相来源。早先这里是拿
        `_body`（上次排版的全局矩形）减去窗口位置算的：只要窗口被外部 `move()`
        搬过（角色走位时 `_on_pet_moved` 就会搬它），算出来的 y 会整体偏出去，
        `_label` 直接落到窗口**外面** —— 框还在、字没了，看门狗也查不出来
        （`visible_text()` 读的是 label 的文本，不是它有没有被画出来，§13.53）。
        """
        w, h = self.width(), self.height()
        if self._side == "top":
            return QRect(0, TAIL, w, max(1, h - TAIL))
        if self._side == "bottom":
            return QRect(0, 0, w, max(1, h - TAIL))
        if self._side == "left":
            return QRect(TAIL, 0, max(1, w - TAIL), h)
        return QRect(0, 0, max(1, w - TAIL), h)

    def _center_label(self) -> None:
        """把 label 垂直居中放进气泡本体里。

        为什么不用 `QLabel` 自带的 `AlignVCenter`：开了 `wordWrap` 之后它按文字
        实际高度 top 对齐，气泡是按整段定高的，于是刚开始只打出一个字时，字贴在
        框顶、下面一大片空白 —— 看着像「空框」（§13.45）。这里自己算高度再摆。
        """
        local = self._body_local()
        inner_w = max(1, local.width() - 2 * PADDING)
        shown = self._label.text()
        if not shown:
            doc_h = 0
        else:
            metrics = QFontMetrics(self._label.font())
            doc_h = metrics.boundingRect(
                QRect(0, 0, inner_w, 4000),
                Qt.TextWordWrap | Qt.TextExpandTabs,
                shown,
            ).height()
        avail = max(1, local.height() - int(PADDING * 1.4))
        top = local.y() + int(PADDING * 0.7) + max(0, (avail - doc_h) // 2)
        self._label.setGeometry(local.x() + PADDING, top, inner_w, max(doc_h + 2, 8))

    def moveEvent(self, event):
        """窗口被搬走（角色走位 / 拖拽）时，把 `_body` 一起挪。

        `_body` 是全局坐标的排版框；窗口动了它不动，后面任何一次
        `_center_label` 都会算出偏移过的位置（§13.53）。
        """
        super().moveEvent(event)
        if self._body is not None:
            delta = self.pos() - event.oldPos()
            if not delta.isNull():
                self._body = self._body.translated(delta)

    @property
    def drifted(self) -> bool:
        """窗口是否已经离开「布局定的位置」（被角色带走了）。"""
        if self._layout_body is None:
            return True
        return self.pos() != self._window_rect(self._layout_body).topLeft()

    def text_visible_ratio(self) -> float:
        """label 实际落在窗口可见范围内的比例（0~1）。

        `visible_text()` 只能证明「文字在」，不能证明「文字被画出来了」——
        这个才是用户能不能看见的判据（§13.53）。
        """
        lab = self._label.geometry()
        if lab.width() <= 0 or lab.height() <= 0:
            return 0.0
        inter = self.rect().intersected(lab)
        return max(0.0, inter.width() * inter.height()) / (lab.width() * lab.height())

    def refit(self, text: str, visible: str | None = None, kind: str | None = None) -> bool:
        """只按整段重新定高，**位置和宽度不动**。

        同页锁位时用：位置继续锁着（不闪），但框的高度必须跟上这一段 ——
        否则「上一段短、这一段长」时下半截被裁掉，用户看到的是半句话（§13.53）。
        """
        if self._body is None or not (text or "").strip():
            return False
        need = self._needed_height(text, self._body.width())
        if abs(need - self._body.height()) <= 4:
            return False
        body = QRect(self._body.x(), self._body.y(), self._body.width(), need)
        self.show_text(text, body, self._anchor, kind or self._kind, visible=visible)
        return True

    def _window_rect(self, body: QRect) -> QRect:
        """本体 + 尾巴的外框。

        和 `paintEvent` 里的方向必须严格对应（那里的本体是从 TAIL 起画的）：
        - `top`   尾巴在上 → 窗口上边 = 本体上边 - TAIL，高度 + TAIL
        - `bottom` 尾巴在下 → 窗口上边 = 本体上边，高度 + TAIL
        - `left`  尾巴在左 → 左边 - TAIL，宽度 + TAIL
        - `right` 尾巴在右 → 左边不动，宽度 + TAIL
        """
        if self._side == "top":
            return QRect(body.x(), body.y() - TAIL, body.width(), body.height() + TAIL)
        if self._side == "bottom":
            return QRect(body.x(), body.y(), body.width(), body.height() + TAIL)
        if self._side == "left":
            return QRect(body.x() - TAIL, body.y(), body.width() + TAIL, body.height())
        return QRect(body.x(), body.y(), body.width() + TAIL, body.height())

    def _decide_side(self, body: QRect, anchor: QPoint) -> str:
        cx, cy = body.center().x(), body.center().y()
        dx, dy = anchor.x() - cx, anchor.y() - cy
        if abs(dy) >= abs(dx):
            return "top" if dy < 0 else "bottom"
        return "left" if dx < 0 else "right"

    # ------------------------------------------------------------ 绘制
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        local_anchor = self._anchor - self.geometry().topLeft()
        if self._side == "top":
            body = QRectF(0, TAIL, self.width(), self.height() - TAIL)
        elif self._side == "bottom":
            body = QRectF(0, 0, self.width(), self.height() - TAIL)
        elif self._side == "left":
            body = QRectF(TAIL, 0, self.width() - TAIL, self.height())
        else:
            body = QRectF(0, 0, self.width() - TAIL, self.height())

        path = QPainterPath()
        path.addRoundedRect(body, RADIUS, RADIUS)

        # 尾巴
        tail = QPainterPath()
        if self._side in ("top", "bottom"):
            tx = min(max(local_anchor.x(), body.left() + RADIUS + 10), body.right() - RADIUS - 10)
            if self._side == "top":
                tail.moveTo(tx - TAIL * 0.6, body.top() + 1)
                tail.lineTo(tx, body.top() - TAIL)
                tail.lineTo(tx + TAIL * 0.6, body.top() + 1)
            else:
                tail.moveTo(tx - TAIL * 0.6, body.bottom() - 1)
                tail.lineTo(tx, body.bottom() + TAIL)
                tail.lineTo(tx + TAIL * 0.6, body.bottom() - 1)
        else:
            ty = min(max(local_anchor.y(), body.top() + RADIUS + 10), body.bottom() - RADIUS - 10)
            if self._side == "left":
                tail.moveTo(body.left() + 1, ty - TAIL * 0.6)
                tail.lineTo(body.left() - TAIL, ty)
                tail.lineTo(body.left() + 1, ty + TAIL * 0.6)
            else:
                tail.moveTo(body.right() - 1, ty - TAIL * 0.6)
                tail.lineTo(body.right() + TAIL, ty)
                tail.lineTo(body.right() - 1, ty + TAIL * 0.6)
        tail.closeSubpath()
        path = path.united(tail)

        style = BUBBLE_STYLES[self._kind]

        fill = QColor(*style["bg"])
        fill.setAlphaF(self._bg_opacity)
        p.setBrush(fill)
        # 边框与段落类型无关：同一支笔，颜色来自设置
        p.setPen(QPen(self._border, BORDER_WIDTH))
        p.drawPath(path)

        accent = style["accent"]
        if accent:
            # 左侧竖条：裁到气泡轮廓里画，圆角处自然收口，不用另算圆角矩形
            p.save()
            p.setClipPath(path)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(*accent))
            inset = max(4.0, RADIUS * 0.35)
            p.drawRect(QRectF(body.left(), body.top() + inset, 4.0, body.height() - inset * 2))
            p.restore()

    def hide_bubble(self) -> None:
        self.hide()
