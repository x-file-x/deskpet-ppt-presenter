"""PresenterEngine：播放状态机（方案 §6）。

刻意不 import Qt —— 时间推进靠外部 tick(dt_ms)，因此可以脱离 GUI 做确定性单测。
UI 只负责把 tick 从 QTimer 喂进来、把事件画出来。

两条硬规则（方案 §6）：
1. 必须先 MOVING 完再 SPEAKING，禁止边走边说。
2. PAUSED 可从任何状态进入，恢复时回到进入前的状态，不重头播。
"""
from __future__ import annotations

import bisect
import math
from enum import Enum
from typing import Callable

from core.deck_parser import content_shapes
from core.speech_clock import (
    FIRST_CHAR_MS,
    PAUSE_COMMA_MS,
    PAUSE_DASH_MS,
    PAUSE_SENT_MS,
    SpeechClock,
    TextClock,
)
from engine import layout_solver
from engine.layout_solver import Rect

MOVE_MIN_MS = 250
MOVE_MAX_MS = 450

# 避让区的三道过滤（都按舞台客户区像素算）。
# 不加过滤的话，一个全页底图或一条 2px 分隔线就会把所有候选点都判成「压内容」，
# 角色只能被挤到角落甚至出画（§13.46）。
AVOID_MIN_AREA_PX = 420.0  # 比这更小的装饰小件不值得为它腾地方
AVOID_THIN_PX = 8.0        # 细长条：分隔线、边框、强调条，压住不影响阅读
AVOID_BACKGROUND_COVER = 0.60  # 单张图/形状盖住六成版面 -> 当底图，不算禁区

# 打字机的停顿常量已搬到 core/speech_clock.py（加语音后节奏可能由音频驱动，
# 常量跟着时钟走才不会出现「两套节奏各算一遍」）。上面 import 进来只为兼容旧引用。


class State(str, Enum):
    IDLE = "IDLE"
    EATING = "EATING"
    PARSING = "PARSING"
    READY = "READY"
    MOVING = "MOVING"
    SPEAKING = "SPEAKING"
    WAITING = "WAITING"
    PAUSED = "PAUSED"
    DONE = "DONE"
    ERROR = "ERROR"


def _ease_in_out(t: float) -> float:
    return 0.5 * (1 - math.cos(math.pi * min(max(t, 0.0), 1.0)))


