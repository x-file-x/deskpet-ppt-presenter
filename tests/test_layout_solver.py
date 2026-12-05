"""LayoutSolver 单测：宠物不压内容、不出舞台、气泡方位合理。"""
from __future__ import annotations

from engine.layout_solver import (
    Rect,
    estimate_bubble_size,
    park_pet,
    solve,
    solve_bubble,
    solve_pet,
)

STAGE = Rect(0, 0, 1280, 720)
PET = (150.0, 200.0)


def test_pet_prefers_below_and_avoids_target():
    target = Rect(200, 200, 400, 120)
    pet, side, degraded = solve_pet(target, STAGE, PET, [])
    assert not degraded
    assert pet.overlap_area(target) == 0
    assert STAGE.contains(pet)
    assert side in ("bottom", "right", "left", "top")


def test_pet_stays_inside_when_target_at_bottom():
    target = Rect(300, 600, 500, 100)  # 贴着底边
    pet, side, degraded = solve_pet(target, STAGE, PET, [])
    assert STAGE.contains(pet)
    assert pet.overlap_area(target) == 0
    assert not degraded


def test_pet_stays_inside_when_target_fills_stage():
    target = Rect(10, 10, 1260, 700)
    pet, side, degraded = solve_pet(target, STAGE, PET, [])
    assert STAGE.contains(pet) or degraded


def test_pet_avoids_other_text_blocks():
    target = Rect(100, 100, 300, 80)
    blocker = Rect(100, 200, 300, 300)  # 正下方有一大块文字
    pet, side, _ = solve_pet(target, STAGE, PET, [blocker])
    assert pet.overlap_area(blocker) == 0
    assert side != "bottom"


def test_bubble_inside_stage_and_off_pet():
    target = Rect(400, 300, 400, 100)
    pet = Rect(500, 420, 150, 200)
    size = estimate_bubble_size("这一页看转化率，Q3 是 2.1%，比 Q2 掉了 0.6 个点。")
    bubble, side = solve_bubble(target, STAGE, size, pet, [])
    assert STAGE.contains(bubble)
    assert bubble.overlap_area(pet) == 0


def test_bubble_side_flips_near_top():
    target = Rect(400, 20, 300, 40)  # 顶部没有空间
    pet = Rect(450, 100, 150, 200)
    size = estimate_bubble_size("短句")
    bubble, side = solve_bubble(target, STAGE, size, pet, [])
    assert STAGE.contains(bubble)
    assert side != "top"


def test_full_solve_returns_complete_layout():
    target = Rect(300, 250, 400, 120)
    result = solve(target, STAGE, PET, "这段话用来测试气泡尺寸估算是否稳定。", [])
    assert set(result) >= {"pet", "bubble", "tail_point", "target", "bubble_side", "pet_degraded"}
    # 宠物必须落在舞台里（或明确标了降级）；气泡允许飘到舞台上方那条带
    assert STAGE.expand_top(64).contains(result["bubble"])
    assert STAGE.contains(result["target"])
    assert STAGE.contains(result["pet"]) or result["pet_degraded"]


def test_bubble_size_grows_with_text():
    small = estimate_bubble_size("短")
    big = estimate_bubble_size("这是一段明显更长的讲解词，用来验证气泡高度会随字数增长而变高。")
    assert big.h >= small.h
    assert big.w >= small.w


def test_tiny_stage_degrades_but_returns_something():
    stage = Rect(0, 0, 320, 180)
    target = Rect(10, 10, 300, 160)
    result = solve(target, stage, (150, 200), "内容", [])
    assert result["pet"].w > 0 and result["bubble"].w > 0


def test_park_pet_finds_clear_spot_instead_of_corner():
    """无锚点时（宠物原地讲）不能把自己当目标解到角落（§13.39）。"""
    avoid = [Rect(0, 0, 1280, 400)]  # 上半页全是字，下半页空
    pet, side, degraded = park_pet(STAGE, PET, avoid, prefer=Rect(600, 100, 150, 200))
    assert pet.overlap_area(avoid[0]) == 0
    assert STAGE.contains(pet)
    assert pet.y > 400  # 落到文字块下方的空白
    assert not degraded


