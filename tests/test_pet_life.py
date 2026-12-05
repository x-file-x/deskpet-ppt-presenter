"""作息状态机测试：首睡 10 分钟、之后每 30 分钟、睡满 5 分钟醒、溜达不越界。

全是纯逻辑，喂 dt 就行 —— 真要等半小时的话这组测试没法跑（整组约 0.5s）。
"""
from __future__ import annotations

import random

from ui import pet_life
from ui.pet_life import Life


class Sim:
    """按 30fps 推进模拟，记录时间轴，方便断言「第几秒发生什么」。"""

    def __init__(self, seed: int, x: float = 200.0, limits=(-5000, 5000)):
        self.life = Life(random.Random(seed))
        self.life.set_limits(*limits)
        self.x = x
        self.t = 0.0
        self.events: list[pet_life.Event] = []

    def run(self, seconds: float, busy: bool = False, dt: float = 1 / 30) -> "Sim":
        for _ in range(int(round(seconds / dt))):
            tick = self.life.step(dt, self.x, busy)
            self.x += tick.dx
            self.t += dt
            self.events.extend(tick.events)
        return self

    def until(self, pred, limit: float, dt: float = 1 / 30) -> float | None:
        """推进到 pred() 为真，返回发生时刻（秒）；超时返回 None。"""
        end = self.t + limit
        while self.t < end:
            tick = self.life.step(dt, self.x)
            self.x += tick.dx
            self.t += dt
            self.events.extend(tick.events)
            if pred():
                return self.t
        return None

    def kinds(self) -> list[str]:
        return [e.kind for e in self.events]

    def clear(self) -> "Sim":
        self.events.clear()
        return self


# ---------------------------------------------------------------- 入睡节奏
def test_first_sleep_is_after_ten_minutes():
    """开机后不动它，10 分钟才睡（原来 60 秒，用户嫌太急）。"""
    sim = Sim(1)
    at = sim.until(lambda: sim.life.state == pet_life.SLEEPING, limit=pet_life.SLEEP_FIRST + 30)
    assert at is not None, "10 分钟内必须睡着"
    assert abs(at - pet_life.SLEEP_FIRST) < 0.2, f"应该 {pet_life.SLEEP_FIRST}s 睡，实际 {at:.1f}s"
    assert sim.kinds().count("sleep") == 1, "睡着只发一次事件，不能每帧都发"
    assert sim.life.sleep_count == 1


def test_second_sleep_waits_thirty_minutes_after_waking():
    """第二觉要等第一觉睡醒之后 30 分钟，不是 10 分钟。"""
    sim = Sim(2)
    slept_at = sim.until(lambda: sim.life.state == pet_life.SLEEPING, limit=700)
    assert slept_at is not None
    assert sim.life.sleep_threshold == pet_life.SLEEP_REPEAT, "睡过一次就该换成 30 分钟阈值"

    woke_at = sim.until(lambda: sim.life.state == pet_life.WAKING, limit=400)
    assert woke_at is not None

    # 睡意从「伸懒腰结束、真正起身」那一刻开始重新计（waking 里会把 idle_t 清零）
    start = woke_at + pet_life.WAKE_STRETCH

    at = sim.until(lambda: sim.life.state == pet_life.SLEEPING, limit=pet_life.SLEEP_REPEAT + 120)
    assert at is not None, "醒后 30 分钟应该睡第二觉"
    assert abs((at - start) - pet_life.SLEEP_REPEAT) < 1.5, (
        f"第二觉间隔应为 {pet_life.SLEEP_REPEAT}s，实际 {at - start:.1f}s"
    )
    assert sim.life.sleep_count == 2
    assert [e.kind for e in sim.events].count("sleep") == 2


def test_self_wander_does_not_postpone_the_second_sleep():
    """自己溜达不该偷走睡意：否则每抖一次小动作就把 30 分钟往后推十几秒。"""
    sim = Sim(20)
    sim.life.sleep_count = 1  # 已经睡过一次，阈值 30min
    sim.life.idle_t = pet_life.SLEEP_REPEAT - 30.0
    sim.life.next_action_in = 0.2
    remaining = pet_life.SLEEP_REPEAT - sim.life.idle_t  # 还差 30 秒

    at = sim.until(lambda: sim.life.state == pet_life.SLEEPING, limit=120)
    assert at is not None
    assert at < remaining + 12, (
        f"溜达期间睡意应继续累积，实际拖到 {at:.1f}s（应约 {remaining:.0f}s）"
    )


