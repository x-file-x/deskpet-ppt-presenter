"""PresenterEngine 状态机单测（不依赖 Qt）。

覆盖方案 §6 的两条硬规则：
1. 必须先 MOVING 完再 SPEAKING
2. PAUSED 恢复后回到进入前的状态，不重头播
"""
from __future__ import annotations

import pytest

from core import script_generator
from engine.presenter_engine import PresenterEngine, State
from infra import config


def _setup(parsed_deck, monkeypatch_settings=None):
    settings = config.load_settings()
    # 默认关掉自动播放：这些用例要精确控制「讲完停在 WAITING」的时机
    settings["speech"]["auto_advance"] = False
    if monkeypatch_settings:
        monkeypatch_settings(settings)
    script = script_generator.generate(parsed_deck, settings)
    events: list[tuple[str, dict]] = []

    def observer(name, payload):
        events.append((name, payload))

    # 本地脚本的第一段来自备注（anchor=None）。这里强制给个锚点，
    # 才能验证「先移动、后说话」这条硬规则。
    first_shape = next(
        (s["id"] for s in parsed_deck["slides"][0]["shapes"] if s["text"].strip()), None
    )
    if script["slides"] and script["slides"][0]["segments"] and first_shape:
        script["slides"][0]["segments"][0]["anchor"] = first_shape

    engine = PresenterEngine(settings, observer=observer)
    engine.load(parsed_deck, script)
    engine.set_stage(1280, 720, (1920, 1080))
    return engine, events, script


def test_state_flow_moves_before_speaking(parsed_deck):
    engine, events, _ = _setup(parsed_deck)
    engine.start()
    assert engine.state == State.MOVING

    # 移动中不许出现气泡
    assert not [e for e in events if e[0] == "bubble_show"]

    for _ in range(100):
        engine.tick(16)
        if engine.state == State.SPEAKING:
            break
    assert engine.state == State.SPEAKING
    assert [e for e in events if e[0] == "bubble_show"]
    assert any(e[0] == "pet_move" for e in events)


def test_speaking_typewriter_reveals_progressively(parsed_deck):
    engine, events, _ = _setup(parsed_deck)
    engine.start()
    for _ in range(100):
        engine.tick(16)
        if engine.state == State.SPEAKING:
            break
    texts = []
    for _ in range(200):
        engine.tick(100)
        texts.extend(p["text"] for n, p in events if n == "bubble_text")
        if engine.state == State.WAITING:
            break
    assert len(set(texts)) > 1, "打字机应该逐步露出文字"
    assert engine.state == State.WAITING


def test_pause_resume_does_not_restart(parsed_deck):
    engine, events, _ = _setup(parsed_deck)
    engine.start()
    for _ in range(100):
        engine.tick(16)
        if engine.state == State.SPEAKING:
            break
    engine.tick(500)
    before = [p["text"] for n, p in events if n == "bubble_text"][-1]

    engine.pause()
    assert engine.state == State.PAUSED
    for _ in range(20):
        engine.tick(100)
    assert engine.state == State.PAUSED

    engine.resume()
    assert engine.state == State.SPEAKING
    after = [p["text"] for n, p in events if n == "bubble_text"][-1]
    assert len(after) >= len(before), "恢复后不应把已说完的字吐回去"


def test_advance_walks_all_segments_to_done(parsed_deck):
    engine, _, script = _setup(parsed_deck)
    engine.start()

    guard = 0
    while engine.state != State.DONE and guard < 5000:
        guard += 1
        engine.tick(100)
        if engine.state == State.WAITING:
            engine.advance()

    assert engine.state == State.DONE
    assert guard < 5000
    assert engine.segment_total() == sum(len(s["segments"]) for s in script["slides"])


