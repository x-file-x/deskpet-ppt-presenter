"""人设编辑对话框（托盘 →「人设…」）。

为什么不塞进托盘菜单里逐项点：人设是「几个短字段 + 两大段自由文本」，
菜单做不了输入框；而且它是唯一会被反复改的东西，值得一个正经表单。

两个必须注意的点：

1. **宠物窗口是 AlwaysOnTop 顶层窗口**。对话框不置顶就会被压在它下面，
   用户会以为「菜单点了没反应」。
2. **对话框只负责取值**，不写配置、更不重写讲稿 —— 落盘和「要不要花 token
   重新生成」都由 `ui/app.py` 决定，免得这里悄悄调 LLM。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core import persona as persona_mod


class PersonaDialog(QDialog):
    """填完点保存 → `values()` 拿到一份可直接写进 settings["persona"] 的 dict。"""

    def __init__(self, settings: dict | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("桌宠人设")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)  # 否则被置顶的桌宠压住
        self.setMinimumWidth(560)

        self._build(persona_mod.Persona.from_settings(settings))
        self.adjustSize()
        self._center_on_screen()

    # ------------------------------------------------------------ 界面
    def _build(self, p: persona_mod.Persona) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)

        self.enable = QCheckBox("启用人设（关掉时讲解词和单击台词都和现在完全一样）")
        self.enable.setChecked(p.enable)
        root.addWidget(self.enable)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)

        self.name = QLineEdit(p.name)
        self.name.setPlaceholderText("比如：小蓝（留空就不报名字）")
        form.addRow("名字", self.name)

        self.user_title = QLineEdit(p.user_title)
        self.user_title.setPlaceholderText("比如：老板 / 你")
        form.addRow("怎么称呼你", self.user_title)

        form.addRow("性格", self._traits_row(p.traits))

        self.hobbies = QLineEdit(p.hobbies)
        self.hobbies.setPlaceholderText("比如：喝茶、看云、收集好看的 PPT")
        form.addRow("爱好", self.hobbies)

        self.verbal_tics = QLineEdit(p.verbal_tics)
        self.verbal_tics.setPlaceholderText("比如：句尾偶尔带「呀」；不用网络流行语")
        form.addRow("说话习惯", self.verbal_tics)

        self.taboo = QLineEdit(p.taboo)
        self.taboo.setPlaceholderText("比如：不许卖萌过头、不许自夸")
        form.addRow("忌讳", self.taboo)

        root.addLayout(form)

        root.addWidget(QLabel("人设词（自由补充，写多少算多少）"))
        self.persona_text = QPlainTextEdit(p.persona_text)
        self.persona_text.setPlaceholderText(
            "例：你是一只住在桌面角落的小家伙，陪人加班。说话短、别客套，"
            "看到做得好的页会真心夸一句，看到含糊的地方会直接说「这里我看不懂」。"
        )
        self.persona_text.setFixedHeight(96)
        root.addWidget(self.persona_text)

        root.addWidget(QLabel("单击台词（一行一句，留空就按性格用预设台词）"))
        self.lines = QPlainTextEdit("\n".join(p.lines))
        self.lines.setPlaceholderText("留空即可。要用名字/称呼可以写 {name}、{user}")
        self.lines.setFixedHeight(74)
        root.addWidget(self.lines)

        tip = QLabel(
            "人设只改语气，不会改事实：讲解词仍然只复述本页内容，"
            "不许编造和爱好、经历相关的数字或人名。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#6b7280;")
        root.addWidget(tip)

        bottom = QHBoxLayout()
        self.preview_btn = QPushButton("看看会怎么写")
        self.preview_btn.clicked.connect(self._on_preview)
        bottom.addWidget(self.preview_btn)
        bottom.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        bottom.addWidget(buttons)
        root.addLayout(bottom)

    def _traits_row(self, traits: tuple[str, ...]) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self._trait_boxes: dict[str, QCheckBox] = {}
        for key in persona_mod.TRAIT_PRESETS:
            box = QCheckBox(key)
            # 精确匹配，不按子串：否则「有点迷糊」会把「迷糊」也勾上，来回保存会越存越多
            box.setChecked(key in traits)
            self._trait_boxes[key] = box
            layout.addWidget(box)
        self.extra_traits = QLineEdit()
        self.extra_traits.setPlaceholderText("补充，如：有点迷糊")
        self.extra_traits.setText("、".join(t for t in traits if t not in persona_mod.TRAIT_PRESETS))
        layout.addWidget(self.extra_traits, 1)
        return row

    def _center_on_screen(self) -> None:
        screen = QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)

    # ------------------------------------------------------------ 取值
    def values(self) -> dict:
        traits = [key for key, box in self._trait_boxes.items() if box.isChecked()]
        traits += persona_mod.split_items(self.extra_traits.text())
        deduped: list[str] = []
        for item in traits:
            if item and item not in deduped:
                deduped.append(item)
        return {
            "enable": self.enable.isChecked(),
            "name": self.name.text().strip(),
            "user_title": self.user_title.text().strip(),
            "traits": deduped,
            "hobbies": self.hobbies.text().strip(),
            "verbal_tics": self.verbal_tics.text().strip(),
            "taboo": self.taboo.text().strip(),
            "persona_text": self.persona_text.toPlainText().strip(),
            "lines": [line.strip() for line in self.lines.toPlainText().splitlines() if line.strip()],
        }

    def _preview_persona(self) -> persona_mod.Persona:
        return persona_mod.Persona.from_settings({"persona": self.values()})

    # ------------------------------------------------------------ 事件
    def _on_preview(self) -> None:
        block = self._preview_persona().prompt_block()
        text = block or "现在没填任何内容，人设不会生效（讲解词和台词都走默认）。"
        box = QMessageBox(self)
        box.setWindowTitle("人设预览")
        box.setText("这段会加在讲解词要求的最前面：")
        box.setInformativeText(text)
        box.setStandardButtons(QMessageBox.Ok)
        box.exec()

    def _on_accept(self) -> None:
        data = self.values()
        has_content = any(
            [data["name"], data["traits"], data["hobbies"], data["verbal_tics"],
             data["taboo"], data["persona_text"], data["lines"]]
        )
        if data["enable"] and not has_content:
            box = QMessageBox(self)
            box.setWindowTitle("还没填内容")
            box.setText("勾了「启用」但一个字都没填，人设不会生效。")
            box.setInformativeText("要么填点内容，要么把「启用」取消掉。")
            box.setIcon(QMessageBox.Warning)
            box.exec()
            return
        if has_content and not data["enable"]:
            # 填了半天没勾启用 = 存了个不会生效的配置，这种坑要在保存时拦住
            box = QMessageBox(self)
            box.setWindowTitle("还没启用")
            box.setText("内容填好了，但「启用」没勾 —— 保存了也不会生效。")
            box.setInformativeText("现在启用吗？（选「否」会先存着，下次勾上就能用）")
            box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            box.button(QMessageBox.Yes).setText("现在启用")
            box.button(QMessageBox.No).setText("先存着")
            if box.exec() == QMessageBox.Yes:
                self.enable.setChecked(True)
        self.accept()
