"""桌面应用装配：窗口 + 状态机 + 导入线程 + 托盘。

这里也是**唯一**把「舞台客户区坐标」换算成「屏幕坐标」的地方
（方案 §3.3 关键设计）。
"""
from __future__ import annotations

import queue
import random
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QColor, QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QInputDialog,
    QMenu,
    QMessageBox,
    QSystemTrayIcon,
)

from core import assist as assist_mod
from core import deck_parser, dialog, pipeline
from core.persona import Persona
from core.speech_clock import AudioClock, TextClock
from engine.layout_solver import Rect
from engine.presenter_engine import PresenterEngine, State
from infra import com_bridge, config, log as log_module, paths, ppt_watch, stt, tts, win_top
from infra.llm import LLMClient, LLMConfig
from ui import mode_dialog, pet_style
from ui.audio_player import AudioPlayer, audio_available
from ui.bubble_window import DEFAULT_BORDER, BubbleWindow
from ui.pet_window import PetWindow
from ui.stage_window import StageWindow
from ui.voice_input import DEFAULT_PTT, PRESETS, MicRecorder, PTTHotkey, mic_available

log = log_module.get("app")

# 「补充这一页」发给模型的 user 消息。真正的规矩在 system prompt 里
# （`dialog._SUPPLEMENT_RULES`）：只补页面之外、不复述页面。
SUPPLEMENT_PROMPT = "（这一页我刚讲完了，你补两句页面之外的。）"

# 同页内气泡位置的锁定容差（像素）。
# 布局求解给出的新位置与当前气泡位置相差在这个范围内，就不重排、只换字；
# 超过说明角色已经走到别处、气泡非换边不可了，这时才按新位置重排。
# 260 ≈ 一个角色宽（252），小于它的位移肉眼看不出「换了地方」。
BUBBLE_LOCK_SLACK = 260

# 单击互动台词在 core/persona.py：没开人设时就是原来那几条，
# 开了就按性格换包（见 Persona.click_lines）。开讲改成双击之后，
# 单击必须有反应，否则用户以为点坏了 —— 所以每套台词都留了一条讲「双击」。


class ImportWorker(QThread):
    """常驻导入线程。

    刻意做成「一条线程 + 队列」而不是每次 new 一个 QThread：
    PowerPoint COM 实例绑定在创建它的线程上，反复换线程会不断启停 PPT，
    实测会出现 com_error 甚至卡死（方案 §11 未列，属于实现期发现的坑）。
    """

    progress = Signal(str, int, int)
    finished_ok = Signal(object, object)
    failed = Signal(str)

    def __init__(self, settings: dict):
        super().__init__()
        self.settings = settings
        self._tasks: queue.Queue[str | None] = queue.Queue()
        self._stopping = False

    def submit(self, path: str) -> None:
        self._tasks.put(path)

    def stop(self) -> None:
        self._stopping = True
        self._tasks.put(None)

    def run(self):
        while not self._stopping:
            path = self._tasks.get()
            if path is None or self._stopping:
                break
            try:
                deck, script = pipeline.import_deck(
                    path,
                    self.settings,
                    progress=lambda stage, done, total: self.progress.emit(stage, done, total),
                )
                self.finished_ok.emit(deck, script)
            except Exception as exc:  # 任何异常都要变成气泡，不让线程静默死掉
                log.exception("导入失败")
                self.failed.emit(str(exc))


class TTSWorker(QThread):
    """后台合成线程。

    和 ImportWorker 一样是「一条线程 + 队列」：合成是网络 IO，每次 new 线程
    反而慢（每次都要重新建连接池）。失败一律吞成 `None` 发回来，由 UI 决定
    降级成纯文字 —— 语音永远不能成为讲解的前置条件。
    """

    ready = Signal(str, object)  # (text, Speech | None)

    def __init__(self, voice: str, rate: str, pitch: str = tts.DEFAULT_PITCH):
        super().__init__()
        self.voice = voice
        self.rate = rate
        self.pitch = pitch
        self._tasks: queue.Queue[str | None] = queue.Queue()
        self._stopping = False

    def submit(self, text: str) -> None:
        if text:
            self._tasks.put(text)

    def submit_many(self, texts: list[str]) -> None:
        for text in texts:
            self.submit(text)

    def stop(self) -> None:
        self._stopping = True
        self._tasks.put(None)

    def run(self):
        while not self._stopping:
            text = self._tasks.get()
            if text is None or self._stopping:
                break
            try:
                speech = tts.synthesize(text, self.voice, self.rate, pitch=self.pitch)
            except Exception as exc:  # 预合成是尽力而为
                log.warning("合成失败：%s", exc)
                speech = None
            self.ready.emit(text, speech)
            # 段间喘口气：edge 是免费公共服务，26 段连发容易被限流。
            # 预合成在后台，慢 8 秒没人体感得到；被 429 封掉就是几分钟不能用。
            if not self._stopping:
                time.sleep(0.35)


class STTWorker(QThread):
    """识别一次录音。模型加载（2–3s）和识别（3–4s）都不许碰主线程。"""

    done = Signal(object)  # stt.STTResult | None

    def __init__(self, transcriber, pcm: bytes, extra_hotwords=None):
        super().__init__()
        self._tr = transcriber
        self._pcm = pcm
        self._extra = list(extra_hotwords or [])

    def run(self):
        try:
            self.done.emit(self._tr.transcribe(self._pcm, extra_hotwords=self._extra))
        except Exception:
            log.exception("识别线程异常")
            self.done.emit(None)


class DialogWorker(QThread):
    """一次提问跑一条线程。

    对话频率低（人问一句答一句），不像导入/预合成那样需要常驻队列；
    用完即弃最省心，也避免「上一次的问题还没答完，这次又排进去」。
    """

    done = Signal(object)  # dialog.Reply | None

    def __init__(self, engine, question: str, ctx, history, presenting: bool = False,
                 last_scene=None, intent: str = "ask"):
        super().__init__()
        self.engine = engine
        self.question = question
        self.ctx = ctx
        self.history = history
        self.presenting = presenting
        self.last_scene = last_scene
        self.intent = intent

    def run(self):
        try:
            reply = self.engine.ask(
                self.question,
                self.ctx,
                self.history,
                presenting=self.presenting,
                last_scene=self.last_scene,
                intent=self.intent,
            )
        except Exception:  # DialogEngine.ask 自己已经不抛了，这里只兜最后一道
            log.exception("对话线程异常")
            reply = None
        self.done.emit(reply)


def should_rebuild_bubble(
    *,
    visible: bool,
    say_active: bool,
    same_slide: bool,
    clamped: bool,
    can_reuse: bool,
    drifted: bool = False,
) -> bool:
    """讲稿发来 `bubble_show` 时：整块重建还是原地换字？

    - **临时气泡（say 发的提示/对话回答）必须重建**：它的几何是「贴头顶 + 按字数
      粗算高度」，和讲解布局（按目标框求解）不是一个坐标系。原地换字会保留对话框
      的位置和高度 —— 位置脱离人物、长讲稿被截断（§13.51）。
    - 同页、没被屏幕夹过、**并且窗口没被角色带走**：原地换字（避免每段闪一下）。
    - `drifted`：同页锁位期间角色走位会把窗口一起搬走，此时「锁住的位置」已经不是
      布局算的那个位置了。继续原地换字会让 label 按旧坐标摆到窗口外面
      —— 框还在、字没了（§13.53）。所以漂了就重建。
    - 其余（换页 / 被夹过）能复用尺寸就复用，否则重建。
    """
    if say_active:
        return True
    if not visible:
        return True
    if clamped:
        return True
    # 窗口被角色带走过：锁住的位置已经不是布局解，位置不可信 → 重排一次。
    # 不重排也能靠 `refit` 把字塞回去，但尾巴方向/贴人距离都会偏（§13.53）。
    if drifted:
        return True
    if same_slide:
        return False
    return not can_reuse


