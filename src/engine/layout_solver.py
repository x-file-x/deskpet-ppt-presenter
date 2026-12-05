"""LayoutSolver：宠物落点 + 气泡方位（方案 §5.2 / §5.3）。

纯函数，不依赖 Qt，方便单测。所有输入输出都是「舞台客户区像素」，
全局坐标只由 UI 层加一次窗口原点 —— 这是全项目唯一允许的坐标换算点。

硬约束（不满足就换候选，而不是扣分了事）：
- 宠物不得压住正在讲的目标（含 12px 安全边）
- 宠物压住其他内容（正文/表格/图片/图表）超过 2% -> 本档淘汰
- 气泡不得压住宠物、不得压住目标超过 15%
优先级：画面内不压内容 > 画面外（黑边）不压内容 > 压得最少。
任何一档都要求宠物矩形完整落在舞台内，保证角色永远完整可见。
全部候选都失败时才降级：宠物退到舞台角落空位，气泡退到遮挡最小的位置。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

PET_SAFE_MARGIN = 12  # 目标外扩形成的禁入区（px）
STAGE_MARGIN = 8
PET_TARGET_GAP = 18  # 必须大于 PET_SAFE_MARGIN，否则候选点必然落进禁入区

PET_MAX_OCCLUSION = 0.12  # 宠物最多压住 12% 的其他文本块
BUBBLE_MAX_TARGET_COVER = 0.15
BUBBLE_MAX_OCCLUSION = 0.25
# 降级（宠物被挤到角落）时，气泡宁可多压一点别的正文，也不能飘到离人半个屏幕：
# 用户对「框和人对不上」的敏感度远高于「框压住一行不讲的字」。
BUBBLE_MAX_OCCLUSION_NEAR = 0.60
BUBBLE_MAX_TARGET_COVER_NEAR = 0.35
BUBBLE_NEAR_FACTOR = 1.4  # 降级时气泡中心离宠物超过「1.4 个身宽」就算脱节
BUBBLE_TOP_ALLOWANCE = 64  # 气泡是独立窗口，可以飘到舞台上方这条带里

SIDE_BONUS = {
    "bottom": 12.0,
    "right": 8.0,
    "left": 6.0,
    "top": 4.0,
    "below_all": 9.0,  # 整块文字下方的空白，密集页最常用
    "above_all": 5.0,
    "outside": 0.0,  # 站到 PPT 画面外的黑边上，不给方位奖励（§13.46）
}

# 「越出 PPT 画面」的代价。给得太小，角色会为了少走两步主动站到框外；
# 给得太大，满页文字的密集页又宁愿糊在字上也不肯出去。
OUTSIDE_WEIGHT = 26.0
# 遮挡 ≤2% 视为「没压住」：bbox 是估算的，卡死在 0 会把合理落点也误杀。
PET_CLEAR = 0.02


@dataclass
class Rect:
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def area(self) -> float:
        return max(0.0, self.w) * max(0.0, self.h)

    def expand(self, d: float) -> "Rect":
        return Rect(self.x - d, self.y - d, self.w + 2 * d, self.h + 2 * d)

    def expand_top(self, px: float) -> "Rect":
        return Rect(self.x, self.y - px, self.w, self.h + px)

    def scaled(self, factor: float) -> "Rect":
        w, h = self.w * factor, self.h * factor
        return Rect(self.cx - w / 2, self.cy - h / 2, w, h)

    def intersect(self, other: "Rect") -> "Rect | None":
        x1, y1 = max(self.x, other.x), max(self.y, other.y)
        x2 = min(self.right, other.right)
        y2 = min(self.bottom, other.bottom)
        if x2 <= x1 or y2 <= y1:
            return None
        return Rect(x1, y1, x2 - x1, y2 - y1)

    def overlap_area(self, other: "Rect") -> float:
        hit = self.intersect(other)
        return hit.area if hit else 0.0

    def contains(self, other: "Rect") -> bool:
        return (
            other.x >= self.x
            and other.y >= self.y
            and other.right <= self.right
            and other.bottom <= self.bottom
        )

    def clamp_into(self, container: "Rect", margin: float = STAGE_MARGIN) -> "Rect":
        inner = container.expand(-margin)
        x = min(max(self.x, inner.x), max(inner.x, inner.right - self.w))
        y = min(max(self.y, inner.y), max(inner.y, inner.bottom - self.h))
        return Rect(x, y, self.w, self.h)

    def center_distance(self, other: "Rect") -> float:
        return math.hypot(self.cx - other.cx, self.cy - other.cy)

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (round(self.x, 1), round(self.y, 1), round(self.w, 1), round(self.h, 1))


def estimate_bubble_size(text: str, max_width: int = 300, font_px: int = 17, padding: int = 14) -> Rect:
    """按字数估气泡尺寸：中文 1 字 ≈ 1em，行高 1.55。"""
    text = text or ""
    usable = max(60.0, max_width - 2 * padding)
    cpl = max(1, int(usable / (font_px * 1.02)))
    lines = max(1, math.ceil(len(text) / cpl))
    width = min(max_width, max(120, int(len(text) * font_px * 1.02) + 2 * padding))
    height = int(lines * font_px * 1.55 + 2 * padding)
    return Rect(0, 0, width, height)


def _pet_candidates(target: Rect, pet_w: float, pet_h: float) -> list[tuple[str, Rect, bool]]:
    """目标四周各三个对齐位（左中右 / 上中下），共 12 个候选。"""
    gap = PET_TARGET_GAP
    xs = [target.x, target.cx - pet_w / 2, target.right - pet_w]
    ys = [target.y, target.cy - pet_h / 2, target.bottom - pet_h]
    out: list[tuple[str, Rect, bool]] = []
    for x in xs:
        out.append(("bottom", Rect(x, target.bottom + gap, pet_w, pet_h), abs(x - (target.cx - pet_w / 2)) < 1))
    for y in ys:
        out.append(("right", Rect(target.right + gap, y, pet_w, pet_h), abs(y - (target.cy - pet_h / 2)) < 1))
        out.append(("left", Rect(target.x - gap - pet_w, y, pet_w, pet_h), abs(y - (target.cy - pet_h / 2)) < 1))
    for x in xs:
        out.append(("top", Rect(x, target.y - gap - pet_h, pet_w, pet_h), abs(x - (target.cx - pet_w / 2)) < 1))
    return out


def _rect_gap(a: Rect, b: Rect) -> float:
    """两个矩形的最短边距；相交/贴住都是 0。"""
    dx = max(0.0, max(a.x - b.right, b.x - a.right))
    dy = max(0.0, max(a.y - b.bottom, b.y - a.bottom))
    return math.hypot(dx, dy)


def _stack_candidates(
    target: Rect, w: float, h: float, avoid: list[Rect]
) -> list[tuple[str, Rect, bool]]:
    """整块文字的上/下空白区。

    满宽正文（bullet 铺满整行）时，贴左右两侧根本塞不下宠物；
    人这时候会站到文字块下面抬头看，所以补这两个候选。
    """
    if not avoid:
        return []
    gap = PET_TARGET_GAP
    bottom = max(b.bottom for b in avoid)
    top = min(b.y for b in avoid)
    return [
        ("below_all", Rect(target.cx - w / 2, bottom + gap, w, h), True),
        ("above_all", Rect(target.cx - w / 2, top - gap - h, w, h), True),
    ]


def _parking_spots(stage: Rect, w: float, h: float) -> list[Rect]:
    """全都不合法时的停车位：四角 + 四边中点。

    只给四角时，密集页四角全是字，宠物只能硬压；补上四边中点后，
    标题与正文之间的空带、两栏之间的空带都可能命中。
    """
    m = STAGE_MARGIN + 8  # 降级停车位离边 16px：贴着边站看起来像要掉出去
    left, right = stage.x + m, stage.right - w - m
    top, bottom = stage.y + m, stage.bottom - h - m
    cx, cy = stage.x + (stage.w - w) / 2, stage.y + (stage.h - h) / 2
    return [
        Rect(right, bottom, w, h),  # 右下（首选）
        Rect(left, bottom, w, h),
        Rect(right, top, w, h),
        Rect(left, top, w, h),
        Rect(cx, bottom, w, h),
        Rect(cx, top, w, h),
        Rect(right, cy, w, h),
        Rect(left, cy, w, h),
    ]


def _scan_spots(stage: Rect, w: float, h: float, cols: int = 7, rows: int = 6) -> list[Rect]:
    """把一个不小于宠物尺寸的矩形铺满整个舞台，含四角/四边停车位。

    网格两端正好吃到 STAGE_MARGIN，因此 **PPT 画面外的黑边也在搜索范围里** ——
    「整页都是内容」时宠物能靠它走到框外（§13.46）。
    """
    out = _parking_spots(stage, w, h)
    span_x = max(0.0, stage.w - 2 * STAGE_MARGIN - w)
    span_y = max(0.0, stage.h - 2 * STAGE_MARGIN - h)
    for i in range(cols):
        for j in range(rows):
            x = stage.x + STAGE_MARGIN + span_x * i / (cols - 1)
            y = stage.y + STAGE_MARGIN + span_y * j / (rows - 1)
            out.append(Rect(x, y, w, h))
    return out


def _score(
    occl: float,
    outside: float,
    dist: float,
    edge: float,
    side: str,
    centered: bool,
    outside_weight: float,
    edge_weight: float = 0.4,
    edge_pull: float = 0.0,
) -> float:
    """`edge` 是离舞台最近边的距离。

    前两档用 `edge_weight` 只做小修正（离边 8px 太贴，24px 刚好，封顶不加分）；
    最后一档换 `edge_pull` 反向拉：既然整页都得压，越靠边越好，别糊在正中央。
    """
    return (
        SIDE_BONUS.get(side, 0.0)
        + (4.0 if centered else 0.0)
        - occl * 140.0
        - outside * outside_weight
        - dist * 0.05
        + min(edge, 24.0) * edge_weight
        - edge * edge_pull
    )


def _evaluate(spot: Rect, stage: Rect, play: Rect, avoid: list[Rect], prefer: Rect | None):
    """返回 (压住内容的面积占比, 落在 PPT 画面外的面积占比, 离 prefer 的距离, 离舞台边的距离)。"""
    area = max(spot.area, 1.0)
    occl = sum(spot.overlap_area(box) for box in avoid) / area
    outside = 1.0 - spot.overlap_area(play) / area
    dist = spot.center_distance(prefer) if prefer else 0.0
    edge = min(spot.x - stage.x, spot.y - stage.y, stage.right - spot.right, stage.bottom - spot.bottom)
    return occl, outside, dist, edge


# 三档退让：(允许出画面, 是否必须零遮挡, 出画面的代价, 是否绝对不许压目标, 贴边权重, 靠边拉力)
#   ① 画面内·零遮挡   ② 画面外·零遮挡   ③ 压得最少（此时「出画面」不罚分，
#   因为用户要求的就是「没空白就站框外」，再罚它就会被逼回去压字；
#   同时放开「不许压目标」——整页就是目标，不放开的话所有候选都被淘汰。
#   第③档用靠边拉力：整页都得压时，站边上比站正中央挡得少）
PET_TIERS = (
    (False, True, OUTSIDE_WEIGHT, True, 0.4, 0.0),
    (True, True, OUTSIDE_WEIGHT, True, 0.4, 0.0),
    (True, False, 0.0, False, 0.0, 0.25),
)


def park_pet(
    stage: Rect,
    pet_size: tuple[float, float],
    avoid: list[Rect] | None = None,
    prefer: Rect | None = None,
    play: Rect | None = None,
) -> tuple[Rect, str, bool]:
    """没有明确指向对象时，给宠物找一块「最不碍事」的地方站着。

    早先这条路由 `solve_pet(pet_rect, ...)` 代劳 —— 把宠物自己当成了要指的
    目标，候选全落在自己脚边，再被 clamp 夹到角落，于是出现「讲着讲着贴到
    右边缘，看着像要掉出去」（§13.39）。

    现在改用「网格 + 停车位」直接搜空位，并按三档退让：
        ① 画面内、不压任何内容（理想）
        ② 画面外（PPT 边框外的黑边）、不压任何内容
        ③ 实在没地方：挑压得最少的（允许跨在画面边上）
    三档都要求矩形**完整落在舞台内**，所以角色不会被窗口裁掉半只（§13.46）。
    """
    avoid = avoid or []
    play = play or stage
    pet_w, pet_h = pet_size

    for allow_outside, must_be_clear, outside_weight, _hard, edge_weight, edge_pull in PET_TIERS:
        for scale in (1.0, 0.9, 0.8):
            w, h = pet_w * scale, pet_h * scale
            best: tuple[float, Rect, float, float] | None = None
            for spot in _scan_spots(stage, w, h):
                if not stage.contains(spot):
                    continue
                occl, outside, dist, edge = _evaluate(spot, stage, play, avoid, prefer)
                if not allow_outside and outside > PET_CLEAR:
                    continue
                if must_be_clear and occl > PET_CLEAR:
                    continue
                # 压内容的权重远大于「离得远」：宁可多走两步，也别挡住字
                score = _score(
                    occl, outside, dist, edge, "hold", False, outside_weight, edge_weight, edge_pull
                )
                if best is None or score > best[0]:
                    best = (score, spot, occl, outside)
            if best:
                spot, occl, outside = best[1], best[2], best[3]
                degraded = occl > PET_MAX_OCCLUSION or outside > 0.5 or scale < 0.999
                return spot, "outside" if outside > 0.5 else "hold", degraded

    w, h = pet_w * 0.8, pet_h * 0.8
    return Rect(stage.x + 8, stage.y + 8, w, h), "corner", True


def _best_pet(
    target: Rect,
    stage: Rect,
    play: Rect,
    pet_size: tuple[float, float],
    avoid: list[Rect],
    forbidden: Rect,
    allow_outside: bool,
    must_be_clear: bool,
    outside_weight: float,
    hard_target: bool,
    edge_weight: float,
    edge_pull: float,
) -> tuple[Rect, str, float, float, float] | None:
    """单档搜索：返回 (矩形, 方位, 遮挡比, 出界比, 缩放)。

    `hard_target=True` 时压住目标就淘汰；最后一档放开它，改为把目标的面积
    算进遮挡比里 —— 否则「整页就是目标」的页面没有任何候选能通过（§13.46）。
    """
    pet_w, pet_h = pet_size
    for scale in (1.0, 0.9, 0.8):
        w, h = pet_w * scale, pet_h * scale
        if w > stage.w - 2 * STAGE_MARGIN or h > stage.h - 2 * STAGE_MARGIN:
            continue
        pool = _pet_candidates(target, w, h) + _stack_candidates(target, w, h, avoid)
        # 前两档铺网格找干净地方；最后一档改用「四角 + 四边中点」：
        # 既然整页都得压，就压在边上，别糊在正中央挡着核心内容（§13.46）。
        spots = _scan_spots(stage, w, h) if hard_target else _parking_spots(stage, w, h)
        pool = pool + [("grid", spot, False) for spot in spots]
        cost_boxes = avoid if hard_target else avoid + [target]
        best: tuple[float, Rect, str, float, float, float] | None = None
        for side, cand, centered in pool:
            if cand.w > stage.w - 2 * STAGE_MARGIN or cand.h > stage.h - 2 * STAGE_MARGIN:
                continue
            placed = cand.clamp_into(stage)  # 夹进舞台 = 保证完整可见
            if hard_target and placed.overlap_area(forbidden) > 0:
                continue  # 压住目标内容，直接淘汰
            occl, outside, dist, edge = _evaluate(placed, stage, play, cost_boxes, target)
            if not allow_outside and outside > PET_CLEAR:
                continue
            if must_be_clear and occl > PET_CLEAR:
                continue
            score = _score(
                occl, outside, dist, edge, side, centered, outside_weight, edge_weight, edge_pull
            )
            if best is None or score > best[0]:
                best = (score, placed, side, occl, outside, scale)
        if best:
            placed, side, occl, outside, scale = best[1], best[2], best[3], best[4], best[5]
            if outside > 0.5:
                side = "outside"  # 实际站在框外，别再用「目标右侧」这种方位名误导日志
            return placed, side, occl, outside, scale
    return None


def solve_pet(
    target: Rect,
    stage: Rect,
    pet_size: tuple[float, float],
    avoid: list[Rect] | None = None,
    play: Rect | None = None,
) -> tuple[Rect, str, bool]:
    """返回 (宠物矩形, 方位名, 是否降级)。

    `play` 是 PPT 画面的实际显示区（letterbox 后的那块）。舞台比画面大时，
    画面外那圈黑边就是「整页都是内容」时的合法站位 —— 但矩形仍夹在舞台里，
    所以永远完整可见（§13.46）。
    """
    avoid = avoid or []
    play = play or stage
    pet_w, pet_h = pet_size
    forbidden = target.expand(PET_SAFE_MARGIN)

    for allow_outside, must_be_clear, outside_weight, hard_target, edge_weight, edge_pull in PET_TIERS:
        hit = _best_pet(
            target,
            stage,
            play,
            (pet_w, pet_h),
            avoid,
            forbidden,
            allow_outside,
            must_be_clear,
            outside_weight,
            hard_target,
            edge_weight,
            edge_pull,
        )
        if hit:
            placed, side, occl, outside, scale = hit
            degraded = occl > PET_MAX_OCCLUSION or outside > PET_CLEAR or scale < 0.999
            return placed, side, degraded

    # 降级：舞台角落停车，选遮挡最小的那个（不压内容优先）
    w, h = pet_w * 0.8, pet_h * 0.8
    best_spot: tuple[float, Rect] | None = None
    for spot in _parking_spots(stage, w, h):
        if not stage.contains(spot):
            continue
        cost = sum(spot.overlap_area(b) for b in avoid) + spot.overlap_area(target) * 2
        if best_spot is None or cost < best_spot[0]:
            best_spot = (cost, spot)
    if best_spot:
        return best_spot[1], "corner", True
    return Rect(stage.x + 8, stage.y + 8, w, h), "corner", True


def solve_bubble(
    target: Rect,
    stage: Rect,
    size: Rect,
    pet: Rect,
    avoid: list[Rect] | None = None,
    near_pet: bool = False,
) -> tuple[Rect, str]:
    """气泡优先贴角色，其次才贴目标。

    早先的顺序相反：target.top 得 10 分、pet_top 只有 6 分，于是气泡经常
    停在目标上方，人却站在下面 —— 用户会觉得「框和人对不上」。
    现在贴角色优先；target.* 仍保留，因为「不压正文」是硬约束，
    压住目标会被直接淘汰，自然落到这几个位置。

    `near_pet=True`：宠物已经被挤到角落（降级）时，气泡必须跟着人走，
    宁可多压一点不讲的正文。不加这个开关，密集页会出现「气泡在页顶、
    人在右下角、相距 880px」的割裂感。
    """
    avoid = avoid or []
    w, h = size.w, size.h
    gap = 10
    near = 30.0 if near_pet else 0.0
    candidates = [
        ("pet_top", Rect(pet.cx - w / 2, pet.y - gap - h, w, h), 14.0 + near),
        ("pet_bottom", Rect(pet.cx - w / 2, pet.bottom + gap, w, h), 8.0 + near),
        ("pet_left", Rect(pet.x - gap - w, pet.cy - h / 2, w, h), 11.0 + near),
        ("pet_right", Rect(pet.right + gap, pet.cy - h / 2, w, h), 11.0 + near),
        ("top", Rect(target.cx - w / 2, target.y - gap - h, w, h), 10.0 if not near_pet else 0.0),
        ("right", Rect(target.right + gap, target.cy - h / 2, w, h), 5.0 if not near_pet else 0.0),
        ("left", Rect(target.x - gap - w, target.cy - h / 2, w, h), 4.0 if not near_pet else 0.0),
        ("bottom", Rect(target.cx - w / 2, target.bottom + gap, w, h), 3.0 if not near_pet else 0.0),
    ]
    max_occl = BUBBLE_MAX_OCCLUSION_NEAR if near_pet else BUBBLE_MAX_OCCLUSION
    max_target = BUBBLE_MAX_TARGET_COVER_NEAR if near_pet else BUBBLE_MAX_TARGET_COVER

    best: tuple[float, Rect, str] | None = None
    fallback: tuple[float, Rect, str] | None = None
    for name, cand, bonus in candidates:
        if w > stage.w - 2 * STAGE_MARGIN or h > stage.h - 2 * STAGE_MARGIN:
            break
        placed = cand.clamp_into(stage)
        if pet.overlap_area(placed) > placed.area * 0.05:
            continue  # 不准盖住宠物的脸
        covered_target = placed.overlap_area(target)
        occluded = sum(placed.overlap_area(box) for box in avoid)
        cost = covered_target / max(placed.area, 1.0) + occluded / max(placed.area, 1.0)

        if covered_target <= max_target * placed.area and occluded <= max_occl * placed.area:
            # 不再按「离目标近」扣分：气泡的首要任务是贴着角色。
            # 之前那个 center_distance*0.02 会让 300px 外的「目标上方」白赚 6 分，
            # 把「贴着角色」的候选压下去——用户看到的就是「框和人对不上」。
            score = bonus - cost * 60
            if best is None or score > best[0]:
                best = (score, placed, name)

        # 记一个「无论如何都能用」的兜底：总遮挡最小
        if fallback is None or cost < fallback[0]:
            fallback = (cost, placed, name)

    if best:
        bubble, side = best[1], best[2]
        if near_pet and _rect_gap(bubble, pet) > pet.w * BUBBLE_NEAR_FACTOR:
            # 密集页最后的保险：四边都超限时，选遮挡最小的那条硬贴上去。
            # 「框飘到页顶、人在角落」比「框压住一行字」更像 bug。
            forced: tuple[float, Rect, str] | None = None
            for name, cand, _bonus in candidates[:4]:
                placed = cand.clamp_into(stage)
                if pet.overlap_area(placed) > placed.area * 0.05:
                    continue
                harm = placed.overlap_area(target) + sum(placed.overlap_area(b) for b in avoid)
                if forced is None or harm < forced[0]:
                    forced = (harm, placed, name)
            if forced:
                return forced[1], forced[2]
        return bubble, side

    # 二阶兜底：在舞台上扫一遍网格，找真正空的地方（密集页很常见：
    # 标题在顶上、正文在中部，只有底下是空的）
    grid = _grid_search(target, stage, size, pet, avoid)
    if grid:
        return grid, "grid"

    if fallback:
        return fallback[1], fallback[2] + "-fallback"

    clamped = Rect(stage.x + 8, stage.y + 8, min(w, stage.w - 16), min(h, stage.h - 16))
    return clamped, "fallback"


def _grid_search(target: Rect, stage: Rect, size: Rect, pet: Rect, avoid: list[Rect]) -> Rect | None:
    cols, rows = 7, 6
    best: tuple[float, Rect] | None = None
    area = max(size.area, 1.0)
    for i in range(cols):
        for j in range(rows):
            x = stage.x + (stage.w - size.w) * i / (cols - 1)
            y = stage.y + (stage.h - size.h) * j / (rows - 1)
            cand = Rect(x, y, size.w, size.h)
            if pet.overlap_area(cand) > area * 0.02:
                continue
            covered = cand.overlap_area(target) + sum(cand.overlap_area(b) for b in avoid)
            cost = covered / area + cand.center_distance(target) * 0.0004
            if best is None or cost < best[0]:
                best = (cost, cand)
    return best[1] if best else None


def solve(
    target: Rect,
    stage: Rect,
    pet_size: tuple[float, float],
    bubble_text: str,
    avoid: list[Rect] | None = None,
    bubble_max_width: int = 300,
    play: Rect | None = None,
) -> dict:
    """一次性求解宠物 + 气泡，返回给 UI 的布局指令。"""
    avoid = avoid or []
    play = play or stage
    pet, side, degraded = solve_pet(target, stage, pet_size, avoid, play=play)
    size = estimate_bubble_size(bubble_text, max_width=bubble_max_width)
    bubble, bubble_side = solve_bubble(
        target,
        stage.expand_top(BUBBLE_TOP_ALLOWANCE),
        size,
        pet,
        avoid,
        near_pet=degraded,
    )

    # 气泡尾巴指向的点：宠物靠近气泡的那一侧
    tail = (min(max(pet.cx, bubble.x), bubble.right), min(max(pet.cy, bubble.y), bubble.bottom))
    return {
        "pet": pet,
        "pet_side": side,
        "pet_degraded": degraded,
        "bubble": bubble,
        "bubble_side": bubble_side,
        "tail_point": tail,
        "target": target,
    }
