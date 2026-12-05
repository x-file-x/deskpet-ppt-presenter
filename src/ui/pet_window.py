"""PetWindow：桌宠形象窗口（方案 §3.1）。

无边框 + 透明 + 置顶 + 按 alpha 定型（setMask），点击只落在不透明像素上。

形象三级回退：`anime/frames` 动画帧 → `assets/pet/pet.png` → 代码画的占位团子。

**渲染模型（第二版，别再改回「按 fps 切帧」）**

第一版是「定时器按 clip 的 fps 切帧」，待机 4 帧 @6fps 每 167ms 跳 1.3–3.1px，
看起来是一跳一跳的台阶。现在改成 **30fps 固定渲染循环 + 每帧算变换**：

- 呼吸 / Q 弹 / 悬空都是连续曲线（pet_motion），每帧只变 0.1px；
- 帧序列（talk）仍然按时间取帧，8fps 内容在 30fps 循环里对齐；
- `procedural=True` 的 clip（idle）不播帧序列，只用首帧 + 连续呼吸，
  眨眼时才切一次闭眼帧。

动画只在窗口可见时跑（`showEvent`/`hideEvent` 控定时器），隐藏后 CPU 归零。
"""
from __future__ import annotations

import math
import random
import time
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QWidget

from infra import paths
from ui import pet_life, pet_rig
from ui.pet_anim import PetAnim
from ui.pet_motion import (
    Transform,
    bounce,
    breathe,
    compose,
    hop,
    hover,
    nod,
    sigh,
    perk,
    pop_in,
    sleep_breathe,
    squash,
    stretch,
)

# 渲染帧率。**必须和素材帧率一致（24）**。
#
# 以前是 30，而素材是 24fps，`_frame_at()` 按 `int(clip_t * 24)` 取帧，
# 于是每 5 个渲染拍里就有 1 帧要连续显示两拍：**33ms / 33ms / 33ms / 33ms / 67ms**
# （5:4 pulldown）。那一下 67ms 的停留，在转头、叹气这种大幅动作里
# 会被眼睛读成「画面定住了再跳」，也就是用户报的「拖影 / 多轮廓」。
# 改成 24 之后，每个渲染拍正好前进一帧，时长完全均匀。
# 想提帧率只能同时给素材补帧，别单独调这个值。
RENDER_FPS = 24
FRAME_DT = 1.0 / RENDER_FPS
FRAME_MS = int(1000 / RENDER_FPS)
# 动作到点后最多再等多久去接缝（秒）。太长会显得动作赖着不走
EXIT_SEAM_MAX = 1.2

# 眨眼：闭眼时长 + 两次之间的随机间隔
BLINK_SEC = 0.13
BLINK_GAP = (3.5, 7.0)
# 换动作的「落位」缓冲（秒 + 竖直像素）。**不做交叉淡入**：
# 两套姿势的轮廓不重合，任何比例的混合都会留下双轮廓 —— 中间几帧看起来
# 就是「边缘发虚、有拉伸感」。改成单一帧 + 2px 的竖直落位，
# 任何时刻画面里只有一个轮廓，物理上不可能出现重影。
ENTER_SEC = 0.16
ENTER_DY = 2.0
# 等后台加载最多等几拍（24fps 下 90 拍 ≈ 3.7 秒）。超过就退回同步加载，
# 宁可卡一下也不能永远不换动作。
CLIP_WAIT_MAX = 90
# 两次单击间隔小于它算双击。不用 Qt 的 mouseDoubleClickEvent：它在 release
# 之后才到，第一次点击的 Q 弹已经放出去了，用户会觉得「点一下抖两下」
DOUBLE_CLICK_SEC = 0.38
# 按住后移动超过这么多像素才算拖动。没有死区的话，按住时手抖 1px 就会
# 进入「悬空」姿态（缩小 + 浮动），边缘细节跟着重采样掉一块
DRAG_THRESHOLD = 4

# 一次性动作最低压到多少。窗口 mask 是**静态轮廓**，压扁时画面整体下移
# (1-sy)×窗高，耳朵尖会落进轮廓外的空白被 setMask 剪掉 —— 动作期间要按
# 这个比例把轮廓向下扫（§13.7）。
ACTION_FLOOR = {
    "squash": 0.88,
    "pop": 0.88,
    "stretch": 0.94,
    "perk": 0.96,
    "bounce": 0.945,
    "nod": 0.95,  # 犯困点头，深 4.8%
    "sigh": 0.97,  # 待机「深吸一口气」，深 3%
}

# 表情 / 特殊动作各自播多久（秒）。素材到位前 `resolve()` 全部退回 idle，
# 所以这里写着也不会有副作用；有帧之后立刻生效。
# 这些 clip 都是「一张定妆图」，播完自动回到 idle。
EXPRESSION_HOLD = {
    "happy": 1.8,
    "surprised": 1.4,
    "shy": 2.2,
    "pout": 2.0,
    "yawn": 1.6,
    "swing": 10.5,  # 兜底值；正常由作息发来的 duration 说话（素材整段 10 秒）
    "wave": 1.6,
    "mutter": 1.8,  # 自言自语：复用现成的 talk 帧，不需要新素材
}

# 手势最长演多久（秒）。豆包这几段素材都是 4.46 秒，但动作 1.5–2 秒就做完了，
# 后面是「保持这个姿势」的静止尾（point_up 冻结了 2.5 秒）。当手势播时按这个上限截，
# 播到静止尾反而像画面卡住。
GESTURE_MAX = 3.2

# 姿势类：**换了身体姿态**（坐下 / 戴墨镜摇摆 / 举着蒲公英）。进出要配压扁/拉伸，
# 否则一帧切过去像被瞬移；走路/讲解里也不能留着（会平移着一张姿势滑走）。
# 打盹（doze）虽然也是「有姿势」，但它只是 1.7 秒的点头，压扁反而像在弹跳，
# 所以不进这个集合 —— 它只按普通表情处理。
# 转身（turn）也不进：它的首帧与 idle_00 逐像素相同，进出本来就是无缝的，
# 压一下反而会把「转完刚好站定」这个细节弄丢。
POSE_CLIPS = frozenset({"swing", "groove"})
# 被碰一下就该结束的：姿势 / 打盹 / 半睡，蹭一下还继续瘫着像没反应
INTERRUPTIBLE = POSE_CLIPS | {"doze", "drowsy"}
# 事件名 -> 实际 clip 名。作息发的是「意图」（打盹），播什么由素材决定。
ACTION_CLIPS = {"nod": "doze"}