def test_auto_advance_finishes_without_user_input(parsed_deck):
    def tune(settings):
        settings["speech"]["auto_advance"] = True
        settings["speech"]["auto_advance_delay_ms"] = 50

    engine, _, script = _setup(parsed_deck, tune)
    engine.start()
    total_chars = sum(len(seg["text"]) for s in script["slides"] for seg in s["segments"])
    budget_ms = int(total_chars / 4.5 * 1000) + 3000 + 1200 * engine.segment_total()

    elapsed = 0
    while engine.state != State.DONE and elapsed < budget_ms * 2:
        engine.tick(50)
        elapsed += 50

    assert engine.state == State.DONE, f"自动播没有走完，停在 {engine.state}，已用 {elapsed}ms"


def test_anchor_maps_to_shape_position(parsed_deck):
    """锚点必须落在目标形状附近，否则就是「指错地方」。"""
    engine, _, _ = _setup(parsed_deck)
    engine.start()
    for _ in range(100):
        engine.tick(16)
        if engine.state == State.SPEAKING:
            break

    layout = engine.layout
    assert layout is not None
    seg = engine.current_seg
    assert seg["anchor"]

    slide = next(s for s in parsed_deck["slides"] if s["index"] == engine.slide_index)
    shape = next(s for s in slide["shapes"] if s["id"] == seg["anchor"])
    scale = engine.display_rect.w / parsed_deck["slide_size_pt"]["w"]
    expected_x = engine.display_rect.x + shape["bbox_pt"]["x"] * scale
    expected_y = engine.display_rect.y + shape["bbox_pt"]["y"] * scale

    assert layout["target"].x == pytest.approx(expected_x, abs=0.6)
    assert layout["target"].y == pytest.approx(expected_y, abs=0.6)
    # 宠物不压住锚点
    assert layout["pet"].overlap_area(layout["target"]) == 0


def test_back_and_replay(parsed_deck):
    engine, events, _ = _setup(parsed_deck)
    engine.start()
    for _ in range(100):
        engine.tick(16)
        if engine.state == State.SPEAKING:
            break
    first_seg = engine.current_seg["id"]

    engine.advance()
    for _ in range(200):
        engine.tick(16)
        if engine.state in (State.SPEAKING, State.WAITING):
            break
    assert engine.current_seg["id"] != first_seg

    engine.back()
    assert engine.current_seg["id"] == first_seg

    engine.replay()
    assert engine.state == State.SPEAKING


def test_close_returns_to_idle(parsed_deck):
    engine, _, _ = _setup(parsed_deck)
    engine.start()
    engine.close()
    assert engine.state == State.IDLE
    assert engine.layout is None


def test_enable_auto_while_waiting_starts_countdown(parsed_deck):
    """在 WAITING 里按 A 打开自动播放，不能等下一段才生效。"""
    engine, _, _ = _setup(parsed_deck)
    engine.start()
    for _ in range(400):
        engine.tick(50)
        if engine.state == State.WAITING:
            break
    assert engine.state == State.WAITING

    engine.set_auto(True)
    assert engine.state == State.SPEAKING  # 回到计时态

    seg_before = engine.seg_index
    for _ in range(40):
        engine.tick(50)
        if engine.seg_index != seg_before or engine.state == State.DONE:
            break
    assert engine.seg_index != seg_before or engine.state == State.DONE


# ------------------------------------------------------------------ 节奏
def test_typewriter_pauses_at_punctuation(parsed_deck):
    """标点后要停：这是「像人在说」和「像播报」的分界。"""
    engine, _, _ = _setup(parsed_deck)
    text = "先看这块，数字在这里。后面还有一句。"
    sched = engine._reveal_schedule(text)
    gaps = [sched[i + 1] - sched[i] for i in range(len(sched) - 1)]
    step = 1000.0 / engine.rate

    assert sched[0] > 0, "首字要有一点延迟，像在想"
    comma_gap = gaps[text.index("，")]
    full_gap = gaps[text.index("。")]
    assert comma_gap > step * 1.5, "逗号后必须有停顿"
    assert full_gap > comma_gap, "句号要停得比逗号久"


