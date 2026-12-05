"""性格 → 动作偏置（人设二期，2026-11-07）。

**为什么单独一层**

人设现在只管**语气**（`core/persona.py`：讲稿怎么写、点一下说什么），
但用户看到的「性格」大半来自**动作**：元气的那只一直在动，毒舌的那只懒得抬手。
这一层把「性格」翻译成两样东西，交给 `Life`：

- `gap_scale`：动作间隔的倍率（>1 更安静，<1 更活跃）
- `weights`：池子里每个动作的权重乘数（只影响**同一层内**的相对概率）

**不新增素材**：五个预设都只用现有 35 段里已有的动作重排权重，
所以换性格不需要重新生成视频。真要新增的动作见
`docs/动作与人设联动.md` §4（都标了「需不需要新素材」）。

**改动边界**（改之前先看）

1. 这里只给**倍率**，不动 `pet_life` 的基准常量 —— 那 20 项测试卡的是基准值，
   调性格不该让「微动作 18–30s」这条契约失效。
2. 没开人设 / 认不出性格 → `NEUTRAL`（全 1.0），行为和现在**逐拍相同**。
   老用户不会因为升级就发现桌宠变了一个人。
3. 认性格复用 `core.persona.TRAIT_PRESETS` 的顺序，和台词包保持一致：
   同一句「温柔、有点迷糊」不能台词走温柔、动作走迷糊。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from core.persona import TRAIT_PRESETS, split_items


@dataclass(frozen=True)
class Style:
    """一套动作偏置。`name` 只用来打日志和测试断言。"""

    name: str = ""
    gap_scale: float = 1.0
    weights: dict[str, float] = field(default_factory=dict)

    def weight(self, action: str) -> float:
        """这个动作在当前性格下的权重乘数。没列出的动作保持原样。"""
        return self.weights.get(action, 1.0)


NEUTRAL = Style()

# 权重只写「和人设明显相关」的动作；没写的就是 1.0。
# 说明：同一层内权重是相对的，所以把 cheer 从 1.0 抬到 2.0、同时把 sigh 压到 0.4，
# 等价于「这个性格下更爱挥手、更少叹气」，不需要动池子本身。
STYLES: dict[str, Style] = {
    # 温柔：安静、爱喝茶看云、容易累。turn / cheer / groove 都压下去。
    "温柔": Style(
        "温柔",
        1.15,
        {
            "look_sky": 2.0,
            "tea_sip": 2.0,
            "sigh": 2.0,
            "look_around": 1.3,
            "tilt_think": 1.2,
            "swing": 1.2,
            "doze": 1.4,
            "turn": 0.5,
            "cheer": 0.6,
            "groove": 0.5,
            "head_shake": 1.8,   # 「这样不行哦」—— 轻轻的
            "facepalm": 0.4,
            "clap": 0.8,
        },
    ),
    # 元气：动作密、幅度大。gap 压到 0.7（约每 12–21 秒一次小动作）。
    "元气": Style(
        "元气",
        0.7,
        {
            "cheer": 2.0,
            "groove": 2.0,
            "play": 1.8,
            "turn": 1.6,
            "perk": 1.6,
            "tail_flick": 1.4,
            "eat": 1.4,
            "stretch_body": 1.2,
            "sigh": 0.4,
            "tea_sip": 0.6,
            "doze": 0.5,
            "clap": 2.6,         # 拍手 = 元气的招牌
            "head_shake": 0.4,
            "facepalm": 0.3,
            "arms_crossed": 0.3,
        },
    ),
    # 毒舌：懒得动、爱叹气、不表演。gap 拉到 1.25。
    "毒舌": Style(
        "毒舌",
        1.25,
        {
            "sigh": 1.8,
            "look_around": 1.2,
            "mutter": 1.2,
            "doze": 1.2,
            "cheer": 0.4,
            "groove": 0.4,
            "turn": 0.8,
            "play": 0.6,
            "head_shake": 2.5,   # 摇头否定
            "arms_crossed": 2.2, # 抱臂看你讲
            "facepalm": 2.4,     # 扶额无语
            "clap": 0.3,
        },
    ),
    # 沉稳：动作少而稳，不原地转圈、不蹦迪，偏伸展和张望。
    "沉稳": Style(
        "沉稳",
        1.1,
        {
            "stretch_body": 1.6,
            "tea_sip": 1.6,
            "look_sky": 1.4,
            "tilt_think": 1.4,
            "sigh": 1.5,
            "turn": 0.4,
            "groove": 0.6,
            "cheer": 0.5,
            "arms_crossed": 2.0,  # 「我在听」
            "head_shake": 0.8,    # 沉稳的人不轻易摇头
            "facepalm": 0.6,
            "clap": 0.6,
        },
    ),
    # 迷糊：张望、托腮、碎碎念。动作不比元气密，但更「散」。
    "迷糊": Style(
        "迷糊",
        0.95,
        {
            "look_around": 1.8,
            "tilt_think": 1.8,
            "mutter": 1.4,
            "doze": 1.6,
            "perk": 1.2,
            "play": 1.2,
            "turn": 1.0,
            "head_shake": 0.4,    # 迷糊的人不太会坚定摇头
            "clap": 0.8,
        },
    ),
}


def style_for(traits, enabled: bool = True) -> Style:
    """按人设词挑一套偏置。认不出 / 没开人设 → NEUTRAL。"""
    if not enabled:
        return NEUTRAL
    joined = " ".join(split_items(traits)) if not isinstance(traits, str) else traits
    for key in TRAIT_PRESETS:
        if key in joined:
            return STYLES.get(key, NEUTRAL)
    return NEUTRAL