class PresenterEngine:
    def __init__(self, settings: dict | None = None, observer: Callable[[str, dict], None] | None = None):
        self._settings = settings or {}
        self._observer = observer
        self.state = State.IDLE
        self.deck: dict | None = None
        self.script: dict | None = None

        self.slide_index = 1
        self.seg_index = 0
        self.current_seg: dict | None = None

        # 几何（全部是舞台客户区像素）
        self.stage_rect = Rect(0, 0, 1280, 720)
        self.display_rect = Rect(0, 0, 1280, 720)
        self.pet_size = (150.0, 200.0)
        self.pet_rect = Rect(0, 0, 150, 200)
        self.bubble_rect: Rect | None = None
        self.layout: dict | None = None

        self._elapsed = 0.0
        self._move_from: Rect | None = None
        self._move_to: Rect | None = None
        self._move_duration = MOVE_MIN_MS
        self._resume_state: State | None = None
        self._speak_done = False
        self._speak_done_at = 0.0
        self._pending_auto = 0.0
        self._revealed = 0
        # 每个字的「该在第几毫秒出现」。按段落算一次就缓存，段落/语速不变就不重算。
        self._reveal_at: list[float] = []
        self._reveal_key: tuple[str, float] | None = None

        self.rate = float(self._settings.get("speech", {}).get("rate_chars_per_sec", 4.5))
        # 节奏时钟：没开语音时是 TextClock（与加语音前逐行一致）；
        # 开语音后由 app 换成 AudioClock，让字跟着声音走（见 core/speech_clock.py）
        self._clock: SpeechClock = TextClock(self.rate)
        self.auto_advance = bool(self._settings.get("speech", {}).get("auto_advance", False))
        self.auto_delay = float(self._settings.get("speech", {}).get("auto_advance_delay_ms", 900))

    # ------------------------------------------------------------ 事件
    def _emit(self, name: str, payload: dict | None = None) -> None:
        if self._observer:
            self._observer(name, payload or {})

    def _enter(self, state: State) -> None:
        self.state = state
        self._elapsed = 0.0
        self._emit("state_changed", {"state": state.value})

    # ------------------------------------------------------------ 装载
    def load(self, deck: dict, script: dict) -> None:
        self.deck = deck
        self.script = script
        self.slide_index = 1
        self.seg_index = 0
        self.current_seg = None
        self._enter(State.READY)
        self._emit_slide()

    def set_stage(self, stage_w: float, stage_h: float, slide_image_px: tuple[int, int] | None = None) -> None:
        """舞台尺寸变化 -> 重算 letterbox 显示区，并重解当前布局。"""
        self.stage_rect = Rect(0, 0, stage_w, stage_h)
        w, h = slide_image_px or (0, 0)
        if w <= 0 or h <= 0:
            if self.deck:
                size = self.deck["slide_size_pt"]
                w, h = int(size["w"] * 2), int(size["h"] * 2)
            else:
                w, h = 16, 9
        scale = min(stage_w / w, stage_h / h)
        disp_w, disp_h = w * scale, h * scale
        self.display_rect = Rect((stage_w - disp_w) / 2, (stage_h - disp_h) / 2, disp_w, disp_h)
        if self.current_seg:
            self._solve_current(preserve_pet=True)
        self._emit("stage_ready", {"display": self.display_rect.as_tuple()})

    def set_auto(self, enabled: bool) -> None:
        """自动播放开关。在 WAITING 里打开时要立刻恢复计时，不然要等下一段才生效。"""
        self.auto_advance = bool(enabled)
        if self.auto_advance and self.state == State.WAITING:
            self.state = State.SPEAKING
            self._speak_done = True
            self._speak_done_at = self._elapsed
            self._emit("state_changed", {"state": self.state.value})

    def place_pet(self, x: float, y: float) -> None:
        """把宠物的「当前坐标」同步成它真实所在的屏幕位置（相对舞台），
        这样开场第一段是从它站的地方走过去，而不是从 (0,0) 瞬移。"""
        self.pet_rect = Rect(x, y, self.pet_size[0], self.pet_size[1])

    def set_pet_size(self, w: float, h: float) -> None:
        self.pet_size = (w, h)
        self.pet_rect = Rect(self.pet_rect.x, self.pet_rect.y, w, h)

    # ------------------------------------------------------------ 查询
    def _slide(self) -> dict | None:
        if not self.deck:
            return None
        for slide in self.deck["slides"]:
            if slide["index"] == self.slide_index:
                return slide
        return None

    def _segments(self) -> list[dict]:
        if not self.script:
            return []
        for slide in self.script.get("slides", []):
            if slide["index"] == self.slide_index:
                return slide.get("segments", [])
        return []

    def segment_total(self) -> int:
        return sum(len(s.get("segments", [])) for s in (self.script or {}).get("slides", []))

    def slide_seg_count(self) -> int:
        return len(self._segments())

    # ------------------------------------------------------------ 坐标
    def _shape_rect(self, shape: dict) -> Rect:
        """pt 坐标 -> 舞台客户区像素。只在这里做一次换算。"""
        slide = self._slide()
        if not slide or not self.deck:
            return Rect(0, 0, 0, 0)
        src = self.deck["slide_size_pt"]
        scale = self.display_rect.w / src["w"] if src["w"] else 1.0
        bbox = shape["bbox_pt"]
        return Rect(
            self.display_rect.x + bbox["x"] * scale,
            self.display_rect.y + bbox["y"] * scale,
            bbox["w"] * scale,
            bbox["h"] * scale,
        )

    def _target_rect(self, seg: dict) -> tuple[Rect, str]:
        slide = self._slide()
        if not slide:
            return self.display_rect, "none"
        anchor = seg.get("anchor")
        if anchor:
            for shape in slide["shapes"]:
                if shape["id"] == anchor:
                    return self._shape_rect(shape), "anchor"
        # 无锚点：以页面中心偏上作为说话对象，宠物原地不动
        center = Rect(
            self.display_rect.cx - self.display_rect.w * 0.18,
            self.display_rect.cy - self.display_rect.h * 0.12,
            self.display_rect.w * 0.36,
            self.display_rect.h * 0.24,
        )
        return center, "none"

    def _avoid_rects(self, anchor: str | None) -> list[Rect]:
        """本页「不许压」的区域：文字、表格、图片、图表、图形块。

        以前只收 `text_shapes()`，于是曲线图、流程图、截图完全不算禁区 ——
        角色会稳稳站在图正中间（用户截图反馈，§13.46）。
        现在收 `content_shapes()`，再用三道过滤排掉底图/分隔线/小图标。
        """
        slide = self._slide()
        if not slide:
            return []
        play = self.display_rect
        out = []
        for shape in content_shapes(slide):
            if anchor and (shape["id"] == anchor or shape["id"].startswith(f"{anchor}_p")):
                continue
            rect = self._shape_rect(shape)
            if rect.area < AVOID_MIN_AREA_PX:
                continue
            if min(rect.w, rect.h) < AVOID_THIN_PX:
                continue  # 分隔线、细边框
            # 底图只对「图形类」生效：整页文本框是真内容，再大也得避
            if shape["type"] in ("picture", "shape") and rect.area >= play.area * AVOID_BACKGROUND_COVER:
                continue
            out.append(rect)
        return out

    # ------------------------------------------------------------ 求解
    def _solve_current(self, preserve_pet: bool = False) -> dict | None:
        if not self.current_seg:
            return None
        target, kind = self._target_rect(self.current_seg)
        if kind == "none":
            # 没有明确指向对象：宠物留在原地讲；但如果原地压着本页文字（换页后很常见），
            # 就得先挪到空位，否则就是「讲的时候挡住要讲的东西」。
            # 宠物此刻可能还在舞台外（桌面上），先收进舞台，再判断是否压到文字
            current = Rect(*self.pet_rect.as_tuple()).clamp_into(self.stage_rect, margin=0)
            avoid = self._avoid_rects(None)
            occluded = sum(current.overlap_area(box) for box in avoid)
            outside = 1.0 - current.overlap_area(self.display_rect) / max(current.area, 1.0)
            # 除了「压着内容」，还有一种要挪：上一页被挤到画面外，这一页有空位了。
            # 不判 outside 的话，角色会一直赖在黑边上不肯回画面（§13.46）。
            if occluded > layout_solver.PET_CLEAR * current.area or outside > layout_solver.PET_CLEAR:
                # 以前这里把「宠物自己」当 target 交给 solve_pet，候选全落在
                # 自己脚边再被夹到角落，看起来像贴着边缘要掉出去（§13.39）。
                # 现在直接搜一块不压内容的空位；画面内没空位就允许站到框外（§13.46）。
                pet, pet_side, degraded = layout_solver.park_pet(
                    self.stage_rect,
                    self.pet_size,
                    avoid,
                    prefer=current,
                    play=self.display_rect,
                )
            else:
                pet, pet_side, degraded = current, "hold", False

            size = layout_solver.estimate_bubble_size(self.current_seg.get("text", ""))
            bubble, bubble_side = layout_solver.solve_bubble(
                pet,
                self.stage_rect.expand_top(layout_solver.BUBBLE_TOP_ALLOWANCE),
                size,
                pet,
                avoid,
                near_pet=degraded,
            )
            layout = {
                "pet": pet,
                "pet_side": pet_side,
                "pet_degraded": degraded,
                "bubble": bubble,
                "bubble_side": bubble_side,
                "tail_point": (min(max(pet.cx, bubble.x), bubble.right), min(max(pet.cy, bubble.y), bubble.bottom)),
                "target": pet,
            }
            self.layout = layout
            self._move_from = current
            self._move_to = pet
            self.bubble_rect = bubble
            self._emit("layout", {
                "pet": pet.as_tuple(),
                "bubble": bubble.as_tuple(),
                "tail": (round(layout["tail_point"][0], 1), round(layout["tail_point"][1], 1)),
                "target": pet.as_tuple(),
                "bubble_side": bubble_side,
                "pet_side": pet_side,
                "degraded": degraded,
                "anchor_kind": "none",
            })
            return layout
        avoid = self._avoid_rects(self.current_seg.get("anchor"))
        layout = layout_solver.solve(
            target,
            self.stage_rect,
            self.pet_size,
            self.current_seg.get("text", ""),
            avoid,
            play=self.display_rect,
        )
        self.layout = layout
        if not preserve_pet:
            self._move_from = Rect(*self.pet_rect.as_tuple())
            self._move_to = layout["pet"]
        self.bubble_rect = layout["bubble"]
        self._emit(
            "layout",
            {
                "pet": layout["pet"].as_tuple(),
                "bubble": layout["bubble"].as_tuple(),
                "tail": (round(layout["tail_point"][0], 1), round(layout["tail_point"][1], 1)),
                "target": layout["target"].as_tuple(),
                "bubble_side": layout["bubble_side"],
                "pet_side": layout["pet_side"],
                "degraded": layout["pet_degraded"],
                "anchor_kind": kind,
            },
        )
        return layout

    # ------------------------------------------------------------ 播放控制
    def start(self) -> None:
        if not self.script or not self.deck:
            return
        self.slide_index = self.deck["slides"][0]["index"]
        self.seg_index = 0
        self._emit_slide()
        self._play_current(force=True)

    def _emit_slide(self) -> None:
        slide = self._slide()
        self._emit(
            "slide_changed",
            {
                "index": self.slide_index,
                "image": (slide or {}).get("image", ""),
                "segments": len(self._segments()),
            },
        )

    def _play_current(self, force: bool = False) -> None:
        segments = self._segments()
        if not segments:
            self._advance_slide(1)
            return
        if self.seg_index >= len(segments):
            self._advance_slide(1)
            return

        seg = segments[self.seg_index]
        self.current_seg = seg
        self._revealed = 0
        self._speak_done = False
        self._pending_auto = 0.0

        layout = self._solve_current()
        start = self._move_from or Rect(*self.pet_rect.as_tuple())
        dist = start.center_distance(layout["pet"]) if layout else 0.0
        if dist > 2:
            self._move_duration = min(MOVE_MAX_MS, MOVE_MIN_MS + dist * 0.35)
            self._enter(State.MOVING)
        else:
            # 无锚点或已在位：不走 MOVING，直接说
            if layout:
                self.pet_rect = layout["pet"]
                self._emit("pet_move_done", {"pet": self.pet_rect.as_tuple()})
            self._enter(State.SPEAKING)
            self._emit("bubble_show", self._bubble_payload())

    def _bubble_payload(self) -> dict:
        rect = self.bubble_rect or Rect(0, 0, 200, 80)
        seg = self.current_seg or {}
        return {
            "text": seg.get("text", ""),
            # 此刻该显示到第几个字。**必须和 text 分开**：text 决定气泡多大，
            # visible 决定里面露多少。早先只给 text，于是「先闪一整句、下一帧
            # 被打字机截成 1 个字、再长回来」，看着像气泡被换掉了（§13.45）。
            "visible": self._partial_text(),
            # 段落类型决定气泡外观（fact 白 / insight 暖+竖条 / extra 蓝+虚线）。
            # 老讲稿可能没有这个字段，落回 fact —— 与升级前画法完全一致。
            "kind": seg.get("kind") or "fact",
            "rect": rect.as_tuple(),
            "anchor": (self.layout or {}).get("tail_point", (rect.cx, rect.bottom)),
            "seed": f"{self.slide_index}-{self.seg_index}",
        }

    def advance(self) -> None:
        """下一段；本页讲完则翻页。"""
        if self.state in (State.IDLE, State.PARSING, State.EATING, State.ERROR):
            return
        segments = self._segments()
        if self.seg_index + 1 < len(segments):
            self.seg_index += 1
            self._play_current()
        else:
            self._advance_slide(1)

    def back(self) -> None:
        """上一段；已在首段则回上一页讲最后一段。"""
        if self.seg_index > 0:
            self.seg_index -= 1
            self._play_current()
            return
        if self.slide_index > 1:
            self._advance_slide(-1, to_last=True)

    def _advance_slide(self, delta: int, to_last: bool = False) -> None:
        if not self.deck:
            return
        indexes = [s["index"] for s in self.deck["slides"]]
        try:
            pos = indexes.index(self.slide_index)
        except ValueError:
            pos = 0
        new_pos = pos + delta
        if new_pos >= len(indexes):
            self._finish()
            return
        if new_pos < 0:
            new_pos = 0
        self.slide_index = indexes[new_pos]
        segments = self._segments()
        self.seg_index = max(0, len(segments) - 1) if to_last and segments else 0
        self._emit_slide()
        if segments:
            self._play_current()
        elif delta > 0:
            self._advance_slide(1)  # 空页自动跳过
        else:
            self._finish()

    def refresh_bubble(self) -> bool:
        """让气泡按「当前段、当前进度」重新显示一次。返回是否真的重发了。

        用途：`say()` 的临时气泡（提示/对话）到期后，如果讲解还在继续，
        不能就这么留一个空档 —— 要么把讲稿文字恢复出来，要么明确收起来。
        `tick` 只在「字数增加」时发 `bubble_text`，气泡一旦被清空/隐藏，
        自己是长不回来的，所以需要这个显式重发（§13.52）。
        """
        if not self.current_seg:
            return False
        if self.state not in (State.SPEAKING, State.MOVING, State.WAITING):
            return False
        self._emit("bubble_show", self._bubble_payload())
        self._emit("bubble_text", {"text": self._partial_text()})
        return True

    def replay(self) -> None:
        """重讲本段（方案 §0 标准 4）。"""
        if self.current_seg:
            self._revealed = 0
            self._speak_done = False
            self._pending_auto = 0.0
            self._enter(State.SPEAKING)
            self._emit("bubble_show", self._bubble_payload())

    def pause(self) -> None:
        if self.state == State.PAUSED:
            return
        if self.state in (State.IDLE, State.DONE, State.ERROR):
            return
        self._resume_state = self.state
        self._enter(State.PAUSED)
        self._emit("bubble_hide", {})

    def resume(self) -> None:
        if self.state != State.PAUSED:
            return
        back = self._resume_state or State.SPEAKING
        self.state = back
        self._emit("state_changed", {"state": back.value})
        if back == State.SPEAKING:
            self._emit("bubble_show", self._bubble_payload())
            self._emit("bubble_text", {"text": self._partial_text()})

    def toggle_pause(self) -> None:
        if self.state == State.PAUSED:
            self.resume()
        else:
            self.pause()

    def toggle(self) -> None:
        """空格：开始 / 暂停 / 继续 / 下一段。"""
        if self.state in (State.IDLE, State.READY, State.DONE):
            self.start()
        elif self.state == State.WAITING:
            self.advance()
        else:
            self.toggle_pause()

    def close(self) -> None:
        self._emit("bubble_hide", {})
        self.current_seg = None
        self.bubble_rect = None
        self.layout = None
        self._enter(State.IDLE)

    def _finish(self) -> None:
        self._emit("bubble_hide", {})
        self._enter(State.DONE)
        self._emit("finished", {})

    def goto_slide(self, index: int) -> None:
        if not self.deck:
            return
        indexes = [s["index"] for s in self.deck["slides"]]
        if index not in indexes:
            return
        self.slide_index = index
        self.seg_index = 0
        self._emit_slide()
        self._play_current()

    # ------------------------------------------------------------ 时间推进
    def tick(self, dt_ms: float) -> None:
        if self.state == State.PAUSED:
            return
        self._elapsed += dt_ms

        if self.state == State.MOVING:
            progress = 1.0 if self._move_duration <= 0 else min(1.0, self._elapsed / self._move_duration)
            if self._move_from and self._move_to:
                ease = _ease_in_out(progress)
                x = self._move_from.x + (self._move_to.x - self._move_from.x) * ease
                y = self._move_from.y + (self._move_to.y - self._move_from.y) * ease
                self.pet_rect = Rect(x, y, self._move_to.w, self._move_to.h)
                self._emit("pet_move", {"pet": self.pet_rect.as_tuple(), "t": progress})
            if progress >= 1.0:
                self.pet_rect = self._move_to or self.pet_rect
                self._enter(State.SPEAKING)
                self._emit("bubble_show", self._bubble_payload())
            return

        if self.state == State.SPEAKING:
            text = (self.current_seg or {}).get("text", "")
            if not self._speak_done:
                schedule = self._reveal_schedule(text)
                # 已经该露出来的字数（含标点后那段停顿造成的「卡住」）
                target_chars = bisect.bisect_right(schedule, self._elapsed)
                if target_chars >= len(text):
                    self._revealed = len(text)
                    self._speak_done = True
                    self._speak_done_at = self._elapsed
                    self._emit("bubble_text", {"text": text, "done": True})
                    if not self.auto_advance:
                        self._enter(State.WAITING)
                elif target_chars > self._revealed:
                    self._revealed = target_chars
                    self._emit("bubble_text", {"text": text[:target_chars], "done": False})
                return

            # 已说完：等待自动推进或用户操作
            if not self.auto_advance:
                if self.state != State.WAITING:
                    self._enter(State.WAITING)
                return
            if self._elapsed - self._speak_done_at >= self.auto_delay:
                if self._at_last_segment() and self._is_last_slide():
                    self._finish()
                else:
                    self.advance()
            return

    def _reveal_schedule(self, text: str) -> list[float]:
        """每个字该出现的时刻（毫秒），由当前节奏时钟算。

        默认时钟（TextClock）就是原来的算法：速率决定基础间隔、标点再加停顿。
        同一段反复算很浪费（tick 每 16ms 就调一次），按 (文本, 时钟) 缓存。
        """
        key = (text, id(self._clock))
        if self._reveal_key == key and self._reveal_at:
            return self._reveal_at

        out = self._clock.schedule(text)
        self._reveal_at = out
        self._reveal_key = key
        return out

    def set_clock(self, clock: SpeechClock) -> None:
        """换节奏时钟（语音模式 / 静音模式）。换完清掉缓存的排期。"""
        self._clock = clock
        self._reveal_key = None
        self._reveal_at = []

    def _partial_text(self) -> str:
        """此刻气泡该显示到哪儿。

        **不是简单的 `text[:_revealed]`**：段落刚起时 `_revealed` 是 0，而打字机
        首字有 150ms 延迟，空档里气泡是个空框 —— 看着就像「上一句被切掉、新的还没来」。
        所以至少先露出第一个字，剩下的再一个字一个字跟上（§13.45）。
        """
        text = (self.current_seg or {}).get("text", "")
        if not text or self._speak_done:
            return text
        return text[: max(1, self._revealed)]

    def _at_last_segment(self) -> bool:
        return self.seg_index >= len(self._segments()) - 1

    def _is_last_slide(self) -> bool:
        if not self.deck:
            return True
        return self.slide_index >= max(s["index"] for s in self.deck["slides"])