def test_typewriter_slower_than_flat_rate(parsed_deck):
    """停顿会让一段话比匀速长，但不能长太多（真实讲稿量级 10%–35%）。

    样本要用真实长度（43–60 字、5–8 个标点）。拿 20 字 9 个标点的极端短句去测，
    比值会飙到 1.9 —— 那是样本不真实，不是节奏有问题。
    """
    engine, _, _ = _setup(parsed_deck)
    text = (
        "Q3 转化率 2.1%，环比掉 0.6 个点。分渠道看，信息流从 1.8% 掉到 1.2%，"
        "搜索基本持平，私域小幅上升。"
    )
    sched = engine._reveal_schedule(text)
    flat = len(text) / engine.rate * 1000
    assert sched[-1] > flat
    assert sched[-1] < flat * 1.35


def test_schedule_is_cached_between_ticks(parsed_deck):
    """tick 每 16ms 调一次，同一段不能每次重算。"""
    engine, _, _ = _setup(parsed_deck)
    first = engine._reveal_schedule("同一段文字，不要重算。")
    second = engine._reveal_schedule("同一段文字，不要重算。")
    assert first is second


# ------------------------------------------------------------------ 段落类型
def test_bubble_payload_carries_kind(parsed_deck):
    """段落类型必须传到 UI —— 气泡靠它决定画白底还是暖底还是蓝底。"""
    engine, _, script = _setup(parsed_deck)
    engine.seg_index = 0
    engine.current_seg = dict(script["slides"][0]["segments"][0], kind="insight")
    assert engine._bubble_payload()["kind"] == "insight"


def test_bubble_payload_defaults_to_fact_when_kind_missing(parsed_deck):
    """老讲稿没有 kind 字段：必须退回 fact，与升级前画法一模一样。"""
    engine, _, script = _setup(parsed_deck)
    seg = dict(script["slides"][0]["segments"][0])
    seg.pop("kind", None)
    engine.seg_index = 0
    engine.current_seg = seg
    assert engine._bubble_payload()["kind"] == "fact"


# ------------------------------------------------------------------ 气泡稳定（§13.45）
def test_bubble_payload_carries_visible_text(parsed_deck):
    """payload 必须把「整段」和「此刻显示到哪」分开给。

    只给整段的话，UI 会先显示一整句、下一帧被打字机截成 1 个字 —— 看着像被换掉。
    """
    engine, _, script = _setup(parsed_deck)
    seg = dict(script["slides"][0]["segments"][0])
    engine.seg_index = 0
    engine.current_seg = seg
    engine._revealed = 3
    engine._speak_done = False

    payload = engine._bubble_payload()
    assert payload["text"] == seg["text"], "整段用来定气泡大小"
    assert payload["visible"] == seg["text"][:3], "只露已打出的三个字"


def test_partial_text_never_empty_at_segment_start(parsed_deck):
    """段落刚起、一个字还没打时，也至少给第一个字。

    否则气泡会空一帧到 150ms（首字延迟），看起来像被切掉了。
    """
    engine, _, script = _setup(parsed_deck)
    seg = dict(script["slides"][0]["segments"][0])
    engine.current_seg = seg
    engine._revealed = 0
    engine._speak_done = False

    assert engine._partial_text() == seg["text"][:1]


def test_partial_text_full_after_speaking(parsed_deck):
    """说完之后必须给整段，否则打字机会把最后一句吞掉。"""
    engine, _, script = _setup(parsed_deck)
    seg = dict(script["slides"][0]["segments"][0])
    engine.current_seg = seg
    engine._revealed = 0
    engine._speak_done = True
    assert engine._partial_text() == seg["text"]


