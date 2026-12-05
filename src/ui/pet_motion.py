"""程序化动作层：让桌宠「活」起来，不需要新增素材。

**为什么要这一层**

这批素材的 idle 是 4 帧 / 6fps 的离散缩放，帧间高度差 3px。240px 显示下
那是 1.3px 的**突变台阶**——人眼对台阶比对缓慢位移敏感得多，所以看起来是
「一跳一跳」，而真呼吸是每帧只变 0.1px 的连续曲线（30fps 下）。

参考 dsh-pet-indesktop：它的待机是 24fps 连续 WebM，天然没有台阶。
我们拿不到连续素材，就用程序把「时间 → 变换」连续算出来。

**三个被窗口边界逼出来的约束（改之前先看）**

1. **只往小里缩**。桌宠窗口是按素材轮廓紧贴裁的，任何 > 1 的缩放都会顶到
   窗口上沿 / 两侧被裁掉，头顶缺一块比不做动画更难看。
2. **不做整帧旋转**。230×240 的图转 2° 就外扩 8px，同样被裁。
   悬空感用「缩小 + 上下浮动」表达，不靠倾斜。
3. 全是纯计算（时间 → 缩放 / 透明度），不 import Qt，可脱离 GUI 单测。

**动作清单**（对应参考项目的 idle / click / drag / sleep）

| 函数 | 触发 | 时长 |
|---|---|---|
| `breathe` | 待机常驻 | 3.4s 一轮 |
| `squash` | 点击 / 落地 | 0.34s |
| `hover` | 拖拽悬空 | 常驻 |
| `sleep_breathe` | 闲置 90s | 6s 一轮，更慢更深 |
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Transform:
    """一次绘制用的变换量。锚点是窗口底部中心（脚底）。

    `dy` 是向下的像素位移（正值往下）。换动作时用它做一个 2px 的「落位」，
    代替原来的交叉淡入 —— 混合两套姿势必然出现双轮廓，位移不会有这个问题。
    """

    sx: float = 1.0
    sy: float = 1.0
    opacity: float = 1.0
    dy: float = 0.0

    def is_identity(self) -> bool:
        return self.sx == 1.0 and self.sy == 1.0 and self.opacity == 1.0 and self.dy == 0.0


# ---------------------------------------------------------------- 待机
def breathe(t: float, period: float = 3.4, amp: float = 0.006) -> tuple[float, float]:
    """呼吸。返回 (sx, sy)。

    从「最高」开始往下缩再回来：`(1-cos)/2` 在 t=0 取 0，所以循环接缝处
    速度也是 0，看不出接头。横向只收 40%，才有「胸腔起伏」的体积感，
    等比缩放看起来像整张图被拉扁。

    **amp 别调大**：缩小重采样会让细线（呆毛、鳍耳边缘）的 alpha 衰减，
    实测 4% 缩小能把头顶不透明像素打掉 70%，看起来就是「边缘不见了」。
    0.6% 只掉 8%，肉眼接近无损。
    """
    s = (1.0 - math.cos(2.0 * math.pi * t / max(0.5, period))) / 2.0
    return 1.0 - amp * 0.40 * s, 1.0 - amp * s


def sleep_breathe(t: float) -> tuple[float, float]:
    """睡着时呼吸更慢更深——节奏变了才知道它睡了，不然只是变透明。"""
    return breathe(t, period=5.6, amp=0.010)


# ---------------------------------------------------------------- 互动
def squash(t: float, duration: float = 0.34) -> tuple[float, float, bool]:
    """Q 弹：被点了一下先压扁再弹回。返回 (sx, sy, 是否播完)。

    **横向一律不放大**（sx 恒为 1）。早先给过 1.024 的「果冻变宽」，结果
    呆毛和耳朵的尖端正好在轮廓最外沿，放大 2.4% 就顶出 mask 被切掉一块。
    纯纵向压扁看起来是「被按下去」，一样有反馈，且永远不会缺肉。
    """
    if t >= duration:
        return 1.0, 1.0, True
    p = t / duration
    # p^0.35 让压扁几乎立刻发生，剩下 3/4 时间慢慢回正
    press = 0.12 * math.sin(math.pi * min(1.0, p ** 0.35))
    return 1.0, 1.0 - press, False


def hover(t: float, period: float = 1.6, amp: float = 0.014) -> tuple[float, float]:
    """被拎起来悬空：整体缩小一点 + 缓慢上下浮动。

    缩小是「离镜头远了」的视觉暗示，浮动是「悬着没落地」。
    用它替代倾斜旋转——旋转会把角色转出窗口。

    **只缩 1.5%**：早先缩 4%，重采样把呆毛和鳍耳边缘的 alpha 衰减掉，
    用户按住鼠标时能看到边缘消失。
    """
    s = math.sin(2.0 * math.pi * t / max(0.3, period))
    return 0.985, 0.985 + amp * s


# ---------------------------------------------------------------- 自主行为
def hop(t: float, hz: float = 2.8, amp: float = 0.014) -> tuple[float, float]:
    """走路时的碎步起伏。返回 (sx, sy)。

    没有腿的帧，位移全靠这个「上下颠」读出来：频率 2.8Hz 接近小碎步，
    横向只收 40%，和呼吸同一条曲线族，所以从走到停不会突然变节奏。

    **amp 上限 0.015**：再大就超过 mask 那 4px 膨胀（240 高 × 0.015 = 3.6px），
    脚底会开始被裁。
    """
    s = (1.0 - math.cos(2.0 * math.pi * hz * t)) / 2.0
    return 1.0 - amp * 0.40 * s, 1.0 - amp * s


def stretch(t: float, duration: float = 0.55, start: float = 0.94) -> tuple[float, float, bool]:
    """刚睡醒的伸懒腰：从压低的姿势慢慢站直。返回 (sx, sy, 是否播完)。

    只能「从矮长到 1」，不能超过 1 —— 超过就会顶出窗口（见模块开头三条约束）。
    缓动用 ease-out：前段快、后段慢，像真的把身子展开。
    """
    if t >= duration:
        return 1.0, 1.0, True
    p = max(0.0, t / max(0.01, duration))
    k = 1.0 - (1.0 - p) ** 3
    sy = start + (1.0 - start) * k
    return 1.0, sy, False


def perk(t: float, duration: float = 0.42, amp: float = 0.040) -> tuple[float, float, bool]:
    """待机小动作「抖一下」：快速压一下再弹回。

    比 Q 弹浅（4% vs 12%）、比 Q 弹慢一点，读起来是「听到动静抬头」，
    而不是「被点了一下」。曲线用 sin 单峰，起落都有加速度。
    """
    if t >= duration:
        return 1.0, 1.0, True
    p = t / max(0.01, duration)
    return 1.0, 1.0 - amp * math.sin(math.pi * p), False


def bounce(t: float, duration: float = 0.50, amp: float = 0.055) -> tuple[float, float, bool]:
    """待机小动作「跳一下」：蹲得比 perk 深、回弹更快。

    同样只往下压（不能往上放大），所以视觉上是「蹲一下又起来」——
    有位移感就够了，硬做上跳会把头顶顶出窗口。
    """
    if t >= duration:
        return 1.0, 1.0, True
    p = t / max(0.01, duration)
    if p < 0.35:  # 前 35% 快速下蹲
        k = math.sin(math.pi * 0.5 * (p / 0.35))
    else:  # 后 65% 回弹
        k = math.cos(math.pi * 0.5 * (p - 0.35) / 0.65)
    return 1.0, 1.0 - amp * k, False


def sigh(t: float, duration: float = 1.9, amp: float = 0.030) -> tuple[float, float, bool]:
    """待机小动作「深吸一口气」：平滑地沉下去再回来。

    和 `stretch` 的区别：stretch 是**从 0.94 开始**（睡醒时正好接得上），
    直接拿到待机里播会「啪」地缩 6% 再长起来，像掉帧。
    这个函数两端都落在 1.0，所以从任何姿态进来都不会跳。
    """
    if t >= duration:
        return 1.0, 1.0, True
    p = max(0.0, min(1.0, t / max(0.01, duration)))
    # 前后各 30% 用余弦缓入缓出，中间保持「憋着」的感觉
    k = (1.0 - math.cos(2.0 * math.pi * p)) / 2.0
    return 1.0, 1.0 - amp * k, False


def nod(t: float, duration: float = 1.6, amp: float = 0.048) -> tuple[float, float, bool]:
    """犯困点头：两下浅点头，第二下比第一下轻（快睡着了，抬不起来）。

    用两个高斯鼓包叠出来，而不是 sin 单峰——单峰只能「点一次」，
    而打瞌睡的特征是「点、抬、又点」。两包之间必然回到 1.0，
    所以不会有「点下去就没抬起来」的错觉。
    """
    if t >= duration:
        return 1.0, 1.0, True
    p = max(0.0, min(1.0, t / max(0.01, duration)))
    first = math.exp(-(((p - 0.20) / 0.09) ** 2))
    second = math.exp(-(((p - 0.58) / 0.11) ** 2)) * 0.62
    k = min(1.0, first + second)
    return 1.0, 1.0 - amp * k, False


def pop_in(t: float, duration: float = 0.22) -> tuple[float, float, bool]:
    """从桌面下方「弹」出来（启动 / 讲解结束时用）。只放大到 1 为止。"""
    if t >= duration:
        return 1.0, 1.0, True
    p = t / duration
    k = 1.0 - (1.0 - p) ** 3  # ease-out
    return 0.88 + 0.12 * k, 0.88 + 0.12 * k, False


# ---------------------------------------------------------------- 组合
def compose(*pairs: tuple[float, float]) -> tuple[float, float]:
    """把多个动作的缩放叠起来（呼吸 + Q 弹同时发生）。"""
    sx = sy = 1.0
    for a, b in pairs:
        sx *= a
        sy *= b
    return sx, sy