# 走路时的起伏：walk 是 8 帧 9fps = 0.89s 一轮，一轮踩两步 → 2.25Hz。
# 必须跟着帧相位走（用 clip_t 而不是全局时钟），脚落地和身体下沉才对得上。
WALK_STEP_HZ = 2.25


class PetWindow(QWidget):
    fileDropped = Signal(str)
    clicked = Signal()      # 单击：互动
    activated = Signal()    # 双击：开讲
    dragStarted = Signal()
    dragFinished = Signal(int, int)
    settled = Signal(int, int)  # 自己溜达完停在哪个坐标（和拖动一样要落盘）
    moved = Signal(int, int)  # 窗口自己挪了（拖动 / 布局重排），气泡要跟着走

    def __init__(self, height_px: int = 200, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.setCursor(Qt.OpenHandCursor)

        # 有动画帧就按帧播，没有就退回静态立绘，再没有就是占位团子。
        # 三级回退保证「素材半成品 / 全缺」都不会让桌宠起不来。
        self._anim = PetAnim.load(paths.pet_anim_dir())
        self._source = self._load_source()
        if self._anim is not None:
            self._aspect = self._anim.aspect
        else:
            # 素材比例决定窗口比例：硬套 0.78 会把宽素材压扁或留大片空白
            self._aspect = (
                self._source.width() / self._source.height()
                if self._source and self._source.height()
                else 0.78
            )

        self._height = max(80, int(height_px))
        self._width = max(40, int(self._height * self._aspect))
        self._mode = "idle"  # idle | talking | sleeping | walk | drag
        self._blink = False
        self._drag_offset: QPoint | None = None
        self._press_pos: QPoint = QPoint(0, 0)
        self._moved = False

        # 帧缓存与 mask 缓存
        self._clip = self._anim.resolve("idle") if self._anim else None
        self._frame_index = 0
        self._scaled: dict[str, tuple[tuple[int, int, float], list[QPixmap]]] = {}
        # mask 按「向下扫的档位」缓存：0 档是静止轮廓，动作期间用 pad 档，来回切换不重算
        self._mask_key: tuple[int, int, float] | None = None
        # 按「动作名 + 下扫档位」缓存：趴睡和站立各有自己的轮廓，不能混用
        self._mask_regions: dict[tuple[str | None, int, str], QRegion] = {}
        self._applied_mask_key: tuple[int, int, float, int, str | None, str] | None = None

        # 动作状态：t 是全局时钟（呼吸相位），clip_t 是当前动作已播时长
        self._t = 0.0
        self._clip_t = 0.0
        self._action = ""  # "" | "squash" | "pop"
        self._action_t = 0.0
        self._tf = Transform()
        self._dragging = False
        # 作息状态机（睡 / 醒 / 溜达）。窗口只负责喂 dt 和照着事件表演
        self._life = pet_life.Life()
        if self._anim is not None:
            # 告诉作息哪些动作真的有素材：没到的（P1/P2）直接跳过，
            # 素材丢进目录重启就生效，不用改 pet_life 的池子
            self._life.set_available(self._anim.clips.keys())
            # 循环类动作的时长 = 圈数 × 帧数 ÷ fps，帧数/fps 只有这里知道
            self._life.set_clip_meta(
                {name: (len(c), c.fps) for name, c in self._anim.clips.items()}
            )
        self._life_enabled = True  # 讲解时关掉：桌宠由布局求解摆位，不能自己走
        self._walk_acc = 0.0  # 位移累加器：62px/s ÷ 30fps ≈ 2.07px，直接取整会走成 3px
        self._blink_until = 0.0
        self._next_blink_at = random.uniform(*BLINK_GAP)
        self._last_click = 0.0
        # 表情槽：play_expression() 填，到点自动清。空字符串=没表情
        self._expression = ""
        self._expression_until = 0.0
        # 这套表情「该演多久」（秒）。和 `_expression_until` 分开：
        # 素材是后台解码的，真正开始播之前不能扣时间（见 play_expression）
        self._expression_hold = 0.0
        # 动作到点后等接缝的累计时长（见 _tick 里的注释）
        self._exit_wait = 0.0
        # 手势槽：play_gesture() 填，**优先级高于说话**。
        # 讲解时既要开口说（talk_idle 循环），又要抬手去指（point_side 这类 4 秒的手势），
        # 两者不能挤在同一个槽里：以前只有一个 `_expression`，而 `_sync_clip` 里
        # 「说话」把表情整条路都截断了 —— 结果就是「讲的时候永远不会指」。
        self._gesture = ""
        self._gesture_until = 0.0

        self._pixmap = self._blank_pixmap()
        # 帧间叠化：`_mix_from` 是上一帧的位图，`_mix_t/_mix_span` 控制淡出时长，
        # `_mix` 是这帧淡入的比例（0 = 纯当前帧）。按**时间**淡，不按位置取样，
        # 所以 30fps 渲染、2fps 素材都能拿到中间值。
        self._mix_from: QPixmap | None = None
        self._mix_t = 0.0
        self._mix_span = 0.0
        self._mix = 0.0
        # 换动作的落位缓冲：只记时间，不存旧帧（存旧帧就会想混合，混合就会重影）
        self._enter_t = ENTER_SEC
        self._enter_on = False
        # 目标动作还在后台加载时，已等了几拍（见 _sync_clip）
        self._clip_wait = 0
        # 2.5D 分层 rig：只有 procedural 的 clip（idle/sit）才建，
        # 没有配置就是 None，绘制完全走老路径（§13.24）
        self._rig: pet_rig.Rig | None = None
        self._rig_key: tuple | None = None
        self._rig_specs: dict = {}
        try:
            self._rig_specs = pet_rig.load_spec(paths.pet_rig_spec())
        except Exception:
            self._rig_specs = {}
        self._refresh_frame()

        self.resize(self._width, self._height)
        self._apply_mask()

        self._render_timer = QTimer(self)
        self._render_timer.setTimerType(Qt.PreciseTimer)
        self._render_timer.timeout.connect(self._tick)

    # ------------------------------------------------------------ 形象
    def _asset(self) -> Path:
        for name in ("pet.png", "pet.webp"):
            p = paths.pet_asset_dir() / name
            if p.exists():
                return p
        return Path()

    def _load_source(self) -> QPixmap | None:
        asset = self._asset()
        if not asset:
            return None
        pix = QPixmap(str(asset))
        return None if pix.isNull() else pix

    # ------------------------------------------------------------ 动画帧
    @property
    def is_animated(self) -> bool:
        return self._anim is not None

    def _clip_obj(self):
        return self._anim.clip(self._clip) if (self._anim and self._clip) else None

    def _sync_clip(self) -> None:
        """按当前状态挑该播哪套帧。状态优先于 mode。

        顺序：说话 > 睡着 > 走路 > 表情 > 待机。睡着要大于 mode，因为待机时 mode
        一直是 idle，不按状态切的话趴睡帧永远播不到（`MODE_ALIASES` 只负责名字映射）。
        **走路排在表情之前**：表情都是站着不动的姿势，坐着被 `shuffle` 带走会变成
        「平移的坐姿」（2026-10-28 改，见 §13.20）。

        素材缺某一套时 `resolve()` 会退回 idle（老素材目录只有 idle/talk 也照跑）；
        表情同理 —— 表情帧还没到时，`play_expression()` 不会把画面弄坏。
        """
        if self._anim is None:
            return
        drop_expression = False
        if self._gesture:
            # 手势排在说话**之前**：讲解时一边开口（talk 循环）、一边抬手指，
            # 才是「在指着讲」。手势只有 2–4 秒，到点自动落回 talk。
            want = self._expression_clip(self._gesture)
        elif self._mode == "talking":
            want = "talk"
            drop_expression = True
        elif self._mode == "listening":
            # 讲完一段等你反应：站直、头微歪、看镜头（和「正在说」明显区分开）
            want = "listen_wait"
            drop_expression = True
        elif self._life.state == pet_life.SLEEPING:
            want = "sleep"
            drop_expression = True
        elif self._life.state == pet_life.WALKING:
            # 走路排在表情**前面**：表情都是站着不动的姿势，坐着被 shuffle 带走
            # 就成了「平移的坐姿」（2026-10-28 修，以前表情排在走路前面）
            want = "walk"
            drop_expression = True
        elif self._expression:
            want = self._expression_clip(self._expression)
        else:
            want = "idle"
        if drop_expression and self._expression:
            # 直接清字段，不走 _clear_expression()：那个会回头再调本函数
            self._expression = ""
            self._expression_until = 0.0
        if self._life.state == pet_life.SLEEPING and self._action:
            # 睡着瞬间掐掉还在播的点头/伸懒腰：不然趴下了身体还在缩，
            # 而且 mask 会按动作深度继续下扫。注意这里判状态不判 clip ——
            # 老素材目录没有 sleep 这套时 clip 名根本不会变，判 clip 就漏了。
            self._action = ""
            self._apply_mask()
        name = self._anim.resolve(want)
        if name and name != self._clip:
            # 素材包是按需加载的：切到没读过的段要解码 36–120 帧 PNG。
            # **不能在这里同步等** —— 实测 idle -> look_around 要 111ms，
            # tail_flick / perk 也要 80–90ms，主线程卡住的这一下就是
            # 「画面定住再跳」（用户报的「拖影」）。
            # 现在只提交后台任务，当前动作继续播，下一拍再看好了没。
            if not self._anim.request(name, size=self._phys_size()):
                self._clip_wait += 1
                if self._clip_wait < CLIP_WAIT_MAX:
                    return
                # 兜底：真加载不出来（文件坏了/尺寸异常）就退回同步读，别永远不切
                self._anim.ensure(name, size=self._phys_size())
            self._clip_wait = 0
            # 换动作：只做一个 2px 的落位缓冲，**不混合旧帧**。
            # 旧实现把切换前那一帧和当前帧交叉淡入，结果两套姿势的轮廓叠在一起，
            # 中间 0.22 秒角色边缘发虚、像被拉伸（两轮廓的 alpha 并集还会外扩）。
            self._clip = name
            self._clip_t = 0.0  # 换动作从头播，不要接着上一套的相位
            # 动作**真正开始播**了，从这一拍起算时长。加载慢的那几秒不再
            # 从播放时间里扣（否则 10 秒的动作只能演到 6 秒）。
            if self._expression and self._expression_clip(self._expression) == name:
                self._expression_until = self._t + self._expression_hold
            self._frame_index = self._frame_at(0.0)
            self._refresh_frame()
            self._enter_t = 0.0
            self._enter_on = True
            self._apply_mask()  # 轮廓跟着换（趴睡的轮廓比站立矮一大截）

    def _frame_at(self, clip_t: float) -> int:
        """按已播时长取帧号。

        procedural 的 clip 只走首帧，眨眼时切到 manifest 标的闭眼帧——
        它自己的 4 帧本来就是呼吸的不同采样点，交给连续曲线后就不需要了。
        """
        clip = self._clip_obj()
        if clip is None:
            return 0
        n = len(clip)
        if n <= 1:
            return 0
        if clip.procedural:
            # 睡着时一直用闭眼帧：这批素材里 idle 的 blink 帧就是闭眼，
            # 不用另做睡姿素材（真睡姿/zzz 留给带新帧的版本）
            if self._life.state == pet_life.SLEEPING and clip.blink is not None:
                return clip.blink
            if clip.blink is not None and self._t < self._blink_until:
                return clip.blink
            return 0
        # `+ 1e-9` 抵消浮点截断：`clip_t` 是用 1/24 累加的，24 拍后实际是
        # 0.9999999999999999，乘 24 得 23.999999999999996，直接 int() 会把
        # 第 24 帧判成第 23 帧 —— 表现为「偶尔重复一帧、再跳掉一帧」。
        # 误差量级是 1e-14，1e-9 足够兜住又不会提前换帧。
        idx = int(clip_t * clip.fps + 1e-9)
        return idx % n if clip.loop else min(idx, n - 1)

    def _to_device_pixmap(self, src: QPixmap) -> QPixmap:
        """把任意位图缩放成「当前窗口 × 设备像素比」的物理尺寸。

        这一步是 HiDPI 下边缘清晰的关键：窗口 230×240、dpr=1.5 时物理要 345×360。
        只按逻辑尺寸生成的话，系统会再放大 1.5 倍 —— 那次放大就是二次重采样，
        呆毛和鳍耳的边缘会被插值糊掉、甚至整条消失。
        """
        dpr = self.devicePixelRatioF()
        pw = max(1, int(round(self._width * dpr)))
        ph = max(1, int(round(self._height * dpr)))
        out = src.scaled(pw, ph, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        out.setDevicePixelRatio(dpr)
        return out

    def _phys_size(self) -> tuple[int, int]:
        """窗口的物理像素尺寸（150% 缩放下是逻辑尺寸的 1.5 倍）。"""
        dpr = self.devicePixelRatioF()
        return (
            max(1, int(round(self._width * dpr))),
            max(1, int(round(self._height * dpr))),
        )

    def _scaled_frames(self, name: str) -> list[QPixmap]:
        """按当前窗口尺寸 + 设备像素比缩放整段 clip，结果缓存起来。

        桌宠只在布局重排时变尺寸（低频），所以尺寸一变就整组重算，
        比维护多份尺寸缓存简单，也不会让内存随缩放一路涨。
        """
        clip = self._anim.clip(name) if self._anim else None
        if clip is None:
            return []
        dpr = self.devicePixelRatioF()
        key = (self._width, self._height, round(dpr, 2))
        cached = self._scaled.get(name)
        if cached is not None and cached[0] == key:
            return cached[1]
        # 素材包里帧是按需加载的：真到要播这段了才读图，解码+缩放都在线程池里，
        # 主线程只做 QImage -> QPixmap（120 帧约 12ms）
        self._anim.ensure(name, size=self._phys_size())
        if not clip.frames:
            return []
        pw, ph = self._phys_size()
        self._scaled.clear()
        frames = []
        for qim in clip.frames:
            if qim.size().width() != pw or qim.size().height() != ph:
                frames.append(self._to_device_pixmap(QPixmap.fromImage(qim)))
                continue
            pix = QPixmap.fromImage(qim)
            pix.setDevicePixelRatio(dpr)
            frames.append(pix)
        self._scaled[name] = (key, frames)
        return frames

    def _blank_pixmap(self) -> QPixmap:
        pix = QPixmap(self._width, self._height)
        pix.fill(Qt.transparent)
        return pix

    def _refresh_frame(self) -> None:
        """把 `_pixmap` 换成当前应该显示的那一帧（未变换，变换在 paintEvent 做）。"""
        if self._anim is not None:
            frames = self._scaled_frames(self._clip or "")
            if frames:
                self._pixmap = frames[self._frame_index % len(frames)]
                self._rebuild_rig()
                return
        if self._source is not None:
            self._pixmap = self._to_device_pixmap(self._source)
            return
        self._pixmap = self._placeholder_pixmap()

    def _rebuild_rig(self) -> None:
        """给 procedural 的 clip 造分层 rig。没配置 / 非 procedural 就清空。

        rig 只在**当前这一帧**上建：眨眼帧和睁眼帧构图略有差异，各自切各自的，
        不会出现「用睁眼图切的层去套闭眼帧」。
        """
        clip = self._clip_obj()
        if clip is None or not clip.procedural or not self._rig_specs:
            self._rig = None
            self._rig_key = None
            return
        if self._pixmap.isNull():
            return
        key = (self._clip, self._frame_index, self._pixmap.cacheKey())
        if key == self._rig_key:
            return
        self._rig_key = key
        try:
            self._rig = pet_rig.build(self._pixmap, self._clip or "", self._rig_specs)
        except Exception:
            self._rig = None

    def _start_mix(self, prev: QPixmap) -> None:
        """换帧了：让上一帧再淡出一小段时间，切帧才不是硬跳。

        时长 = `blend ÷ fps`（也就是「本帧间隔的百分之多少用来叠」），
        夹在 20ms–250ms 之间：太短看不见，太长会糊成一团。
        """
        clip = self._clip_obj()
        if clip is None or clip.procedural or clip.blend <= 0.0 or prev.isNull():
            self._mix_from = None
            self._mix = 0.0
            return
        self._mix_from = prev
        self._mix_t = 0.0
        # 下限 50ms：30fps 渲染下至少要能取到 2 个中间值，否则等于没叠
        self._mix_span = min(0.25, max(0.05, clip.blend / max(1.0, clip.fps)))
        self._mix = 0.0

    def _enter_offset(self) -> float:
        """换动作后那一小段「落位」位移（像素，负值=偏上，落回地面用）。

        为什么用位移而不是交叉淡入：两套姿势的轮廓本来就不重合，
        按任何比例混合都会留下双轮廓 —— 用户看到的就是「中间帧边缘发虚、
        有拉伸感」。位移只改位置，画面里始终只有一张图，不可能出重影。
        """
        if not self._enter_on:
            return 0.0
        if self._enter_t >= ENTER_SEC:
            return 0.0
        x = self._enter_t / ENTER_SEC
        # 起始偏上 ENTER_DY，落回 0；两端速度为 0，起步不突兀、落地不撞。
        # 方向选「从上落下」而不是「从下升起」：换姿势观感是身体一沉，
        # 往上顶会读成被弹起来。
        return -ENTER_DY * (1.0 - x * x * (3.0 - 2.0 * x))

    def _render_layers(self) -> tuple[tuple[QPixmap, float], ...]:
        """这一帧要画哪几层、各占多少不透明度。

        换动作时**只有一层**（单一轮廓，不会有重影）；帧间叠化（`_mix`，
        只给低帧率手绘素材用）才可能出两层，那时两层的不透明度加起来是 1。
        """
        if self._mix_from is not None:
            return ((self._pixmap, 1.0), (self._mix_from, 1.0 - self._mix))
        return ((self._pixmap, 1.0),)

    # ------------------------------------------------------------ 渲染循环
    def _tick(self, dt: float = FRAME_DT) -> None:
        self._t += dt
        self._clip_t += dt
        self._action_t += dt

        # 换动作的落位缓冲走完就归零（它只是位移，不涉及轮廓并集）
        if self._enter_on:
            self._enter_t += dt
            if self._enter_t >= ENTER_SEC:
                self._enter_on = False

        # 用户正占着它（说话 / 拖着 / 讲解中）就不自己活动
        busy = self._dragging or not self._life_enabled or self._mode != "idle"
        self._advance_life(self._life.step(dt, self.x(), busy))
        if self._expression and self._t >= self._expression_until:
            # 到点先别急着切：演到一半切回待机，等于把「伸懒腰伸到一半」直接抹掉，
            # 这就是用户说的「切换痕迹」。等到这套素材自己的接缝（帧号绕回 0）再走，
            # 那时它已经回到标准站姿，淡入才真的看不出来。最多多等 EXIT_SEAM_MAX 秒。
            if self._at_seam():
                self._clear_expression()
            else:
                self._exit_wait += dt
                if self._exit_wait > EXIT_SEAM_MAX:
                    self._clear_expression()
        # 手势到点直接收，不等接缝：它的时长本来就是「指一下」的注意力长度，
        # 多留半秒反而像卡住。
        if self._gesture and self._t >= self._gesture_until:
            self._clear_gesture()
        self._sync_clip()  # 状态变了就换帧（趴睡 / 走路 / 待机）

        was_blinking = self._blink
        asleep = self._life.state == pet_life.SLEEPING
        if self._t >= self._blink_until and self._t >= self._next_blink_at and not asleep:
            self._blink_until = self._t + BLINK_SEC
            self._next_blink_at = self._t + random.uniform(*BLINK_GAP)
        self._blink = self._t < self._blink_until

        idx = self._frame_at(self._clip_t)
        if idx != self._frame_index or was_blinking != self._blink:
            prev = self._pixmap
            self._frame_index = idx
            self._refresh_frame()
            self._start_mix(prev)

        if self._mix_from is not None:
            self._mix_t += dt
            if self._mix_t >= self._mix_span:
                self._mix_from = None
                self._mix = 0.0
            else:
                x = self._mix_t / self._mix_span
                self._mix = x * x * (3.0 - 2.0 * x)  # smoothstep
        action_before = self._action
        self._tf = self._compute_transform()
        if self._action != action_before:
            self._apply_mask()  # 动作播完，轮廓还原成静态版
        self.update()

    def _at_seam(self) -> bool:
        """这套素材是不是正好停在「能无缝接回待机」的位置。

        循环素材：帧号回到 0/1（manifest 的 loop_blend 已经把接缝做成相邻帧）。
        单次素材：本来就停在自己的结尾，不用等。
        """
        clip = self._clip_obj()
        if clip is None or not clip.loop:
            return True
        return self._frame_index <= 1

    @staticmethod
    def _expression_clip(name: str) -> str:
        """表情名 -> 实际 clip 名。现在每套表情都有自己的素材段，不用再借帧。"""
        return name

    def play_expression(self, name: str, hold: float | None = None) -> bool:
        """播一张表情 / 特殊姿势，到点自动回待机。返回是否真的切了。

        素材没有这套 clip 时直接返回 False（`lookup()` 会返回 None；
        要是用 `resolve()`，它会退回 idle，就成了「切了但没变化」）。

        `hold` 不传时按帧数和 fps 算：多帧一次性动作（抖耳朵、张望、打盹）
        必须播完整套，手写死的时长和 fps 一改就对不上。
        """
        if self._anim is None:
            return False
        name = ACTION_CLIPS.get(name, name)
        key = self._expression_clip(name)
        clip = self._anim.clip(self._anim.lookup(key) or "")
        if clip is None:
            return False
        if self._life.state == pet_life.SLEEPING:
            return False  # 睡着的时候别做表情，先叫醒再说
        if hold is None or hold <= 0:
            # 一次性动作（manifest 里 loop=false）按真实长度播完，**不加收尾 padding**：
            # 多出来的 0.2 秒会把最后一帧冻在那里（帧号被 clamp 到 n-1），
            # 看起来就是「动作做完了却卡一下才切走」。
            hold = (
                len(clip) / max(1.0, clip.fps)
                if not clip.loop and len(clip) > 1
                else EXPRESSION_HOLD.get(name, 2.0)
            )
        was_pose = self._expression in POSE_CLIPS
        self._expression = name
        # 记下「这套动作该演多久」。**`_expression_until` 现在不代表已开始播** ——
        # 素材是后台解码的，241 帧 WebP 首次要 1–3 秒才就绪，这段时间画面还在播
        # 上一套。真正的计时起点在 `_sync_clip` 里切到这套动作那一刻（见 `_hold_now`）。
        # 以前这里直接从 `self._t` 起算，等于把加载耗时算进播放时长：
        # 实测 10 秒的 look_around 只播到第 156 帧就被切回 idle。
        self._expression_hold = max(0.2, hold)
        self._expression_until = self._t + self._expression_hold
        self._exit_wait = 0.0
        if name in POSE_CLIPS:
            # 蹲下去那一瞬：切姿势同时压扁，读起来才是「坐」而不是「换了一张图」
            self._start_action("squash")
        elif was_pose:
            # 从坐姿切到别的表情：先站起来，别拿坐姿接表情
            self._start_action("stretch")
        self._sync_clip()
        return True

    def _clear_expression(self) -> None:
        if not self._expression:
            return
        was_pose = self._expression in POSE_CLIPS
        self._expression = ""
        self._expression_until = 0.0
        # 动作到点后等接缝的累计时长（见 _tick 里的注释）
        self._exit_wait = 0.0
        if was_pose:
            self._start_action("stretch")  # 坐完站起来，衔接不突兀
        self._sync_clip()

    # ------------------------------------------------------------ 手势（讲解用）
    def play_gesture(self, name: str, hold: float | None = None) -> bool:
        """讲解时插一个手势：指向 / 摊手 / 点头 / 翻页。

        和 `play_expression` 的区别是**优先级**：手势压过「正在说话」，
        所以能一边 talk 循环一边抬手去指；到点自动落回 talk（或待机）。

        素材没有这套 clip 时返回 False，不硬切（`lookup()` 严格查名）。
        `hold` 不传时按素材长度算，但**最多 3.2 秒** —— 这几段素材后面
        都有一截「保持姿势」的静止尾（最长的 2.5 秒），当手势播会像卡住。
        """
        if self._anim is None or not name:
            return False
        clip = self._anim.clip(self._anim.lookup(name) or "")
        if clip is None:
            return False
        if self._life.state == pet_life.SLEEPING:
            return False
        if hold is None or hold <= 0:
            natural = len(clip) / max(1.0, clip.fps) if len(clip) > 1 else 2.0
            hold = min(natural, GESTURE_MAX)
        self._gesture = name
        self._gesture_until = self._t + max(0.3, hold)
        self._on_activity()
        self._sync_clip()
        return True

    def _clear_gesture(self) -> None:
        if not self._gesture:
            return
        self._gesture = ""
        self._gesture_until = 0.0
        self._sync_clip()

    def _advance_life(self, tick: "pet_life.Tick") -> None:
        """把状态机这一帧的产物落到窗口上：挪位置 + 播对应的小动作。"""
        if tick.dx:
            # 46px/s ÷ 30fps ≈ 1.5px，逐帧取整会走成 2px，所以要攒零头
            self._walk_acc += tick.dx
            step = int(self._walk_acc)
            if step:
                self._walk_acc -= step
                self.move(self.x() + step, self.y())

        for ev in tick.events:
            if ev.kind == "wake":
                # 睡醒先伸个懒腰再走动，一睁眼就起步会像被弹起来
                self._start_action("stretch")
                self._frame_index = self._frame_at(self._clip_t)
                self._refresh_frame()
            elif ev.kind == "wander_end":
                self._walk_acc = 0.0
                self.settled.emit(self.x(), self.y())
            elif ev.kind == "action":
                # 先按「有没有这套素材」试播 clip，没有才退回程序化动作。
                # 作息发的是意图（nod = 打盹），这里才决定用 doze 帧还是程序化点头。
                if ev.detail == "mutter":
                    # 自助「自言自语」：直接借 talk 帧，不冒气泡、不算真说话
                    self.play_expression("mutter")
                elif self.play_expression(ev.detail, ev.duration or None):
                    pass
                else:
                    self._start_action(ev.detail)

    def _start_action(self, name: str) -> None:
        """播一个一次性动作（会自动按深度把 mask 向下扫）。"""
        if name not in ACTION_FLOOR:
            return
        self._action = name
        self._action_t = 0.0
        self._apply_mask()

    def _compute_transform(self) -> Transform:
        """当前这一帧的缩放 / 透明度。叠加顺序：基础姿态 → 一次性动作。"""
        tf = Transform()
        parts: list[tuple[float, float]] = []

        if self._dragging:
            parts.append(hover(self._t))
            tf.opacity = 0.96
        elif self._life.state == pet_life.WALKING:
            # 起伏必须跟**帧相位**走（clip_t），不能用全局时钟：用全局时钟的话
            # 每次起步都从随机相位开始，脚落地时身体可能正在往上弹，读起来像踩空。
            parts.append(hop(self._clip_t, hz=WALK_STEP_HZ, amp=0.010))
        elif self._life.state in (pet_life.SLEEPING, pet_life.WAKING):
            parts.append(sleep_breathe(self._t))
            tf.opacity = 0.90
        elif self._mode == "talking":
            # 说话时呼吸减半：口型已经在动，再加满幅呼吸会显得抖
            parts.append(breathe(self._t, amp=0.006))
        else:
            parts.append(breathe(self._t))

        if self._action == "squash":
            sx, sy, done = squash(self._action_t)
            parts.append((sx, sy))
            if done:
                self._action = ""
        elif self._action == "pop":
            sx, sy, done = pop_in(self._action_t)
            parts.append((sx, sy))
            if done:
                self._action = ""
        elif self._action == "stretch":
            sx, sy, done = stretch(self._action_t)
            parts.append((sx, sy))
            if done:
                self._action = ""
        elif self._action == "perk":
            sx, sy, done = perk(self._action_t)
            parts.append((sx, sy))
            if done:
                self._action = ""
        elif self._action == "bounce":
            sx, sy, done = bounce(self._action_t)
            parts.append((sx, sy))
            if done:
                self._action = ""
        elif self._action == "nod":
            sx, sy, done = nod(self._action_t)
            parts.append((sx, sy))
            if done:
                self._action = ""
        elif self._action == "sigh":
            sx, sy, done = sigh(self._action_t)
            parts.append((sx, sy))
            if done:
                self._action = ""

        tf.sx, tf.sy = compose(*parts) if parts else (1.0, 1.0)
        # 硬约束：任何 >1 的缩放都会顶出窗口边界被裁（呆毛/耳朵尖就是这么丢的）。
        # 动作函数本身已经保证 <=1，这里是最后一道保险，防止以后加动作时踩坑。
        tf.sx = min(1.0, tf.sx)
        tf.sy = min(1.0, tf.sy)
        # 换动作那一下的落位位移（2px 级别，只改位置不改形状）
        tf.dy = self._enter_offset()
        return tf

    def play_squash(self) -> None:
        """被点了一下 / 落地时的 Q 弹。"""
        self._start_action("squash")

    def play_pop(self) -> None:
        """登场：从 0.88 弹到 1。"""
        self._start_action("pop")

    def set_life_style(self, style) -> None:
        """人设 → 动作偏置（人设二期）。只影响抽签，不改基准间隔常量。"""
        self._life.set_style(style)

    def set_life_enabled(self, enabled: bool) -> None:
        """讲解期间关掉自主行为。

        讲解时桌宠由布局求解摆到高亮框旁边，它要是自己再走两步，
        就会跟高亮框错位。关掉的瞬间如果正在睡，也一并叫醒，
        免得一开讲就是闭着眼睛的姿势。
        """
        self._life_enabled = bool(enabled)
        if not enabled:
            self._life.wake_now()
            self._action = ""
            self._walk_acc = 0.0
            # 正坐着/打盹时要先站起来：否则开讲后是一张坐姿被拖到锚点上
            # （`set_life_enabled` 原来只叫醒睡着的，管不到姿势）
            self._expression = ""
            self._expression_until = 0.0
            self._sync_clip()  # 正在趴睡/走路/坐着的话，立刻切回站立
            self._apply_mask()
        self._life.touch()

    def _on_activity(self) -> None:
        """用户碰了它：睡意清零，睡着就带着伸懒腰醒过来。"""
        self._life.touch()
        if self._expression in INTERRUPTIBLE:
            # 坐着被摸头还继续瘫着、打盹被点还闭着眼，都像没反应
            self._clear_expression()
        if self._life.wake_now():
            self._start_action("stretch")
            self._sync_clip()  # 从趴睡帧切回站立
            self._frame_index = self._frame_at(self._clip_t)
            self._refresh_frame()

    def _update_life_limits(self) -> None:
        """把可走范围限制在当前这块屏的可用区里（单屏约定，见 §8）。"""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        margin = pet_life.EDGE_MARGIN
        self._life.set_limits(
            geo.left() + margin, geo.right() - self._width - margin + 1
        )

    def showEvent(self, event):
        super().showEvent(event)
        self._update_life_limits()
        self._render_timer.start(FRAME_MS)

    def hideEvent(self, event):
        super().hideEvent(event)
        self._render_timer.stop()

    # ------------------------------------------------------------ 占位形象
    def _placeholder_pixmap(self) -> QPixmap:
        pix = QPixmap(self._width, self._height)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing, True)

        w, h = self._width, self._height
        body = QRect(int(w * 0.08), int(h * 0.24), int(w * 0.84), int(h * 0.70))

        # 触角
        p.setPen(QPen(QColor("#5C7FA8"), max(2, w // 40)))
        p.drawLine(int(w * 0.5), int(h * 0.26), int(w * 0.5), int(h * 0.12))
        p.setBrush(QColor("#FF8A80"))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPoint(int(w * 0.5), int(h * 0.10)), max(3, w // 22), max(3, w // 22))

        # 耳朵
        p.setBrush(QColor("#8FB3D9"))
        p.drawEllipse(QPoint(int(w * 0.26), int(h * 0.27)), int(w * 0.10), int(w * 0.10))
        p.drawEllipse(QPoint(int(w * 0.74), int(h * 0.27)), int(w * 0.10), int(w * 0.10))

        # 身体
        p.setBrush(QColor("#9CBEDD"))
        p.drawEllipse(body)
        # 肚子
        p.setBrush(QColor("#E8F3FB"))
        p.drawEllipse(QRect(int(w * 0.24), int(h * 0.52), int(w * 0.52), int(h * 0.38)))

        # 眼睛
        p.setBrush(QColor("#2B3A4A"))
        eye_y = int(h * 0.46)
        for ex in (int(w * 0.38), int(w * 0.62)):
            if self._blink:
                p.setPen(QPen(QColor("#2B3A4A"), max(2, w // 40)))
                p.drawLine(ex - int(w * 0.06), eye_y, ex + int(w * 0.06), eye_y)
                p.setPen(Qt.NoPen)
            else:
                p.drawEllipse(QPoint(ex, eye_y), int(w * 0.055), int(w * 0.065))
                p.setBrush(QColor("#FFFFFF"))
                p.drawEllipse(
                    QPoint(ex - int(w * 0.018), eye_y - int(h * 0.012)),
                    int(w * 0.018),
                    int(w * 0.018),
                )
                p.setBrush(QColor("#2B3A4A"))

        # 嘴
        p.setBrush(QColor("#FF8A80") if self._mode == "talking" else QColor("#5C7FA8"))
        p.setPen(Qt.NoPen)
        if self._mode == "talking":
            p.drawEllipse(QPoint(int(w * 0.5), int(h * 0.585)), int(w * 0.055), int(h * 0.035))
        else:
            p.drawEllipse(QPoint(int(w * 0.5), int(h * 0.585)), int(w * 0.035), int(h * 0.016))

        # 腮红
        p.setBrush(QColor(255, 170, 170, 110))
        p.drawEllipse(QPoint(int(w * 0.26), int(h * 0.56)), int(w * 0.055), int(h * 0.025))
        p.drawEllipse(QPoint(int(w * 0.74), int(h * 0.56)), int(w * 0.055), int(h * 0.025))
        p.end()
        return pix

    # ------------------------------------------------------------ 掩码
    def _mask_pad_down(self) -> int:
        """当前动作会让画面整体下移多少（逻辑像素），据此把轮廓向下扫。

        压得越深下移越多（squash 12%、stretch 6%、bounce 5.5%、nod 5%）。
        呼吸 0.6%、走路起伏 1%、睡眠呼吸 1% 都在下面那 4px 膨胀的兜底范围内，
        不需要动 mask。
        """
        floor = ACTION_FLOOR.get(self._action)
        if floor is None:
            return 0
        return int(math.ceil((1.0 - floor) * self._height)) + 2

    def _apply_mask(self) -> None:
        """按 alpha 定型：透明处点击穿透，形象上可点。

        动画模式用**所有帧轮廓的并集**，切帧时不需要重算 setMask：
        走路时脚会动，但并集已经把它们全包住了，不会出现「某帧点不到」。

        ⚠ setMask 同时也是**绘制裁剪区**。轮廓是静态的，而 Q 弹会把画面整体
        下移最多 12% 窗高——耳朵尖（轮廓最外沿）会移到轮廓外的空白处，被直接
        剪掉，白底上看起来就是「被白色盖住」。所以动作期间要让轮廓向下扫
        `_mask_pad_down()` 那么多（见 §13.7），动作结束还原。
        """
        pad = self._mask_pad_down()
        key = (
            self._width,
            self._height,
            round(self.devicePixelRatioF(), 2),
            pad,
            self._clip,
        )
        if key == self._applied_mask_key:
            return  # 没变就别反复 setMask（它会触发窗口区域更新）
        try:
            if self._anim is not None:
                region = self._anim_region(pad)
                if region.isEmpty():
                    self.clearMask()
                else:
                    self.setMask(region)
            else:
                self.setMask(QRegion(self._pixmap.mask()))
            self._applied_mask_key = key
        except Exception:
            self.clearMask()

    def _anim_region(self, pad_down: int = 0) -> QRegion:
        dpr = round(self.devicePixelRatioF(), 2)
        geom = (self._width, self._height, dpr)
        if self._mask_key != geom:  # 尺寸/DPR 变了，旧缓存全作废
            self._mask_key = geom
            self._mask_regions.clear()
        cache_key = (self._clip, pad_down)
        cached = self._mask_regions.get(cache_key)
        if cached is not None:
            return cached
        # **按当前这套动作出轮廓**，不用全体并集：趴睡只有半个身子高，
        # 用并集会把站立时的上半身那片空白也算成人物，睡了以后那里点不到桌面。
        #
        # 换动作不做交叉淡入，画面里永远只有当前这一套素材，
        # 所以轮廓也只取它自己（以前要并上「上一套」是因为旧帧还在淡出）。
        mask = self._anim.mask_for(self._clip).scaled(
            self._width, self._height, Qt.IgnoreAspectRatio, Qt.SmoothTransformation
        )
        # 必须走 QPixmap.mask()：QBitmap→QRegion 会退化成整个矩形（实测）
        region = QRegion(QPixmap.fromImage(mask).mask())
        # 向外膨胀。两个原因：呼吸/悬空会把整帧轻微缩小，重采样后边缘 alpha 变低；
        # 而 setMask 用的是**逻辑坐标**，在 150% 缩放下系统要把它映射到物理像素，
        # 会有半像素级错位。膨胀 4px 能同时兜住这两件事。
        dilate = 4 if dpr > 1.0 else 2
        if self._rig is not None:
            # 头肩摆出去的那几像素也要算进轮廓，否则发梢被 setMask 剪掉
            dilate += self._rig.margin
        for dx, dy in ((dilate, 0), (-dilate, 0), (0, dilate), (0, -dilate)):
            region = region.united(region.translated(dx, dy))
        # 动作期间再向下扫：压扁后内容逐像素下移，中间每一档都要盖住，
        # 所以是 1px 步进的累加并集（31 档实测 0.8ms，且结果按 pad 缓存，只算一次）。
        for d in range(1, pad_down + 1):
            region = region.united(region.translated(0, d))
        self._mask_regions[cache_key] = region
        return region

    # ------------------------------------------------------------ 状态
    def set_mode(self, mode: str) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        if mode == "talking":
            # 真说话优先于表情；不主动清掉的话，讲完话那张表情会「接着播」
            self._expression = ""
            self._expression_until = 0.0
        self._on_activity()
        self._sync_clip()  # talking -> talk_idle / listening -> listen_wait，其余交给作息状态决定
        self._frame_index = self._frame_at(0.0)
        self._refresh_frame()
        self.update()

    def set_pet_height(self, height_px: int) -> None:
        self.set_pet_size(int(height_px * 0.78), height_px)

    def set_pet_size(self, width: int, height: int) -> None:
        """布局求解会按比例缩小宠物，位图和掩码必须跟着重建，否则会被裁掉。"""
        width, height = max(40, int(width)), max(50, int(height))
        if (width, height) == (self._width, self._height):
            return
        self._width, self._height = width, height
        self.resize(width, height)
        self._update_life_limits()  # 变窄了，能走到的右边就变了
        # 淡入快照是旧尺寸的位图，留着会被拉伸成糊的；直接丢掉重来
        self._enter_on = False
        self._refresh_frame()
        self._apply_mask()
        self.update()

    def size_hint(self) -> tuple[int, int]:
        return self._width, self._height

    # ------------------------------------------------------------ 绘制
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        tf = self._tf
        if not tf.is_identity():
            # 锚点在窗口底部中心：缩放时脚底钉住、头顶起伏，才像呼吸
            w, h = float(self._width), float(self._height)
            p.translate(w / 2.0, h + tf.dy)
            p.scale(tf.sx, tf.sy)
            p.translate(-w / 2.0, -h)
        # 逐层按 SourceOver 画：底层不透明、上层按比例压上去，就是线性叠化。
        # **不要用 CompositionMode_Plus** —— Qt 的 Plus 不累加 alpha
        # （实测 0.5+0.5 得 191 而不是 255），会把角色画成半透明。
        # 分层身体运动：叠化期间走普通路径（那时只有一帧在动，不值得拆层）
        rig = self._rig
        if rig and self._mix_from is None:
            alpha = max(0.0, min(1.0, tf.opacity))
            for pix, layer_tf in rig.layers_at(self._t):
                p.save()
                p.setTransform(layer_tf, True)  # 叠加在外层呼吸变换之上
                p.setOpacity(alpha)
                p.drawPixmap(0, 0, pix)
                p.restore()
            p.end()
            return

        for pix, k in self._render_layers():
            p.setOpacity(max(0.0, min(1.0, tf.opacity * k)))
            p.drawPixmap(0, 0, pix)

    # ------------------------------------------------------------ 交互
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
            self._drag_offset = self._press_pos - self.frameGeometry().topLeft()
            self._moved = False
            self.setCursor(Qt.ClosedHandCursor)
            self._on_activity()

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            gp = event.globalPosition().toPoint()
            if not self._moved:
                # 死区：按住不动（或手抖几像素）不算拖动，避免误入悬空姿态
                if (gp - self._press_pos).manhattanLength() < DRAG_THRESHOLD:
                    return
                self._moved = True
                self._dragging = True  # 一移动就进入「被拎起来」的姿态
                self._action = ""  # 别和 Q 弹叠加：两个缩放相乘会压得过深
                self._apply_mask()  # 取消 Q 弹 → 轮廓跟着还原
                self._frame_index = self._frame_at(self._clip_t)
                self.dragStarted.emit()
            self.move(gp - self._drag_offset)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setCursor(Qt.OpenHandCursor)
            if self._moved:
                self._dragging = False
                self.play_squash()  # 落地弹一下
                self.dragFinished.emit(self.x(), self.y())
            else:
                now = time.monotonic()
                if now - self._last_click <= DOUBLE_CLICK_SEC:
                    self._last_click = 0.0  # 双击后重置，避免连点三下又被算成双击
                    self.play_squash()
                    self.activated.emit()
                else:
                    self._last_click = now
                    self.play_squash()
                    self.clicked.emit()
        self._drag_offset = None

    def moveEvent(self, event):
        super().moveEvent(event)
        self.moved.emit(self.x(), self.y())

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if any(u.toLocalFile().lower().endswith(".pptx") for u in urls):
            event.acceptProposedAction()
            self.play_squash()  # 「张嘴吃掉」的反馈，光换表情不够明显
            self.set_mode("talking")

    def dragLeaveEvent(self, event):
        self.set_mode("idle")

    def dropEvent(self, event):
        self.set_mode("idle")
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path.lower().endswith(".pptx"):
                self.fileDropped.emit(path)
                event.acceptProposedAction()
                return

    def show_badge(self, text: str) -> None:
        """临时角标：解析进度这类短信息。"""
        self.setToolTip(text)
