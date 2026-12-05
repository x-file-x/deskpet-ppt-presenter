"""气泡样式对话框（托盘 →「气泡…」）。

只做一件事：选边框颜色。三种段落类型（事实/判断/延伸）共用同一个边框，
所以颜色是全局设置，不是每类各配一份 —— 早先按类型换边框，段间切换时
文字会跟着重排一次，肉眼看到的是「卡一下」。

对话框只负责取值，不写配置、不碰窗口。落盘与即时生效由 `ui/app.py` 决定，
和 `persona_dialog` 的分工保持一致。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from ui.bubble_window import DEFAULT_BORDER

# 预设都按「白 / 暖黄 / 淡蓝」三种底色都压得住来挑：太艳会抢正文，太浅看不出边框。
PRESETS: list[tuple[str, str]] = [
    ("灰蓝", "#A0B4C8"),
    ("深灰", "#7C8A99"),
    ("墨绿", "#5F8A73"),
    ("砖红", "#B5706E"),
    ("深蓝", "#4A6E9B"),
    ("米金", "#C6A96B"),
]


class BubbleDialog(QDialog):
    def __init__(self, settings: dict | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("气泡样式")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)  # 否则被置顶的桌宠压住
        self.setMinimumWidth(430)

        bubble = ((settings or {}).get("ui", {}) or {}).get("bubble", {}) or {}
        current = QColor(str(bubble.get("border_color") or DEFAULT_BORDER))
        self._color = current.name() if current.isValid() else DEFAULT_BORDER
        self._swatches: list[tuple[QPushButton, str]] = []

        self._build()
        self.adjustSize()
        self._center_on_screen()

    # ------------------------------------------------------------ 界面
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(12)

        tip = QLabel(
            "边框颜色对所有气泡生效（复述、我的判断、延伸科普共用一条边框）。\n"
            "气泡里的底色和左侧竖条表示段落类型，不受这里影响。"
        )
        tip.setWordWrap(True)
        root.addWidget(tip)

        grid = QGridLayout()
        grid.setSpacing(8)
        for i, (name, color) in enumerate(PRESETS):
            btn = QPushButton(name)
            btn.setFixedSize(120, 40)
            btn.clicked.connect(lambda _=False, c=color: self._select(c))
            self._swatches.append((btn, color))
            grid.addWidget(btn, i // 3, i % 3)
        root.addLayout(grid)

        row = QHBoxLayout()
        self._custom = QPushButton("自定义颜色…")
        self._custom.clicked.connect(self._pick_custom)
        row.addWidget(self._custom)
        self._value = QLabel()
        row.addWidget(self._value, 1)
        root.addLayout(row)

        # 预览：用真实边框粗细画一个示意气泡
        preview_wrap = QFrame()
        preview_wrap.setObjectName("previewWrap")
        preview_wrap.setStyleSheet("#previewWrap { background:#EEF1F5; border-radius:10px; }")
        pv = QVBoxLayout(preview_wrap)
        pv.setContentsMargins(14, 12, 14, 12)
        self._preview = QFrame()
        self._preview.setMinimumHeight(52)
        inner = QHBoxLayout(self._preview)
        inner.setContentsMargins(14, 10, 14, 10)
        label = QLabel("这页列了三个结论，信息流成本涨了 18%。")
        label.setStyleSheet("color:#23303D; background:transparent; border:none;")
        inner.addWidget(label)
        pv.addWidget(self._preview)
        root.addWidget(preview_wrap)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._refresh()

    # ------------------------------------------------------------ 选色
    def _select(self, color: str) -> None:
        c = QColor(color)
        if c.isValid():
            self._color = c.name()
            self._refresh()

    def _pick_custom(self) -> None:
        picked = QColorDialog.getColor(QColor(self._color), self, "选择边框颜色")
        if picked.isValid():
            self._color = picked.name()
            self._refresh()

    def _refresh(self) -> None:
        for btn, color in self._swatches:
            picked = QColor(color).name() == self._color
            border = "3px solid #23303D" if picked else "1px solid #C9D2DB"
            # 深色块上白字、浅色块上深字：不然「深蓝」「墨绿」这种标签会糊在一起
            c = QColor(color)
            luma = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
            fg = "#FFFFFF" if luma < 150 else "#1B2430"
            btn.setStyleSheet(
                "QPushButton {"
                f" background:{color}; border:{border}; border-radius:8px;"
                f" color:{fg}; font-weight:600;"
                "}"
            )
        self._value.setText(f"当前：{self._color}")
        self._preview.setStyleSheet(
            "QFrame {"
            f" background:#FFFFFF; border:2px solid {self._color}; border-radius:12px;"
            "}"
        )

    def _center_on_screen(self) -> None:
        screen = QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)

    # ------------------------------------------------------------ 取值
    def color(self) -> str:
        return self._color
