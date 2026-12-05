"""演讲模式选择（拖入 PPT 之后、开讲之前）。

只做一件事：问一句「这次怎么讲」，把结果交回 app。**不写配置、不开讲、不碰引擎**
—— 和 `persona_dialog` / `bubble_dialog` 的分工保持一致。

两种模式：
- **AI 自主演讲**：现有流程，桌宠按讲稿自己讲（还带对话补充）
- **辅助演讲**：用户自己讲，桌宠负责限时提醒、随问随答、讲完补充
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from core import assist as assist_mod
from ui.fonts import ui_font


class ModeDialog(QDialog):
    """返回 `(mode, budget_min)`；用户关掉窗口返回 `None`。"""

    def __init__(self, title: str = "", slide_count: int = 0, settings: dict | None = None,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("这次怎么讲？")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)  # 否则被置顶的桌宠压住
        self.setMinimumWidth(420)
        # 用 App 统一字体：系统默认字体在部分机器上是 Light 字重，中文会发虚
        self.setFont(ui_font(14))
        self._result: tuple[str, float] | None = None

        cfg = ((settings or {}).get("assist", {}) or {})
        self._remember = QCheckBox("以后导入完直接按上次选的模式来，不再问")
        self._remember.setChecked(not bool(cfg.get("ask_mode_on_import", True)))
        self._budget = QDoubleSpinBox()
        self._budget.setRange(0, 480)
        self._budget.setDecimals(0)
        self._budget.setSuffix(" 分钟")
        self._budget.setSingleStep(5)
        self._budget.setValue(float(cfg.get("default_budget_min") or 0))
        self._budget.setSpecialValueText("不限时")

        self._title = title
        self._slides = slide_count
        self._build()
        self.adjustSize()
        self._center_on_screen()

    # ------------------------------------------------------------ 界面
    def _build(self) -> None:
        # 显式写死配色：系统是深色主题时，QDialog 底色仍是浅色、文字却跟着变浅，
        # 结果是一片「白底浅字」看不清。这里不依赖系统调色板。
        self.setStyleSheet(
            "QDialog{background:#F7F9FC;}"
            "QLabel{color:#22303D;font-size:13px;}"
            "QCheckBox{color:#4A5A6B;font-size:12px;}"
            "QDoubleSpinBox{color:#22303D;background:#FFFFFF;border:1px solid #C8D4E0;"
            "border-radius:6px;padding:3px 6px;min-width:96px;}"
            "QPushButton{color:#22303D;background:#FFFFFF;border:1px solid #C8D4E0;"
            "border-radius:8px;padding:6px 14px;}"
            "QPushButton:hover{border-color:#5C8FD6;background:#F4F8FF;}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        head = f"《{self._title}》" if self._title else "这份 PPT"
        if self._slides:
            head += f"（{self._slides} 页）"
        headline = QLabel(f"{head}准备好了。这次你想怎么讲？")
        headline.setWordWrap(True)
        root.addWidget(headline)

        root.addWidget(self._card(
            "AI 自主演讲",
            "我照着讲稿从头讲到尾，中间你可以随时问我、让我补充。",
            "auto",
        ))
        root.addWidget(self._card(
            "辅助演讲",
            "你自己讲，我在旁边补位：限时提醒、随问随答、讲完补充。"
            "开讲前跟我说一句「只有 5 分钟」，我会按进度提醒你。",
            "assist",
        ))

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("本次限时（辅助演讲用）"))
        row.addWidget(self._budget)
        row.addStretch(1)
        root.addLayout(row)
        root.addWidget(self._remember)

        foot = QHBoxLayout()
        foot.addStretch(1)
        cancel = QPushButton("先不开讲")
        cancel.clicked.connect(self.reject)
        foot.addWidget(cancel)
        root.addLayout(foot)

    def _card(self, name: str, desc: str, mode: str) -> QPushButton:
        """一块可点的「模式卡片」—— 用按钮而不是单选，点哪儿都能选中。"""
        btn = QPushButton(f"{name}\n{desc}")
        btn.setCheckable(False)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setStyleSheet(
            "QPushButton{text-align:left;padding:12px 14px;border:1px solid #C8D4E0;"
            "border-radius:10px;background:#FFFFFF;color:#22303D;font-size:13px;}"
            "QPushButton:hover{border-color:#5C8FD6;background:#F4F8FF;}"
        )
        btn.setMinimumHeight(72)
        btn.clicked.connect(lambda: self._choose(mode))
        return btn

    # ------------------------------------------------------------ 结果
    def _choose(self, mode: str) -> None:
        budget = float(self._budget.value())
        self._result = (mode, budget if budget > 0 else 0.0)
        self.accept()

    def choice(self) -> tuple[str, float] | None:
        return self._result

    def remember(self) -> bool:
        return self._remember.isChecked()

    def _center_on_screen(self) -> None:
        screen = self.screen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)


def ask_mode(title: str = "", slide_count: int = 0, settings: dict | None = None,
             parent=None) -> tuple[str, float, bool] | None:
    """弹一次模式选择。

    返回 `(mode, budget_min, remember)`；
    用户选「先不开讲」返回 `None`。
    """
    dlg = ModeDialog(title, slide_count, settings, parent)
    dlg.exec()
    choice = dlg.choice()
    if choice is None:
        return None
    mode, budget = choice
    return mode, budget, dlg.remember()


__all__ = ["ModeDialog", "ask_mode", "assist_mod"]
