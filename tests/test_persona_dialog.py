"""人设对话框的离屏冒烟测试：只验「取值/回填对不对」，不验像素。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _dialog(settings):
    from ui.persona_dialog import PersonaDialog

    return PersonaDialog(settings)


def test_dialog_roundtrips_existing_persona(qapp):
    """存进去的字段必须能原样取回来，否则每次保存都在偷偷改配置。"""
    settings = {
        "persona": {
            "enable": True,
            "name": "小蓝",
            "user_title": "老板",
            "traits": ["温柔", "有点迷糊"],
            "hobbies": "喝茶",
            "verbal_tics": "句尾带呀",
            "taboo": "不自夸",
            "persona_text": "陪加班的小家伙",
            "lines": ["嗨 {user}"],
        }
    }
    dialog = _dialog(settings)
    data = dialog.values()
    assert data["enable"] is True
    assert data["name"] == "小蓝"
    assert data["traits"] == ["温柔", "有点迷糊"]
    assert data["lines"] == ["嗨 {user}"]
    assert data["persona_text"] == "陪加班的小家伙"
    dialog.deleteLater()


def test_dialog_collects_edits(qapp):
    dialog = _dialog({"persona": {}})
    dialog.enable.setChecked(True)
    dialog.name.setText("阿蓝")
    dialog._trait_boxes["毒舌"].setChecked(True)
    dialog.extra_traits.setText("嘴硬")
    dialog.hobbies.setText("看云")
    data = dialog.values()
    assert data["enable"] is True
    assert data["name"] == "阿蓝"
    assert data["traits"] == ["毒舌", "嘴硬"]
    assert data["hobbies"] == "看云"
    dialog.deleteLater()


def test_dialog_survives_empty_settings(qapp):
    dialog = _dialog(None)
    assert dialog.values()["enable"] is False
    dialog.deleteLater()
