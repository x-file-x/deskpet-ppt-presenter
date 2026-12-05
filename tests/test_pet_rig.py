"""2.5D 分层 rig 测试：不依赖真素材，用矩形合成帧。

验四件事：
1. 正弦动作的相位/滞后算得对；
2. 自动分层（上下两块 + 羽化）切得出来，坏配置一律返回 None（窗口退回老路径）；
3. mask 余量盖得住摆动，不会把发梢剪掉；
4. 真窗口里「头动了、身体基本没动」——这是这套东西存在的唯一理由。
"""
from __future__ import annotations

import json
import math
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PIL import Image, ImageDraw
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap

SPEC = {
    "idle": {
        "mode": "auto_split",
        "split_y": 0.62,
        "feather": 0.05,
        "layers": [
            {"part": "body", "motion": {"dx": 0.0, "period": 4.0}},
            {"part": "head", "motion": {"dx": 8.0, "period": 4.0}},
        ],
    }
}


@pytest.fixture()
def qapp():
    """QPixmap / QWidget 都要有 QApplication（和 test_pet_anim.py 里那份一样）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def qapp():
    """QPixmap / QWidget 都要有 QApplication（和 test_pet_anim.py 里那份一样）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _write_frame(directory, name, box, size=(80, 80), color=(200, 60, 60, 255)):
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(im).rectangle(box, fill=color)
    im.save(directory / name)


def _write_manifest(directory, states, frame_size=(80, 80)):
    (directory / "manifest.json").write_text(
        json.dumps({"frame_size": list(frame_size), "baseline_y": 74, "states": states}),
        encoding="utf-8",
    )


def _make_idle_anim(directory):
    """idle 两帧（睁眼 + 闭眼，procedural），body 占满下半、head 在上半。"""
    _write_frame(directory, "idle_00.png", (20, 10, 62, 76))
    _write_frame(directory, "idle_01.png", (20, 10, 62, 76))
    _write_frame(directory, "walk_00.png", (20, 10, 62, 76))
    _write_manifest(
        directory,
        {
            "idle": {
                "fps": 6,
                "loop": True,
                "procedural": True,
                "blink": 1,
                "frames": ["idle_00.png", "idle_01.png"],
            },
            "walk": {"fps": 9, "loop": True, "frames": ["walk_00.png"]},
        },
    )


def _blank_pixmap(w=80, h=80):
    """建一张空画布。**必须在 qapp 夹具之后调用** —— QPixmap 依赖 QGuiApplication。"""
    pix = QPixmap(w, h)
    pix.fill(Qt.transparent)
    return pix


def _write_rig(root, spec):
    (root / "anime" / "rig.json").write_text(
        json.dumps(spec, ensure_ascii=False), encoding="utf-8"
    )


# ---------------------------------------------------------------- 纯逻辑
def test_motion_is_a_sine_with_optional_lag():
    from ui.pet_rig import Motion

    m = Motion(dx=10.0, period=4.0)
    assert m.at(0.0)[0] == pytest.approx(0.0)
    assert m.at(1.0)[0] == pytest.approx(10.0)  # 四分之一周期
    assert m.at(2.0)[0] == pytest.approx(0.0)
    assert m.at(3.0)[0] == pytest.approx(-10.0)

    lagged = Motion(dx=10.0, period=4.0, lag=math.pi / 2)
    assert lagged.at(0.0)[0] == pytest.approx(-10.0), "滞后 π/2 就是反相起步"


def test_motion_rejects_bad_period():
    """周期写成 0 会让除零；取 0.2s 保底，动作再快也不至于崩。"""
    from ui.pet_rig import Motion

    assert Motion.from_dict({"period": 0}).period == pytest.approx(0.2)
    assert Motion.from_dict({"period": "abc", "dx": "x"}).dx == 0.0


def test_auto_split_returns_two_layers_with_same_canvas(qapp):
    from ui.pet_rig import from_spec

    pix = _blank_pixmap()
    rig = from_spec(pix, SPEC["idle"])
    assert rig is not None and len(rig.layers) == 2
    for layer in rig.layers:
        assert layer.pix.size() == pix.size(), "切完还是整张画布，靠 alpha 分层"


def test_bad_specs_return_none_instead_of_crashing(qapp):
    """配置写错时要静默退回普通绘制，不能把桌宠搞挂。"""
    from ui.pet_rig import from_spec

    pix = _blank_pixmap()
    assert from_spec(pix, {}) is None
    assert from_spec(pix, {"layers": []}) is None
    assert from_spec(pix, {"mode": "layers", "layers": [{"part": "head"}]}) is None
    # part 名字对不上（没有 head 这一块）
    assert from_spec(pix, {"layers": [{"part": "tail"}]}) is None
    assert from_spec(QPixmap(), SPEC["idle"]) is None
    assert from_spec(pix, {"mode": "unknown", "layers": [{"part": "head"}]}) is None


