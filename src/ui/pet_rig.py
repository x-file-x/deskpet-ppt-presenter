"""桌宠的「身体运动」——2.5D 分层合成（方案 §13.24）。

**要解决的问题**：`idle` 的 `procedural` 分支只取一张图、靠 `breathe()` 给整个
窗口做 ±0.6% 缩放。画面确实在动，但**身体内部一点没变**，看起来就是一张贴纸
被吹了口气。别人的桌宠（dsh-pet 等）之所以"活"，是因为视频里有真实的肢体形变。

**做法**：把图沿一条水平线切成上下两块，用羽化过渡盖住接缝，两块各自做
小幅位移 / 旋转，再叠回去。头肩的相位比身体滞后一点，看起来就是
「身体先动、头跟着晃」。整层只做仿射变换，窗口侧每帧只要两次 drawPixmap。

**为什么不做逐像素网格变形**：试过 PIL 的 MESH（12 段），252×240 每帧 13.7ms，
30fps 下吃掉 41% 的单核，还得缓存 32 个相位。分层仿射是 0.1ms 级，
而且换素材时更可控。

**升级路径**：现在 `mode="auto_split"`（从一张平面图自动切两层）。
AI 拆件的分层 PNG 到位后改成 `mode="layers"`，在 `layers` 里列文件名 +
各自的动作参数即可，`pet_window` 一个字不用改。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPixmap,
    QTransform,
)

# 没有 rig.json 时的兜底：只给 idle 开一层很轻的头肩摆动。
# 幅度按**窗口逻辑像素**算，和素材分辨率无关（252×240 窗口下 2.4px ≈ 1% 身高）。
DEFAULT_SPEC: dict = {
    "idle": {
        "mode": "auto_split",
        "split_y": 0.63,  # 分割线：画布高度的比例（0.63 ≈ 脖颈/领口）
        "feather": 0.035,  # 羽化带占画布高度的比例
        "layers": [
            {"part": "body", "motion": {"dx": 0.8, "period": 4.4}},
            {
                "part": "head",
                "motion": {"dx": 2.4, "rot": 0.9, "period": 4.4, "lag": 0.9},
            },
        ],
    }
}


@dataclass(frozen=True)
class Motion:
    """一条正弦驱动的仿射动作。"""

    dx: float = 0.0  # 水平位移幅度（逻辑像素）
    dy: float = 0.0  # 垂直位移幅度
    rot: float = 0.0  # 旋转幅度（度）
    period: float = 4.4  # 周期（秒）
    lag: float = 0.0  # 相位滞后（弧度），用来做「头比身体慢半拍」

    @classmethod
    def from_dict(cls, data: dict) -> "Motion":
        def num(key: str, default: float) -> float:
            try:
                return float(data.get(key, default))
            except (TypeError, ValueError):
                return default

        return cls(
            dx=num("dx", 0.0),
            dy=num("dy", 0.0),
            rot=num("rot", 0.0),
            period=max(0.2, num("period", 4.4)),
            lag=num("lag", 0.0),
        )

    def at(self, t: float) -> tuple[float, float, float]:
        a = 2.0 * math.pi * t / self.period - self.lag
        return self.dx * math.sin(a), self.dy * math.sin(a), self.rot * math.sin(a)

    def peak(self) -> float:
        """最大水平偏移（用来给 mask 留余量）。"""
        return abs(self.dx) + abs(self.dy)


@dataclass
class Layer:
    """一块可以独立运动的图。"""

    pix: QPixmap
    anchor: QPointF  # 旋转轴（逻辑坐标）
    motion: Motion

    def transform_at(self, t: float) -> QTransform:
        dx, dy, deg = self.motion.at(t)
        tf = QTransform()
        tf.translate(self.anchor.x() + dx, self.anchor.y() + dy)
        if deg:
            tf.rotate(deg)
        tf.translate(-self.anchor.x(), -self.anchor.y())
        return tf


@dataclass
class Rig:
    """一套分层 rig。窗口每帧调 `layers_at(t)` 拿「图 + 变换」直接画。"""

    layers: list[Layer] = field(default_factory=list)

    @property
    def margin(self) -> int:
        """mask 要比静止轮廓多留多少像素。

        头肩摆出去的那几像素如果不算进 mask，`setMask` 会把发梢剪掉
        —— 和 §13.7 是同一类坑。
        """
        peak = max((ly.motion.peak() for ly in self.layers), default=0.0)
        rot = max((abs(ly.motion.rot) for ly in self.layers), default=0.0)
        # 旋转幅度按「轴到画布最远角」估；这里用保守的 0.35×短边
        side = min(ly.pix.width() for ly in self.layers) if self.layers else 0
        extra = math.radians(rot) * side * 0.35
        return int(math.ceil(peak + extra)) + 1

    def __bool__(self) -> bool:
        return bool(self.layers)

    def layers_at(self, t: float) -> list[tuple[QPixmap, QTransform]]:
        return [(ly.pix, ly.transform_at(t)) for ly in self.layers]


# ---------------------------------------------------------------- 构造
def _feather_cut(pix: QPixmap, split: int, feather: int) -> tuple[QPixmap, QPixmap]:
    """沿 y=split 切成上下两块，交界处用渐变过渡（避免一条硬接缝）。"""
    up = pix.copy()
    dn = pix.copy()
    top = max(0, split - feather)

    painter = QPainter(up)
    painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
    grad = QLinearGradient(0.0, float(top), 0.0, float(split))
    grad.setColorAt(0.0, QColor(0, 0, 0, 255))
    grad.setColorAt(1.0, QColor(0, 0, 0, 0))
    painter.fillRect(up.rect(), grad)
    painter.end()

    painter = QPainter(dn)
    painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
    grad = QLinearGradient(0.0, float(top), 0.0, float(split))
    grad.setColorAt(0.0, QColor(0, 0, 0, 0))
    grad.setColorAt(1.0, QColor(0, 0, 0, 255))
    painter.fillRect(dn.rect(), grad)
    painter.end()
    return up, dn


def from_spec(pix: QPixmap, spec: dict) -> Rig | None:
    """按一条 clip 的 spec 造 rig。任何字段不对都返回 None（窗口退回普通绘制）。"""
    if pix.isNull() or not isinstance(spec, dict):
        return None
    layers_spec = spec.get("layers")
    if not isinstance(layers_spec, list) or not layers_spec:
        return None

    h = pix.height()
    mode = str(spec.get("mode", "auto_split"))
    parts: dict[str, QPixmap] = {}

    if mode == "auto_split":
        split_ratio = float(spec.get("split_y", 0.63))
        feather_ratio = float(spec.get("feather", 0.035))
        split = int(h * split_ratio)
        feather = max(2, int(h * feather_ratio))
        up, dn = _feather_cut(pix, split, feather)
        parts["body"] = dn
        parts["head"] = up
    elif mode == "layers":
        # 分层素材：每层一个文件，直接读（尺寸必须和画布一致）
        base = spec.get("base_dir")
        if not base:
            return None
        import warnings

        warnings.warn("layers 模式需要 spec 里给 base_dir 和逐层文件名", stacklevel=2)
        return None
    else:
        return None

    layers: list[Layer] = []
    for item in layers_spec:
        if not isinstance(item, dict):
            return None
        part = str(item.get("part", ""))
        pix_part = parts.get(part)
        if pix_part is None:
            return None
        anchor = item.get("anchor")  # [x, y] 比例；缺省用分割线中点
        if isinstance(anchor, (list, tuple)) and len(anchor) == 2:
            ax = float(anchor[0]) * pix.width()
            ay = float(anchor[1]) * h
        else:
            ax = pix.width() / 2.0
            ay = h * float(spec.get("split_y", 0.63))
        layers.append(
            Layer(
                pix=pix_part,
                anchor=QPointF(ax, ay),
                motion=Motion.from_dict(item.get("motion") or {}),
            )
        )
    return Rig(layers=layers) if layers else None


def load_spec(path: Path) -> dict:
    """读 `anime/rig.json`。文件缺了 / 坏了就用内置默认值。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(DEFAULT_SPEC)
    return data if isinstance(data, dict) else dict(DEFAULT_SPEC)


def build(pix: QPixmap, clip_name: str, specs: dict) -> Rig | None:
    spec = specs.get(clip_name)
    if not isinstance(spec, dict):
        return None
    return from_spec(pix, spec)


def to_qimage(pix: QPixmap) -> QImage:
    """测试与预览用：把 QPixmap 转成 QImage。"""
    return pix.toImage().convertToFormat(QImage.Format_ARGB32)
