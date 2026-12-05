"""人设（persona）：把配置里的人设词变成 prompt 段 / 台词池 / 缓存指纹。

纯逻辑，**不 import Qt** —— 和 pet_life / pet_motion 一样能脱网单测。

三条原则（改之前先看）：

1. **关掉人设时一个字都不产出**：`prompt_block()` 返回空串，
   `script_generator.system_prompt()` 的结果与不接人设时逐字节相同。
   老用户的稿子不该被这个功能改动。
2. **人设只决定语气，不许当内容**：`_GUARD` 是硬约束。删了它，模型就会把
   「爱好：旅行」编成讲解里的「我上次去…」，而 validator 查不出编造。
3. **台词永远有兜底**：配置写坏（类型错、空数组、超长）就退回默认那几条，
   单击互动不能因为配置问题变成哑巴。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

# ---------------------------------------------------------------- 默认台词
# 没开人设时就是这几条（原 ui/app.py 的 PET_LINES，搬到这里统一管）。
DEFAULT_LINES = (
    "嘿嘿，好痒",
    "摸头会长不高的…",
    "我在呢，双击就能开讲",
    "还有 PPT 吗？我还没看够",
    "这一页讲得好不好，你说了算",
)
DEFAULT_LINES_NO_DECK = (
    "把 .pptx 拖到我身上试试",
    "双击我就能开讲——不过得先喂我一份 PPT",
    "好无聊…有没有 PPT 给我看看",
)

# 性格预设的顺序 = 匹配优先级。第一个命中的包会被整包启用。
TRAIT_PRESETS = ("温柔", "元气", "毒舌", "沉稳", "迷糊")

# 每套 (有 PPT 时的台词, 还没喂 PPT 时的台词)。
# 硬约束：每套都得有一条把「双击开讲」说出来 —— 否则入口藏起来，用户找不到。
_PACKS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "温柔": (
        (
            "嗯…我在这儿，慢慢看",
            "这一页讲得好不好，你说了算",
            "要不要我陪你过一遍？双击就行",
            "别急，PPT 又不会跑",
        ),
        (
            "把 .pptx 拖给我吧，我等着",
            "双击我可以开讲——不过得先给我一份 PPT",
            "今天想讲点什么？我准备好了",
        ),
    ),
    "元气": (
        (
            "来啦来啦！要讲哪份？",
            "这页我看懂了，要不要听我说？",
            "双击！双击我就开讲！",
            "还有别的 PPT 吗？我还能看！",
        ),
        (
            "拖个 .pptx 过来，我马上开工",
            "双击我就能开讲——先喂我一份 PPT 呀",
            "闲着也是闲着，给我看份 PPT 嘛",
        ),
    ),
    "毒舌": (
        (
            "又点我？PPT 就在旁边，自己也能看",
            "行吧，双击，我给你讲讲",
            "这份稿子…算了，先讲完再说",
            "你确定这页是要拿去汇报的？",
        ),
        (
            "空手来的？.pptx 拖过来",
            "双击也没用，先给我一份 PPT",
            "没 PPT 就别点了，我很闲，但也没那么闲",
        ),
    ),
    "沉稳": (
        (
            "我在。要讲哪一页？",
            "双击开始，我按顺序讲",
            "这页的重点在下面那段",
            "不着急，一段一段来",
        ),
        (
            "把 .pptx 拖过来，我先过一遍",
            "双击开讲，前提是有一份 PPT",
            "准备好文件了再叫我",
        ),
    ),
    "迷糊": (
        (
            "欸？你刚才说什么…",
            "哦哦，双击，我记得的",
            "这页我好像看过…再看一遍吧",
            "等等，让我反应一下",
        ),
        (
            "PPT 呢？是不是忘在我这儿了",
            "双击我能开讲——啊，还没给我文件",
            "我刚刚是不是把文件弄丢了…",
        ),
    ),
}

_NEUTRAL_PACK = (
    (
        "我在呢",
        "双击就能开讲",
        "这一页你想听哪段？",
        "讲得不好你随时打断我",
    ),
    (
        "把 .pptx 拖到我身上",
        "双击我就能开讲——先喂我一份 PPT",
        "有没有 PPT 给我看看",
    ),
)

# 人设段的硬约束。别删、别缩短：它是「不许编造」唯一生效的地方。
_GUARD = (
    "以上只决定你的语气和用词，不是 PPT 的内容：不许把人设里的身份、经历、爱好当成讲解内容，"
    "也不许编造与之相关的见闻、数字或人名。fact 段仍然只复述本页文字，"
    "只有 insight 段可以带性格与倾向。"
)

MAX_TEXT = 1200      # 人设词上限，再长会挤掉讲解规则
MAX_TRAITS = 6
MAX_LINES = 30
MAX_LINE_CHARS = 80


# ---------------------------------------------------------------- 小工具
def _text(value, limit: int = 200) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是")
    return bool(value)


def split_items(value) -> list[str]:
    """把 "温柔、有点迷糊" / ["温柔", "迷糊"] 统一成去重列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw = [str(v) for v in value]
    else:
        raw = str(value).replace("，", "、").replace(",", "、").replace("；", "、")
        raw = raw.replace(";", "、").replace("/", "、").replace("\n", "、").split("、")
    out: list[str] = []
    for item in raw:
        item = item.strip()
        if item and item not in out:
            out.append(item[:12])
    return out