def test_margin_grows_with_sway_and_rotation(qapp):
    from ui.pet_rig import Rig, from_spec

    pix = _blank_pixmap()
    still = from_spec(
        pix,
        {"layers": [{"part": "head", "motion": {"dx": 0.0}}]},
    )
    moving = from_spec(pix, SPEC["idle"])
    assert still is not None and moving is not None
    assert moving.margin > still.margin >= 1, "摆得越大，mask 要留得越多"
    assert moving.margin >= 8, "dx=8 至少要留 8px 余量"


# ---------------------------------------------------------------- 窗口接线
def _centroid_x(im, y0, y1):
    a = im.getchannel("A").crop((0, y0, im.width, y1))
    px = a.load()
    total = sx = 0
    for y in range(a.height):
        for x in range(a.width):
            if px[x, y] > 40:
                total += 1
                sx += x
    return sx / total if total else 0.0


def _render(pet):
    from PySide6.QtCore import QBuffer, QIODevice

    pm = QPixmap(pet.size())
    pm.fill(Qt.transparent)
    pet.render(pm)
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    pm.save(buf, "PNG")
    import io

    return Image.open(io.BytesIO(bytes(buf.data()))).convert("RGBA")


def test_window_only_builds_rig_for_procedural_clips(data_root, qapp):
    """走路这种逐帧动作不建 rig：它每一帧本来就在动，再拆层只是白花钱。"""
    from infra import paths
    from ui.pet_window import PetWindow

    d = paths.pet_anim_dir()
    d.mkdir(parents=True, exist_ok=True)
    _make_idle_anim(d)
    _write_rig(data_root, SPEC)

    pet = PetWindow(120)
    try:
        assert pet._rig is not None, "idle 是 procedural，应该建 rig"
        pet._expression = "walk"
        pet._expression_until = 1e9
        pet._sync_clip()
        assert pet._clip == "walk"
        assert pet._rig is None, "决定不建"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_no_spec_means_no_rig(data_root, qapp):
    """`rig.json` 里没写这套动作 → 完全走老路径（等于功能不存在）。"""
    from infra import paths
    from ui.pet_window import PetWindow

    d = paths.pet_anim_dir()
    d.mkdir(parents=True, exist_ok=True)
    _make_idle_anim(d)
    _write_rig(data_root, {})

    pet = PetWindow(120)
    try:
        assert pet._rig is None
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_head_sways_while_body_stays(data_root, qapp):
    """核心断言：头的重心随相位移动，身体几乎不动。"""
    from infra import paths
    from ui.pet_window import PetWindow

    d = paths.pet_anim_dir()
    d.mkdir(parents=True, exist_ok=True)
    _make_idle_anim(d)
    _write_rig(data_root, SPEC)

    pet = PetWindow(120)
    try:
        pet._life_enabled = False
        assert pet._rig is not None
        h = pet.height()
        head_band = (0, int(h * 0.45))
        body_band = (int(h * 0.72), h)

        pet._t = 1.0  # 四分之一周期：头摆到最右
        right = _render(pet)
        pet._t = 3.0  # 再走半个周期：摆到最左
        left = _render(pet)

        head_shift = abs(_centroid_x(right, *head_band) - _centroid_x(left, *head_band))
        body_shift = abs(_centroid_x(right, *body_band) - _centroid_x(left, *body_band))
        assert head_shift > 6.0, f"头应该摆过 8px 量级，实测 {head_shift:.1f}"
        assert body_shift < head_shift / 3, (
            f"身体不该跟着一起摆（头 {head_shift:.1f} / 身 {body_shift:.1f}）"
        )
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_mask_covers_the_sway(data_root, qapp):
    """mask 要把摆出去的那几像素算进去，否则发梢被 setMask 剪掉（§13.7 同类）。"""
    from infra import paths
    from ui.pet_window import PetWindow

    d = paths.pet_anim_dir()
    d.mkdir(parents=True, exist_ok=True)
    _make_idle_anim(d)
    _write_rig(data_root, {})

    plain = PetWindow(120)
    try:
        plain_mask = plain.mask()
    finally:
        plain._render_timer.stop()
        plain.hide()

    _write_rig(data_root, SPEC)
    with_rig = PetWindow(120)
    try:
        assert with_rig._rig is not None
        assert with_rig.mask().boundingRect().width() >= plain_mask.boundingRect().width()
        # 余量至少 8px，即左右各多出 8px 的可点区域
        assert (
            with_rig.mask().boundingRect().width()
            >= plain_mask.boundingRect().width() + 8
        )
    finally:
        with_rig._render_timer.stop()
        with_rig.hide()