# ------------------------------------------------------------------ 气泡稳定（§13.45）
def test_bubble_payload_carries_visible_text(parsed_deck):
    """payload 必须把「整段」和「此刻显示到哪」分开给。

    只给整段的话，UI 会先显示一整句、下一帧被打字机截成 1 个字 —— 看着像被换掉。
    """
    engine, _, script = _setup(parsed_deck)
    seg = dict(script["slides"][0]["segments"][0])
    engine.seg_index = 0
    engine.current_seg = seg
    engine._revealed = 3
    engine._speak_done = False

    payload = engine._bubble_payload()
    assert payload["text"] == seg["text"], "整段用来定气泡大小"
    assert payload["visible"] == seg["text"][:3], "只露已打出的三个字"


def test_partial_text_never_empty_at_segment_start(parsed_deck):
    """段落刚起、一个字还没打时，也至少给第一个字。

    否则气泡会空一帧到 150ms（首字延迟），看起来像被切掉了。
    """
    engine, _, script = _setup(parsed_deck)
    seg = dict(script["slides"][0]["segments"][0])
    engine.current_seg = seg
    engine._revealed = 0
    engine._speak_done = False

    assert engine._partial_text() == seg["text"][:1]


def test_partial_text_full_after_speaking(parsed_deck):
    """说完之后必须给整段，否则打字机会把最后一句吞掉。"""
    engine, _, script = _setup(parsed_deck)
    seg = dict(script["slides"][0]["segments"][0])
    engine.current_seg = seg
    engine._revealed = 0
    engine._speak_done = True
    assert engine._partial_text() == seg["text"]


# ---------------------------------------------------------------- 内容避让（§13.46）
def _picture(shape_id: str, x: float, y: float, w: float, h: float) -> dict:
    return {
        "id": shape_id,
        "name": "picture",
        "type": "picture",
        "bbox_pt": {"x": x, "y": y, "w": w, "h": h},
        "text": "",
        "level": 0,
        "font_pt": None,
        "bbox_source": "xfrm",
    }


def _engine_with_picture(parsed_deck, pic: dict):
    import copy

    deck = copy.deepcopy(parsed_deck)
    deck["slides"][0]["shapes"].append(pic)
    engine = PresenterEngine()
    engine.deck = deck
    engine.slide_index = 1
    # slide 960x540 -> 舞台 1280x720，scale = 4/3
    engine.set_stage(1280, 720, (1280, 720))
    return engine


def test_avoid_rects_include_picture(parsed_deck):
    """曲线图这类图片必须进禁区，否则角色直接站在图上（用户截图反馈）。"""
    engine = _engine_with_picture(parsed_deck, _picture("s1_99", 480, 100, 400, 300))
    rects = engine._avoid_rects(None)
    assert any(abs(r.w - 400 * 4 / 3) < 2 and abs(r.h - 300 * 4 / 3) < 2 for r in rects), (
        f"图片没进禁区：{[r.as_tuple() for r in rects]}"
    )


def test_avoid_rects_skip_background_picture(parsed_deck):
    """盖住大半版的底图不算禁区，否则整页都无处可站。"""
    engine = _engine_with_picture(parsed_deck, _picture("s1_98", 0, 0, 960, 540))
    rects = engine._avoid_rects(None)
    assert not any(r.w >= engine.display_rect.w - 1 and r.h >= engine.display_rect.h - 1 for r in rects)


def test_avoid_rects_exclude_anchor_itself(parsed_deck):
    """锚点就是图的时候，不能既当目标又当禁区（会把所有候选都淘汰）。"""
    engine = _engine_with_picture(parsed_deck, _picture("s1_97", 480, 100, 400, 300))
    rects = engine._avoid_rects("s1_97")
    assert not any(abs(r.w - 400 * 4 / 3) < 2 and abs(r.h - 300 * 4 / 3) < 2 for r in rects)


def test_avoid_rects_skip_thin_decoration(parsed_deck):
    """2px 分隔线不值得为它腾地方。"""
    engine = _engine_with_picture(parsed_deck, _picture("s1_96", 100, 400, 800, 2))
    rects = engine._avoid_rects(None)
    assert not any(r.h < 10 for r in rects)