def _clean_lines(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.splitlines()
    elif isinstance(value, (list, tuple)):
        raw = [str(v) for v in value]
    else:
        return []
    out: list[str] = []
    for item in raw:
        item = item.strip()[:MAX_LINE_CHARS]
        if item and item not in out:
            out.append(item)
    return out[:MAX_LINES]


# ---------------------------------------------------------------- 主体
@dataclass(frozen=True)
class Persona:
    """一份人设。所有字段都已清洗过，`from_settings()` 之外的构造方式不作保证。"""

    enable: bool = False
    name: str = ""
    user_title: str = ""
    traits: tuple[str, ...] = ()
    hobbies: str = ""
    verbal_tics: str = ""
    taboo: str = ""
    persona_text: str = ""
    lines: tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, settings: dict | None) -> "Persona":
        raw = (settings or {}).get("persona")
        # 容错：有人会直接把整段话写成 persona: "……"，当人设词处理，别崩
        if isinstance(raw, str):
            raw = {"persona_text": raw}
        if not isinstance(raw, dict):
            raw = {}
        return cls(
            enable=_as_bool(raw.get("enable", False)),
            name=_text(raw.get("name"), 20),
            user_title=_text(raw.get("user_title"), 20),
            traits=tuple(split_items(raw.get("traits"))[:MAX_TRAITS]),
            hobbies=_text(raw.get("hobbies"), 120),
            verbal_tics=_text(raw.get("verbal_tics"), 120),
            taboo=_text(raw.get("taboo"), 120),
            persona_text=_text(raw.get("persona_text"), MAX_TEXT),
            lines=tuple(_clean_lines(raw.get("lines"))),
        )

    # -------------------------------------------------------- prompt
    def prompt_block(self) -> str:
        """拼成 SYSTEM_PROMPT 前面那段。没开人设 / 没填内容时返回空串。

        `user_title` 单独出现**不算内容**：它的默认值就是「老板」，
        只勾开关不填东西的用户不该因此多出一段 prompt、白掉一次缓存。
        """
        if not self.enable:
            return ""
        body: list[str] = []
        if self.name:
            body.append(f"你的名字是「{self.name}」。")
        if self.traits:
            body.append("性格：" + "、".join(self.traits) + "。")
        if self.hobbies:
            body.append(f"爱好：{self.hobbies.rstrip('。')}。")
        if self.verbal_tics:
            body.append(f"说话习惯：{self.verbal_tics.rstrip('。')}。")
        if self.taboo:
            body.append(f"忌讳：{self.taboo.rstrip('。')}。")
        if self.persona_text:
            body.append(f"补充设定：{self.persona_text}")
        if not body:
            # 只勾了开关、一个字没填：等于没开，别往 prompt 里塞空段
            return ""
        if self.user_title:
            body.insert(1 if self.name else 0, f"你称呼对方为「{self.user_title}」。")
        return "【人设】\n" + "\n".join(body) + "\n\n" + _GUARD

    def fingerprint(self) -> str:
        """进缓存键的指纹。只覆盖**会影响讲稿**的字段。

        台词（lines）故意不算：改几句点击台词不该让讲解稿重新烧一遍 token。
        没启用时返回空串 —— 空串进 extra 不会改变原有缓存键，老稿继续命中。
        """
        if not self.prompt_block():
            return ""
        payload = json.dumps(
            {
                "name": self.name,
                "user_title": self.user_title,
                "traits": list(self.traits),
                "hobbies": self.hobbies,
                "verbal_tics": self.verbal_tics,
                "taboo": self.taboo,
                "text": self.persona_text,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]

    # -------------------------------------------------------- 台词
    def _pack_key(self) -> str:
        joined = " ".join(self.traits)
        for key in TRAIT_PRESETS:
            if key in joined:
                return key
        return ""

    def click_lines(self, has_deck: bool = True) -> tuple[str, ...]:
        """单击互动用的台词池。永远返回非空元组。"""
        defaults = DEFAULT_LINES if has_deck else DEFAULT_LINES_NO_DECK
        if not self.enable:
            return defaults
        if self.lines:
            pool = self.lines
        elif not self.prompt_block():
            # 勾了开关却什么都没填 = 等于没开，台词也别偷偷换（和 prompt 保持同一套语义）
            return defaults
        else:
            deck_lines, no_deck_lines = _PACKS.get(self._pack_key(), _NEUTRAL_PACK)
            pool = deck_lines if has_deck else no_deck_lines

        name = self.name or "我"
        user = self.user_title or "你"
        filled = tuple(
            line.replace("{name}", name).replace("{user}", user) for line in pool
        )
        return filled or defaults