def test_touch_restarts_the_countdown():
    """动了桌宠就重新算：第 9 分钟点一下，不能在第 10 分钟照样睡着。"""
    sim = Sim(3)
    sim.run(pet_life.SLEEP_FIRST - 60.0)
    assert sim.life.state == pet_life.AWAKE

    sim.life.touch()
    sim.run(90.0)
    assert sim.life.state == pet_life.AWAKE, "刚被碰过，早该重新计时了"

    at = sim.until(lambda: sim.life.state == pet_life.SLEEPING, limit=pet_life.SLEEP_FIRST + 30)
    assert at is not None
    assert at >= pet_life.SLEEP_FIRST, "重新计时后仍要静置满 10 分钟"


def test_sleep_threshold_switches_once_per_sleep():
    life = Life(random.Random(4))
    assert life.sleep_threshold == pet_life.SLEEP_FIRST
    life.sleep_count = 1
    assert life.sleep_threshold == pet_life.SLEEP_REPEAT
    life.sleep_count = 9
    assert life.sleep_threshold == pet_life.SLEEP_REPEAT


# ---------------------------------------------------------------- 醒 / 走
def test_wakes_after_five_minutes_then_walks():
    sim = Sim(5)
    slept_at = sim.until(lambda: sim.life.state == pet_life.SLEEPING, limit=700)
    assert slept_at is not None

    woke_at = sim.until(lambda: sim.life.state == pet_life.WAKING, limit=400)
    assert woke_at is not None, "睡了 5 分钟必须自己醒"
    assert abs((woke_at - slept_at) - pet_life.SLEEP_FOR) < 0.2, (
        f"睡眠时长应为 {pet_life.SLEEP_FOR}s，实际 {woke_at - slept_at:.1f}s"
    )
    assert "wake" in sim.kinds()

    walked_at = sim.until(lambda: sim.life.state == pet_life.WALKING, limit=5)
    assert walked_at is not None
    assert walked_at - woke_at >= pet_life.WAKE_STRETCH - 0.1
    assert "wander_start" in sim.kinds()


def test_walking_moves_and_stays_on_screen():
    sim = Sim(6, x=200.0, limits=(100, 300))
    sim.life._start_walk(3)
    assert sim.life.state == pet_life.WALKING

    sim.run(30.0)
    assert 100 <= sim.x <= 300, f"走出屏幕了：x={sim.x:.1f}"

    # 贴着边界时方向必须翻过来，而不是卡住不动
    sim2 = Sim(7, x=100.0, limits=(100, 300))
    sim2.life._start_walk(2)
    sim2.life.dir = -1  # 故意朝墙走
    sim2.run(4.0)
    assert sim2.x > 100, "顶到左边必须掉头往回走"


def test_walk_speed_matches_constant():
    sim = Sim(8, x=0.0, limits=(-5000, 5000))
    sim.life._start_walk(1, (400.0, 400.0))
    sim.run(1.0)
    assert abs(abs(sim.x) - pet_life.WALK_SPEED) < 3, (
        f"1 秒应该走约 {pet_life.WALK_SPEED}px，实际 {abs(sim.x):.1f}"
    )


def test_one_leg_is_at_least_240px():
    """用户嫌「走动距离太短」：单段最短也得 240px，比原来翻三倍。"""
    assert pet_life.WALK_MIN >= 240.0
    life = Life(random.Random(9))
    life._start_leg()
    assert life.remain >= pet_life.WALK_MIN


