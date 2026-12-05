"""人设二期：性格 → 动作偏置（ui/pet_style.py）。

卡三件事：
1. 没开人设 / 认不出性格时，行为和以前**逐拍相同**（老用户不该被升级惊到）。
2. 五个预设确实把权重拉向各自的方向（不是写了张表没人读）。
3. 换性格时已排好的倒计时按倍率缩放，立刻能看出区别。
"""
from __future__ import annotations

import random

from ui import pet_style
from ui.pet_life import SMALL_POOL, Life


def _traits(text: str) -> list[str]:
    return [text]


def test_neutral_when_disabled_or_unknown():
    assert pet_style.style_for([], enabled=True) is pet_style.NEUTRAL
    assert pet_style.style_for(["温柔"], enabled=False) is pet_style.NEUTRAL
    assert pet_style.style_for(["暴躁"], enabled=True) is pet_style.NEUTRAL


def test_preset_order_matches_line_packs():
    """台词包先命中「温柔」，动作也必须走温柔 —— 否则一张嘴一个性格。"""
    style = pet_style.style_for(["毒舌", "温柔"])
    assert style.name == "温柔"


def test_presets_point_in_expected_direction():
    gentle = pet_style.style_for(["温柔"])
    lively = pet_style.style_for(["元气"])
    sharp = pet_style.style_for(["毒舌"])
    calm = pet_style.style_for(["沉稳"])
    dizzy = pet_style.style_for(["迷糊"])
    assert gentle.gap_scale > 1.0 and lively.gap_scale < 1.0
    assert sharp.gap_scale > 1.0
    assert lively.weight("cheer") > 1.5 and gentle.weight("cheer") < 1.0
    assert gentle.weight("tea_sip") > 1.5 and lively.weight("tea_sip") < 1.0
    assert sharp.weight("sigh") > 1.5
    assert calm.weight("turn") < 1.0
    assert dizzy.weight("look_around") > 1.5


def test_unknown_action_keeps_weight():
    for style in pet_style.STYLES.values():
        assert style.weight("brand_new_action") == 1.0


def test_neutral_style_is_bit_identical():
    """不设 style 和设 NEUTRAL，跑出来的事件序列必须一样（老用户零感知）。"""
    def run(apply_neutral: bool):
        life = Life(random.Random(7))
        if apply_neutral:
            life.set_style(pet_style.NEUTRAL)
        life.set_available({"idle", "walk", "look_around", "sigh", "cheer", "tea_sip"})
        out = []
        for _ in range(600 * 20):
            tick = life.step(0.05, 400.0)
            out.extend((e.kind, e.detail) for e in tick.events)
        return out

    assert run(False) == run(True)


def test_set_style_scales_pending_timers():
    life = Life(random.Random(3))
    life.timers["small"] = 20.0
    life.set_style(pet_style.style_for(["元气"]))
    assert abs(life.timers["small"] - 14.0) < 1e-6  # 20 × 0.7
    life.set_style(pet_style.style_for(["温柔"]))
    assert abs(life.timers["small"] - 23.0) < 1e-6  # 14 × (1.15 / 0.7)


def test_lively_picks_cheer_more_than_gentle():
    """同一个动作池、同一个种子，性格不同 → 抽到的动作分布不同。"""
    def count(style_name: str, action: str, rounds: int = 400) -> int:
        life = Life(random.Random(11))
        life.set_style(pet_style.style_for([style_name]))
        picks = [life._pick(SMALL_POOL) for _ in range(rounds)]
        return sum(1 for p in picks if p == action)

    assert count("元气", "cheer") > count("温柔", "cheer")
    assert count("温柔", "tea_sip") > count("元气", "tea_sip")
