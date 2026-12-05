"""GUI 冒烟测试：离屏模式下把三个窗口和状态机真跑一遍。

验证的是「接线对不对」：引擎事件 → 窗口位置/可见性，不是像素级视觉。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication

from engine.presenter_engine import State


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def desk(qapp, data_root):
    from ui.app import DeskPetApp

    app = DeskPetApp(qapp)
    yield app
    app._tick_timer.stop()
    app.pet.hide()
    app.bubble.hide_bubble()
    app.stage.hide()
    if getattr(app, "tray", None):
        app.tray.hide()
    # 常驻导入线程必须显式停掉，否则 pytest 跑完不退（QThread 还在跑）
    app.worker.stop()
    app.worker.wait(3000)


def test_pet_window_has_mask(desk):
    assert desk.pet.width() > 0 and desk.pet.height() > 0
    assert not desk.pet.mask().isEmpty(), "透明窗口必须按 alpha 定型，否则整块矩形挡桌面"


def test_bubble_renders_and_fits(desk):
    desk.bubble.show_text("这是一句测试气泡，看看会不会跑出屏幕。", QRect(100, 100, 260, 70), QPoint(200, 180))
    assert desk.bubble.isVisible()
    assert desk.bubble.text() == "这是一句测试气泡，看看会不会跑出屏幕。"
    assert desk.bubble.width() >= 140
    desk.bubble.hide_bubble()


def test_stage_letterbox(desk, sample_pptx):
    from core import deck_parser

    deck = deck_parser.parse_pptx(sample_pptx, "d_smoke", "sha")
    desk.stage.resize(1000, 800)  # 不是 16:9，测试 letterbox
    desk.stage.set_slide("", 1, deck["slide_count"], deck["title"])
    content = desk.stage.content_rect()
    assert abs(content.width() / content.height() - 16 / 9) < 0.02
    assert content.height() <= 800 and content.width() <= 1000


def test_presentation_wiring_moves_pet_and_bubble(desk, parsed_deck):
    from core import script_generator

    script = script_generator.generate(parsed_deck, desk.settings)
    first_shape = next(s["id"] for s in parsed_deck["slides"][0]["shapes"] if s["text"].strip())
    script["slides"][0]["segments"][0]["anchor"] = first_shape
    desk.deck = parsed_deck
    desk.script = script
    desk.engine.load(parsed_deck, script)

    desk.stage.resize(1280, 720)
    desk.stage.show()
    desk.engine.set_stage(1280, 720, (1920, 1080))
    desk.engine.start()

    start_pos = desk.pet.pos()
    for _ in range(120):
        desk.engine.tick(16)
        if desk.engine.state == State.SPEAKING:
            break

    assert desk.engine.state == State.SPEAKING
    assert desk.pet.pos() != start_pos, "宠物应该移动到锚点旁边"
    assert desk.bubble.isVisible(), "说话时必须显示气泡"

    # 宠物必须落在舞台窗口范围内（单屏 MVP 的硬约束）
    stage_geo = desk.stage.geometry()
    pet_geo = desk.pet.geometry()
    assert stage_geo.contains(pet_geo), f"宠物跑出舞台：{pet_geo} vs {stage_geo}"

    desk.engine.close()


def test_esc_closes_presentation(desk, parsed_deck):
    from core import script_generator

    script = script_generator.generate(parsed_deck, desk.settings)
    desk.deck = parsed_deck
    desk.script = script
    desk.engine.load(parsed_deck, script)
    desk.engine.start()
    desk._on_command("close")
    assert desk.engine.state == State.IDLE


def test_pet_uses_asset_and_keeps_aspect(desk):
    """有 assets/pet/pet.png 时必须用图，且窗口比例跟素材一致（不然会糊/变形）。"""
    if desk.pet._source is None:
        pytest.skip("没有形象素材，当前是占位团子")
    assert abs(desk.pet.width() / desk.pet.height() - desk.pet._aspect) < 0.02
    assert not desk.pet.mask().isEmpty()
    # 掩码不该等于整个窗口：否则透明区域也会挡住桌面点击
    mask_area = desk.pet.mask().boundingRect().width() * desk.pet.mask().boundingRect().height()
    assert mask_area < desk.pet.width() * desk.pet.height()


def test_bootstrap_does_not_crash(qapp, data_root):
    """启动路径必须能跑通：`python main.py` 起不来是这个项目最贵的 bug。"""
    from ui.app import bootstrap

    result = bootstrap([])
    assert result is not None, "数据根可写时 bootstrap 不该返回 None"
    app, desk = result
    try:
        assert desk.pet.width() > 0
        assert not desk.pet.mask().isEmpty()
        assert desk.engine.segment_total() == 0
    finally:
        desk.worker.stop()
        desk.worker.wait(3000)
        desk.pet.hide()


def test_pet_stays_inside_stage_after_resize(desk, parsed_deck):
    """窗口缩小后，宠物必须还在舞台可视区内（用户报的「人物跑出框外」）。"""
    from core import script_generator
    from engine.presenter_engine import State

    script = script_generator.generate(parsed_deck, desk.settings)
    first_shape = next(s["id"] for s in parsed_deck["slides"][0]["shapes"] if s["text"].strip())
    script["slides"][0]["segments"][0]["anchor"] = first_shape
    desk.deck, desk.script = parsed_deck, script
    desk.engine.load(parsed_deck, script)
    desk.stage.resize(1280, 720)
    desk.stage.show()
    desk.engine.set_stage(1280, 674, (1920, 1080))
    desk.engine.start()
    for _ in range(200):
        desk.engine.tick(16)
        if desk.engine.state == State.SPEAKING:
            break

    # 缩到最小尺寸
    desk.stage.resize(640, 400)
    desk._on_stage_resized(640, 400)
    desk._resync_layout()

    view = desk.stage.viewport()
    pet = desk.pet.geometry()
    rel = pet.translated(-desk.stage.geometry().topLeft())
    assert view.contains(rel), f"宠物跑出可视区：{rel} vs {view}"
    desk.engine.close()


def test_bubble_hidden_while_moving(desk, parsed_deck):
    """换段移动时气泡要收起，否则会出现「气泡留在原地、人和框脱节」。"""
    from core import script_generator
    from engine.presenter_engine import State

    script = script_generator.generate(parsed_deck, desk.settings)
    first_shape = next(s["id"] for s in parsed_deck["slides"][0]["shapes"] if s["text"].strip())
    script["slides"][0]["segments"][0]["anchor"] = first_shape
    desk.deck, desk.script = parsed_deck, script
    desk.engine.load(parsed_deck, script)
    desk.stage.resize(1280, 720)
    desk.stage.show()
    desk.engine.set_stage(1280, 674, (1920, 1080))
    desk.engine.start()
    for _ in range(200):
        desk.engine.tick(16)
        if desk.engine.state == State.SPEAKING:
            break
    assert desk.bubble.isVisible()

    desk.engine.advance()  # 进入下一段 -> MOVING
    if desk.engine.state == State.MOVING:
        assert not desk.bubble.isVisible()
    desk.engine.close()


def test_import_does_not_open_stage_and_starts_fullscreen(desk, parsed_deck):
    """喂完文件不自动弹舞台；双击开讲时直接全屏。

    用户原话：「喂完 PPT 不要立马打开 PPT，需要用户自行选择是否在什么时候双击人物打开」。
    """
    from core import script_generator

    script = script_generator.generate(parsed_deck, desk.settings)
    desk._on_import_done(parsed_deck, script)

    assert not desk.stage.isVisible(), "解析完不该自己弹舞台，等用户双击"
    assert desk.engine.state == State.READY
    assert desk.engine.segment_total() > 0, "导入完就该能讲，只是不显示"

    desk.toggle_presentation()
    assert desk.stage.isVisible(), "双击后必须开窗"
    assert desk.stage.isFullScreen(), "开讲即全屏"

    desk.engine.close()
    desk.stage.hide()


def test_stage_window_fullscreen_and_maximize(desk):
    """缩放/全屏是这一版新增的，至少要保证不崩、resized 信号能发出来。"""
    desk.stage.show()
    seen = []
    desk.stage.resized.connect(lambda w, h: seen.append((w, h)))

    desk.stage.toggle_maximized()
    desk.stage.toggle_maximized()
    desk.stage.toggle_fullscreen()
    assert desk.stage.width() > 0 and desk.stage.height() > 0
    desk.stage.toggle_fullscreen()
    assert seen, "窗口状态变化必须触发 resized，否则宠物/气泡不会重排"
    desk.stage.hide()


def test_persona_reload_reaches_worker(desk):
    """保存人设后必须同时打到三处：内存配置、导入线程、单击台词。

    这里卡的是「引用」而不是值：ImportWorker 在构造时拿了 settings 的引用，
    要是 `_reload_settings` 换成新 dict，重新导入还会用旧人设，而且完全没报错。
    """
    from infra import config

    def mutate(cfg):
        cfg["persona"] = {
            "enable": True,
            "name": "小蓝",
            "traits": ["毒舌"],
            "hobbies": "喝茶",
            "lines": [],
        }

    config.update_settings(mutate)
    desk._reload_settings()

    assert desk.persona.enable is True
    assert desk.persona.name == "小蓝"
    assert desk.worker.settings is desk.settings, "导入线程拿的必须是同一个 dict"
    assert desk.settings["persona"]["name"] == "小蓝"
    lines = desk.persona.click_lines(True)
    assert any("双击" in line for line in lines), "换性格也要留一条讲双击"
    # 人设二期：性格要同时打到动作偏置上（不只是台词）
    assert desk.pet._life.style.name == "毒舌"
    assert desk.pet._life.style.weight("sigh") > 1.0


# ------------------------------------------------------------------ 气泡复用
def test_bubble_reuses_same_place(qapp):
    """同一页连着讲的几段：位置宽度都一样时只换字，不重排（重排会闪）。"""
    from ui.bubble_window import BubbleWindow

    b = BubbleWindow()
    b.resize(220, 120)
    b.show()
    body = QRect(100, 100, 320, 80)
    anchor = QPoint(260, 220)
    b.show_text("第一段话，讲到这儿。", body, anchor)

    # 同位置、更短的新文字 → 可以直接换字
    assert b.can_reuse(body, anchor, "第二段。")
    # 位置挪开 80px → 必须重排
    assert not b.can_reuse(body.translated(80, 0), anchor, "第二段。")
    # 新文字长出很多 → 高度可能不够，必须重排
    assert not b.can_reuse(body, anchor, "长" * 120)
    # 气泡收起来以后一律重排
    b.hide()
    assert not b.can_reuse(body, anchor, "第二段。")


# ------------------------------------------------------------------ 气泡三态
def test_bubble_kind_switch_keeps_geometry(qapp):
    """换段落类型只重绘、不重排 —— 重排会让气泡跳一下。"""
    from ui.bubble_window import BubbleWindow

    b = BubbleWindow()
    b.resize(240, 120)
    b.show()
    body = QRect(100, 100, 300, 80)
    anchor = QPoint(250, 220)

    b.show_text("这一页列了三个结论。", body, anchor, "fact")
    assert b.kind == "fact"
    geo = b.geometry()

    b.update_text("这一页还有两句补充。", "fact")
    assert b.geometry() == geo, "同类型换字不该动几何"

    b.update_text("我的判断是，第一条才是重点。", "insight")
    assert b.kind == "insight"
    assert b.geometry() == geo, "换类型也不能重排"

    b.update_text("顺便说一句，口径不同数字差很多。", "extra")
    assert b.kind == "extra"
    assert b.geometry() == geo, "换类型也不能重排"


def test_bubble_unknown_kind_falls_back_to_fact(qapp):
    """未知类型（老讲稿没字段、以后新增的 kind）一律按 fact 画，不能画成没样式的框。"""
    from ui.bubble_window import BubbleWindow

    b = BubbleWindow()
    b.resize(240, 120)
    b.show()
    body = QRect(100, 100, 300, 80)
    anchor = QPoint(250, 220)

    b.show_text("随便一段。", body, anchor, "nonsense")
    assert b.kind == "fact"

    b.show_text("换一种。", body, anchor, "insight")
    assert b.kind == "insight"
    # 再传一个坏值，应该退回 fact 而不是保持 insight
    b.show_text("又一段。", body, anchor, "")
    assert b.kind == "fact"


def test_kind_switch_does_not_touch_label_style(qapp):
    """换类型绝不能碰 QLabel 的样式表。

    早先按类型换文字色（setStyleSheet）时，每切一段 QLabel 就重排一次，
    用户看到的是「边框来回切换会卡文字」。现在文字色固定。
    """
    from ui.bubble_window import BubbleWindow

    b = BubbleWindow()
    b.resize(240, 120)
    b.show()
    body = QRect(100, 100, 300, 80)
    anchor = QPoint(250, 220)

    b.show_text("第一段是复述。", body, anchor, "fact")
    before = b._label.styleSheet()
    assert before, "文字样式应该在初始化时就设好"

    for kind in ("insight", "extra", "fact"):
        b.update_text("换一段。", kind)
        assert b.kind == kind
        assert b._label.styleSheet() == before, f"切到 {kind} 时不该重设文字样式"


def test_bubble_border_color_is_configurable(qapp):
    """边框颜色来自设置；非法值忽略，不把气泡画成黑色。"""
    from ui.bubble_window import DEFAULT_BORDER, BubbleWindow

    b = BubbleWindow(border_color="#123456")
    assert b.border_color == "#123456"

    assert b.set_border_color("not-a-color") is False
    assert b.border_color == "#123456", "坏值不能改掉现有颜色"

    assert b.set_border_color("#ABCDEF") is True
    assert b.border_color == "#abcdef"

    # 没传颜色时用默认色，与升级前一致（QColor.name() 一律返回小写）
    plain = BubbleWindow()
    assert plain.border_color.lower() == DEFAULT_BORDER.lower()


# ------------------------------------------------------------------ 气泡稳定（§13.45）
def test_bubble_sizes_by_full_text_but_shows_partial(qapp):
    """气泡按整段定大小（稳定），但只显示已打到的那截。

    早先 `show_text` 直接把整段 setText，下一帧打字机又截成 1 个字，
    肉眼就是「气泡闪一下整句、缩成一个字、再长回来」。
    """
    from ui.bubble_window import BubbleWindow

    full = "封面就一行正题：基于计算机视觉与VLM智能体的干涉法测量热膨胀系数实验系统"
    b = BubbleWindow()
    b.show()
    body = QRect(100, 100, 320, 60)
    b.show_text(full, body, QPoint(160, 260), "fact", visible="封")

    assert b.text() == full, "排版用的仍是整段"
    assert b.visible_text() == "封", "只显示一个字"

    geo = b.geometry()
    b.update_text(full)
    assert b.geometry() == geo, "逐字打满也不能改窗口大小"


def test_bubble_window_includes_tail(qapp):
    """窗口必须比本体多出尾巴那 12px，否则本体底部被裁、文字贴顶。"""
    from ui.bubble_window import TAIL, BubbleWindow

    b = BubbleWindow()
    b.show()
    body = QRect(100, 100, 300, 80)
    b.show_text("随便一段话。", body, QPoint(250, 260), "fact")

    # 本体高度由 _fit_body 算，窗口要把它完整装下再加尾巴
    assert b.height() == b._body.height() + TAIL
    # label 不能跑到窗口外（早先 side=top 时 y 是 -2）
    assert b._label.geometry().y() >= 0
    assert b._label.geometry().bottom() <= b.height()


def test_bubble_label_vertically_centered_when_short(qapp):
    """只有一个字时，字要落在气泡中间，不能贴顶（贴顶看着像空框）。"""
    from ui.bubble_window import BubbleWindow

    full = "这段话说得比较长，会占好几行，但气泡高度是按整段算的。再补一点凑够三行。"
    b = BubbleWindow()
    b.show()
    b.show_text(full, QRect(100, 100, 300, 60), QPoint(250, 260), "fact", visible="这")

    label = b._label.geometry()
    body_top = b._body.y() - b.y()
    body_h = b._body.height()
    # 文字中心应该落在本体中线附近（允许 12px 误差）
    text_center = label.y() + label.height() / 2
    assert abs(text_center - (body_top + body_h / 2)) <= 12


def test_can_reuse_compares_full_text_not_partial(qapp):
    """复用判断要比整段长度：拿「已打出的半截」比会永远判成变长了。"""
    from ui.bubble_window import BubbleWindow

    b = BubbleWindow()
    b.show()
    body = QRect(100, 100, 300, 80)
    anchor = QPoint(250, 220)
    b.show_text("第一段话，一共十几个字。", body, anchor, "fact", visible="第一")
    # 新段长度差不多 → 应该允许原地换字
    assert b.can_reuse(body, anchor, "第二段话，也是十几个字。")
    # 新段长出很多 → 必须重排（高度可能不够）
    assert not b.can_reuse(body, anchor, "长" * 200)


# ------------------------------------------------------------------ 气泡稳定（§13.45）
def test_bubble_sizes_by_full_text_but_shows_partial(qapp):
    """气泡按整段定大小（稳定），但只显示已打到的那截。

    早先 `show_text` 直接把整段 setText，下一帧打字机又截成 1 个字，
    肉眼就是「气泡闪一下整句、缩成一个字、再长回来」。
    """
    from ui.bubble_window import BubbleWindow

    full = "封面就一行正题：基于计算机视觉与VLM智能体的干涉法测量热膨胀系数实验系统"
    b = BubbleWindow()
    b.show()
    body = QRect(100, 100, 320, 60)
    b.show_text(full, body, QPoint(160, 260), "fact", visible="封")

    assert b.text() == full, "排版用的仍是整段"
    assert b.visible_text() == "封", "只显示一个字"

    geo = b.geometry()
    b.update_text(full)
    assert b.geometry() == geo, "逐字打满也不能改窗口大小"


def test_bubble_window_includes_tail(qapp):
    """窗口必须比本体多出尾巴那 12px，否则本体底部被裁、文字贴顶。"""
    from ui.bubble_window import TAIL, BubbleWindow

    b = BubbleWindow()
    b.show()
    body = QRect(100, 100, 300, 80)
    b.show_text("随便一段话。", body, QPoint(250, 260), "fact")

    # 本体高度由 _fit_body 算，窗口要把它完整装下再加尾巴
    assert b.height() == b._body.height() + TAIL
    # label 不能跑到窗口外（早先 side=top 时 y 是 -2）
    assert b._label.geometry().y() >= 0
    assert b._label.geometry().bottom() <= b.height()


def test_bubble_label_vertically_centered_when_short(qapp):
    """只有一个字时，字要落在气泡中间，不能贴顶（贴顶看着像空框）。"""
    from ui.bubble_window import BubbleWindow

    full = "这段话说得比较长，会占好几行，但气泡高度是按整段算的。再补一点凑够三行。"
    b = BubbleWindow()
    b.show()
    b.show_text(full, QRect(100, 100, 300, 60), QPoint(250, 260), "fact", visible="这")

    label = b._label.geometry()
    body_top = b._body.y() - b.y()
    body_h = b._body.height()
    # 文字中心应该落在本体中线附近（允许 12px 误差）
    text_center = label.y() + label.height() / 2
    assert abs(text_center - (body_top + body_h / 2)) <= 12


def test_can_reuse_compares_full_text_not_partial(qapp):
    """复用判断要比整段长度：拿「已打出的半截」比会永远判成变长了。"""
    from ui.bubble_window import BubbleWindow

    b = BubbleWindow()
    b.show()
    body = QRect(100, 100, 300, 80)
    anchor = QPoint(250, 220)
    b.show_text("第一段话，一共十几个字。", body, anchor, "fact", visible="第一")
    # 新段长度差不多 → 应该允许原地换字
    assert b.can_reuse(body, anchor, "第二段话，也是十几个字。")
    # 新段长出很多 → 必须重排（高度可能不够）
    assert not b.can_reuse(body, anchor, "长" * 200)


def test_bubble_position_locked_within_slide(desk):
    """同一页里换段：气泡位置必须不动，只换字。

    layout 是「贴着这一段指的那个框」算的，同页不同段的目标框在页面不同角落，
    早先每段都按 layout 重排，气泡就在页面上来回跳 —— 用户说「气泡一直被切换」。
    """
    desk.bubble.hide_bubble()

    def show(seed, x, y):
        desk._on_engine_event(
            "bubble_show",
            {
                "rect": (x, y, 300, 90),
                "anchor": (x + 150, y + 90),
                "text": "这一段话的内容。",
                "visible": "这一段话的内容。",
                "kind": "fact",
                "seed": seed,
            },
        )

    show("3-0", 100, 300)
    first = desk.bubble.geometry()

    # 同页第二段：layout 给出的位置差 400px，但气泡必须留在原处
    show("3-1", 500, 700)
    assert desk.bubble.geometry().topLeft() == first.topLeft(), "同页不该换位置"

    # 换页：允许重新求解
    show("4-0", 500, 700)
    assert desk.bubble.geometry().topLeft() != first.topLeft(), "换页应该按新位置重排"


def test_voice_pitch_reaches_worker_and_cache_lookup(desk):
    """音色三件套必须一路接到合成线程和缓存查询上（漏一个就会「改了没生效」）。"""
    from infra import tts

    assert desk._voice_id == tts.DEFAULT_VOICE
    assert desk._voice_pitch == tts.DEFAULT_PITCH
    assert desk.tts_worker.voice == desk._voice_id
    assert desk.tts_worker.rate == desk._voice_rate
    assert desk.tts_worker.pitch == desk._voice_pitch