def test_wander_end_returns_to_awake_without_resetting_sleepiness():
    """走完回待机，但**不清零**睡意：清零的话每挪两步就把入睡时间往后推。"""
    sim = Sim(10)
    sim.life._start_walk(1, (40.0, 40.0))
    end = sim.until(lambda: sim.life.state == pet_life.AWAKE, limit=5)
    assert end is not None
    assert "wander_end" in sim.kinds()
    # 40px ÷ 62px/s ≈ 0.65s，溜达这段时间睡意照常累积
    assert 0.4 < sim.life.idle_t < 1.2, f"溜达期间睡意应继续累积（idle_t={sim.life.idle_t:.2f}）"


# ---------------------------------------------------------------- busy
def test_busy_keeps_it_awake_and_resets_idle_timer():
    sim = Sim(11)
    sim.run(pet_life.SLEEP_FIRST - 30.0)
    assert sim.life.state == pet_life.AWAKE

    sim.clear().run(20.0, busy=True)  # 用户一直在说话/拖动
    assert sim.life.state == pet_life.AWAKE, "忙的时候不许睡着"
    assert "sleep" not in sim.kinds()
    assert sim.life.idle_t == 0.0

    sim.run(pet_life.SLEEP_FIRST - 2.0)
    assert sim.life.state == pet_life.AWAKE


def test_busy_wakes_a_sleeper_immediately():
    sim = Sim(12)
    sim.until(lambda: sim.life.state == pet_life.SLEEPING, limit=700)
    assert sim.life.state == pet_life.SLEEPING

    sim.clear().run(0.2, busy=True)
    assert sim.life.state == pet_life.AWAKE
    assert [e.detail for e in sim.events if e.kind == "wake"] == ["busy"]


def test_busy_stops_a_walker():
    sim = Sim(13)
    sim.life._start_walk(3)
    sim.run(1.0)
    assert sim.life.state == pet_life.WALKING

    sim.clear().run(0.2, busy=True)
    assert sim.life.state == pet_life.AWAKE
    assert "wander_end" in sim.kinds()


# ---------------------------------------------------------------- 小动作
def test_idle_action_fires_and_can_be_a_short_shuffle():
    sim = Sim(14)
    sim.life.idle_t = 20.0  # 已经静了一会儿，允许抖小动作
    sim.life.next_action_in = 0.1

    sim.run(0.3)
    picked = [e.detail for e in sim.events if e.kind in ("action", "wander_start")]
    assert picked, "待机到点应该抖一下"
    assert picked[0] in (*pet_life.IDLE_ACTIONS, "shuffle")


def test_idle_action_pool_has_variety():
    """池子按层分开写：小动作至少 5 种（含自言自语），姿势层有荡秋千/打盹。

    换成 dsh 素材后没有「坐下」这套了，姿势改用「荡秋千」顶上（§13.26）。
    """
    names = {n for n, _ in pet_life.SMALL_POOL}
    assert "mutter" in names
    assert len(names) >= 5
    assert {"swing", "doze"} <= {n for n, _ in pet_life.POSE_POOL}
    assert "turn" in names
    assert "groove" in {n for n, _ in pet_life.PLAY_POOL}


def test_no_idle_action_right_after_interaction():
    """刚被点过 12 秒内不抖小动作，否则点一下会像抽搐。"""
    sim = Sim(15)
    sim.life.touch()
    sim.life.next_action_in = 0.1
    sim.run(0.3)
    assert sim.kinds() == [], "刚交互完不该有小动作"
    assert sim.life.next_action_in > 0, "跳过这次也要重新排下一次"


def test_wake_now_reports_whether_it_was_asleep():
    life = Life(random.Random(16))
    assert life.wake_now() is False
    life.state = pet_life.SLEEPING
    assert life.wake_now() is True
    assert life.state == pet_life.AWAKE


# ---------------------------------------------------------------- 犯困点头
def test_nods_in_the_last_minute_before_sleeping():
    """入睡前 40 秒要点头——没有 drowsy 素材时，这是「困了」的唯一信号。"""
    sim = Sim(30)
    sim.life.next_action_in = 1e9  # 别让别的小动作混进来
    sim.life.idle_t = pet_life.SLEEP_FIRST - pet_life.DROWSY_BEFORE + 1.0

    sim.run(pet_life.DROWSY_BEFORE - 6.0)
    nods = [e for e in sim.events if e.kind == "action" and e.detail == "nod"]
    assert len(nods) >= 3, f"40 秒里应该点好几次头，实际 {len(nods)} 次"
    assert sim.life.state == pet_life.AWAKE, "点头期间还没睡着"


