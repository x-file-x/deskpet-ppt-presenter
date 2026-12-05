"""程序化动作曲线测试。纯数学，不需要 QApplication。

重点验两件事：
1. 连续 —— 相邻帧的变化必须远小于素材那 3px 台阶，否则又会「一跳一跳」；
2. 不越界 —— 所有缩放 <= 1（Q 弹的横向微宽除外），窗口是按素材轮廓紧贴裁的。
"""
from __future__ import annotations

import pytest

from ui.pet_motion import (
    Transform,
    breathe,
    compose,
    hop,
    hover,
    nod,
    sigh,
    sigh,
    pop_in,
    sleep_breathe,
    squash,
)


# ---------------------------------------------------------------- 呼吸
def test_breathe_never_grows_beyond_frame():
    """只缩小不放大：放大就会顶到窗口上沿，头顶缺一块。"""
    for i in range(300):
        sx, sy = breathe(i * 0.017)
        assert sy <= 1.0 + 1e-9
        assert sx <= 1.0 + 1e-9


def test_breathe_is_smooth_at_30fps():
    """相邻帧高度差远小于素材的 0.56% 台阶。

    这条是这次改动的核心验收：素材 4 帧 @6fps 每步跳 3px（0.56%），
    连续曲线每步应该只有 0.04%。
    """
    prev = None
    for i in range(int(3.4 * 30) + 30):
        _, sy = breathe(i / 30.0)
        if prev is not None:
            step = abs(sy - prev)
            assert step < 0.0015, f"第 {i} 帧跳了 {step:.4f}，又变成台阶了"
        prev = sy


def test_breathe_loop_seam_is_smooth():
    """首尾接缝速度接近 0，循环时才不会「顿一下」。"""
    step = abs(breathe(3.4)[1] - breathe(3.4 - 1 / 30)[1])
    assert step < 0.001


def test_breathe_period_is_stable():
    assert breathe(0.0)[1] == pytest.approx(breathe(3.4)[1], abs=1e-6)


def test_sleep_breathe_is_slower_and_deeper():
    """睡着要比醒着更深，否则只是变透明，看不出睡了。"""
    awake = min(breathe(i / 30.0)[1] for i in range(300))
    asleep = min(sleep_breathe(i / 30.0)[1] for i in range(300))
    assert asleep < awake


def test_breathe_amplitude_is_edge_safe():
    """呼吸最低点不能压太深 —— 缩小重采样会衰减细线 alpha。

    实测：缩 4% 头顶不透明像素 430 -> 128（-70%），缩 1.2% -> 358（-17%）。
    0.6% 只掉 8%，肉眼接近无损。
    """
    low = min(breathe(i / 30.0)[1] for i in range(400))
    assert low >= 0.993, f"呼吸最低点 {low:.4f} 太深，呆毛/耳朵边缘会被采样掉"


# ---------------------------------------------------------------- Q 弹
def test_squash_starts_and_ends_neutral():
    assert squash(0.0)[:2] == pytest.approx((1.0, 1.0))
    sx, sy, done = squash(0.34)
    assert done, "超时后必须报完成，否则动作状态清不掉"
    assert (sx, sy) == (1.0, 1.0)


def test_squash_actually_presses_down():
    """中间必须真的压下去，否则点了跟没点一样。"""
    low = min(squash(i / 100.0)[1] for i in range(35))
    assert low < 0.92


def test_squash_never_widens_too_much():
    """横向最多 1.024 —— 再宽会被窗口两侧切掉，看起来像人被裁了。"""
    peak = max(squash(i / 200.0)[0] for i in range(70))
    assert peak <= 1.025


# ---------------------------------------------------------------- 其他动作
def test_hover_shrinks_and_floats():
    sx, sy = hover(0.0)
    assert sx == 0.985, "悬空只缩 1.5%：缩太多会把边缘细节采样掉"
    assert 0.97 < sy <= 1.0


def test_hover_stays_shallow():
    """悬空缩放必须很浅。缩 4% 实测能把头顶不透明像素打掉 70%。"""
    for i in range(100):
        sx, sy = hover(i / 30.0)
        assert 0.98 <= sx <= 1.0
        assert 0.97 <= sy <= 1.0


def test_pop_in_grows_to_full():
    sx, sy, done = pop_in(0.0)
    assert sx < 0.90
    sx, sy, done = pop_in(0.5)
    assert done and sx == 1.0


def test_compose_multiplies():
    sx, sy = compose((0.9, 0.8), (0.5, 0.5))
    assert sx == pytest.approx(0.45)
    assert sy == pytest.approx(0.40)


def test_transform_identity():
    assert Transform().is_identity()
    assert not Transform(sy=0.99).is_identity()
    assert not Transform(opacity=0.9).is_identity()


# ---------------------------------------------------------------- 犯困点头
def test_nod_never_grows_and_ends():
    sx, sy, done = nod(0.0)
    assert done is False and sx == 1.0 and 0.94 < sy <= 1.0
    for i in range(60):
        sx, sy, _ = nod(i / 30.0)
        assert sx == 1.0
        assert 0.94 <= sy <= 1.0, "点头只往下压，不能顶出窗口"
    assert nod(2.0)[2] is True


def test_nod_dips_twice():
    """「点、抬、又点」：两个鼓包之间必须回到 1.0，否则读起来是压下去不动。"""
    lows = []
    for i in range(160):
        t = i / 100.0
        lows.append(nod(t)[1])
    first = min(lows[10:40])
    between = max(lows[38:52])
    second = min(lows[80:110])
    assert first < 0.99 and second < 0.99, "应该点两下"
    assert between > min(first, second), "两下之间要抬起来"
    assert first <= second + 0.02, "第二下应该更轻（快睡着了）"


def test_hop_never_grows():
    for i in range(40):
        sx, sy = hop(i / 30.0)
        assert 0.98 <= sx <= 1.0 and 0.98 <= sy <= 1.0


def test_sigh_starts_and_ends_at_one():
    """待机里播的动作两端都必须落在 1.0，否则会「啪」地缩一下。"""
    assert sigh(0.0)[1] == 1.0
    assert sigh(5.0) == (1.0, 1.0, True)
    for i in range(120):
        sx, sy, _ = sigh(i / 30.0)
        assert sx == 1.0 and 0.96 <= sy <= 1.0
    assert min(sigh(i / 60.0)[1] for i in range(120)) < 0.975, "要真的沉下去，不能几乎不动"


def test_sigh_starts_and_ends_at_one():
    """待机里播的动作两端都必须落在 1.0，否则会「啪」地缩一下。"""
    assert sigh(0.0)[1] == 1.0
    assert sigh(5.0) == (1.0, 1.0, True)
    for i in range(120):
        sx, sy, _ = sigh(i / 30.0)
        assert sx == 1.0 and 0.96 <= sy <= 1.0
    assert min(sigh(i / 60.0)[1] for i in range(120)) < 0.975, "要真的沉下去，不能几乎不动"
