"""字体选择：换机后字体不全时也要有可用字形（方案 §13.5 第 5 项）。

优先用系统里真实存在的中文字体，取不到就按候选列表交给 Qt 自行回退。
"""
from __future__ import annotations

from PySide6.QtGui import QFont, QFontDatabase

CANDIDATES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "SimHei",
    "Segoe UI",
)

_resolved: str | None = None


def ui_family() -> str:
    global _resolved
    if _resolved:
        return _resolved
    try:
        available = set(QFontDatabase.families())
    except Exception:
        available = set()
    for name in CANDIDATES:
        if name in available:
            _resolved = name
            return name
    _resolved = CANDIDATES[0]
    return _resolved


def ui_font(pixel_size: int, bold: bool = False) -> QFont:
    font = QFont(ui_family())
    font.setPixelSize(max(10, int(pixel_size)))
    font.setBold(bold)
    return font
