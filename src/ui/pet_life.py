"""自主行为状态机：待机 → 打瞌睡 → 睡够自己醒 → 起身 → 溜达 → 回到待机。

**为什么单独一层**

参考项目（dsh-pet-indesktop）把动作分成 idle / move / click / drag / random 五类，
其中 `random` 是「待机时随机挑一个小动作」，并规定非待机动作之间要有等待间隔。
我们照这个骨架做，但把它写成**纯逻辑**：喂 dt 和当前位置，吐出「发生了什么」和
「这一帧该挪多少像素」。好处是 60s 睡眠、5min 闹钟、走到屏幕边缘掉头这些
都能在毫秒级单测里跑完，不用真等 6 分钟。

**状态机**

    AWAKE ──(首次 10min / 之后 30min)──> SLEEPING ──(睡满 5min)──> WAKING ──(伸懒腰 0.55s)──> WALKING
      ↑                                                                                       │
      └───────────────────(睡醒后溜达 2~3 段，重新开始攒睡意)────────────────────────────────┘

- `busy=True`（正在说话 / 被拖动 / 讲解中）时：待机计时清零，睡着会被叫醒，走路立刻停。
  这一条是**硬约束**：讲解时桌宠由布局求解摆位，它自己再挪一步就会跟高亮框错位。
- 睡够之后不是直接开始走，中间有 WAKING 的伸懒腰，视觉上才有「刚醒」的过程。

**待机动作分四层**（2026-10-28 改，见 `docs/桌宠动画素材-第四批提示词.md`）：
微动作 18–30s / 小动作 16–32s / 姿势 55–110s / 玩法 150–300s。
四层各走各的倒计时，同帧只播最稀有的那层；刚被点过时小动作静默 12 秒、微动作 4 秒；
长动作（坐/打盹/玩/吃）播完冷场 20 秒。

**四个时长都可以调**：`SLEEP_FIRST`（600s）、`SLEEP_REPEAT`（1800s）、
`SLEEP_FOR`（300s）、`WAKE_STRETCH`。
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

from ui.pet_style import NEUTRAL, Style

# 第一次入睡前的静置时长（秒）。用户要求 10 分钟：刚开机先让它精神一会儿，
# 不然启动几十秒就趴下睡，主人根本还没用上。
SLEEP_FIRST = 600.0
# 之后每一觉的间隔（秒）：睡醒之后要再精神 30 分钟才睡第二觉（用户要求）。
# 睡过一次就把阈值切成这个，越往后越「耐熬」。
SLEEP_REPEAT = 1800.0
# 兼容旧名字：首睡时长
SLEEP_AFTER = SLEEP_FIRST
# 睡多久自己醒（用户要求 5 分钟）
SLEEP_FOR = 300.0
# 醒来先伸懒腰，再决定要不要溜达
WAKE_STRETCH = 0.55

# 走路速度（逻辑像素/秒）。这个数是从新 8 帧素材量出来的，不是拍脑袋：
# 支撑脚在地面线(y=559)上的接触点逐帧是 302→292→268→244→234，
# 也就是每个动画帧后退 17 画布 px；9fps → 153 画布 px/s；
# 乘显示缩放 0.437（窗口高 240 / 画布高 549）≈ 66px/s。
# 比这个快，脚就会在地上打滑；慢太多又会像被拖走。
WALK_SPEED = 66.0
# 一段路的长度（逻辑像素）。原来 70~190 太短：2 秒就走完，看着像原地蹭。
WALK_MIN, WALK_MAX = 240.0, 520.0
# 段与段之间站住歇一会（别太长，否则像卡住）
WALK_PAUSE = (0.6, 1.6)
# 醒来后溜达几段
WANDER_BOUTS = (2, 3)
# 待机动作分四层，各走各的倒计时（2026-10-28，第四批素材到位后改的）。
#
# 原来只有一层（26–52s 抽一个），平均 39 秒画面才动一下，桌面上一眼看过去像贴纸。
# 分层之后：微动作 18–30s 一次，小动作 16–32s，姿势 55–110s，玩法 150–300s。
# 层与层之间不是「同时播」：同帧多层到点只播最稀有的那层，其余顺延。
#
# 2026-11-04：微动作 6–12s → **18–30s**。原来的密度下（实测 300 秒 28 次、
# 平均 10.7 秒一次动作，每次只有 1.5–2.5 秒）用户反馈「切换太频繁、
# 一个动作还没做完就切下一个」。微动作是这层密度的主要来源，故单独拉长；
# 小动作/姿势/玩法三层没动。
MICRO_GAP = (18.0, 30.0)
SMALL_GAP = (16.0, 32.0)
POSE_GAP = (55.0, 110.0)
PLAY_GAP = (150.0, 300.0)
# 兼容旧名字：老的那一层就是现在的「小动作」
IDLE_ACTION_GAP = SMALL_GAP
# 刚被交互过多久内不抖小动作（否则点一下就抽一下）。微动作放宽到 4 秒。
ACTION_ARM_DELAY = 12.0
MICRO_ARM_DELAY = 4.0
# 任意两个动作之间至少隔多久（秒）。演完的时间轴已经挡住了「动作套动作」，
# 但挡不住「一个演完、下一个立刻接上」：某一层的倒计时如果正好在动作期间快要到点，
# 它会在动作结束的那一拍直接触发。实测出现过连续两次只隔 1.5 秒（= 上个动作的时长），
# 观感就是「一个刚完又来一个、没喘气」。开动作时把所有「快到期」的层一起顺延。
ACTION_MIN_GAP = 6.0
# 长动作（坐/打盹/玩/吃）播完静一会儿，别一站起来又坐下
POSE_COOLDOWN = 20.0
# 最近播过的动作不进候选，避免连着两次「抖耳朵」
RECENT_MAX = 3
# 入睡前多久开始「点头打瞌睡」。没有 doze 素材时，这是唯一能看出「困了」的信号：
# 越接近入睡点越频繁，最后一下还没点完就趴下，衔接反而自然。
DROWSY_BEFORE = 40.0
NOD_GAP = (3.5, 7.0)
# 贴着屏幕边留多少余量，别让尾巴鳍顶出可视区
EDGE_MARGIN = 16

AWAKE = "awake"
SLEEPING = "sleeping"
WAKING = "waking"
WALKING = "walking"

# 每层的池子：(动作名, 权重)。权重是**同一层内**抽中的相对概率。
# 素材没到齐的（tail_flick / groom / stretch_body / play / eat）先照样写进来，
# 窗口会把「手上没有这套素材」的名字报给 `set_available()`，没到的自动跳过，
# 到了不用改这里的代码。
MICRO_POOL = (("tail_flick", 1.0), ("perk", 1.0))
SMALL_POOL = (
    ("look_around", 3.0),
    ("turn", 2.0),  # 原地转一圈；给到 2 是因为它是这批最抓眼的
    ("stretch_body", 1.0),
    ("cheer", 1.0),
    ("sigh", 1.0),
    ("mutter", 1.0),
    # 2026-11-05 新到的人设动作（豆包生成，§13.36）。权重按「温柔·爱喝茶看云」排：
    # 张望最贴「有点迷糊」所以最高；喝茶/看云是人设招牌，给到 2.5；托腮思考弱一点。
    ("look_sky", 2.5),      # 抬头看云
    ("tea_sip", 2.5),       # 捧杯喝茶（唯一带道具的动作）
    ("tilt_think", 1.5),    # 托腮歪头
    # 2026-11-07 人设二期补的 4 段（豆包生成，§13.41）。基础权重都给得低，
    # 靠 `pet_style.py` 按性格抬：毒舌抬摇头/抱臂/扶额，元气抬拍手。
    ("head_shake", 1.2),    # 摇头（否定/无奈）
    ("arms_crossed", 1.2),  # 抱臂站着
    ("facepalm", 1.0),      # 扶额（无语）
    ("clap", 1.2),          # 拍手（开心/完成）
)
# 姿势类：dsh 素材里没有「坐下」，用「荡秋千」顶上（同样是换了个身体姿态）。
POSE_POOL = (("swing", 3.0), ("doze", 1.0))
PLAY_POOL = (("groove", 2.0), ("play", 2.0), ("eat", 1.0))
_POOLS = {
    "micro": MICRO_POOL,
    "small": SMALL_POOL,
    "pose": POSE_POOL,
    "play": PLAY_POOL,
}
_GAPS = {
    "micro": MICRO_GAP,
    "small": SMALL_GAP,
    "pose": POSE_GAP,
    "play": PLAY_GAP,
}
_ARM = {
    "micro": MICRO_ARM_DELAY,
    "small": ACTION_ARM_DELAY,
    "pose": ACTION_ARM_DELAY,
    "play": ACTION_ARM_DELAY,
}
# 抽签优先级：稀有的先来。都到点时先播「坐下」，而不是先抖一下耳朵。
_LAYERS = ("play", "pose", "small", "micro")

# 待机动作池（老名字，测试和文档都还在用；= 除微动作外的全部）
IDLE_ACTIONS = tuple(n for n, _ in (*SMALL_POOL, *POSE_POOL))

# 纯程序化动作：不依赖素材，永远可用
PROGRAMMATIC = frozenset(
    {"perk", "hop", "sigh", "shuffle", "nod", "stretch", "squash", "pop", "bounce"}
)
# 每个动作大约演多久（秒）。窗口按 `Event.duration` 播，两边不再各写一份。
# 多帧套的时长 = 帧数 / fps + 一点收尾（和素材文档 §10 的算法一致）。
ACTION_SECONDS = {
    "ear_twitch": 0.4,  # 2 帧 @10fps
    "tail_flick": 0.8,  # 4 帧 @8fps（P1 素材，未到）
    "look_around": 0.5,  # 2 帧 @6fps
    "groom": 1.0,  # 4 帧 @5fps（P1，未到）
    "stretch_body": 1.5,  # 4 帧 @3fps（P1，未到）
    "play": 1.4,  # 7 帧 @6fps（P2，未到）
    "eat": 1.0,  # 4 帧 @5fps（P2，未到）
    "doze": 1.7,  # 3 帧 @2fps
    "mutter": 1.8,  # 借 talk 帧循环
    "hop": 0.8,
    "sigh": 1.4,
    "perk": 0.6,
    "nod": 1.7,
}
# 循环类动作播几圈。时长 = 圈数 × 帧数 ÷ fps，帧数/fps 由窗口启动时报给
# `set_clip_meta()`，所以这里不写死秒数 —— manifest 改 fps 不会对不上。
# turn 只能 1 圈：它是 360° 转一圈，转两圈像卡带；而且 turn_00 与 idle_00 逐像素相同，
# 播完一圈切回待机是接得上的。
# arms_crossed 是「抱臂站着」，素材只有 2.4 秒，1 圈太短（像抖一下），
# 3 圈 7.1 秒才读得出「保持这个姿势」；上限 MAX_ACTION_SECONDS 仍会兜住。
ACTION_CYCLES = {"turn": 1, "arms_crossed": 3}
# 单个动作最长演多久（秒）。素材换成 24fps 视频后，一段动辄 4–5 秒，
# 不加盖会让「抖一下耳朵」演满 5 秒。
#
# 2026-11-04：6.0 -> 12.0。素材改成「整段全导」后每段是完整叙事 241 帧 / 10.04 秒，
# 6 秒会把每段尾巴砍掉 4 秒 —— 这正是用户说的「动作还没做完就切下一个」。
# 12 秒刚好覆盖最长的一段（10.04 秒）+ 余量，同时仍能兜住误入的异常长素材。
MAX_ACTION_SECONDS = 12.0
# 换了姿势要停多久（秒）：太短看不出「换了个姿势」，太长像卡住。
# 素材是一段 4 秒的循环，停在这里的期间它会自己重播。
POSE_HOLD = (8.0, 14.0)
# 姿势层的动作名：这些按 POSE_HOLD 停留，其余按素材实际长度播一遍
POSE_NAMES = frozenset(n for n, _ in POSE_POOL)
# 微动作层的动作名（测试和窗口都用它判断「这是不是抖一下那种小动作」）
MICRO_NAMES = frozenset(n for n, _ in MICRO_POOL)
# 微动作层的动作名（测试和窗口都用它判断「这是不是抖一下那种小动作」）
MICRO_NAMES = frozenset(n for n, _ in MICRO_POOL)
# 播完要冷场的长动作
LONG_ACTIONS = frozenset({"swing", "doze", "play", "eat"})


@dataclass(frozen=True)
class Event:
    """状态机吐出的一次性事件。窗口负责把它变成画面/信号。

    `duration` 是「这个动作该演多久」，由这里算、窗口照着播 ——
    坐下要停多久只在一个地方定义，不会两头写不一样。
    """

    kind: str  # sleep | wake | wander_start | wander_end | action
    detail: str = ""
    duration: float = 0.0


@dataclass
class Tick:
    events: list[Event] = field(default_factory=list)
    dx: float = 0.0


class Life:
    """一只桌宠的作息。不含任何 Qt / 屏幕概念，位置由调用方传进来。"""

    def __init__(self, rng: random.Random | None = None):
        self.rng = rng or random.Random()
        self.state = AWAKE
        self.idle_t = 0.0
        self.state_t = 0.0
        # 已经睡过几次。决定下一个入睡阈值：首睡 10min，之后每觉 30min
        self.sleep_count = 0
        # 走路：方向、还剩多少像素、段间停顿、本轮还剩几段
        self.dir = 1
        self.remain = 0.0
        self.pause = 0.0
        self.bouts_left = 0
        # 性格偏置（ui/pet_style.py）。默认中性 = 行为和以前逐拍相同。
        # 必须在 timers 之前就位：初始化那四个倒计时也要按性格排。
        self.style = NEUTRAL
        # 四层各自的倒计时（秒）。键名见 _LAYERS
        self.timers = {name: self._roll(name) for name in _LAYERS}
        # 正在演的动作要到什么时候（clock 时间轴）。演完之前别的层不插话。
        self.clock = 0.0
        self.action_until = 0.0
        # 最近播过的动作名（不连播）。只在动作真的播了时才记。
        self.recent: list[str] = []
        # 素材目录里实际有哪些 clip。None = 不筛（纯逻辑测试、老素材目录）
        self.available: set[str] | None = None
        # clip 的 (帧数, fps)，由窗口启动时报进来。循环类动作的时长靠它算
        self.clip_meta: dict[str, tuple[int, float]] = {}
        self.next_nod_in = self.rng.uniform(*NOD_GAP)
        self.drowsy = False  # 是否已经进入「困了」的窗口（用来只在进窗时先点一次头）
        # 屏幕可用区间（窗口左上角 x 的上下限），由窗口在显示/缩放时更新
        self.xmin = -10**6
        self.xmax = 10**6

    @property
    def next_action_in(self) -> float:
        """小动作层的倒计时。老名字保留：测试直接改它来催动作。"""
        return self.timers["small"]

    @next_action_in.setter
    def next_action_in(self, value: float) -> None:
        self.timers["small"] = float(value)

    @property
    def sleep_threshold(self) -> float:
        """距离下一次入睡需要静置多久。

        首睡 10 分钟；睡过一次之后放宽到 30 分钟（用户指定）。
        `touch()` 只清 `idle_t`，所以「动了桌宠就重新算」对两种阈值都成立。
        """
        return SLEEP_FIRST if self.sleep_count == 0 else SLEEP_REPEAT

    # ------------------------------------------------------------ 外部接口
    def set_limits(self, xmin: float, xmax: float) -> None:
        self.xmin, self.xmax = float(xmin), float(xmax)
        if self.xmax < self.xmin:
            self.xmax = self.xmin

    def set_available(self, names) -> None:
        """告诉作息「素材目录里实际有哪些动作」。

        素材是一批一批来的（P0 四套已到，P1/P2 还没出）。池子里写全名，
        没到齐的自动跳过，等素材丢进 frames/ 再启动就生效，不用改代码。
        """
        self.available = set(names)

    def set_clip_meta(self, meta: dict[str, tuple[int, float]]) -> None:
        """告诉作息「每套素材几帧、多少 fps」。

        循环类动作（groove / dandelion / turn）的时长 = 圈数 × 帧数 ÷ fps，
        帧数和 fps 只有 manifest 知道，所以由窗口报进来，这里不写死秒数。
        """
        self.clip_meta = dict(meta)

    def set_style(self, style: Style | None) -> None:
        """换性格偏置（人设二期）。

        权重下一拍就生效；**已经排好的倒计时也按倍率缩放**，否则改完性格
        要干等半分钟才看出区别，用户会以为没生效。已经到点（<=0）的不动 ——
        那是「马上要播」，不该被拉远。
        """
        style = style or NEUTRAL
        old = self.style.gap_scale or 1.0
        self.style = style
        ratio = style.gap_scale / old
        if abs(ratio - 1.0) > 1e-6:
            for name in _LAYERS:
                if self.timers[name] > 0:
                    self.timers[name] *= ratio

    def _roll(self, layer: str) -> float:
        """按当前性格排一个该层的间隔（秒）。基准值仍是 _GAPS 里那四个。"""
        return self.rng.uniform(*_GAPS[layer]) * self.style.gap_scale

    def touch(self) -> None:
        """用户动了一下：待机计时清零，睡着就被叫醒。

        只清计时，不改 state —— 叫醒要带伸懒腰动作，交给 `step` 里统一处理，
        免得「点一下」和「睡够自己醒」两条路走出两种表现。
        """
        self.idle_t = 0.0

    def wake_now(self) -> bool:
        """立刻醒（返回是否本来在睡）。"""
        if self.state in (SLEEPING, WAKING):
            self.state = AWAKE
            self.state_t = 0.0
            self.idle_t = 0.0
            return True
        return False

    def step(self, dt: float, x: float, busy: bool = False) -> Tick:
        """推进 dt 秒。`x` 是窗口当前左上角横坐标，`busy` 表示用户正占着它。"""
        dt = max(0.0, float(dt))
        self.clock += dt
        out = Tick()

        if busy:
            # 用户在用：睡着/走着的立刻收住。动作由窗口那边叠，不在这里发事件
            if self.state in (SLEEPING, WAKING):
                self.state = AWAKE
                self.state_t = 0.0
                out.events.append(Event("wake", "busy"))
            elif self.state == WALKING:
                self.state = AWAKE
                self.state_t = 0.0
                self.bouts_left = 0
                out.events.append(Event("wander_end", "busy"))
            self.idle_t = 0.0
            return out

        getattr(self, f"_step_{self.state}")(dt, x, out)
        return out

    # ------------------------------------------------------------ 各状态
    def _step_awake(self, dt: float, x: float, out: Tick) -> None:
        self.idle_t += dt

        if self.sleep_threshold - self.idle_t <= DROWSY_BEFORE:
            # 睡前 40 秒只打盹：小动作 / 姿势 / 玩法全停，不然「困了」这件事看不出来
            self._tick_nod(dt, out)
        else:
            self.drowsy = False
            self.next_nod_in = self.rng.uniform(*NOD_GAP)
            # 上一个动作还在演：只攒睡意，别的层别插话（坐下时抖耳朵会像抽搐）
            if self.clock >= self.action_until:
                self._tick_layers(dt, out)

        if self.idle_t >= self.sleep_threshold:
            self.state = SLEEPING
            self.state_t = 0.0
            self.sleep_count += 1  # 睡过一次，下次阈值拉长到 30min
            out.events.append(Event("sleep"))

    def _tick_nod(self, dt: float, out: Tick) -> None:
        """犯困点头。有 doze 素材时窗口会播它，没有就退回程序化点头。"""
        if not self.drowsy:
            # 刚进入困区就先来一下：否则要等 3.5~7 秒才第一次犯困，
            # 用户会觉得「怎么还没反应」。
            # **但上一个动作还在演时不能插**：实测 10 秒的 turn 演到一半，
            # 困区一到就点头，两次动作只隔 0.2 秒 —— 看起来就是抽了一下，
            # 正是用户说的「一个动作没做完就切下一个」。
            self.drowsy = True
            self.next_nod_in = self.rng.uniform(*NOD_GAP)
            if self.clock >= self.action_until:
                self._fire("nod", out)
            return
        self.next_nod_in -= dt
        if self.next_nod_in > 0 or self.clock < self.action_until:
            return
        self.next_nod_in = self.rng.uniform(*NOD_GAP)
        self._fire("nod", out)

    def _tick_layers(self, dt: float, out: Tick) -> None:
        """四层各走各的倒计时；同帧多层到点只播最稀有的那个。"""
        for name in _LAYERS:
            self.timers[name] -= dt
        for name in _LAYERS:
            if self.timers[name] > 0:
                continue
            self.timers[name] = self._roll(name)
            if self.idle_t < _ARM[name]:
                continue  # 刚被点过：这次跳过，等下一轮
            pick = self._pick(_POOLS[name])
            if pick is None:
                continue
            self._fire(pick, out)
            # 同一时刻只播一个：其它层这一轮也顺延，免得下一帧立刻又冒一个。
            # 顺延条件用 ACTION_MIN_GAP 而不是「已经到点」：动作演到一半时
            # 另一层的倒计时可能只剩 0.1 秒，原本会在动作结束那一拍立刻触发，
            # 于是两个动作只隔了一个动作的时长 —— 用户读成「连着切」。
            for other in _LAYERS:
                if other != name and self.timers[other] < ACTION_MIN_GAP:
                    self.timers[other] = self._roll(other)
            return

    def _pick(self, pool) -> str | None:
        """按权重抽一个，最近播过的不进候选。池子抽空时返回 None。"""
        # 性格只乘「同一层内」的相对权重：元气抬 cheer、毒舌抬 sigh，
        # 不需要为每种性格各写一份池子，也就不会漏掉后来加的动作。
        cand = [(n, w * self.style.weight(n)) for n, w in pool if w > 0 and self._has(n)]
        cand = [(n, w) for n, w in cand if w > 0]
        if not cand:
            return None
        # 只比「这一层自己」最近播过什么：跨层比会把上一个动作记成别层的名字，
        # 结果这一层照样连抽两次同一个（实测：tail_flick 会连着来）。
        names = {n for n, _ in cand}
        same = [n for n in self.recent if n in names]
        # 池子不足 RECENT_MAX 个时只排最近几个，否则会「永远抽不出东西」
        keep = min(RECENT_MAX, len(cand) - 1)
        banned = set(same[-keep:]) if keep > 0 else set()
        use = [(n, w) for n, w in cand if n not in banned] or cand
        total = sum(w for _, w in use)
        r = self.rng.uniform(0.0, total)
        acc = 0.0
        for n, w in use:
            acc += w
            if r <= acc:
                return n
        return use[-1][0]

    def _has(self, name: str) -> bool:
        if self.available is None:
            return True
        if name == "shuffle":
            # 没人能原地「挪两步」：没有 walk 帧就别抽它，否则位置动了、画面没动
            return "walk" in self.available
        if name in PROGRAMMATIC:
            return True
        return name in self.available

    def _fire(self, name: str, out: Tick) -> None:
        """真的播一个动作：发事件、占住时间轴、记进「不连播」名单。"""
        dur = self._duration(name)
        if name == "shuffle":
            self._start_walk(1, (50.0, 90.0))
            out.events.append(Event("wander_start", "shuffle", dur))
        else:
            out.events.append(Event("action", name, dur))
        cooldown = POSE_COOLDOWN if name in LONG_ACTIONS else 0.0
        self.action_until = self.clock + dur + cooldown
        self.recent = (self.recent + [name])[-RECENT_MAX:]

    def _duration(self, name: str) -> float:
        meta = self.clip_meta.get(name)
        natural = None
        if meta:
            # 素材实际长度就是最自然的时长：播完一遍正好回到首帧
            frames, fps = meta
            cycles = ACTION_CYCLES.get(name, 1)
            natural = min(MAX_ACTION_SECONDS, frames * float(cycles) / max(1.0, float(fps)))
        if name in POSE_NAMES:
            hold = self.rng.uniform(*POSE_HOLD)
            # 素材比「姿势停留」还长时必须跟着拉长，否则动作播一半就被切走。
            # 2026-11-04：素材从「截 4 秒」改成「整段 10 秒」，swing/groove
            # 都会超出 POSE_HOLD 的 8–14 秒区间下沿。
            return max(hold, natural) if natural else hold
        if natural is not None:
            return natural
        cycles = ACTION_CYCLES.get(name)
        if cycles:
            return 2.0 * float(cycles)
        return ACTION_SECONDS.get(name, 0.8)

    def _step_sleeping(self, dt: float, x: float, out: Tick) -> None:
        self.state_t += dt
        if self.state_t >= SLEEP_FOR:
            self.state = WAKING
            self.state_t = 0.0
            out.events.append(Event("wake", "timer"))

    def _step_waking(self, dt: float, x: float, out: Tick) -> None:
        self.state_t += dt
        if self.state_t < WAKE_STRETCH:
            return
        self.idle_t = 0.0  # 睡醒是新的开始，重新攒睡意
        self._start_walk(self.rng.randint(*WANDER_BOUTS))
        out.events.append(Event("wander_start", "wake"))

    def _step_walking(self, dt: float, x: float, out: Tick) -> None:
        # 自己溜达也算「没被打扰」，睡意继续攒。
        # 不计的话：待机时每抖一次小动作（shuffle）就偷走几秒，
        # 实测首睡从 600s 变成 603s、第二觉偏 13s，节奏就不准了。
        self.idle_t += dt
        if self.pause > 0:
            self.pause -= dt
            return

        # 贴边就掉头，而不是卡住：卡住会像「撞墙不动」
        if x <= self.xmin:
            self.dir = 1
        elif x >= self.xmax:
            self.dir = -1

        want = self.dir * WALK_SPEED * dt
        # 别越过段尾，也别越出屏幕
        if self.dir > 0:
            want = min(want, self.remain, self.xmax - x)
        else:
            want = max(want, -self.remain, self.xmin - x)
        if want * self.dir <= 1e-9:  # 顶到边/走完了，本帧不动
            want = 0.0
        out.dx = want
        self.remain -= abs(want)

        if self.remain <= 1e-6:
            if self.bouts_left > 1:
                self.bouts_left -= 1
                self.pause = self.rng.uniform(*WALK_PAUSE)
                self._start_leg()
            else:
                self.bouts_left = 0
                self.state = AWAKE
                self.state_t = 0.0
                # **不重置 idle_t**：待机中自己挪两步不该把 60 秒睡意清零，
                # 否则「溜达一下」会把入睡时间拖到 110 秒。
                out.events.append(Event("wander_end"))

    # ------------------------------------------------------------ 内部
    def _start_walk(self, bouts: int, dist: tuple[float, float] | None = None) -> None:
        self.state = WALKING
        self.state_t = 0.0
        self.bouts_left = max(1, int(bouts))
        self.pause = 0.0
        self._start_leg(dist)

    def _start_leg(self, dist: tuple[float, float] | None = None) -> None:
        lo, hi = dist or (WALK_MIN, WALK_MAX)
        self.remain = self.rng.uniform(lo, hi)
        # 一半概率接着往同一方向走，看起来是「继续溜达」而不是「原地折返」
        if self.rng.random() < 0.5:
            self.dir = -self.dir