def test_no_nodding_when_still_awake_and_fresh():
    sim = Sim(31)
    sim.life.next_action_in = 1e9
    sim.run(120.0)
    assert not [e for e in sim.events if e.detail == "nod"], "精神的时候不该点头"


def test_first_nod_fires_as_soon_as_it_gets_drowsy():
    """刚进入「困了」的窗口就要先犯一次困，不能干等 3.5~7 秒。"""
    sim = Sim(32)
    sim.life.next_action_in = 1e9
    sim.life.idle_t = pet_life.SLEEP_FIRST - pet_life.DROWSY_BEFORE + 0.5
    sim.run(0.5)
    nods = [e for e in sim.events if e.kind == "action" and e.detail == "nod"]
    assert nods, "进入困区第一帧就该点头"


# ---------------------------------------------------------------- 四层待机动作
def _actions(sim) -> list[str]:
    return [e.detail for e in sim.events if e.kind == "action"]


def test_idle_is_split_into_four_layers():
    """待机不再是「一个池子 26–52 秒抽一次」：四层间隔递进，稀有层不会被频繁层饿死。"""
    assert set(pet_life._LAYERS) == {"micro", "small", "pose", "play"}
    # 2026-11-04 微动作拉到 18–30s（切换太频繁）：单点已不再必然早于小动作，
    # 但**平均间隔**仍要 <= 小动作，否则这一层就失去「垫底」的意义。
    assert sum(pet_life.MICRO_GAP) <= sum(pet_life.SMALL_GAP)
    assert pet_life.SMALL_GAP[1] <= pet_life.POSE_GAP[0]
    assert pet_life.POSE_GAP[1] <= pet_life.PLAY_GAP[0]


def test_micro_action_shows_up_inside_two_minutes():
    """微动作 18–30 秒一次（2026-11-04 从 6–12s 拉长）：两分钟里至少动两次。

    窗口取 120 秒而不是 60：`ACTION_MIN_GAP` 会把「快到期」的层一起顺延，
    单层的标称间隔不等于实际落点，60 秒可能刚好被小动作挤掉一次。
    """
    sim = Sim(40)
    sim.life.idle_t = 30.0  # 已经静了一会儿，不被「刚交互」的冷却挡住
    sim.run(120.0)
    micro = [a for a in _actions(sim) if a in pet_life.MICRO_NAMES]
    assert len(micro) >= 2, f"两分钟里只播了 {micro}"


def test_no_action_repeats_back_to_back():
    """最近几个不进候选：不会连着两次「抖耳朵」。"""
    sim = Sim(41)
    sim.life.idle_t = 20.0
    sim.run(300.0)
    acts = _actions(sim)
    assert len(acts) >= 6, f"5 分钟里只有 {len(acts)} 个动作"
    for a, b in zip(acts, acts[1:]):
        assert a != b, f"连着播了两次 {a}"


def test_missing_assets_are_skipped_not_emitted():
    """素材没到的动作不抽：P1/P2 还没出，抽出来只会空放一次。"""
    sim = Sim(42)
    sim.life.set_available({"idle", "talk", "tail_flick"})
    sim.life.idle_t = 20.0
    sim.run(300.0)
    acts = set(_actions(sim))
    assert acts <= {"tail_flick", "perk", "sigh", "mutter"}, acts
    assert not [
        e for e in sim.events if e.kind == "wander_start" and e.detail == "shuffle"
    ], "shuffle 要走路，素材里没有 walk 就别抽它"