def test_bubble_stays_near_pet_when_degraded():
    """宠物被挤到角落时，气泡不许飘到半个屏幕外（§13.39）。"""
    target = Rect(40, 40, 1200, 620)  # 几乎满页的正文
    avoid = [target]
    result = solve(target, STAGE, (252.0, 285.0), "这是一段很长的讲解词。" * 4, avoid)
    assert result["pet_degraded"]
    pet, bubble = result["pet"], result["bubble"]
    dx = max(0.0, max(bubble.x - pet.right, pet.x - bubble.right))
    dy = max(0.0, max(bubble.y - pet.bottom, pet.y - bubble.bottom))
    assert (dx * dx + dy * dy) ** 0.5 <= 252.0 * 1.5


# ---------------------------------------------------------------- 越界避让（§13.46）
PLAY_43 = Rect(160, 0, 960, 720)  # 4:3 画面居中，左右各 160px 黑边
FULL_43 = Rect(160, 0, 960, 720)


def test_pet_stands_outside_frame_when_page_is_full():
    """整页都是内容 -> 允许站到 PPT 边框外的黑边里，但必须完整可见。"""
    pet, side, degraded = solve_pet(FULL_43, STAGE, PET, [FULL_43], play=PLAY_43)
    assert STAGE.contains(pet), "宠物不能超出舞台，否则会被窗口裁掉"
    assert pet.overlap_area(PLAY_43) == 0, "应该完全站在画面外的黑边里"
    assert pet.overlap_area(FULL_43) == 0
    assert side == "outside"
    assert degraded, "站框外要让上层知道（气泡得跟着人走）"


def test_pet_keeps_inside_frame_when_blank_exists():
    """画面里有干净地方时不许跑出去（优先级：画面内空白 > 框外）。"""
    target = Rect(200, 100, 400, 200)
    blocker = Rect(200, 320, 700, 300)
    pet, side, degraded = solve_pet(target, STAGE, PET, [target, blocker], play=PLAY_43)
    assert pet.overlap_area(PLAY_43) == pet.area, "有空白就该站画面内"
    assert pet.overlap_area(target) == 0
    assert pet.overlap_area(blocker) == 0
    assert not degraded


def test_pet_stays_visible_when_frame_fills_stage():
    """16:9 满屏、整页都是内容：没有框外空间，也不能出舞台。"""
    pet, _side, degraded = solve_pet(STAGE, STAGE, PET, [STAGE], play=STAGE)
    assert STAGE.contains(pet)
    assert degraded


def test_pet_prefers_page_edge_when_everything_is_covered():
    """实在没地方时贴边站，别糊在正中央挡核心内容。"""
    pet, _side, _ = solve_pet(STAGE, STAGE, PET, [STAGE], play=STAGE)
    edge = min(pet.x, pet.y, STAGE.right - pet.right, STAGE.bottom - pet.bottom)
    assert edge <= 40, f"应该贴边，实际离边 {edge:.0f}px"


def test_pet_avoids_picture_area():
    """图片/图表也是禁区：宠物不许压在右半页的曲线上（用户截图那个问题）。"""
    curve = Rect(640, 60, 600, 600)
    pet, _side, degraded = solve_pet(curve, STAGE, PET, [curve])
    assert pet.overlap_area(curve) == 0
    assert not degraded


def test_park_pet_goes_outside_when_page_is_full():
    pet, side, degraded = park_pet(
        STAGE, PET, [FULL_43], prefer=Rect(600, 300, 150, 200), play=PLAY_43
    )
    assert STAGE.contains(pet)
    assert pet.overlap_area(PLAY_43) == 0
    assert side == "outside"
    assert degraded