class DeskPetApp:
    def __init__(self, app: QApplication):
        self.qt_app = app
        self.settings = config.load_settings()
        self.machine = config.load_machine()
        # 人设快照：只在打开对话框保存时重建，别每次点击都去解析一遍配置
        self.persona = Persona.from_settings(self.settings)

        paths.ensure_dirs()
        self.llm = LLMClient(LLMConfig.from_settings(self.settings))

        self.pet = PetWindow(int(self.settings["ui"]["pet"]["height_px"]))
        self.pet.set_life_style(self._life_style())
        self.stage = StageWindow()
        self.bubble = BubbleWindow(
            font_scale=float(self.settings["ui"]["bubble"]["font_scale"]),
            opacity=float(self.settings["ui"]["bubble"]["opacity"]),
            border_color=self.settings["ui"]["bubble"].get("border_color"),
        )

        self.engine = PresenterEngine(self.settings, observer=self._on_engine_event)
        self.engine.set_pet_size(*self.pet.size_hint())

        self.worker = ImportWorker(self.settings)
        self.worker.start()
        self._importing = False
        self.deck: dict | None = None
        self.script: dict | None = None
        self._say_timer = QTimer()
        self._say_timer.setSingleShot(True)
        # 到期后**不能无条件 hide**：讲解还在继续的时候，这样会留下一个空档
        # （框没了、讲稿还在讲，直到下一段 bubble_show 才回来）——§13.52
        self._say_timer.timeout.connect(self._on_say_timeout)
        # 气泡看门狗：讲解中可见却一个字都没有 → 自愈重发 + 留证据。
        # 正常打字机首字也有 1 个字，所以不会误伤。
        self._bubble_watchdog = QTimer()
        self._bubble_watchdog.setInterval(600)
        self._bubble_watchdog.timeout.connect(self._check_bubble_alive)
        self._bubble_watchdog.start()
        # 「临时气泡」标记：say() 发的提示/对话回答用的是一套临时几何（贴头顶、
        # 按字数粗算高度），和讲解布局（按目标框求解）不是一个坐标系。
        # 讲解接管时必须**作废重建**，否则会沿用对话框的位置和高度 →
        # 文字被截、气泡脱离人物、残留的 _say_timer 还会把讲稿气泡藏掉（§13.51）。
        self._say_active = False
        # 下一条回答用什么气泡底色：chat（问答）/ extra（补充这一页）
        self._reply_kind = "chat"
        # 单击的台词延迟一点再冒：双击时第一击也会走 clicked，若不延迟，
        # 用户会看到「冒一句话 + 立刻开讲」的抖动
        self._click_timer = QTimer()
        self._click_timer.setSingleShot(True)
        self._click_timer.timeout.connect(self._on_activity_bubble)
        # 拖动开始时记下气泡相对角色的偏移，拖动中按这个偏移平移，松手再重排
        self._bubble_offset: QPoint | None = None
        # 气泡当前「属于哪一页」：同页内位置锁定只换字，换页才重新求解位置
        self._bubble_slide: str = ""
        # 上一次跟随时有没有被屏幕边缘夹住：夹住说明相对位置已经保不住，下次开口重排
        self._bubble_clamped = False
        # 最近几次「点它」的时间戳：连点三次就换害羞表情（见 _on_activity_bubble）
        self._pet_clicks: list[float] = []
        # 讲解手势：layout 事件先算好「这一段要指哪儿」，等 SPEAKING 真正开口那一拍
        # 再抬手（layout 发生在状态切换之前，那时直接播会被 MOVING 的走路压掉）
        self._pending_point: tuple[str, tuple, tuple] | None = None
        # 已经为哪一段播过手势了。seed = "slide-seg"，同一段不重复指
        self._gesture_seed = ""

        self._tick_timer = QTimer()
        self._tick_timer.setInterval(16)
        self._tick_timer.timeout.connect(self._tick)

        # ---------------------------------------------------------- 语音朗读
        # 关掉时（默认）这条链路上的东西一个都不会被调用：不建播放器、
        # 不启合成线程、引擎继续用 TextClock —— 行为与加语音前完全一致。
        self._voice_cfg = self.settings.get("voice", {})
        self.voice_on = bool(self._voice_cfg.get("enabled")) and audio_available()
        if self._voice_cfg.get("enabled") and not audio_available():
            log.warning("配置要求语音，但没有可用的音频输出设备，本次按静音运行")
        self._voice_id = str(self._voice_cfg.get("voice_id") or tts.DEFAULT_VOICE)
        self._voice_rate = str(self._voice_cfg.get("rate") or tts.DEFAULT_RATE)
        # 音高和音色是两件事：晓伊本身是少女声，+15Hz 才落到女童区（§13.56）
        self._voice_pitch = str(self._voice_cfg.get("pitch") or tts.DEFAULT_PITCH)
        # 常驻一个 TextClock：每段都 new 一个的话，_reveal_schedule 的缓存键
        # （text, id(clock)）每次都变，等于每段都重算一遍
        self._text_clock = TextClock(self.engine.rate)
        # 非讲稿文本（开场白 / 限时提醒 / 对话回答）在等合成：
        # 合成回来就播这一句，见 _on_speech_ready（§13.61）
        self._pending_say = ""
        self.player = AudioPlayer(float(self._voice_cfg.get("volume", 1.0)))
        self.player.finished.connect(self._on_speech_finished)
        self.player.failed.connect(self._on_speech_failed)
        self.tts_worker = TTSWorker(self._voice_id, self._voice_rate, self._voice_pitch)
        self.tts_worker.ready.connect(self._on_speech_ready)
        self.tts_worker.start()
        # 内存里存一份：讲稿同一段可能被「重讲」反复触发，别每次都读盘+解析 json
        self._speech_mem: dict[str, tts.Speech] = {}
        self._speech_failed: set[str] = set()  # 合成失败的段，别无限重试

        # ---------------------------------------------------------- 对话
        self.history = dialog.History()
        self.dialog_engine = dialog.DialogEngine(self.llm, self.persona)
        self._dialog: DialogWorker | None = None
        self._pending_question = ""
        self._last_scene: str | None = None  # 上一轮对话场景（短句沿用它）

        # ---------------------------------------------------------- 演讲模式 / 辅助演讲
        # `mode` 只决定「双击开讲」走哪条路：auto = 引擎自己讲；assist = 用户讲、桌宠补位。
        # 两条路互斥：辅助模式下 PresenterEngine 保持 IDLE，不跑播放循环。
        self.mode: str = assist_mod.MODE_AUTO
        self.assist: assist_mod.Session | None = None
        # 导入期间先记下「导入完要进哪个模式」（拖到 PPT 上触发时用）
        self._pending_mode: str | None = None
        # 还没开讲时下的「限时」指令先存这里，开讲时再生效
        self._pending_budget_min: float = 0.0
        # 计时：每秒算一次预算提醒；页码：每 0.7s 问一次 PowerPoint 放映到第几页
        self._assist_timer = QTimer()
        self._assist_timer.setInterval(1000)
        self._assist_timer.timeout.connect(self._assist_tick)
        self._assist_poll = QTimer()
        self._assist_poll.setInterval(700)
        self._assist_poll.timeout.connect(self._poll_ppt_page)
        # 有动画/视频的片子交给 PowerPoint 放（§13.63），这里只做「页码同步」
        self._ppt_mode = False
        self._ppt_sync_until = 0.0     # 程序性跳页后的静默窗口，别自己打自己
        self._ppt_gone = 0             # 连续读不到放映的次数（连续 3 次算结束）
        self._ppt_poll = QTimer()
        self._ppt_poll.setInterval(700)
        self._ppt_poll.timeout.connect(self._poll_ppt_mode)
        # 所有 PowerPoint COM 都走后台线程（§13.64）。
        # UI 线程碰 COM 一旦被挡住，就是整个桌宠冻住 —— 这条线不能越过。
        self.ppt = com_bridge.PptBridge()
        self.ppt.index_ready.connect(self._on_ppt_index)
        self.ppt.start_finished.connect(self._on_ppt_started)
        self.ppt.step_finished.connect(self._on_ppt_step)
        self.ppt.dead.connect(self._on_ppt_dead)
        self._ppt_live = False         # 最近一次探测：真有放映在放
        self._ppt_pending = False      # 已请求 PowerPoint 接管，等回话
        self._ppt_disabled = False     # 熔断：本次会话不再驱动 PowerPoint
        # 上次渲染中断会留下无窗口的 POWERPNT（自动化实例）。它不响应放映，
        # 还会让 PowerPoint 变成单实例死锁 —— 开机顺手清掉（只清没窗口的，§13.64）
        threading.Thread(
            target=self._cleanup_powerpoint_leftovers, name="ppt-cleanup", daemon=True
        ).start()
        # 上次渲染中断会留下无窗口的 POWERPNT（自动化实例）。它不响应放映，
        # 还会让 PowerPoint 变成单实例死锁 —— 开机顺手清掉（只清没窗口的，§13.64）
        threading.Thread(
            target=self._cleanup_powerpoint_leftovers, name="ppt-cleanup", daemon=True
        ).start()
        self._ppt_miss = 0            # 连续读不到页码的次数（够多就先停一会儿）
        self._ppt_rest_until = 0.0    # 暂停轮询到这个时刻

        # ---------------------------------------------------------- 语音输入（V2）
        # PTT：按住配置的键（默认 Ctrl+Alt+D，`voice.ptt_key` 可改）说话，松开识别。
        # 朗读（voice.enabled）是另一个开关，两个互不牵连。
        # **默认不用 Ctrl+Alt+Space**：space 与 PPT 放映翻页、舞台窗口暂停讲解、
        # 输入法切全半角都冲突，而且组合里的 space 会透传给前台窗口（§13.49）。
        self._stt_cfg = self.settings.get("voice", {})
        self.recorder = MicRecorder(self.qt_app)
        self.hotkey = PTTHotkey(str(self._stt_cfg.get("ptt_key") or "ctrl+alt+d"), self.qt_app)
        self.hotkey.pressed.connect(self._on_ptt_pressed)
        self.hotkey.released.connect(self._on_ptt_released)
        log.info("按住说话快捷键：%s", self.hotkey.label)
        stt_on = bool(self._stt_cfg.get("stt_enabled")) and mic_available()
        if self._stt_cfg.get("stt_enabled") and not mic_available():
            log.warning("配置要语音输入，但没有麦克风，本次关闭该功能")
        self.hotkey.set_enabled(stt_on)
        self._stt: STTWorker | None = None
        self._ptt_paused_presentation = False  # 按下 PTT 时是否正在讲解
        self._resume_after_reply = False  # PTT 打断讲解提问后要续上
        self._resume_on_tts_end = False  # 回答 TTS 播完再续
        self.transcriber = stt.Transcriber(str(self._stt_cfg.get("stt_model") or stt.DEFAULT_MODEL))
        if stt_on:
            # 延迟 12s 预热：避开启动高峰；模型加载 2–3s 在后台线程，不挡 UI
            QTimer.singleShot(12_000, lambda: threading.Thread(target=self.transcriber.warmup, daemon=True).start())

        self._wire()
        self._restore_pet_position()
        self._build_tray()

        auto = bool(self.settings["speech"].get("auto_advance", True))
        self.engine.set_auto(auto)
        self.stage.set_auto_play(auto)

    # ------------------------------------------------------------ 装配
    def _wire(self) -> None:
        self.worker.progress.connect(self._on_import_progress)
        self.worker.finished_ok.connect(self._on_import_done)
        self.worker.failed.connect(self._on_import_failed)

        self.pet.fileDropped.connect(self.import_file)
        self.pet.clicked.connect(self._on_pet_clicked)
        self.pet.activated.connect(self._on_pet_activated)
        self.pet.moved.connect(self._on_pet_moved)
        self.pet.dragStarted.connect(self._on_drag_start)
        self.pet.dragFinished.connect(self._on_drag_finished)
        self.pet.settled.connect(self._on_pet_settled)

        self.stage.command.connect(self._on_command)
        self.stage.clicked.connect(self._on_stage_clicked)
        self.stage.wheel.connect(self._on_stage_wheel)
        self.stage.resized.connect(self._on_stage_resized)
        self.stage.moved.connect(lambda *_: self._resync_layout())

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self._make_icon(), self.qt_app)
        self.tray.setToolTip("桌宠 PPT 讲解助手")
        menu = QMenu()
        act_present = QAction("开始 / 暂停讲解", menu)
        act_present.triggered.connect(self.toggle_presentation)
        act_close = QAction("结束讲解", menu)
        act_close.triggered.connect(self.close_presentation)
        # 语音朗读：默认关。没有声卡时直接置灰，免得点了没反应还以为是 bug
        act_voice = QAction("语音朗读", menu)
        act_voice.setCheckable(True)
        act_voice.setChecked(self.voice_on)
        act_voice.setEnabled(audio_available())
        act_voice.toggled.connect(self.toggle_voice)
        self._act_voice = act_voice
        act_ask = QAction("问一句…", menu)
        act_ask.triggered.connect(self.ask_question)
        # 按住说话：独立于朗读开关。没有麦克风时置灰
        act_stt = QAction(f"按住说话 ({self.hotkey.label})", menu)
        act_stt.setCheckable(True)
        act_stt.setChecked(self.hotkey.enabled)
        act_stt.setEnabled(mic_available())
        act_stt.toggled.connect(self.hotkey.set_enabled)
        self._act_stt = act_stt
        # 快捷键子菜单：改键立刻生效并写回配置（托盘里点两下就换了，
        # 不用去翻 settings.json）
        keys_menu = QMenu("对话快捷键", menu)
        self._key_acts: list[QAction] = []
        for spec, label in PRESETS:
            act = QAction(label, keys_menu)
            act.setCheckable(True)
            act.setChecked(spec == (self._stt_cfg.get("ptt_key") or DEFAULT_PTT))
            # 用默认参数绑定 spec，避免闭包晚绑定把所有项都指向最后一个
            act.triggered.connect(lambda _=False, s=spec: self.set_ptt_key(s))
            keys_menu.addAction(act)
            self._key_acts.append(act)
        act_persona = QAction("人设…", menu)
        act_persona.triggered.connect(self.open_persona_dialog)
        act_bubble = QAction("气泡…", menu)
        act_bubble.triggered.connect(self.open_bubble_dialog)

        # 演讲模式：两种模式二选一，开讲前随时能换（拖到 PPT 上也会自动切到辅助）
        mode_menu = QMenu("演讲模式", menu)
        self._act_mode: list[tuple[QAction, str]] = []
        for value, label in ((assist_mod.MODE_AUTO, "AI 自主演讲"),
                             (assist_mod.MODE_ASSIST, "辅助演讲（我讲，它补位）")):
            act = QAction(label, mode_menu)
            act.setCheckable(True)
            act.setChecked(value == self.mode)
            act.triggered.connect(lambda _=False, v=value: self.set_mode(v))
            mode_menu.addAction(act)
            self._act_mode.append((act, value))

        # 辅助演讲的常用动作。不在辅助模式时置灰，免得点了没反应
        assist_menu = QMenu("辅助演讲", menu)
        act_suppl = QAction("补充这一页 (R)", assist_menu)
        act_suppl.triggered.connect(self.supplement_page)
        act_brief = QAction("下达指令…（限时 / 节奏）", assist_menu)
        act_brief.triggered.connect(self.ask_instruction)
        act_prev = QAction("上一页", assist_menu)
        act_prev.triggered.connect(lambda: self.assist_step(-1))
        act_next = QAction("下一页", assist_menu)
        act_next.triggered.connect(lambda: self.assist_step(1))
        assist_menu.addAction(act_suppl)
        assist_menu.addAction(act_brief)
        assist_menu.addSeparator()
        assist_menu.addAction(act_prev)
        assist_menu.addAction(act_next)
        self._assist_menu = assist_menu
        self._assist_acts = (act_suppl, act_brief, act_prev, act_next)
        # 只在辅助演讲进行中可用（开讲前「补充」没有页可补）
        for act in self._assist_acts:
            act.setEnabled(False)

        act_quit = QAction("退出", menu)
        act_quit.triggered.connect(self._quit)
        menu.addAction(act_present)
        menu.addAction(act_close)
        menu.addMenu(mode_menu)
        menu.addMenu(assist_menu)
        menu.addSeparator()
        menu.addAction(act_voice)
        menu.addAction(act_stt)
        menu.addMenu(keys_menu)
        menu.addAction(act_ask)
        menu.addSeparator()
        menu.addAction(act_persona)
        menu.addAction(act_bubble)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.show()

    def _make_icon(self) -> QIcon:
        pix = QPixmap(64, 64)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#9CBEDD"))
        p.drawEllipse(6, 14, 52, 44)
        p.setBrush(QColor("#2B3A4A"))
        p.drawEllipse(22, 30, 7, 9)
        p.drawEllipse(37, 30, 7, 9)
        p.end()
        return QIcon(pix)

    def _restore_pet_position(self) -> None:
        pos = (self.machine or {}).get("pet_position")
        screens = self.qt_app.screens()
        target = None
        if pos:
            x, y = int(pos.get("x", 0)), int(pos.get("y", 0))
            if self._visible_on_any_screen(QRect(x, y, self.pet.width(), self.pet.height()), screens):
                target = QPoint(x, y)
            else:
                log.info("宠物坐标不在可见区（换机/换屏），重置到主屏右下角")
        if target is None and screens:
            geo = screens[0].availableGeometry()
            target = QPoint(geo.right() - self.pet.width() - 80, geo.bottom() - self.pet.height() - 60)
        if target:
            self.pet.move(target)

    @staticmethod
    def _visible_on_any_screen(rect: QRect, screens) -> bool:
        for screen in screens:
            geo = screen.availableGeometry()
            hit = geo.intersected(rect)
            if hit.width() >= min(48, rect.width()) and hit.height() >= min(48, rect.height()):
                return True
        return False

    def _save_pet_position(self, x: int, y: int) -> None:
        self.machine["pet_position"] = {"screen": "primary", "x": float(x), "y": float(y)}
        config.save_machine(self.machine)

    # ------------------------------------------------------------ 导入
    def import_file(self, path: str) -> None:
        if self._importing:
            self.say("我还在啃上一个文件…")
            return
        self._importing = True
        self.engine._enter(State.EATING)
        self.pet.set_mode("talking")
        self.say("吃掉啦，让我看看…")
        self.worker.submit(path)

    def _on_import_progress(self, stage: str, done: int, total: int) -> None:
        text = {
            "hash": "算指纹…",
            "cached": "这份我见过，直接用缓存",
            "parse": "拆解文字和坐标…",
            "render_open": "打开 PowerPoint 渲染…（大文件要十几秒）",
            "render": f"渲染第 {done}/{total} 页…",
            "web": "先去网上查查这主题…",
            "script": f"写讲解词 {done}/{total} 页…" if total else "写讲解词…",
            "done": "好啦",
        }.get(stage, stage)
        if stage in ("render", "script") and total:
            text = f"{text}"
        self.say(text, 60000)

    def _on_import_done(self, deck: dict, script: dict) -> None:
        self._importing = False
        self.deck = deck
        self.script = script
        self.pet.set_mode("idle")
        # 换了一份片子：上一份的对话上下文（「刚才那个公式」）已经不成立了
        self.history.clear()
        self._pending_question = ""

        # **不自动打开舞台**：解析完只把第一页准备好、窗口摆好，等用户自己双击开讲。
        # 早先是 show() 直接弹出来，用户刚喂完文件就被一个窗口糊脸。
        self.stage.set_slide("", 1, deck["slide_count"], deck.get("title", ""))
        self.stage.center_on_screen()
        self.pet.raise_()

        self.engine.load(deck, script)
        vw, vh = self._stage_viewport()
        self.engine.set_stage(vw, vh, self._image_px(1))

        if deck.get("render_error"):
            self.say("解析好了，但没找到 PowerPoint / LibreOffice，看不到画面")
        elif not script.get("slides") or self.engine.segment_total() == 0:
            self.say("这份 PPT 里没找到可讲的文字")
        else:
            self.say(
                f"《{deck.get('title', '')}》{deck['slide_count']} 页准备好了，双击我开始讲",
                12000,
            )
            self.pet.play_expression("happy")
            # 语音开着就顺手把讲稿全合成一遍（后台）。双击时基本全命中，开口就有声。
            self._precache_script()
            # 拖到 PPT 上触发的那次已经定好模式了，别再问一遍
            self._after_import_mode(deck)

    def _after_import_mode(self, deck: dict) -> None:
        """导入完问一句「这次怎么讲」。

        三个来源，优先级从高到低：
        1. `_pending_mode`（把桌宠拖到 PPT 上触发的那次）→ 直接进辅助演讲；
        2. 配置里 `assist.ask_mode_on_import=False`（用户勾过「以后别问」）→ 沿用上次；
        3. 弹模式选择框。
        """
        if self._pending_mode == assist_mod.MODE_ASSIST:
            self._pending_mode = None
            self.set_mode(assist_mod.MODE_ASSIST)
            self.say("辅助演讲就绪：双击我开讲，我盯着时间；你讲的时候随时叫我补充", 9000)
            return

        cfg = self.settings.get("assist", {}) or {}
        if not bool(cfg.get("ask_mode_on_import", True)):
            self.set_mode(str(cfg.get("last_mode") or assist_mod.MODE_AUTO))
            return
        if self._headless():
            # 无头环境（单测 / 远程）：模态框会把事件循环堵死，直接按默认走
            return

        result = mode_dialog.ask_mode(
            str(deck.get("title") or ""), int(deck.get("slide_count") or 0),
            self.settings, self.stage,
        )
        if result is None:
            return  # 用户点了「先不开讲」，模式保持原样
        mode, budget, remember = result
        self.set_mode(mode, budget_min=budget)
        if remember:
            cfg["ask_mode_on_import"] = False
            cfg["last_mode"] = mode
            self.settings["assist"] = cfg
            config.save_settings(self.settings)
        if budget > 0:
            self.say(f"记着了：这次限时 {budget:g} 分钟", 5000, kind="chat")

    def _on_import_failed(self, message: str) -> None:
        self._importing = False
        self._pending_mode = None      # 别让下一次导入莫名其妙进辅助模式
        self.engine._enter(State.ERROR)
        self.pet.set_mode("idle")
        self.say(f"出错了：{message[:40]}", 8000)
        # 慌张 + 抱歉，不是 pout 那种傲娇生气（人设里她不发脾气）
        self.pet.play_expression("oops_sweat")
        log.error("导入失败：%s", message)

    # ------------------------------------------------------------ 交互
    def _on_pet_clicked(self) -> None:
        """单击 = 互动。开讲是双击 —— 否则「想摸摸它」就会把 PPT 打开。"""
        if self.engine.state in (
            State.SPEAKING,
            State.MOVING,
            State.WAITING,
            State.PAUSED,
        ):
            self.toggle_presentation()  # 讲解中点击仍是暂停/继续，这里不存在歧义
            return
        self._click_timer.start(320)

    def _on_pet_activated(self) -> None:
        """双击 = 开讲 / 重讲。"""
        self._click_timer.stop()  # 别让第一击的台词紧跟着冒出来
        self.toggle_presentation()

    def _on_activity_bubble(self) -> None:
        lines = self.persona.click_lines(bool(self.deck))
        self.say(random.choice(lines), 2400)
        # 连着点三次就不只是开心了 —— 一直笑会显得没反应，换「不好意思」更像活的
        now = time.monotonic()
        self._pet_clicks = [t for t in self._pet_clicks if now - t < 6.0] + [now]
        self.pet.play_expression("shy" if len(self._pet_clicks) >= 3 else "happy")

    # ------------------------------------------------------------ 气泡跟随
    def _on_drag_start(self) -> None:
        """记下气泡相对角色的偏移，拖动中按这个偏移平移（不重新排版，不闪）。"""
        self.pet.play_expression("surprised", 1.2)  # 突然被拎起来：先吓一跳
        self._bubble_offset = (
            QPoint(self.bubble.x() - self.pet.x(), self.bubble.y() - self.pet.y())
            if self.bubble.isVisible()
            else None
        )

    def _on_pet_moved(self, x: int, y: int) -> None:
        """角色一挪气泡就跟着挪，否则会出现「气泡留在原地、人和框脱节」。"""
        if not self.bubble.isVisible() or self._bubble_offset is None:
            return
        rect = QRect(
            x + self._bubble_offset.x(),
            y + self._bubble_offset.y(),
            self.bubble.width(),
            self.bubble.height(),
        )
        target = self._clamp_to_screen(rect)
        self.bubble.move(target.topLeft())
        self.bubble.set_anchor(QPoint(x + self.pet.width() // 2, y + 8))
        # 贴到屏幕边被夹住了 → 气泡已经没法保持相对位置，下次开口要重新求解，
        # 否则会一直压在角色身上（§13.45）
        self._bubble_clamped = target.topLeft() != rect.topLeft()

    def _on_drag_finished(self, x: int, y: int) -> None:
        self._bubble_offset = None
        self._save_pet_position(x, y)
        # 拖到 PPT 上 = 想让它辅助演讲（这是「辅助演讲」的第二个入口）
        self._maybe_assist_from_drop()

    def _on_pet_settled(self, x: int, y: int) -> None:
        """自己溜达完停在别处，也要落盘，否则下次启动会「跳回」老位置。"""
        self._save_pet_position(x, y)

    # ------------------------------------------------------------ 辅助演讲：入口
    def _maybe_assist_from_drop(self) -> None:
        """桌宠被放到某个窗口上：如果是放映中的 PPT，就切到辅助演讲。

        识别链：光标下窗口的进程名 → PowerPoint/WPS → COM 读当前文件路径。
        任何一步失败都**静默返回**（用户只是随手挪一下位置，别每次都弹话）。
        """
        if self.engine.state not in (State.IDLE, State.READY, State.DONE, State.ERROR):
            return  # 正在讲，挪位置不算触发
        cx = self.pet.x() + self.pet.width() // 2
        cy = self.pet.y() + self.pet.height() // 2
        exe = ppt_watch.window_exe_at(cx, cy)
        if not ppt_watch.is_presentation_app(exe):
            return
        path = ppt_watch.active_deck_path()
        if not path:
            self.say("像是 PPT 的窗口，但我读不到它——把文件直接拖到我身上吧", 6000)
            return
        if self._same_deck_file(path):
            # 已经是这份片子：直接切模式，不重复导入
            self.set_mode(assist_mod.MODE_ASSIST)
            self.say("这份我带着呢，辅助演讲——你讲，我盯着时间", 6000)
            return
        log.info("拖到 PPT 上触发辅助演讲：%s", path)
        self._pending_mode = assist_mod.MODE_ASSIST
        self.say("见到 PPT 了，先让我看一眼…", 5000)
        self.import_file(path)

    def set_mode(self, mode: str, *, budget_min: float | None = None) -> None:
        """切换演讲模式（托盘 / 模式选择框 / 拖到 PPT 上都走这里）。"""
        if mode not in (assist_mod.MODE_AUTO, assist_mod.MODE_ASSIST):
            return
        self.mode = mode
        if budget_min is not None:
            self._pending_budget_min = float(budget_min)
        log.info("演讲模式：%s", "辅助演讲" if mode == assist_mod.MODE_ASSIST else "AI 自主演讲")
        for act, value in getattr(self, "_act_mode", []):
            act.setChecked(value == mode)

    def _same_deck_file(self, path: str) -> bool:
        """握手时的 PPT 路径和手上这份是不是同一个文件。"""
        src = (self.deck or {}).get("source")
        if not src:
            return False
        p = Path(src)
        if not p.is_absolute():
            p = paths.data_root() / p
        try:
            return p.resolve() == Path(path).resolve()
        except OSError:
            return False

    def toggle_presentation(self) -> None:
        if not self.deck or not self.script:
            self.say("先拖一份 PPT 给我")
            return
        if self.mode == assist_mod.MODE_ASSIST:
            if self.assist is None:
                self.start_assist()
            else:
                self.close_presentation()
            return
        if self.engine.state in (State.IDLE, State.READY, State.DONE, State.ERROR):
            self._start_presentation()
        elif self.engine.state == State.PAUSED:
            self.engine.resume()
        else:
            self.engine.pause()

    def _cleanup_powerpoint_leftovers(self) -> None:
        """清掉以前残留的无窗口 PowerPoint（只清没有标题窗口的，用户文稿不动）。"""
        try:
            from core.render_worker import kill_orphan_powerpoint  # 延迟导入，避免拖慢启动

            killed = kill_orphan_powerpoint(min_age=60.0)
            if killed:
                log.info("清掉残留的无窗口 PowerPoint：%s", killed)
        except Exception as exc:  # noqa: BLE001 —— 清理是尽力而为
            log.debug("清理残留 PowerPoint 失败：%s", exc)

    def _cleanup_powerpoint_leftovers(self) -> None:
        """清掉以前残留的无窗口 PowerPoint（只清没有标题窗口的，用户文稿不动）。"""
        try:
            from core.render_worker import kill_orphan_powerpoint  # 延迟导入，避免拖慢启动

            killed = kill_orphan_powerpoint(min_age=60.0)
            if killed:
                log.info("清掉残留的无窗口 PowerPoint：%s", killed)
        except Exception as exc:  # noqa: BLE001 —— 清理是尽力而为
            log.debug("清理残留 PowerPoint 失败：%s", exc)

    # ------------------------------------------------------------ 开讲：谁负责放
    def _start_presentation(self) -> None:
        """开讲：**先把自己的舞台放出来**，再后台问 PowerPoint 要不要接管。

        顺序是关键（§13.64）。以前是「同步启动放映 → 成功了才开舞台」，
        PowerPoint 一被卡住（无窗口残留实例 / 弹了不可见对话框），
        双击就等于把整个桌宠冻死。现在双击立刻有画面，
        最坏情况也只是继续用静态页。
        """
        self._ppt_pending = False
        self._start_stage_presentation()
        if not self._wants_powerpoint():
            return
        path = self._deck_path()
        if path is None:
            return
        if self.ppt.request_start(path):
            self._ppt_pending = True
            log.info("已请求 PowerPoint 接管放映：%s", path.name)

    def _start_stage_presentation(self) -> None:
        """我们的静态舞台（动画/视频放不出来，但布局、高亮、气泡都在自己手里）。"""
        # 开讲直接进全屏：讲 PPT 的时候桌面露出来没意义，还会挡住宠物。
        # 过程中按 F11 仍可随时退出全屏，退出后不会被强制拉回去。
        self.pet.set_life_enabled(False)  # 讲解期间不许自己溜达，否则和高亮框错位
        self.stage.show_fullscreen()
        self.pet.raise_()  # 舞台也是置顶窗口，不抬一下宠物会被压到下面
        vw, vh = self._stage_viewport()
        self.engine.set_stage(vw, vh, self._image_px(1))
        # 先收起状态气泡，再开播：否则无锚点的首段气泡会被这行 hide 掉
        self._say_timer.stop()
        self.bubble.hide_bubble()
        self.engine.set_pet_size(*self.pet.size_hint())
        self.engine.place_pet(
            self.pet.x() - self.stage.x(),
            self.pet.y() - self.stage.y(),
        )
        self.engine.start()
        self._tick_timer.start()

    def _deck_path(self) -> Path | None:
        """手上这份片子的 pptx 在哪（导入时拷到 deck 目录里的那一份）。"""
        src = (self.deck or {}).get("source")
        if not src:
            return None
        p = Path(src)
        if not p.is_absolute():
            p = paths.data_root() / p
        return p if p.exists() else None

    def _playback_info(self) -> dict:
        info = (self.deck or {}).get("playback")
        if isinstance(info, dict):
            return info
        # 老缓存没这个字段：现算一次（导入时也会补写，见 pipeline）
        path = self._deck_path()
        if path is not None:
            info = deck_parser.playback_info(path)
            self.deck["playback"] = info
            return info
        return {"media": False, "animation": False}

    def _wants_powerpoint(self) -> bool:
        """这份片子要不要用 PowerPoint 放。

        判据只有两条：**有视频/音频** 或 **有动画**。静态 PNG 放不出这两样，
        其余情况一律用我们自己的舞台（布局、高亮、气泡都更可控）。
        """
        if self._ppt_disabled or not self.ppt.available:
            return False            # 熔断过就别再试了，直接静态页
        cfg = self.settings.get("playback") or {}
        if not cfg.get("prefer_powerpoint", True):
            return False
        info = self._playback_info()
        return bool(info.get("media") or info.get("animation"))

    def _ppt_slide_rect(self) -> QRect:
        """PowerPoint 全屏放映时，幻灯片在屏幕上的实际矩形（4:3 片子有左右黑边）。"""
        screen = QGuiApplication.screenAt(self.pet.frameGeometry().center())
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        geo = screen.geometry()
        size = (self.deck or {}).get("slide_size_pt") or {}
        aw, ah = float(size.get("w") or 16), float(size.get("h") or 9)
        if aw <= 0 or ah <= 0:
            return geo
        scale = min(geo.width() / aw, geo.height() / ah)
        w, h = int(aw * scale), int(ah * scale)
        return QRect(geo.x() + (geo.width() - w) // 2,
                     geo.y() + (geo.height() - h) // 2, w, h)

    def _on_ppt_started(self, ok: bool, message: str) -> None:
        """后台「启动放映」的回执（主线程）。"""
        self._ppt_pending = False
        if not ok:
            log.info("PowerPoint 没能接管放映，继续用静态舞台：%s", message)
            self.say("PowerPoint 没接管，这次动画和视频放不出来", 6000)
            return
        if self.assist is not None:
            # 辅助模式没有引擎在跑，只把舞台收起来，页码继续靠 0.7s 轮询跟
            self._ppt_live = True
            self._ppt_miss = 0
            self._ppt_rest_until = 0.0      # 启动这十几秒里可能已经触发退避，重置
            if self.stage.isVisible():
                self.stage.hide()
            self.say("放映已打开", 3000)
            log.info("辅助演讲：PowerPoint 放映已接管，收起我们的舞台")
            return
        self._enter_ppt_mode()

    def _enter_ppt_mode(self) -> None:
        """PowerPoint 已经在放了：藏起自己的舞台，只借它的几何算坐标。"""
        # 以前把 DONE 也挡在外面：PowerPoint 冷启动十几秒，短一点的本子早讲完了，
        # 于是就永远切不过去（动画/视频当然不出现，§13.65）。只要还有片子就切。
        if not self.deck or self.engine.state == State.IDLE:
            return
        self._ppt_mode = True
        self._ppt_gone = 0
        self._ppt_sync_until = 0.0
        self.stage.setGeometry(self._ppt_slide_rect())
        self.stage.hide()
        vw, vh = self._stage_viewport()
        self.engine.set_stage(vw, vh, self._image_px(self.engine.slide_index))
        self.engine.place_pet(self.pet.x() - self.stage.x(), self.pet.y() - self.stage.y())
        self._ppt_poll.start()
        self._keep_pet_above()
        self.say("有动画/视频，交给 PowerPoint 放", 5000)
        log.info("已切到 PowerPoint 放映模式")
        # 启动这段时间讲稿可能已经往后走了：把放映拉到同一页，别让两边越走越远。
        # 延 200ms 是因为「启动」请求刚回，后台线程还没腾出手（§13.64 不排队）。
        page = int(self.engine.slide_index or 1)
        if page > 1:
            self._ppt_sync_until = time.monotonic() + 1.2
            QTimer.singleShot(200, lambda p=page: self._request_goto(p))

    def _request_goto(self, page: int) -> None:
        if self._ppt_mode and self.ppt.available:
            self.ppt.request_goto(int(page))

    def _poll_ppt_mode(self) -> None:
        """每 0.7 秒问一次页码（后台问，UI 不等）。"""
        if not self._ppt_mode:
            return
        self._keep_pet_above()
        self.ppt.request_index()

    def _on_ppt_index(self, idx: int) -> None:
        """后台读完页码的回调（主线程）。辅助演讲和自主演讲共用这一条。"""
        self._ppt_live = idx > 0
        if self.assist is not None:
            self._on_assist_index(idx)
            return
        if not self._ppt_mode:
            return
        if idx <= 0:
            self._ppt_gone += 1
            if self._ppt_gone >= 3:     # 连续 3 次读不到 = 用户按了 Esc
                log.info("PowerPoint 放映已结束，收尾")
                self.close_presentation()
            return
        self._ppt_gone = 0
        if time.monotonic() < self._ppt_sync_until:
            return
        if idx != self.engine.slide_index:
            log.info("放映页变了（%s → %s），跟着跳", self.engine.slide_index, idx)
            self.engine.goto_slide(idx)

    def _on_assist_index(self, idx: int) -> None:
        """辅助演讲的页码回调：用户自己按 F5 放，我们就收起自己的舞台。"""
        if idx <= 0:
            self._ppt_miss += 1
            if self._ppt_miss >= 3:
                self._ppt_miss = 0
                self._ppt_rest_until = time.monotonic() + 30
                log.info("读不到放映页码，暂停自动跟页 30s（可手动翻页）")
            return
        self._ppt_miss = 0
        if self.stage.isVisible() and self.stage.isFullScreen():
            # 用户自己在 PowerPoint 里按了 F5：我们的全屏舞台会整块盖住片子，收起来
            self.stage.hide()
            log.info("检测到 PowerPoint 放映，收起全屏舞台")
        if idx != self.assist.page:
            self.assist_go_page(idx)

    def _on_ppt_step(self, ok: bool, page: int = -1) -> None:
        """翻页回执。带主动画的页只会推进一步动画、页码不变，这里要说清楚（§13.65）。"""
        if not ok:
            self._ppt_live = False
            log.info("翻页没驱动到放映（可能已经结束放映）")
            return
        if page <= 0 or self.assist is None:
            return
        if page == getattr(self, "_ppt_step_from", -1):
            # 页码没变 = 这一页还有动画要播，别谎报「翻好了」
            self.say("这一页还有动画，再翻一次才到下一页", 3200)
            return
        log.info("翻页后放映在第 %s 页", page)
        self.assist_go_page(page)

    def _on_ppt_dead(self, reason: str) -> None:
        """PowerPoint 失联：熔断，退回自己的舞台，本次会话不再打 COM。"""
        self._ppt_disabled = True
        self._ppt_live = False
        self._ppt_pending = False
        log.warning("PowerPoint 失联（%s），本次会话改用静态舞台", reason)
        if self._ppt_mode:
            self._ppt_poll.stop()
            self._ppt_mode = False
            self._ppt_gone = 0
            if self.stage.isHidden():
                # 舞台本来藏起来了（让给放映），现在得还回来，不然眼前什么都没有
                self.stage.showFullScreen()
                vw, vh = self._stage_viewport()
                self.engine.set_stage(vw, vh, self._image_px(self.engine.slide_index))
            self.say("PowerPoint 卡住了，改用静态页", 6000)
        elif self.assist is not None and self.stage.isHidden():
            self.stage.showFullScreen()
            self._assist_show_page(self.assist.page)
            self.say("PowerPoint 没响应，用我自己的舞台翻页", 6000)

    def close_presentation(self) -> None:
        if self._ppt_mode:
            self._ppt_poll.stop()
            self.ppt.request_end()      # 后台收放映，UI 不等
            self._ppt_mode = False
            self._ppt_gone = 0
            self._ppt_pending = False
        self.engine.close()
        self._tick_timer.stop()
        self.close_assist()
        self.stage.hide()
        self.bubble.hide_bubble()
        self.pet.set_life_enabled(True)  # 讲完把作息还给它
        self._save_pet_position(self.pet.x(), self.pet.y())

    # ------------------------------------------------------------ 辅助演讲：开讲/收尾
    def start_assist(self) -> None:
        """开辅助演讲：不放讲稿，桌面宠在旁边计时 + 待命。

        没有 PowerPoint 放映可跟时，我们的舞台**直接全屏**（§13.61.2）——
        以前是窗口化，用户想放大得点一下再按 F11，可一点就翻页了。
        """
        if not self.deck or not self.script:
            self.say("先拖一份 PPT 给我")
            return
        self.pet.set_life_enabled(False)
        self._say_timer.stop()
        self._say_active = False
        self.bubble.hide_bubble()
        self._bubble_slide = ""
        self._bubble_clamped = False
        self._bubble_offset = None

        self.assist = assist_mod.Session(self.deck, self.script)
        if self._pending_budget_min > 0:
            self.assist.set_budget(minutes=self._pending_budget_min)

        # 辅助模式的开场顺序（§13.64）：
        # 1) **立刻**把自己的全屏舞台放出来 —— 不碰 COM，双击当场有画面；
        # 2) 再后台问一句「现在有放映吗」，有就收起舞台跟着它走。
        # 之前在这里同步调 COM，PowerPoint 一卡，双击就把桌宠冻住了（02:02 实拍）。
        if self._ppt_live and self.ppt.available:
            # 上一拍刚探测到放映还在：直接不显示自己的舞台，免得闪一下再收起
            self.stage.hide()
        else:
            self.stage.showFullScreen()
            self._assist_show_page(self.assist.page)
        self.pet.raise_()
        # **顺序要紧**：后台通道同一时刻只接一个请求，先发「读页码」会把紧接着的
        # 「启动放映」挤掉（§13.64 不排队），表现就是又回到静态页。
        # 所以先按「有动画/视频」这个最强需求发；页码交给 0.7s 的轮询去读。
        if self._wants_powerpoint():
            path = self._deck_path()
            if path is not None and self.ppt.request_start(path):
                self._ppt_pending = True
                log.info("辅助演讲：片子里有动画/视频，请求 PowerPoint 放映")
        else:
            self.ppt.request_index()

        # 开场白只要一句：用户明确说「就说辅助模式已启动就行了」（§13.61）。
        # 预算、翻页方式这些都能从界面/后续提醒里知道，不该占开场白。
        intro = "辅助模式已启动"
        self.say(intro, 3000, kind="chat")
        self._keep_pet_above()  # 放映已经全屏时，气泡第一下就得在放映上面
        self._speak_text(intro)
        self._assist_timer.start()
        self._assist_poll.start()
        self._ppt_miss = 0
        self._ppt_rest_until = 0.0
        for act in getattr(self, "_assist_acts", ()):
            act.setEnabled(True)
        log.info("辅助演讲开始：%s 页，预算 %s", self.assist.total, self.assist.budget_s)

    def close_assist(self) -> None:
        """结束辅助演讲（幂等，`close_presentation` 里也会调）。"""
        self._assist_timer.stop()
        self._assist_poll.stop()
        self.assist = None
        self._pending_mode = None
        for act in getattr(self, "_assist_acts", ()):
            act.setEnabled(False)

    def _assist_show_page(self, index: int) -> None:
        """把页码同步到舞台（舞台没开就不管）。"""
        if not self.deck or not self.stage.isVisible():
            return
        slide = next((s for s in self.deck.get("slides", []) if s.get("index") == index), None)
        self.stage.set_slide(
            (slide or {}).get("image", ""),
            index,
            int(self.deck.get("slide_count") or 1),
            str(self.deck.get("title") or ""),
        )
        self.stage.set_highlight(None)  # 辅助演讲不指页，别和用户的板书抢注意力

    def assist_go_page(self, index: int) -> None:
        if not self.assist:
            return
        cue = self.assist.go_page(index)
        self._assist_show_page(self.assist.page)
        if cue:
            self._announce_cue(cue)

    def assist_step(self, delta: int) -> bool:
        """翻一页。返回 True = 翻的是 PowerPoint 放映，False = 翻的是我们自己的舞台。

        **为什么要分两条路**（§13.57）：辅助演讲时用户看的是 PowerPoint 的放映窗，
        我们那个窗口化舞台在他身后（甚至没开）。只翻自己的 `assist.page`，
        用户屏幕上什么都不会变 —— 表现就是「说了翻页，有时能翻有时不能」。
        COM 的 `View.Next()` 不依赖焦点，能直接推动真片子。
        """
        if not self.assist:
            return False
        if self._ppt_live and self.ppt.request_step(delta):
            # 乐观更新：页码先动，0.7s 后的轮询会拿真页码把它对齐
            self._ppt_step_from = self.assist.page      # 记下翻之前在哪页，回执要用
            cue = self.assist.go_page(self.assist.page + delta)
            if cue:
                self._announce_cue(cue)
            log.info("翻页指令 → PowerPoint 放映（delta=%+d）", delta)
            return True
        cue = self.assist.go_page(self.assist.page + delta)
        self._assist_show_page(self.assist.page)
        if cue:
            self._announce_cue(cue)
        return False

    def _assist_tick(self) -> None:
        if not self.assist:
            return
        cue = self.assist.tick()
        if cue:
            self._announce_cue(cue)
        # 每秒顺手把自己顶回置顶层最前：全屏放映的 PPT 一按键就排到我们前面（§13.55）
        self._keep_pet_above()

    def _keep_pet_above(self) -> None:
        """把桌宠和气泡顶回置顶层最前（不抢焦点）。

        `WindowStaysOnTopHint` 只在「非置顶窗口」之上有效；PowerPoint 放映窗
        同样是置顶窗口，置顶层内部按激活顺序排，用户在放映里按一下键，
        它就到我们前面了 —— 桌宠「消失」正是这个原因。
        `SetWindowPos(HWND_TOPMOST, SWP_NOACTIVATE)` 不激活窗口、只改 z 序。
        """
        win_top.keep_widget_above(self.pet)
        if self.bubble.isVisible():
            win_top.keep_widget_above(self.bubble)

    def _poll_ppt_page(self) -> None:
        """每 0.7 秒问一次放映进度。读不到就退避 30 秒，绝不刷 COM。"""
        if not self.assist:
            return
        # 置顶这件事跟 COM 读不读得到无关：先顶上去，再问页码
        self._keep_pet_above()
        if time.monotonic() < self._ppt_rest_until:
            return
        # 后台问，结果走 _on_assist_index；UI 线程不碰 COM
        self.ppt.request_index()

    def _announce_cue(self, cue) -> None:
        """把一条提醒说出来：气泡 + 动作 +（开着语音就）朗读。"""
        log.info("辅助提醒[%s]：%s", cue.kind, cue.text)
        self.say(cue.text, 9000, kind="chat")
        self._keep_pet_above()  # 提醒必须看得见，不能压在放映下面
        self.pet.play_expression("surprised" if cue.urgent else "nod", 1.2)
        self._speak_text(cue.text)

    def _on_command(self, command: str) -> None:
        # 辅助演讲：舞台只是「页码遥控器」，不跑议程。方向键翻页、R 键补充、
        # 空格保持不动（人在讲话，误按空格不该把会话关掉）。
        if self.assist is not None:
            if command == "next":
                self.assist_step(1)
            elif command == "prev":
                self.assist_step(-1)
            elif command == "replay":
                self.supplement_page()
            elif command == "close":
                self.close_presentation()
            return
        if command == "next":
            self.engine.advance()
        elif command == "prev":
            self.engine.back()
        elif command == "toggle":
            if self.engine.state in (State.IDLE, State.READY, State.DONE, State.ERROR):
                self.engine.start()
            elif self.engine.state == State.WAITING:
                self.engine.advance()
            else:
                self.engine.toggle_pause()
        elif command == "replay":
            self.engine.replay()
        elif command == "auto":
            self.set_auto_play(not self.engine.auto_advance)
        elif command == "close":
            self.close_presentation()

    def _on_stage_clicked(self) -> None:
        """在幻灯片上**单击** = 下一页（鼠标替代方向键，§13.59）。"""
        self._advance_slide(1)

    def _on_stage_wheel(self, delta: int) -> None:
        """滚轮翻页（§13.63）：向下 = 下一页，向上 = 上一页。

        和单击同一套语义（辅助演讲翻真片子；自主演讲跳页重讲），
        只是多了 `-1` 方向。滚轮事件在舞台层已经节流过（触控板会连发）。
        """
        self._advance_slide(int(delta))

    def _advance_slide(self, delta: int) -> None:
        """按页前后跳。两条模式的语义分开，别混：

        - 辅助演讲：走 `assist_step(±1)` —— 有 PowerPoint 放映就翻真片子，
          没有才翻我们的舞台；
        - 自主演讲：**跳到相邻页重新讲**（`goto_slide`）。键盘 `→` 仍然是「下一段」，
          两者刻意不同：鼠标是「翻页」，键盘是「往下推进度」。
        """
        if not delta:
            return
        if self.assist is not None:
            self.assist_step(delta)
            return
        if not self.deck or self.engine.state in (
            State.IDLE, State.PARSING, State.EATING, State.ERROR, State.DONE
        ):
            return
        indexes = [s["index"] for s in self.deck.get("slides", [])]
        if self.engine.slide_index not in indexes:
            return
        pos = indexes.index(self.engine.slide_index) + delta
        if 0 <= pos < len(indexes):
            self.engine.goto_slide(indexes[pos])

    def set_auto_play(self, enabled: bool) -> None:
        self.engine.set_auto(enabled)
        self.stage.set_auto_play(enabled)
        self.settings["speech"]["auto_advance"] = enabled

        def mutate(cfg: dict) -> None:
            cfg["speech"]["auto_advance"] = enabled

        config.update_settings(mutate)
        self.say(f"自动播放已{'开启' if enabled else '关闭'}", 1800)

    # ------------------------------------------------------------ 人设
    def open_persona_dialog(self) -> None:
        """托盘「人设…」。保存后立刻生效，并问要不要把手上这份 PPT 重写一遍。"""
        from ui.persona_dialog import PersonaDialog

        dialog = PersonaDialog(self.settings)
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.values()
        before = self.persona.fingerprint()  # 只覆盖「会影响讲稿」的字段

        def mutate(cfg: dict) -> None:
            cfg["persona"] = data

        config.update_settings(mutate)
        self._reload_settings()
        log.info("人设已保存：enable=%s name=%s", data.get("enable"), data.get("name"))
        self.say("人设存好了", 2400)
        # 只改了台词 / 勾了开关但没填内容 → 讲稿不可能变，别拿一个没意义的确认框烦用户
        if before != self.persona.fingerprint():
            self._offer_script_rewrite()

    def open_bubble_dialog(self) -> None:
        """托盘「气泡…」。只换边框颜色，改完立刻生效，不用重写讲稿。"""
        from ui.bubble_dialog import BubbleDialog

        dialog = BubbleDialog(self.settings)
        if dialog.exec() != QDialog.Accepted:
            return

        color = dialog.color()

        def mutate(cfg: dict) -> None:
            cfg.setdefault("ui", {}).setdefault("bubble", {})["border_color"] = color

        config.update_settings(mutate)
        self._reload_settings()
        log.info("气泡边框颜色已保存：%s", color)
        self.say("好，换个颜色", 1800)

    def _reload_settings(self) -> None:
        """把磁盘上的配置读回内存。

        **必须原地更新这个 dict**：ImportWorker / PresenterEngine 拿的是它的引用，
        换成新对象的话，它们会继续用旧配置跑（重新导入还是旧人设，很难查）。
        """
        fresh = config.load_settings()
        self.settings.clear()
        self.settings.update(fresh)
        self.worker.settings = self.settings
        self.persona = Persona.from_settings(self.settings)
        self.pet.set_life_style(self._life_style())
        self.llm = LLMClient(LLMConfig.from_settings(self.settings))
        # 气泡边框色也来自配置：改完设置立刻重画，不用重启
        self.bubble.set_border_color(
            self.settings["ui"]["bubble"].get("border_color") or DEFAULT_BORDER
        )

    def _life_style(self):
        """人设 → 动作偏置（人设二期）。没开人设就是中性，行为和以前一样。"""
        return pet_style.style_for(self.persona.traits, enabled=bool(self.persona.prompt_block()))

    def _offer_script_rewrite(self) -> None:
        """旧稿不会自己变。问一句再花 token，绝不静默重跑。"""
        if not self.deck:
            self.say(
                "下次拖 PPT 给我，就按这个语气讲" if self.persona.prompt_block()
                else "下次拖 PPT 给我，用默认语气讲",
                4200,
            )
            return
        if self.engine.state not in (State.IDLE, State.READY, State.DONE, State.ERROR):
            self.say("这一遍先讲完，再换语气重写", 4200)
            return
        if not self.llm.available:
            # 没配大模型时讲稿是「照读原句」，人设只影响单击台词，重跑一遍不会有变化
            self.say("没配大模型，人设只影响点了我说的话", 5000)
            return

        title = self.deck.get("title", "")
        box = QMessageBox()
        box.setWindowFlag(Qt.WindowStaysOnTopHint, True)  # 桌宠也是置顶的，不抬一下就看不见
        box.setWindowTitle("重写讲解词")
        box.setText(f"要不要现在按新人设重写《{title}》的讲解词？")
        box.setInformativeText("大约 7 秒、会调用一次大模型。选「以后再说」就等你下次拖入这份 PPT 再换。")
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.button(QMessageBox.Yes).setText("现在重写")
        box.button(QMessageBox.No).setText("以后再说")
        if box.exec() != QMessageBox.Yes:
            self.say("那先这样，下次拖回来就用新语气", 3600)
            return

        source = paths.deck_source_path(self.deck["id"])
        if not source.exists():
            self.say("源文件不在了，把 PPT 再拖一次吧", 5000)
            return
        # 复用导入流程：哈希命中已有 deck，只重跑「生成讲解词」这一步
        self.import_file(str(source))

    def _stage_viewport(self) -> tuple[int, int]:
        if self._ppt_mode:
            # 舞台是隐藏的坐标原点（大小 = 幻灯片在屏幕上的显示矩形），没有控制条
            return self.stage.width(), self.stage.height()
        view = self.stage.viewport()
        return view.width(), view.height()

    def _on_stage_resized(self, w: int, h: int) -> None:
        if self.assist is not None:
            # 辅助演讲里舞台只是「页码遥控器」：不跑布局求解，更不能因为拖一下窗口
            # 就把角色按讲解布局摆走（用户自己摆的位置要留住）
            return
        if self.deck:
            vw, vh = self._stage_viewport()
            self.engine.set_stage(vw, vh, self._image_px(self.engine.slide_index))
            self._resync_layout()

    def _resync_layout(self) -> None:
        """舞台被拖动/缩放后，把宠物和气泡按同一次求解结果重新贴位。"""
        if self.assist is not None:
            return
        if not self.deck or self.engine.state == State.IDLE:
            return
        layout = self.engine.layout
        if not layout:
            return
        self._place_pet(layout["pet"])
        if self._say_active:
            # 临时气泡（提示/对话）自己贴头顶，讲解的布局不适用于它；
            # 硬按 layout["bubble"] 重排就会「对话到一半框子跳走」（§13.51）
            return
        if self.bubble.isVisible():
            body = self._clamp_to_screen(self._to_global_rect(layout["bubble"]))
            anchor = self._to_global_point(layout["tail_point"])
            # 带着当前 kind 重排：否则缩放/拖窗一次，延伸段就悄悄变回白底。
            # 同时带上「已经打到哪儿」：只用半截文字重排会让气泡瞬间缩小一圈。
            self.bubble.show_text(
                self.bubble.text(),
                body,
                anchor,
                self.bubble.kind,
                visible=self.bubble.visible_text(),
            )

    # ------------------------------------------------------------ 引擎事件
    def _on_engine_event(self, name: str, payload: dict) -> None:
        if name == "state_changed":
            state = payload["state"]
            if state in ("SPEAKING", "MOVING"):
                self.pet.set_mode("talking")
            elif state == "WAITING":
                # 讲完一段等你反应：换一套「站直 + 微歪头看镜头」的素材，
                # 和「正在说」明显分开（以前两种都是 idle，看不出在等你）
                self.pet.set_mode("listening")
            elif state in ("READY", "IDLE"):
                self.pet.set_mode("idle")
            # 声音跟着状态走：开口才播，其余一律先安静。
            # 不这么做的话，暂停/翻页后上一段的音频还在放，听起来像卡带。
            if state == "SPEAKING":
                self._speak_segment()
            elif state in ("PAUSED", "WAITING", "DONE", "IDLE", "ERROR"):
                self.player.stop()
            # MOVING 不再隐藏气泡：一段说完走到下一个锚点只有 250–450ms，
            # 收起来再弹出来会被看成「气泡被切掉」。改成跟着角色平移（见 pet_move）。
            if state in ("DONE", "IDLE"):
                self._tick_timer.stop()
                if state == "DONE":
                    self.pet.set_mode("idle")
                    self.pet.play_expression("bow_done")  # 讲完鞠躬，而不是欢呼
                    self.say("讲完啦。按空格可以再讲一遍", 6000)

        elif name == "slide_changed":
            if self.deck:
                self.stage.set_slide(
                    payload.get("image", ""),
                    payload.get("index", 1),
                    self.deck["slide_count"],
                    self.deck.get("title", ""),
                )
                # 讲的过程中翻页才做「掀一页」的手势；开始讲的第一页不做
                if self.engine.state in (State.SPEAKING, State.WAITING, State.MOVING):
                    self.pet.play_gesture("page_turn", hold=1.6)
                vw, vh = self._stage_viewport()
                self.engine.set_stage(vw, vh, self._image_px(payload.get("index", 1)))
                if self._ppt_mode:
                    # 讲稿翻到下一页 → 让 PowerPoint 也翻（1.2 秒静默，别把轮询绕回来）
                    self._ppt_sync_until = time.monotonic() + 1.2
                    self.ppt.request_goto(int(payload.get("index", 1)))

        elif name == "layout":
            # 只更新高亮；宠物位置由 pet_move（MOVING 插值）驱动，
            # 这里不能直接落位，否则会先瞬移到目标再被动画拉回去。
            if payload.get("anchor_kind") == "none":
                self.stage.set_highlight(None)
            else:
                self.stage.set_highlight(QRect(*[int(v) for v in payload["target"]]))
            # 记下「这一段要指哪儿」，等开口那一刻再抬手
            self._pending_point = (
                payload.get("anchor_kind", "none"),
                tuple(payload.get("target") or ()),
                tuple(payload.get("pet") or ()),
            )

        elif name == "pet_move":
            self._place_pet(Rect(*payload["pet"]))
            # 走位过程中气泡跟着平移，不留下「人走了框还挂在原地」的空档
            self._on_pet_moved(self.pet.x(), self.pet.y())

        elif name == "pet_move_done":
            self._place_pet(Rect(*payload["pet"]))

        elif name == "bubble_show":
            body = self._clamp_to_screen(self._to_global_rect(Rect(*payload["rect"])))
            anchor = self._to_global_point(payload["anchor"])
            text = payload.get("text", "")
            visible = payload.get("visible")
            if visible is None:
                visible = text
            kind = payload.get("kind", "fact")
            seed = payload.get("seed", "")
            slide_no = str(seed).split("-")[0]

            # 气泡位置在同一页里**完全锁住**，只换字。
            #
            # 早先每段都按 layout 重新求解位置，而 layout 是「贴着这一段指的那个框」
            # 算的：同一页里指左下角就把气泡放左下，指右上角就放右上。一段 3–5 秒，
            # 于是气泡在页面上来回跳 —— 用户读起来就是「气泡一直被切换」（§13.45）。
            # 现在页内第一次开口定位置，之后靠 _bubble_offset 跟着角色平移；
            # 只有「换页」或「角色走到屏幕边、气泡被夹住」时才重新求解。
            #
            # 但**对话/提示气泡（say）不能沿用这套锁**：它是贴头顶的临时几何，
            # 讲稿接管时必须整块重建，否则位置、尺寸、定时器三样全错（§13.51）。
            taking_over = self._say_active
            if taking_over:
                # 不停掉这个定时器，到点会把讲稿气泡一并藏掉 —— 就是用户看到的
                # 「说着说着字没了」。旧偏移是对话框的，也一并作废。
                self._say_timer.stop()
                self._say_active = False
                self._bubble_offset = None
            same_slide = bool(slide_no) and slide_no == self._bubble_slide
            if should_rebuild_bubble(
                visible=self.bubble.isVisible(),
                say_active=taking_over,
                same_slide=same_slide,
                clamped=self._bubble_clamped,
                can_reuse=self.bubble.can_reuse(body, anchor, text),
                drifted=self.bubble.drifted,
            ):
                # 气泡大小按整段算（否则打字机会把框越撑越大），内容只露已打出的部分
                self.bubble.show_text(text, body, anchor, kind, visible=visible)
            else:
                # 复用高度：整段文字只用来判长度，显示的还是「已打到哪儿」
                self.bubble.update_text(visible, kind, full=text)
                # 位置锁着不动，但高度得跟上这一段：上一段短、这一段长时，
                # 只换字会让下半截被裁掉（§13.53）
                self.bubble.refit(text, visible=visible, kind=kind)
            self._bubble_slide = slide_no
            self._bubble_clamped = False
            # 记下此刻气泡相对角色的偏移：走位（MOVING）时按这个偏移整体平移，
            # 气泡就不会消失。拖拽结束会把 offset 清掉，下次开口再重新记。
            self._bubble_offset = QPoint(
                self.bubble.x() - self.pet.x(), self.bubble.y() - self.pet.y()
            )
            # 真正开口的这一拍才抬手：说「这里」的同时指过去
            self._gesture_for_segment(seed)

        elif name == "bubble_text":
            self.bubble.update_text(payload.get("text", ""))

        elif name == "bubble_hide":
            # 讲稿结束/翻页前收起：临时气泡的定时器也要一起清，
            # 否则它会在之后某一刻把刚出现的下一段藏掉（§13.51）
            self._say_timer.stop()
            self._say_active = False
            self.bubble.hide_bubble()
            self.pet.set_mode("idle")

        elif name == "finished":
            self._tick_timer.stop()

    def _gesture_for_segment(self, seed: str) -> None:
        """这一段开口时做哪个手势。

        - 目标在角色上方 → `point_up`（举手强调。豆包两版都出成「握拳举耳边」，
          读不出"指向斜上方"，所以只当强调用，见 §13.36.4）
        - 目标在左边 → `point_side_left`，在右边 → `point_side`
        - 没有明确目标 → `nod_talk` / `open_hands` 交替，免得每段都同一个动作

        同一个 seed（slide-seg）只播一次：恢复播放、拖动重排都会再发一次
        `bubble_show`，不挡住就会重复抬手。
        """
        if seed and seed == self._gesture_seed:
            return
        kind, target, pet = self._pending_point or ("none", (), ())
        if len(target) < 4 or len(pet) < 4:
            return
        self._gesture_seed = seed
        tx, ty, tw, th = target[:4]
        px, py, pw, ph = pet[:4]
        if kind == "anchor":
            if ty + th < py + ph * 0.25:
                name, hold = "point_up", 2.4
            elif tx + tw / 2 < px + pw / 2:
                name, hold = "point_side_left", 2.4
            else:
                name, hold = "point_side", 2.4
        else:
            try:
                si, gi = (int(v) for v in seed.split("-"))
                name = "nod_talk" if (si + gi) % 2 == 0 else "open_hands"
            except (ValueError, AttributeError):
                name = "nod_talk"
            hold = 2.2
        self.pet.play_gesture(name, hold=hold)

    # ------------------------------------------------------------ 坐标
    def _to_global_point(self, point) -> QPoint:
        origin = self.stage.geometry().topLeft()
        return QPoint(int(origin.x() + point[0]), int(origin.y() + point[1]))

    def _to_global_rect(self, rect: Rect) -> QRect:
        top_left = self._to_global_point((rect.x, rect.y))
        return QRect(top_left.x(), top_left.y(), int(rect.w), int(rect.h))

    def _place_pet(self, rect: Rect) -> None:
        rect = self._clamp_pet_rect(rect)
        pt = self._to_global_point((rect.x, rect.y))
        if rect.w > 0 and abs(rect.w - self.pet.width()) > 4:
            self.pet.set_pet_size(int(rect.w), int(rect.h))
        if self.pet.pos() != pt:
            self.pet.move(pt)
        self.pet.raise_()

    def _clamp_pet_rect(self, rect: Rect) -> Rect:
        """宠物窗口是独立顶层窗口，不会被舞台裁剪 —— 所以必须自己夹紧。
        换片、缩放、拖窗之后这里兜底，避免「人物跑出框外」。

        留 8px 安全边：夹到 0 时角色是「紧贴边缘站着」，用户读成「要掉出去了」，
        和真的出界只差一层窗户纸。求解层 `STAGE_MARGIN` 也是 8，两边口径一致。
        """
        margin = 8
        vw, vh = self._stage_viewport()
        w, h = min(rect.w, max(1, vw - 2 * margin)), min(rect.h, max(1, vh - 2 * margin))
        x = min(max(rect.x, float(margin)), max(float(margin), vw - w - margin))
        y = min(max(rect.y, float(margin)), max(float(margin), vh - h - margin))
        return Rect(x, y, w, h)

    def _image_px(self, index: int) -> tuple[int, int] | None:
        if not self.deck:
            return None
        for slide in self.deck["slides"]:
            if slide["index"] == index:
                px = slide.get("image_px") or {}
                if px.get("w"):
                    return (px["w"], px["h"])
                size = self.deck["slide_size_pt"]
                return (int(size["w"] * 2), int(size["h"] * 2))
        return None

    # ------------------------------------------------------------ 语音朗读
    def toggle_voice(self, enabled: bool) -> None:
        """托盘开关。关掉立刻安静，并把节奏交回打字机（行为=加语音前）。"""
        enabled = bool(enabled) and audio_available()
        self._act_voice.blockSignals(True)
        self._act_voice.setChecked(enabled)
        self._act_voice.blockSignals(False)
        if enabled == self.voice_on:
            return
        self.voice_on = enabled
        config.update_settings(
            lambda s: s.setdefault("voice", {}).__setitem__("enabled", enabled)
        )
        if enabled:
            self.say("好，我开始念了", 2200)
            # 刚打开时导入早就完成了，这里补一次预合成，不然要等到下次拖 PPT
            self._precache_script()
            if self.engine.state in (State.SPEAKING, State.MOVING):
                self._speak_segment()
        else:
            self._pending_say = ""   # 关掉语音就别再补播刚合成好的那一句
            self.player.stop()
            self.engine.set_clock(self._text_clock)
            self.say("好，安静讲", 2000)

    def _speak_segment(self) -> None:
        """一段开口前决定「这段有没有声音」。

        命中缓存（内存或磁盘）→ 起播 + 换 `AudioClock`，字跟着声音走；
        没命中 → **不硬等**，本段继续用打字机，同时丢给后台合成（下一段就有了）。
        这是「第一次看这份 PPT 可能半程才有声、第二次全有」的原因。
        """
        if not self.voice_on:
            return
        text = ((self.engine.current_seg or {}).get("text") or "").strip()
        if not text:
            return

        speech = self._speech_mem.get(text)
        if speech is None:
            speech = tts.peek_cache(text, self._voice_id, self._voice_rate, self._voice_pitch)
            if speech:
                self._speech_mem[text] = speech

        if speech is None:
            self.engine.set_clock(self._text_clock)
            if text not in self._speech_failed:
                self.tts_worker.submit(text)
            return
        if not self.player.play(speech.path):
            self.engine.set_clock(self._text_clock)
            return
        self.engine.set_clock(AudioClock(speech.sentences, speech.duration_ms))

    def _speak_text(self, text: str) -> None:
        """临时说一句（对话回答）：有缓存就播，没有就后台合成、这次只显示文字。"""
        text = (text or "").strip()
        if not self.voice_on or not text:
            return
        speech = self._speech_mem.get(text) or tts.peek_cache(
            text, self._voice_id, self._voice_rate, self._voice_pitch
        )
        if speech:
            self._speech_mem[text] = speech
            self._pending_say = ""
            self.player.play(speech.path)
        elif text not in self._speech_failed:
            self._pending_say = text      # 合成回来就把这一句接上（辅助模式全靠它）
            self.tts_worker.submit(text)

    def _on_speech_ready(self, text: str, speech) -> None:
        if speech is None:
            self._speech_failed.add(text)
            if text == self._pending_say:
                self._pending_say = ""
            return
        self._speech_mem[text] = speech
        # 开场白 / 限时提醒 / 对话回答：这些在辅助演讲里是**唯一的发声途径**
        # （引擎那时是 IDLE，永远走不到「正在讲的那一段」分支）。
        # 以前这条分支不存在，合成回来就被丢掉 —— 用户看到的就是「开了语音却不响」。
        if text == self._pending_say:
            self._pending_say = ""
            if self.voice_on and not self.player.playing:
                if not self.player.play(speech.path):
                    log.warning("这句没播出来：%s", text[:20])
            return
        # 正好是「此刻要讲、还没开口」这一段：赶得上就现在换时钟并起播。
        # 已经念到一半的不补 —— 半路突然出声比没声音更像 bug。
        if (
            self.voice_on
            and self.engine.current_seg
            and (self.engine.current_seg.get("text") or "").strip() == text
            and self.engine.state == State.MOVING
        ):
            if self.player.play(speech.path):
                self.engine.set_clock(AudioClock(speech.sentences, speech.duration_ms))

    def _on_speech_finished(self) -> None:
        """一段念完。推进交给引擎的 elapsed；PTT 打断场景下这是恢复讲解的信号。"""
        self._maybe_resume_presentation()

    def _on_speech_failed(self, message: str) -> None:
        log.warning("播放失败，本段退回文字：%s", message)
        self._pending_say = ""
        self.engine.set_clock(self._text_clock)

    def _precache_script(self) -> None:
        """导入完成后把整份讲稿丢进合成队列（后台，不阻塞任何操作）。"""
        if not self.voice_on or not self._voice_cfg.get("precache", True):
            return
        self._repair_voice_cache()
        texts: list[str] = []
        for slide in (self.script or {}).get("slides", []):
            for seg in slide.get("segments", []):
                text = (seg.get("text") or "").strip()
                if text and text not in self._speech_mem and text not in self._speech_failed:
                    texts.append(text)
        if texts:
            log.info("预合成 %s 段语音", len(texts))
            self.tts_worker.submit_many(texts)

    def _repair_voice_cache(self) -> None:
        """把断网时落下的 SAPI 兜底缓存换回角色音色（§13.65）。

        为什么必须单独跑：`precache` 只合成「内存里没有」的句子，而断网那次的
        SAPI 结果已经写进磁盘缓存，`synthesize` 以前直接当命中返回 ——
        于是女童声被永久换成系统成年音，联网也不恢复。
        """
        if not self.voice_on or tts.edge_cooling():
            return
        texts: list[str] = []
        for slide in (self.script or {}).get("slides", []):
            for seg in slide.get("segments", []):
                text = (seg.get("text") or "").strip()
                if text and text not in texts:
                    texts.append(text)
        if not texts:
            return

        threading.Thread(
            target=self._repair_voice_cache_apply,
            args=(texts,),
            name="voice-repair",
            daemon=True,
        ).start()

    def _repair_voice_cache_apply(self, texts: list[str]) -> int:
        """真正干活的部分（单独拆出来是为了能在测试里同步调用）。"""
        fixed = 0
        for text in texts:
            if tts.edge_cooling():
                break
            cached = tts.peek_cache(text, self._voice_id, self._voice_rate, self._voice_pitch)
            if cached is None or cached.backend != "sapi":
                continue
            try:
                if tts.synthesize(
                    text, self._voice_id, self._voice_rate, pitch=self._voice_pitch
                ):
                    self._speech_mem.pop(text, None)   # 内存里那份也是兜底音，一起换掉
                    fixed += 1
            except Exception as exc:  # noqa: BLE001
                log.debug("修复兜底语音失败：%s", exc)
                break
        if fixed:
            log.info("语音缓存修复：%s 段兜底音换回角色音色", fixed)
        return fixed

    # ------------------------------------------------------------ 按住说话（PTT）
    def set_ptt_key(self, spec: str) -> None:
        """换 PTT 快捷键：立刻生效 + 写回配置 + 同步托盘勾选。

        托盘里点两下就能换，不用手改 settings.json；换了以后立即按新键。
        """
        self.hotkey.set_spec(spec)
        self.settings.setdefault("voice", {})["ptt_key"] = spec
        try:
            config.save_settings(self.settings)
        except Exception as exc:  # 存不下不影响本次生效
            log.warning("保存快捷键配置失败：%s", exc)
        if hasattr(self, "_act_stt"):
            self._act_stt.setText(f"按住说话 ({self.hotkey.label})")
        for act, (key, _label) in zip(getattr(self, "_key_acts", []), PRESETS):
            act.setChecked(key == spec)
        self.say(f"说话键改成 {self.hotkey.label}", 4000, kind="chat")

    def _on_ptt_pressed(self) -> None:
        """按下热键：掐断正在播的一切，进入录音。

        barge-in 三件事的顺序有讲究：先停 TTS（不掐的话它还在往时钟里推进度）、
        再暂停讲解（记住现场）、最后开录音。录音开在暂停之后，
        免得讲解的 TTS 尾音被录进问题里。
        """
        if self.recorder.recording:
            return  # 轮询边沿毛刺，忽略
        self.player.stop()
        self._ptt_paused_presentation = self.engine.state in (State.SPEAKING, State.MOVING, State.WAITING)
        if self._ptt_paused_presentation:
            self.engine.pause()
        if not self.recorder.start():
            # 开不了麦：讲解得还回去，不然就卡在 PAUSED 动不了了
            if self._ptt_paused_presentation:
                self.engine.resume()
                self._ptt_paused_presentation = False
            self.say("麦克风开不了，去系统设置里看看权限", 5000)
            return
        self.say("🎙 在听…说完松开", 60_000, kind="chat")

    def _on_say_timeout(self) -> None:
        """临时气泡到期：讲解还在就恢复讲稿气泡，否则才真正收起。

        这是「说着说着字没了」的自愈点：`say()`（问候、语音开关、PTT 提示）
        会临时接管气泡，到期时如果讲解仍在进行，必须把当前段重新显示出来，
        不能留一个空框/空档（§13.52）。
        """
        self._say_active = False
        if self.engine.refresh_bubble():
            return
        self.bubble.hide_bubble()

    def _check_bubble_alive(self) -> None:
        """看门狗：讲解中气泡可见、字却「看不见」→ 重发当前段。

        两个判据缺一不可：
        - `visible_text()` 为空：label 被某条路径清空（§13.52）；
        - `text_visible_ratio()` 太低：**文字还在，但 label 被摆到了窗口外面**
          （§13.53 —— 角色走位把窗口搬走、label 还按旧坐标摆，框里就是空的）。
          只看前者会漏掉整整一类「框在、字没了」，之前就是这个洞。
        """
        if self._say_active or not self.bubble.isVisible():
            return
        if self.engine.state not in (State.SPEAKING, State.MOVING, State.WAITING):
            return
        shown = self.bubble.visible_text()
        ratio = self.bubble.text_visible_ratio()
        if shown.strip() and ratio > 0.5:
            return
        log.warning(
            "气泡文字看不见（state=%s，整段 %s 字，已显示 %s 字，可见比 %.2f，窗口 %sx%s），重发当前段",
            self.engine.state.value,
            len(self.bubble.text()),
            len(shown),
            ratio,
            self.bubble.width(),
            self.bubble.height(),
        )
        if not self.engine.refresh_bubble():
            self.bubble.hide_bubble()

    def _clear_temp_bubble(self) -> None:
        """收起 say() 发的临时气泡（PTT 误触、录音为空时用）。

        不主动收的话，「🎙 在听…」这种 60 秒的提示会一直挂在头顶（§13.51）。
        """
        if not self._say_active:
            return
        self._say_timer.stop()
        self._say_active = False
        self.bubble.hide_bubble()

    def _stt_hotwords(self) -> list[str]:
        """这一次识别要用的额外热词：用户词表 + 当前页的英文词（§13.61）。

        为什么按页取：用户问「Neuro-sama 是谁」时，页面上正写着这个词；
        把页面上的英文词喂给 whisper，它才不会把 /njʊəroʊ/ 听成「油肉」。
        """
        terms: list[str] = []
        for item in self._voice_cfg.get("hotwords") or []:
            item = str(item).strip()
            if item:
                terms.append(item)
        if self._voice_cfg.get("dynamic_hotwords", True) and self.deck:
            try:
                ctx = dialog.SlideContext.from_deck(self.deck, self._current_page())
                terms.extend(stt.terms_from_text(ctx.text))
            except Exception as exc:  # 识别不能因为取热词失败而挂掉
                log.warning("取页面热词失败：%s", exc)
        seen: set[str] = set()
        out: list[str] = []
        for term in terms:
            if term.lower() not in seen:
                seen.add(term.lower())
                out.append(term)
        return out[:10]

    def _on_ptt_released(self) -> None:
        """松开：太短当误触丢弃；否则识别 -> 走同一套对话管线。"""
        paused = self._ptt_paused_presentation
        self._ptt_paused_presentation = False
        pcm = self.recorder.stop()
        if not pcm:
            self._clear_temp_bubble()
            return
        if self.recorder.duration_ms < 300:
            # 误触：一句话没说。不弹提示打扰，悄悄恢复现场
            self._clear_temp_bubble()
            if paused:
                self.engine.resume()
            return
        if self._stt is not None and self._stt.isRunning():
            self.say("上一个还没认完…", 3000, kind="chat")
            if paused:
                self.engine.resume()
            return
        self.say("…在认字", 60_000, kind="chat")
        if not self.transcriber.available():
            # 多半是模型还没下完/没加载好：给明确提示 + 30s 后重试预热，
            # 别让用户对着「没听清」猜（§13.48 踩过：预热撞下载，永久静默）
            self.say("语音识别还没准备好（首次要下载模型），先用托盘问一句试试", 8000, kind="chat")
            self._resume_after_reply = paused
            self._maybe_resume_presentation(delay_ms=8000)
            QTimer.singleShot(
                30_000, lambda: threading.Thread(target=self.transcriber.warmup, daemon=True).start()
            )
            return
        self._resume_after_reply = paused  # 回答完把讲解续上
        self._stt = STTWorker(self.transcriber, pcm, self._stt_hotwords())
        self._stt.done.connect(self._on_stt_done)
        self._stt.start()

    def _on_stt_done(self, result) -> None:
        self._stt = None
        if result is None:
            self.say("没听清你说什么，再试一次？", 4000, kind="chat")
            self._maybe_resume_presentation()
            return
        log.info("PTT 识别（%sms）：%s", result.duration_ms, result.text)
        # 识别文本直接进对话管线：ask() 自己处理"没 PPT / 并发中"等情况
        self.ask(result.text)

    def _maybe_resume_presentation(self, delay_ms: int = 0) -> None:
        """PTT 从讲解中打断进来的，回答展示完（或失败）后把讲解续上。

        只在 `_resume_after_reply` 置位时动作：讲稿每段播完也会走到这里，
        不能误伤正常流程。语音还在播就等它（`_on_speech_finished` 再叫一次）。
        """
        if not getattr(self, "_resume_after_reply", False):
            return
        if self.voice_on and self.player.playing:
            self._resume_on_tts_end = True
            return
        QTimer.singleShot(max(delay_ms, 0), self._do_resume_presentation)

    def _do_resume_presentation(self) -> None:
        self._resume_after_reply = False
        self._resume_on_tts_end = False
        if self.engine.state == State.PAUSED:
            self.engine.resume()

    # ------------------------------------------------------------ 状态气泡

    # ------------------------------------------------------------ 对话
    def ask_question(self) -> None:
        """托盘「问一句…」。没拖 PPT 也能聊——场景判定会自动选闲聊模式（§13.50）。"""
        if not self.deck:
            text, ok = QInputDialog.getText(self.stage, "聊一句", "想说什么？")
        else:
            hint = f"关于第 {self._current_page()} 页，或者随便聊点什么？"
            if self.mode == assist_mod.MODE_ASSIST:
                hint += "\n（也可以直接下指令：只有 5 分钟 / 每页 2 分钟 / 不限时）"
            text, ok = QInputDialog.getText(self.stage, "问一句", hint)
        if ok and text.strip():
            self.ask(text.strip())

    def ask_instruction(self) -> None:
        """托盘「下达指令…」：开讲**前**也能先把限时交代清楚。"""
        text, ok = QInputDialog.getText(
            self.stage,
            "演讲指令",
            "比如：只有 5 分钟 / 每页 2 分钟 / 只剩 3 分钟 / 不限时",
        )
        if ok and text.strip():
            self._apply_instruction_or_say(text.strip())

    def _current_page(self) -> int:
        """当前在第几页。

        辅助演讲时页码由 `assist.Session`（或 PowerPoint 放映窗）驱动，
        **不依赖引擎**——引擎那时是 IDLE，`slide_index` 还停在上一次的位置。
        """
        if self.assist is not None:
            return self.assist.page
        return self.engine.slide_index

    def ask(self, question: str) -> None:
        """问一句。异步跑，绝不阻塞 UI（模型 1–3 秒）。

        `presenting` 只在「正在讲/暂停在讲」时为真——没开讲时就算手里有 PPT，
        也由对话场景判定（`dialog.detect_scene`）决定按闲聊还是按页面回答。

        进来先过三道**本地**闸（不调模型，立刻有回应）：
        1. 演讲指令（「只有 5 分钟」「不限时」）→ 改预算
        2. 翻页（「下一页」）→ 只在辅助演讲里生效
        3. 补充（「补充一下」）→ 走 supplement 链路
        """
        text = (question or "").strip()
        if not text:
            return
        if self.mode == assist_mod.MODE_ASSIST or self.assist is not None:
            ins = assist_mod.parse_instruction(text)
            if ins is not None:
                self._apply_instruction(ins)
                return
            page_cmd = assist_mod.parse_page_command(text)
            if page_cmd and self.assist is not None:
                moved = self.assist_step(1 if page_cmd == "next" else -1)
                # 必须给反馈：没反馈的话用户不知道是没听见、没听懂、还是翻过了
                self.say("翻好了" if moved else f"第 {self.assist.page} 页", 1500, kind="chat")
                self._maybe_resume_presentation()
                return
            if page_cmd and self.assist is None:
                # 选了辅助模式但还没开讲：别把「下一页」丢给大模型答一句「我翻不了」
                self.say("还没开讲——双击我开始辅助演讲，翻页交给我", 3000, kind="chat")
                return
            if assist_mod.is_supplement_request(text):
                self.supplement_page()
                return

        if self._dialog is not None and self._dialog.isRunning():
            self.say("等我把上一个问题答完…", 2000, kind="chat")
            return
        ctx = dialog.SlideContext.from_deck(self.deck, self._current_page())
        # 辅助演讲里「正在讲」是用户自己在讲，也按 PPT 场景答
        presenting = self.assist is not None or self.engine.state in (
            State.SPEAKING, State.MOVING, State.WAITING, State.PAUSED
        )
        intent = dialog.INTENT_EXPAND if self.assist is not None else dialog.INTENT_ASK
        self._pending_question = text
        self._reply_kind = "chat"
        # 先给反馈：不然 2 秒没动静，用户会以为没听见
        self.say(random.choice(("嗯…我想想", "让我看看", "稍等，我捋一下")), 12000, kind="chat")
        self.pet.set_mode("listening")
        self._dialog = DialogWorker(
            self.dialog_engine, text, ctx, self.history,
            presenting=presenting, last_scene=self._last_scene, intent=intent,
        )
        self._dialog.done.connect(self._on_dialog_reply)
        self._dialog.start()

    def supplement_page(self) -> None:
        """「这一页讲完了，补两句」——只补页面之外的东西，不复述。"""
        if not self.deck:
            self.say("先拖一份 PPT 给我", 4000)
            return
        if self._dialog is not None and self._dialog.isRunning():
            self.say("等我把上一个问题答完…", 2000, kind="chat")
            return
        if self.assist is not None:
            self.assist.mark_page_done()
        ctx = dialog.SlideContext.from_deck(self.deck, self._current_page())
        self._pending_question = ""      # 不进历史：它不是用户问的
        self._reply_kind = "extra"       # 淡蓝底，和「问答」「讲稿」都区分开
        self.say("让我想想这页还能补点什么", 12000, kind="chat")
        self.pet.set_mode("listening")
        self._dialog = DialogWorker(
            self.dialog_engine, SUPPLEMENT_PROMPT, ctx, self.history,
            presenting=True, last_scene=dialog.SCENE_WORK, intent=dialog.INTENT_SUPPLEMENT,
        )
        self._dialog.done.connect(self._on_dialog_reply)
        self._dialog.start()
        log.info("请求补充：第 %s 页", ctx.index)

    def _apply_instruction(self, ins) -> None:
        """执行一条演讲指令。**本地完成**：改预算 + 回一句确认，不调模型。"""
        if ins.kind == "cancel":
            if self.assist:
                self.assist.cancel_budget()
            self._pending_budget_min = 0.0
        elif ins.kind == "pace":
            if self.assist:
                self.assist.set_pace(ins.seconds)
            else:
                self.say("开讲后再说「每页几分钟」，我按那个打拍子", 5000, kind="chat")
                return
        elif ins.kind == "budget":
            if self.assist:
                self.assist.set_budget(seconds=ins.seconds)
            else:
                self._pending_budget_min = ins.seconds / 60
        elif ins.kind == "remaining":
            if self.assist:
                self.assist.keep_remaining(ins.seconds)
            else:
                self._pending_budget_min = ins.seconds / 60
        else:
            return
        log.info("演讲指令：%s（%s）", ins.kind, ins.raw[:30])
        self.say(ins.text, 6000, kind="chat")
        self._speak_text(ins.text)

    def _headless(self) -> bool:
        """没有真实屏幕（单测的 offscreen / minimal 平台）——模态框会堵死事件循环。"""
        try:
            return self.qt_app.platformName() in ("offscreen", "minimal")
        except Exception:
            return False

    def _apply_instruction_or_say(self, text: str) -> bool:
        """托盘里手输的指令：解析不出来就明说，别静默吞掉。"""
        ins = assist_mod.parse_instruction(text)
        if ins is None:
            self.say("没听明白——说「限时五分钟」或「不限时」都行", 5000, kind="chat")
            return False
        self._apply_instruction(ins)
        return True

    def _on_dialog_reply(self, reply) -> None:
        self._dialog = None
        question, self._pending_question = self._pending_question, ""
        kind, self._reply_kind = self._reply_kind, "chat"
        if reply is None:
            self.say("刚才走神了，再问一次？", 4000, kind="chat")
            self.pet.set_mode("idle")
            self._maybe_resume_presentation(delay_ms=4000)
            return
        if question:
            self.history.append("user", question)
            self.history.append("assistant", reply.text)
        # 记住这一轮场景：下一句「为什么」「再说说」这种短句沿用，不用重新猜
        self._last_scene = getattr(reply, "scene", None)
        log.info("对话回答场景：%s（%s 字）", self._last_scene, len(reply.text))
        # 回答用 chat 底色；「补充这一页」用 extra（淡蓝），一眼看出是额外内容
        hold = max(4000, len(reply.text) * 240)
        self.say(reply.text, hold, kind=kind)
        self.pet.set_mode("idle")
        self._speak_text(reply.text)
        # PTT 打断进来的讲解：语音开着等 TTS 播完，否则等气泡展示完
        self._maybe_resume_presentation(delay_ms=hold)

    # ------------------------------------------------------------ 状态气泡
    def say(self, text: str, ms: int = 4000, kind: str = "fact") -> None:
        """非讲解状态下的提示气泡，贴在宠物头顶。

        `kind` 传 `chat` 时底色/竖条换成「问答」那一套 —— 用户要能一眼分清
        「这是我写的稿子」还是「这是它临场答的」。
        """
        if not text:
            return
        self.bubble.hide_bubble()
        body_w = min(320, max(160, int(len(text) * 17 * 0.95) + 30))
        h = 46 + (len(text) // max(1, int((body_w - 28) / 17))) * 24
        pet_geo = self.pet.geometry()
        body = QRect(pet_geo.center().x() - body_w // 2, pet_geo.top() - h - 12, body_w, h)
        body = self._clamp_to_screen(body)
        anchor = QPoint(pet_geo.center().x(), pet_geo.top())
        self.bubble.show_text(text, body, anchor, kind)
        # 临时气泡：几何归 say 管。作废讲解的「同页锁位」，并记下跟随偏移，
        # 这样拖角色时对话框也贴着走；讲解一旦接管就整体重建（bubble_show）。
        self._say_active = True
        self._bubble_slide = ""
        self._bubble_clamped = False
        self._bubble_offset = QPoint(self.bubble.x() - self.pet.x(), self.bubble.y() - self.pet.y())
        self._say_timer.start(ms)

    def _clamp_to_screen(self, rect: QRect) -> QRect:
        screen = self.qt_app.primaryScreen()
        if not screen:
            return rect
        geo = screen.availableGeometry()
        x = min(max(rect.x(), geo.left() + 8), geo.right() - rect.width() - 8)
        y = min(max(rect.y(), geo.top() + 8), geo.bottom() - rect.height() - 8)
        return QRect(x, y, rect.width(), rect.height())

    # ------------------------------------------------------------ 主循环
    def _tick(self) -> None:
        self.engine.tick(16)

    def _quit(self) -> None:
        self._save_pet_position(self.pet.x(), self.pet.y())
        self._tick_timer.stop()
        self.close_assist()
        self.player.stop()
        self.ppt.stop()
        self.tts_worker.stop()
        self.tts_worker.wait(1500)
        self.worker.stop()
        self.worker.wait(3000)
        self.qt_app.quit()


def bootstrap(argv: list[str] | None = None) -> tuple[QApplication, DeskPetApp] | None:
    """建应用、查权限、装日志、起窗口。返回 None 表示前置检查没过。"""
    app = QApplication.instance() or QApplication(argv or sys.argv)
    app.setQuitOnLastWindowClosed(False)

    if not paths.is_writable():
        QMessageBox.critical(
            None,
            "目录不可写",
            f"数据目录不可写：{paths.data_root()}\n\n"
            "便携版不能放在 Program Files 等受保护目录，请换到有写权限的文件夹再启动。",
        )
        return None

    log_module.setup()
    # 首次运行就把默认配置落盘，用户想改 LLM 不用等第一次导入
    config.ensure_current()
    config.refresh_display_info()

    return app, DeskPetApp(app)


def run() -> int:
    result = bootstrap()
    if result is None:
        return 1
    app, desk = result
    desk.pet.show()
    desk.say("把 .pptx 拖到我身上", 6000)
    log.info("启动完成，数据根：%s", paths.data_root())
    return app.exec()
