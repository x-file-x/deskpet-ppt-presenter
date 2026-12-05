"""辅助演讲的接线（app 层）：入口、页码、指令、补充、收尾。

跑的是真 `DeskPetApp`（offscreen），但把 COM 和 LLM 都挡掉：
- `ppt_watch` 换成假的（测试机不一定开着 PowerPoint）
- `DialogEngine.available` 为 False → 回答走 fallback，不发网络请求
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from core import assist as assist_mod
from engine.presenter_engine import State


DECK = {
    "id": "d_test_assist",
    "title": "测试片子",
    "source": "",
    "sha256": "x",
    "slide_size_pt": {"w": 960.0, "h": 540.0},
    "slide_count": 3,
    "renderer": "test",
    "parsed_at": "",
    "slides": [
        {
            "index": i,
            "image": "",
            "image_px": {"w": 960, "h": 540},
            "shapes": [
                {"id": f"s{i}_01", "name": "t", "type": "text", "bbox_pt": {"x": 40, "y": 40, "w": 800, "h": 100},
                 "text": f"第 {i} 页的标题", "level": 0, "font_pt": 32, "bbox_source": "xfrm"},
            ],
        }
        for i in (1, 2, 3)
    ],
}

SCRIPT = {
    "slides": [
        {"index": i, "segments": [{"text": f"第 {i} 页的讲稿内容。", "anchor": f"s{i}_01", "kind": "fact"}]}
        for i in (1, 2, 3)
    ]
}


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def desk(qapp, data_root, monkeypatch):
    import ui.app as app_mod

    # COM 全挡掉：测试机不一定开着 PPT，而且不该在单测里碰进程外的东西
    monkeypatch.setattr(app_mod.ppt_watch, "slideshow_index", lambda: None)
    monkeypatch.setattr(app_mod.ppt_watch, "active_deck_path", lambda: None)
    monkeypatch.setattr(app_mod.ppt_watch, "window_exe_at", lambda x, y: None)
    # 绝不能真去驱动 PowerPoint：测试机上开着放映的话会把用户的片子翻掉
    monkeypatch.setattr(app_mod.ppt_watch, "slideshow_step", lambda delta: False)
    # 绝不能真去驱动 PowerPoint：测试机上开着放映的话会把用户的片子翻掉
    monkeypatch.setattr(app_mod.ppt_watch, "slideshow_step", lambda delta: False)

    app = app_mod.DeskPetApp(qapp)
    app.deck, app.script = DECK, SCRIPT
    app.engine.load(DECK, SCRIPT)
    yield app
    app.close_assist()
    app._tick_timer.stop()
    app._ppt_poll.stop()
    app.pet.hide()
    app.bubble.hide_bubble()
    app.stage.hide()
    if getattr(app, "tray", None):
        app.tray.hide()
    app.worker.stop()
    app.worker.wait(3000)


def test_mode_defaults_to_auto(desk):
    assert desk.mode == assist_mod.MODE_AUTO
    assert desk.assist is None


def test_start_assist_creates_session_and_timers(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert desk.assist is not None
    assert desk.assist.page == 1 and desk.assist.total == 3
    assert desk._assist_timer.isActive()
    # 引擎没在跑播放循环（辅助模式不用它讲）
    assert desk.engine.state in (State.IDLE, State.READY)


def test_assist_page_step_syncs_session(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk.assist_step(1)
    assert desk.assist.page == 2
    desk.assist_step(-1)
    assert desk.assist.page == 1
    # 越界不炸
    desk.assist_step(-5)
    assert desk.assist.page == 1


def test_instruction_sets_budget_without_calling_llm(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk.ask("本次演讲只有5分钟")
    assert desk.assist.budget_s == pytest.approx(300)
    assert desk.assist.remaining() is not None
    # 没有发起对话线程（指令是本地执行的）
    assert desk._dialog is None


def test_instruction_before_start_is_kept(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.ask("只有 3 分钟")
    assert desk._pending_budget_min == pytest.approx(3)
    desk.start_assist()
    assert desk.assist.remaining() == pytest.approx(180, abs=2)


def test_cancel_instruction(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk.ask("只有5分钟")
    desk.ask("不限时")
    assert desk.assist.remaining() is None


def test_supplement_uses_extra_bubble_kind(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk.bubble.hide_bubble()
    desk.supplement_page()
    # 走的是 supplement 意图，气泡用 extra 底色（回答本身由下一条用例验证）
    assert desk._reply_kind == "extra"
    assert desk._dialog is not None and desk._dialog.intent == "supplement"
    desk._dialog.wait(3000)


def test_supplement_prompt_returns_text(desk):
    """补充链路本身要出话（没配模型时走 fallback，也不能空手）。"""
    import ui.app as app_mod
    from core import dialog

    ctx = dialog.SlideContext.from_deck(DECK, 2)
    reply = desk.dialog_engine.ask(
        app_mod.SUPPLEMENT_PROMPT, ctx, intent=dialog.INTENT_SUPPLEMENT
    )
    assert reply.text.strip()
    assert reply.scene == dialog.SCENE_WORK


def test_close_presentation_stops_assist(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk.close_presentation()
    assert desk.assist is None
    assert not desk._assist_timer.isActive()
    assert not desk._assist_poll.isActive()


def test_auto_mode_still_uses_engine(desk):
    """辅肋模式不能污染自主模式：切回去还是老路径。"""
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk.close_presentation()
    desk.set_mode(assist_mod.MODE_AUTO)
    assert desk.assist is None
    desk.engine.start()
    assert desk.engine.state in (State.SPEAKING, State.MOVING)


def test_cue_is_spoken_into_bubble(desk):
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    cue = assist_mod.Cue("budget", "还剩 2 分钟。", urgent=True)
    desk._announce_cue(cue)
    assert "还剩 2 分钟" in desk.bubble.visible_text()


# ---------------------------------------------------------------- 入口：拖到 PPT 上（§13.54.1）
def _patch_drop(monkeypatch, exe, path):
    import ui.app as app_mod

    monkeypatch.setattr(app_mod.ppt_watch, "window_exe_at", lambda x, y: exe)
    monkeypatch.setattr(app_mod.ppt_watch, "active_deck_path", lambda: path)


def test_drop_on_powerpoint_queues_assist_and_imports(desk, monkeypatch):
    _patch_drop(monkeypatch, "powerpnt.exe", "D:/x/other.pptx")
    calls = []
    monkeypatch.setattr(desk, "import_file", lambda p: calls.append(p))
    desk._maybe_assist_from_drop()
    assert desk._pending_mode == assist_mod.MODE_ASSIST
    assert calls == ["D:/x/other.pptx"]


def test_drop_on_own_deck_switches_without_reimport(desk, monkeypatch):
    _patch_drop(monkeypatch, "wps.exe", "D:/x/same.pptx")
    monkeypatch.setattr(desk, "_same_deck_file", lambda p: True)
    monkeypatch.setattr(desk, "import_file", lambda p: pytest.fail("不该重复导入"))
    desk._maybe_assist_from_drop()
    assert desk.mode == assist_mod.MODE_ASSIST
    assert desk._pending_mode is None


def test_drop_on_other_window_is_silent(desk, monkeypatch):
    _patch_drop(monkeypatch, "chrome.exe", "D:/x/a.pptx")
    monkeypatch.setattr(desk, "import_file", lambda p: pytest.fail("不该导入"))
    desk._maybe_assist_from_drop()
    assert desk.mode == assist_mod.MODE_AUTO
    assert desk._pending_mode is None


def test_ppt_window_without_path_says_so(desk, monkeypatch):
    _patch_drop(monkeypatch, "powerpnt.exe", None)
    monkeypatch.setattr(desk, "import_file", lambda p: pytest.fail("不该导入"))
    desk._maybe_assist_from_drop()
    assert "读不到" in desk.bubble.visible_text()


# ---------------------------------------------------------------- 入口：拖到 PPT 上（§13.54.1）
def _patch_drop(monkeypatch, exe, path):
    import ui.app as app_mod

    monkeypatch.setattr(app_mod.ppt_watch, "window_exe_at", lambda x, y: exe)
    monkeypatch.setattr(app_mod.ppt_watch, "active_deck_path", lambda: path)


def test_assist_intro_is_one_short_line(desk):
    """开场白只要一句「辅助模式已启动」：用户明确说别在开头铺一长串（§13.61）。"""
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    text = desk.bubble.visible_text().strip()
    assert text == "辅助模式已启动", text
    assert "五分钟" not in text and "5 分钟" not in text


def test_assist_tick_keeps_pet_above_slideshow(desk, monkeypatch):
    """全屏放映的 PowerPoint 也是置顶窗口，桌面宠必须被重新顶上去。"""
    import ui.app as app_mod

    calls = []
    monkeypatch.setattr(
        app_mod.win_top, "keep_widget_above", lambda w: calls.append(w) or True
    )
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert desk.pet in calls  # 开讲第一句就得在放映上面
    calls.clear()
    desk._assist_tick()
    assert desk.pet in calls


def test_poll_follows_powerpoint_slideshow(desk, monkeypatch):
    """轮询只是「发一个后台请求」，页码回走回调 —— UI 线程不碰 COM。"""
    asked = []
    monkeypatch.setattr(desk.ppt, "request_index", lambda: asked.append(1) or True)

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk._poll_ppt_page()
    assert asked, "轮询必须发请求"

    # 后台把页码读回来了
    desk._on_ppt_index(3)
    assert desk.assist.page == 3
    assert desk._ppt_live is True


def test_page_command_flips_own_stage_when_no_slideshow(desk, monkeypatch):
    """没有放映时翻自己的舞台，并给一句反馈（不能静默）。"""
    stepped = []
    monkeypatch.setattr(desk.ppt, "request_step", lambda d: stepped.append(d) or True)

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk._ppt_live = False              # 没探测到放映
    desk.ask("放到下一耶。")             # 真实日志里的误识别
    assert stepped == [], "没有放映就不该去驱动 PowerPoint"
    assert desk.assist.page == 2
    assert desk.bubble.visible_text().strip()


def test_page_command_drives_powerpoint_when_presenting(desk, monkeypatch):
    """有放映时翻真片子（后台 COM），不靠焦点、不用用户自己点。"""
    stepped = []
    monkeypatch.setattr(desk.ppt, "request_step", lambda d: stepped.append(d) or True)

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk._ppt_live = True
    desk.ask("PPT 翻到下一页。")
    assert stepped == [1]
    assert desk.bubble.visible_text().strip() == "翻好了"


def test_question_about_page_is_not_a_command(desk, monkeypatch):
    """「下一页讲什么」是提问，不能被当成翻页。"""
    import ui.app as app_mod

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    monkeypatch.setattr(
        app_mod.ppt_watch, "slideshow_step", lambda d: pytest.fail("这是提问，不该翻页")
    )
    desk.ask("下一页讲什么")
    assert desk._dialog is not None   # 走的是对话
    desk._dialog.wait(3000)


# ---------------------------------------------------------------- 翻页：识别 → 执行（§13.57）
def test_page_command_before_start_says_how_to_start(desk):
    """选了辅助模式但还没开讲：给一句提示，别让大模型答「我翻不了」。"""
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.ask("下一页")
    assert desk.assist is None
    assert "还没开讲" in desk.bubble.visible_text()
    assert desk._dialog is None


# ---------------------------------------------------------------- 鼠标翻页（§13.59）
def test_stage_click_flips_page_in_assist_mode(desk, monkeypatch):
    stepped = []
    monkeypatch.setattr(desk.ppt, "request_step", lambda d: stepped.append(d) or True)

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk._ppt_live = False
    desk._on_stage_clicked()
    assert stepped == []
    assert desk.assist.page == 2


def test_stage_click_jumps_to_next_slide_in_auto_mode(desk, monkeypatch):
    """自主演讲：鼠标点一下 = 跳到下一页重新讲；键盘 → 仍是「下一段」。"""
    calls = []
    monkeypatch.setattr(desk.engine, "goto_slide", lambda i: calls.append(i))
    desk.engine.start()
    desk._on_stage_clicked()
    assert calls == [2]


def test_assist_starts_stage_fullscreen(desk, monkeypatch):
    """辅助模式里没有放映可跟：舞台直接全屏，别让用户「点一下 + F11」（§13.61）。"""
    import ui.app as app_mod

    monkeypatch.setattr(app_mod.ppt_watch, "slideshow_index", lambda: None)
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert desk.stage.isFullScreen()
    assert desk.stage.isVisible()


def test_poll_hides_our_fullscreen_stage_when_powerpoint_presents(desk, monkeypatch):
    """用户在 PowerPoint 里按了 F5：我们的全屏舞台会盖住片子，必须收起来。"""
    monkeypatch.setattr(desk.ppt, "request_index", lambda: True)

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert desk.stage.isFullScreen()
    desk._on_ppt_index(2)               # 后台读到放映页码
    assert not desk.stage.isVisible()
    assert desk.assist.page == 2


def test_pending_say_is_played_when_synthesis_returns(desk, monkeypatch):
    """辅助模式里开场白/提醒/回答都是临时合成的：回来就必须播（§13.61）。

    以前 `_on_speech_ready` 只认「正在 MOVING 的讲稿段」，而辅助演讲里引擎是 IDLE，
    于是这些句子合成完就被丢掉——表现就是「开了语音却不响」。
    """
    from pathlib import Path

    from infra import tts

    played = []
    monkeypatch.setattr(desk, "voice_on", True)
    monkeypatch.setattr(desk.player, "play", lambda path: played.append(path) or True)
    monkeypatch.setattr(type(desk.player), "playing", property(lambda self: False))
    monkeypatch.setattr(tts, "peek_cache", lambda *a, **k: None)
    monkeypatch.setattr(desk.tts_worker, "submit", lambda text: None)

    desk._speak_text("过半了，还剩两分钟。")
    assert desk._pending_say == "过半了，还剩两分钟。"
    assert not played

    speech = tts.Speech(path=Path("fake.mp3"), duration_ms=3000)
    desk._on_speech_ready("过半了，还剩两分钟。", speech)
    assert played == [speech.path]
    assert desk._pending_say == ""


def test_stt_hotwords_pull_english_from_current_page(desk, monkeypatch):
    """当前页写着 Neuro-sama，就该把它喂给识别器（§13.61）。"""
    import copy

    deck = copy.deepcopy(DECK)
    deck["slides"][1]["shapes"].append({
        "id": "s2_en", "name": "t", "type": "text",
        "bbox_pt": {"x": 40, "y": 200, "w": 800, "h": 100},
        "text": "Neuro-sama 是 Twitch 上的 AI VTuber",
        "level": 0, "font_pt": 24, "bbox_source": "xfrm",
    })
    desk.deck = deck
    desk._voice_cfg["hotwords"] = ["Kurzgesagt"]
    desk._voice_cfg["dynamic_hotwords"] = True
    monkeypatch.setattr(desk, "_current_page", lambda: 2)

    words = desk._stt_hotwords()
    assert "Kurzgesagt" in words          # 手写词表
    assert "Neuro-sama" in words          # 页面上的英文词
    assert words.index("Kurzgesagt") < words.index("Neuro-sama")  # 手写的优先
    assert len(words) <= 10


# ---------------------------------------------------------------- 滚轮翻页（§13.63）
def test_wheel_flips_page_in_assist_mode(desk, monkeypatch):
    import ui.app as app_mod

    monkeypatch.setattr(app_mod.ppt_watch, "slideshow_step", lambda d: False)
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk._on_stage_wheel(1)
    assert desk.assist.page == 2
    desk._on_stage_wheel(-1)
    assert desk.assist.page == 1


def test_wheel_jumps_adjacent_slide_in_auto_mode(desk, monkeypatch):
    calls = []
    monkeypatch.setattr(desk.engine, "goto_slide", lambda i: calls.append(i))
    desk.engine.start()
    desk.engine.slide_index = 2          # 模拟已经讲到第 2 页
    desk._on_stage_wheel(1)
    desk._on_stage_wheel(-1)
    assert calls == [3, 1]


def test_wheel_at_first_page_does_not_go_back(desk, monkeypatch):
    """第 1 页再往上滚不该跳（越界直接忽略）。"""
    calls = []
    monkeypatch.setattr(desk.engine, "goto_slide", lambda i: calls.append(i))
    desk.engine.start()
    desk._on_stage_wheel(-1)
    assert calls == []


# ---------------------------------------------------------------- 动画/视频交给 PowerPoint（§13.63）
def test_wants_powerpoint_only_when_media_or_animation(desk):
    desk.deck["playback"] = {"media": False, "animation": True}
    assert desk._wants_powerpoint()
    desk.deck["playback"] = {"media": True, "animation": False}
    assert desk._wants_powerpoint()
    desk.deck["playback"] = {"media": False, "animation": False}
    assert not desk._wants_powerpoint()


def test_ppt_mode_starts_slideshow_and_hides_stage(desk, monkeypatch):
    """开讲：先出静态舞台，再后台请求放映；回执成功才把舞台藏起来（§13.64）。"""
    from pathlib import Path

    started = []
    monkeypatch.setattr(desk.ppt, "request_start", lambda p: started.append(str(p)) or True)
    monkeypatch.setattr(desk, "_deck_path", lambda: Path("a.pptx"))
    desk.deck["playback"] = {"media": True, "animation": False}

    desk._start_presentation()
    assert started == ["a.pptx"]
    assert desk.stage.isVisible(), "双击必须立刻有画面，不能等 PowerPoint"
    assert desk._ppt_mode is False, "回执没来之前不算进了放映模式"

    desk._on_ppt_started(True, "")
    assert desk._ppt_mode is True
    assert not desk.stage.isVisible()          # 舞台藏起来，屏幕让给 PowerPoint
    assert desk.stage.width() > 0              # 但几何还在（宠物/气泡按它算坐标）


def test_ppt_mode_syncs_slide_changes(desk, monkeypatch):
    """讲稿翻页 → PowerPoint 跟着翻，否则两边会越走越远。"""
    calls = []
    monkeypatch.setattr(desk.ppt, "request_goto", lambda i: calls.append(i) or True)
    desk._ppt_mode = True
    desk._on_engine_event("slide_changed", {"index": 2, "image": ""})
    assert calls == [2]
    assert desk._ppt_sync_until > 0


def test_poll_follows_manual_advance_in_ppt_mode(desk, monkeypatch):
    """用户在 PowerPoint 里自己翻页 → 讲解跟着跳。"""
    jumps = []
    monkeypatch.setattr(desk.engine, "goto_slide", lambda i: jumps.append(i))
    desk._ppt_mode = True
    desk._ppt_sync_until = 0.0
    desk._on_ppt_index(3)
    assert jumps == [3]


def test_poll_closes_when_slideshow_ended(desk, monkeypatch):
    closed = []
    monkeypatch.setattr(desk, "close_presentation", lambda: closed.append(1))
    desk._ppt_mode = True
    desk._ppt_gone = 0
    for _ in range(3):
        desk._on_ppt_index(-1)
    assert closed


def test_ppt_start_falls_back_to_stage(desk, monkeypatch):
    """PowerPoint 拉不起来（没装/被占）→ 继续静态舞台，不能打不开片子。"""
    from pathlib import Path

    monkeypatch.setattr(desk.ppt, "request_start", lambda p: True)
    monkeypatch.setattr(desk, "_deck_path", lambda: Path("a.pptx"))
    desk.deck["playback"] = {"media": True}
    desk._start_presentation()
    desk._on_ppt_started(False, "没接管")
    assert desk._ppt_mode is False
    assert desk.stage.isVisible()


def test_close_ends_powerpoint_slideshow(desk, monkeypatch):
    import ui.app as app_mod

    ended = []
    monkeypatch.setattr(app_mod.ppt_watch, "end_slideshow", lambda: ended.append(1) or True)
    desk._ppt_mode = True
    desk.close_presentation()
    assert ended == [1]
    assert desk._ppt_mode is False


def test_assist_never_launches_powerpoint_itself(desk, monkeypatch):
    """辅助模式**不再自己启动放映**（§13.64）。

    用户自己在 PowerPoint 里按 F5，我们只负责跟；主动去 `start_slideshow()`
    会连到渲染残留的无窗口实例上，把界面挂死 —— 这就是 02:02 那次卡死的直接原因。
    """
    started = []
    monkeypatch.setattr(desk.ppt, "request_start", lambda p: started.append(str(p)) or True)
    monkeypatch.setattr(desk.ppt, "request_index", lambda: True)
    desk.deck["playback"] = {"media": False, "animation": True}

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert started == [], "辅助模式绝不自己启动 PowerPoint"
    assert desk.stage.isFullScreen(), "没有放映时用自己的全屏舞台"




# ---------------------------------------------------------------- COM 不能卡 UI（§13.64）
def test_assist_start_is_instant_even_if_powerpoint_hangs(desk, monkeypatch):
    """双击开讲不能等 PowerPoint：请求发出去就返回，舞台立刻出现。"""
    monkeypatch.setattr(desk.ppt, "request_index", lambda: True)

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert desk.assist is not None
    assert desk.stage.isFullScreen()
    assert desk.bubble.visible_text().strip() == "辅助模式已启动"


def test_ppt_dead_falls_back_to_fullscreen_stage(desk):
    """PowerPoint 失联 → 舞台还回全屏、熔断，本次会话不再试。"""
    desk._ppt_mode = True
    desk.stage.hide()
    desk._on_ppt_dead("index 超过 4 秒没响应")
    assert desk._ppt_disabled is True
    assert desk._ppt_mode is False
    assert desk.stage.isVisible()
    assert "静态页" in desk.bubble.visible_text()
    assert desk._wants_powerpoint() is False


def test_deck_without_media_never_requests_powerpoint(desk, monkeypatch):
    started = []
    monkeypatch.setattr(desk.ppt, "request_start", lambda p: started.append(str(p)) or True)
    desk.deck["playback"] = {"media": False, "animation": False}
    desk._start_presentation()
    assert started == []
    assert desk.stage.isVisible()


# ---------------------------------------------------------------- 有动画/视频：辅助模式也要放开（§13.65）
def test_assist_requests_powerpoint_when_deck_has_animation(desk, monkeypatch):
    """辅助模式也要主动开放映：只靠用户按 F5，他一忘就是整场静态页。"""
    from pathlib import Path

    started, asked = [], []
    monkeypatch.setattr(desk.ppt, "request_start", lambda p: started.append(str(p)) or True)
    monkeypatch.setattr(desk.ppt, "request_index", lambda: asked.append(1) or True)
    monkeypatch.setattr(desk, "_deck_path", lambda: Path("a.pptx"))
    desk.deck["playback"] = {"media": True, "animation": True}

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert started == ["a.pptx"]
    assert desk._ppt_pending is True
    assert asked == [], "不能先发读页码，否则启动放映会被后台通道挤掉"


def test_assist_start_result_hides_our_stage(desk, monkeypatch):
    """放映起来之后收起我们的舞台，别整块盖住片子。"""
    monkeypatch.setattr(desk.ppt, "request_index", lambda: True)
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert desk.stage.isVisible()

    desk._on_ppt_started(True, "")
    assert not desk.stage.isVisible()
    assert desk._ppt_live is True
    assert desk.bubble.visible_text().strip() == "放映已打开"


def test_assist_without_media_does_not_open_powerpoint(desk, monkeypatch):
    """没有动画/视频的片子不该去动 PowerPoint（用户可能正在编辑别的文稿）。"""
    started = []
    monkeypatch.setattr(desk.ppt, "request_start", lambda p: started.append(str(p)) or True)
    monkeypatch.setattr(desk.ppt, "request_index", lambda: True)
    desk.deck["playback"] = {"media": False, "animation": False}

    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    assert started == []


def test_enter_ppt_mode_not_blocked_by_done_state(desk, monkeypatch):
    """PowerPoint 冷启动十几秒，短本子可能已经 DONE —— 仍要切过去，否则动画永远不出现。"""
    from engine.presenter_engine import State

    monkeypatch.setattr(desk.ppt, "request_goto", lambda i: True)
    desk._ppt_mode = False
    desk.engine.state = State.DONE
    desk._enter_ppt_mode()
    assert desk._ppt_mode is True


def test_repair_voice_cache_replaces_sapi_entries(desk, monkeypatch):
    """断网留下的兜底音要能换回角色音色（§13.65）。"""
    from infra import tts

    sapi = tts.Speech(path=__import__("pathlib").Path("a.wav"), duration_ms=1000,
                      backend="sapi")
    edge = tts.Speech(path=__import__("pathlib").Path("a.mp3"), duration_ms=1000,
                      backend="edge")
    monkeypatch.setattr(tts, "peek_cache", lambda *a, **k: sapi)
    monkeypatch.setattr(tts, "synthesize", lambda *a, **k: edge)
    monkeypatch.setattr(tts, "edge_cooling", lambda: False)
    desk._speech_mem["这一页"] = sapi

    fixed = desk._repair_voice_cache_apply(["这一页", "这一页"])
    assert fixed >= 1
    assert "这一页" not in desk._speech_mem, "内存里那份兜底音也要清掉"


def test_step_feedback_tells_truth_when_only_animation_advanced(desk, monkeypatch):
    """带主动画的页：View.Next() 只推进一步动画，页码没变，不能说「翻好了」。"""
    monkeypatch.setattr(desk.ppt, "request_step", lambda d: True)
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk._ppt_live = True
    desk._ppt_step_from = 3
    desk.assist.page = 4          # 乐观更新后的页码

    desk._on_ppt_step(True, 3)    # 放映仍停在第 3 页
    assert "还有动画" in desk.bubble.visible_text()


def test_step_feedback_aligns_page_when_it_really_moved(desk, monkeypatch):
    monkeypatch.setattr(desk.ppt, "request_step", lambda d: True)
    desk.set_mode(assist_mod.MODE_ASSIST)
    desk.start_assist()
    desk._ppt_live = True
    desk._ppt_step_from = 1
    desk._on_ppt_step(True, 2)
    assert desk.assist.page == 2
