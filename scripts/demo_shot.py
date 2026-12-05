"""离屏跑一遍完整流程并存图，用于人工视觉验收。

    python scripts/demo_shot.py data/sample.pptx docs/screenshots
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.pop("QT_QPA_PLATFORM", None)  # 离屏平台没有字体，中文会变方块


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from engine.presenter_engine import State  # noqa: E402
from ui.app import DeskPetApp  # noqa: E402


def finish_speech(desk: DeskPetApp, app: QApplication) -> None:
    """把当前这段的字打完就停手。

    现在默认开自动播放，一旦打完字会自己翻到下一段并收起气泡；
    所以这里卡在「文字刚好出全」的瞬间截图，而不是等状态离开 SPEAKING。
    """
    for _ in range(600):
        desk.engine.tick(30)
        app.processEvents()
        if not desk.engine.state == State.SPEAKING:  # 已经走了就不用等
            return
        if desk.engine._speak_done:
            return


def pump(app, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def compose(desk: DeskPetApp, out: Path, caption: str) -> None:
    stage_geo = desk.stage.geometry()
    pet_geo = desk.pet.geometry()
    bubble_geo = desk.bubble.geometry()

    union = stage_geo.united(pet_geo).united(bubble_geo)
    canvas = QPixmap(union.width(), union.height() + 30)
    canvas.setDevicePixelRatio(1.0)
    canvas.fill(QColor("#DDE4EA"))  # 模拟桌面底色，方便看透明/遮罩效果

    p = QPainter(canvas)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)

    def put(widget, geo):
        # grab() 在 DPR>1 时返回物理像素，先落到逻辑尺寸再贴，避免错位/缩放
        img = widget.grab().toImage().scaled(
            geo.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation
        )
        img.setDevicePixelRatio(1.0)
        p.drawImage(geo.topLeft() - union.topLeft(), img)

    put(desk.stage, stage_geo)
    if desk.bubble.isVisible():
        put(desk.bubble, bubble_geo)
    put(desk.pet, pet_geo)

    p.setPen(QColor("#33414F"))
    p.setFont(QFont("Microsoft YaHei UI", 10))
    p.drawText(10, union.height() + 20, caption)
    p.end()

    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(str(out))
    desk.pet.grab().save(str(out.with_name(out.stem + "_petgrab.png")))
    print(
        f"saved {out}  state={desk.engine.state.value}  slide={desk.engine.slide_index}  "
        f"stage={stage_geo.width()}x{stage_geo.height()} pet={pet_geo.width()}x{pet_geo.height()}"
        f"@({pet_geo.x()},{pet_geo.y()})  mask={desk.pet.mask().boundingRect()}"
    )


def main() -> int:
    argv = [a for a in sys.argv[1:] if not a.startswith("--")]
    stage_size = (1280, 720)
    for arg in sys.argv[1:]:
        if arg.startswith("--size="):
            w, h = arg.split("=", 1)[1].lower().split("x")
            stage_size = (int(w), int(h))
    source = Path(argv[0] if argv else "data/sample.pptx")
    out_dir = Path(argv[1] if len(argv) > 1 else "docs/screenshots")

    app = QApplication([])
    desk = DeskPetApp(app)
    # 用真实平台拿字体，但不真的弹到屏幕上
    for w in (desk.pet, desk.stage, desk.bubble):
        w.setAttribute(Qt.WA_DontShowOnScreen, True)
    desk.pet.show()

    desk.import_file(str(source))
    deadline = time.time() + 180
    while desk._importing and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    pump(app, 0.6)

    if not desk.deck:
        print("导入失败，检查 logs/app.log")
        return 1

    desk.stage.resize(*stage_size)
    desk.stage.show()
    desk.engine.set_stage(*stage_size, (1920, 1080))
    desk.toggle_presentation()
    desk._tick_timer.stop()  # 截图走手动 tick，别让定时器把自动播放推进走

    # 跑到第一个 SPEAKING
    for _ in range(400):
        desk.engine.tick(16)
        app.processEvents()
        if desk.engine.state == State.SPEAKING:
            break
    finish_speech(desk, app)
    pump(app, 0.2)
    compose(desk, out_dir / "01-cover-speaking.png", "第 1 页：整页旁白（无锚点）· 宠物停空白处，气泡不压正文")

    # 走到第 2 页（多段 bullet 页），验证段落级锚点
    guard = 0
    while desk.engine.state != State.DONE and guard < 20000:
        guard += 1
        desk.engine.tick(50)
        if desk.engine.state == State.WAITING:
            desk.engine.advance()
        if desk.engine.slide_index == 2 and desk.engine.state in (State.SPEAKING, State.WAITING):
            break
    finish_speech(desk, app)
    pump(app, 0.2)
    compose(desk, out_dir / "02-bullets-speaking.png", "第 2 页：整页旁白（无锚点）· 宠物原地讲，不瞎指")

    # 第 2 页后续段：验证「锚到具体形状」和段落级锚点
    def next_segment_and_shot(name: str, caption: str) -> None:
        desk.engine.advance()
        for _ in range(300):
            desk.engine.tick(16)
            app.processEvents()
            if desk.engine.state == State.SPEAKING:
                break
        finish_speech(desk, app)
        pump(app, 0.2)
        compose(desk, out_dir / name, caption)

    next_segment_and_shot("02b-title-anchor.png", "第 2 页第 2 段：锚到标题 · 高亮框指着标题，气泡飘到舞台上沿")
    next_segment_and_shot("02c-bullet-anchor.png", "第 2 页第 3 段：锚到某一条 bullet · 宠物站在文字块下方空白处")

    # 第 3 页
    guard = 0
    while desk.engine.state != State.DONE and guard < 20000:
        guard += 1
        desk.engine.tick(50)
        if desk.engine.state == State.WAITING:
            desk.engine.advance()
        if desk.engine.slide_index == 3 and desk.engine.state in (State.SPEAKING, State.WAITING):
            break
    finish_speech(desk, app)
    pump(app, 0.2)
    compose(desk, out_dir / "03-data-speaking.png", "第 3 页：整页旁白（无锚点）· 宠物让到空白处，不压正文")

    desk.engine.close()
    desk._tick_timer.stop()
    desk.worker.stop()
    desk.worker.wait(3000)
    return 0


if __name__ == "__main__":
    sys.exit(main())