def test_pose_carries_its_duration_and_blocks_other_layers():
    """姿势要停 8–14 秒：时长由作息算好带给窗口，这段时间别的层不能插话。"""
    sim = Sim(43)
    sim.life.idle_t = 60.0
    for name in ("micro", "small", "play"):
        sim.life.timers[name] = 1e9
    sim.life.timers["pose"] = 0.05

    sim.run(0.2)
    poses = [e for e in sim.events if e.detail in pet_life.POSE_NAMES]
    assert len(poses) == 1
    hold = poses[0].duration
    assert pet_life.POSE_HOLD[0] - 1e-6 <= hold <= pet_life.POSE_HOLD[1] + 1e-6

    sim.clear()
    sim.life.timers["micro"] = 0.05  # 强行让微动作到点
    sim.run(hold + pet_life.POSE_COOLDOWN - 1.0)
    assert _actions(sim) == [], "坐着（和刚站起来）的时候不该再抖耳朵"


def test_only_doze_in_the_last_forty_seconds():
    """睡前 40 秒只打盹：不能还在东张西望、坐下。"""
    sim = Sim(44)
    sim.life.idle_t = pet_life.SLEEP_FIRST - pet_life.DROWSY_BEFORE + 1.0
    sim.run(pet_life.DROWSY_BEFORE - 2.0)
    acts = set(_actions(sim))
    assert acts == {"nod"}, acts


def test_touch_cools_down_micro_before_small():
    """被点过 4 秒内连耳朵都不许抖，12 秒内不许播小动作——两层冷却不一样。"""
    sim = Sim(45)
    sim.life.idle_t = 30.0
    sim.life.touch()
    for name in pet_life._LAYERS:
        sim.life.timers[name] = 0.05
    sim.run(3.0)
    assert _actions(sim) == [], "刚点完 3 秒内什么都不该播"

    sim.run(1.5)  # idle_t 到 4.5s：微动作的 4 秒冷却已过
    sim.life.timers["micro"] = 0.05
    sim.life.timers["small"] = 0.05
    sim.run(1.0)  # 小动作还要等到 12s，所以只该有一个
    acts = _actions(sim)
    assert len(acts) == 1 and acts[0] in ("ear_twitch", "tail_flick"), acts


def test_nod_event_is_an_intent_not_a_clip_name():
    """nod 是「打盹」这个意图，播 doze 帧还是程序化点头由窗口按素材决定。"""
    sim = Sim(46)
    sim.life.idle_t = pet_life.SLEEP_FIRST - pet_life.DROWSY_BEFORE + 0.5
    sim.run(0.5)
    nods = [e for e in sim.events if e.detail == "nod"]
    assert nods and nods[0].duration > 0, "事件要带时长，窗口照它播"


# ---------------------------------------------------------------- 循环类动作（第五批）
def test_loop_action_duration_comes_from_cycles():
    """时长按素材算，不写死秒数。

    换成视频素材后每段本身就是完整的「起承转合」（4–5 秒），所以默认只播 1 圈；
    只有老的 2 帧循环（dandelion）才需要多转几圈。
    """
    life = Life(random.Random(50))
    life.set_clip_meta({"turn": (12, 12.0), "groove": (96, 24.0), "mutter": (60, 24.0)})
    assert abs(life._duration("turn") - 1.0) < 1e-6, "360° 只能转一圈"
    assert abs(life._duration("groove") - 4.0) < 1e-6, "视频素材播一遍就够"
    assert abs(life._duration("mutter") - 2.5) < 1e-6


def test_long_clip_is_capped():
    """素材再长也不能让一个动作演十几秒 —— 「抖一下耳朵」会变成「站着不动」。"""
    life = Life(random.Random(52))
    life.set_clip_meta({"mutter": (480, 24.0)})  # 20 秒的素材
    assert life._duration("mutter") == pet_life.MAX_ACTION_SECONDS


def test_loop_action_without_meta_still_has_a_duration():
    """老素材目录 / 测试里没报 meta 时，退回默认秒数，不能返回 0（否则动作一闪而过）。"""
    life = Life(random.Random(51))
    assert life._duration("turn") > 0.2


def test_turn_only_spins_once_per_event():
    """turn 的圈数必须是 1：转两圈像卡带。"""
    assert pet_life.ACTION_CYCLES["turn"] == 1
    # 视频素材（groove 等）不在表里 = 默认 1 圈
    assert pet_life.ACTION_CYCLES.get("groove", 1) == 1
