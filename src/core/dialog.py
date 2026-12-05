"""对话：区分「日常闲聊」和「PPT 工作」两种场景来回答。

和讲解词生成的区别（别混）：

| | 讲解词（script_generator） | 对话（本模块） |
|---|---|---|
| 时机 | 导入时一次生成、落盘缓存 | 每次都现算，不缓存 |
| 形态 | 每页 1–4 段，排序好 | 一问一答，30–60 字 |
| 作用 | 推动播放 | **只回答，不推动任何状态** |

因此本模块**不持有 PresenterEngine**，只接受一个只读的 `SlideContext`。
这条边界是刻意的：对话要是能翻页、能改稿，后面一定会出「问答把讲解带跑」的 bug。

**场景（2026-11-14 加）**：早先不管什么场合都把「当前页内容」塞进 system prompt，
开场白还写着「你正在给用户讲这份 PPT」——于是没开讲时打招呼「你好」，它也会答
「这页真没字，就一张图」。现在分两条路：

| 场景 | 什么时候 | prompt 差异 |
|---|---|---|
| `work` | 讲解中 / 问到页面、图表、公式 | 注入当前页内容 + 工作口吻（可不硬扯页面） |
| `daily` | 寒暄、情绪、生活、关于它自己 | **不注入页面** + 闲聊口吻，看不到页面就直说 |

判定见 `detect_scene`：先看**日常强信号**（问候/感谢/情绪/生活/身份）和**纯语气词**
（嗯/哦/好），再看是否讲解中，再看**页面强信号**（这页/图里/公式/PPT…），
最后才看「手上有 PPT 且在问材料」，短句沿用上一轮场景。**手上有 PPT 不等于在讲**。规则可测、零延迟；两套 prompt 里也各留了一句弹性话术，
判错时模型不会硬拐。

`client` 可以是 None（没配 LLM），此时走 `_fallback`：work 念本页原文并标明，
daily 给一句自然的日常接话——绝不编造。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from infra import log, llm

log = log.get("dialog")

MAX_ANSWER_CHARS = 120
MAX_PAGE_CHARS = 800
MAX_HISTORY_TURNS = 8

SCENE_WORK = "work"
SCENE_DAILY = "daily"

# ---------------------------------------------------------------- 场景判定
# 日常强信号：命中就按闲聊答，**哪怕正在讲解**——讲解中用户说「你好」，
# 回一句「这页讲的是…」就是 bug。宁可判错成闲聊，也别把寒暄按页回。
_DAILY_RE = re.compile(
    r"你好|您好|在吗|在不在|哈喽|嗨|(^|\s)hi(\s|$)|hello|早上好|早安|午安|晚上好|晚安|"
    r"好久不见|谢谢|谢了|多谢|辛苦了|不好意思|抱歉|对不起|"
    r"再见|拜拜|bye|先这样|下次聊|"
    r"累|困了|饿了|无聊|好烦|郁闷|开心|难过|高兴|摆烂|摸鱼|好惨|"
    r"天气|下雨|下雪|太阳|吃什么|吃饭|吃了吗|咖啡|奶茶|零食|外卖|"
    r"周末|下班|加班|睡觉|失眠|睡不醒|"
    r"游戏|电影|电视剧|动漫|动画|音乐|唱歌|小说|"
    r"笑话|讲故事|讲个故事|聊天|聊聊天|陪我聊|随便聊|"
    r"猫|狗|宠物|"
    r"你是谁|你叫什么|你的名字|你会什么|你能做什么|你喜欢|你的爱好|你几岁",
    re.I,
)

# 页面强信号：出现这些词基本就是在问这份 PPT。
_WORK_RE = re.compile(
    r"这页|这一页|那页|那一页|本页|该页|当前页|上一页|下一页|前一页|前页|"
    r"第\s*\d+\s*页|这章|本章|这一章|这部分|这段|这句|这行|这一节|"
    r"ppt|幻灯片|slide|课件|讲义|讲稿|大纲|备注|"
    r"这张图|这个图|这图|图里|图上|图表|曲线|坐标|公式|方程|表格|代码|框图|电路|"
    r"标题|目录|要点|结论|这页的|本页的",
    re.I,
)

# 纯语气词/应答：**一句「嗯」不构成任何指向**，不能因为手上有 PPT 就按页回答。
# 必须整句匹配（「嗯，这页呢」不算），否则会把真问题吞掉。
_FILLER_RE = re.compile(
    r"^(嗯+|哦+|噢+|喔+|啊+|呀+|呃+|额+|诶+|哎+|唉+|嗷+|好+|行|ok|okay|"
    r"收到|明白|懂了|是吧|对啊|是的|确实|可以|没事|算了)+$",
    re.I,
)

# 「像在问这份材料」的弱信号：只有配合「手上有 PPT 且没在放映」才用，
# 用来区分「嗯」和「这个怎么理解」。宁可漏判成闲聊，也别把语气词按页回。
_ASK_RE = re.compile(r"什么|啥|怎么|为什么|如何|讲|说|总结|介绍|分析|解释|看看|看下|查|找|多少|几")

# 短句沿用上一轮的场景（「再讲讲」「为什么」「还有呢」这类脱离上下文看不懂）
_MAX_CONTEXT_CHARS = 12


@dataclass
class SlideContext:
    """当前页的只读快照。对话只读它，不碰 deck 本体。"""

    index: int = 1
    total: int = 1
    title: str = ""
    text: str = ""

    @classmethod
    def from_deck(cls, deck: dict | None, slide_index: int, max_chars: int = MAX_PAGE_CHARS) -> "SlideContext":
        if not deck:
            return cls()
        slide = next((s for s in deck.get("slides", []) if s.get("index") == slide_index), None)
        if not slide:
            return cls(index=slide_index, total=int(deck.get("slide_count") or 1))
        parts: list[str] = []
        for shape in slide.get("shapes", []):
            text = (shape.get("text") or "").strip()
            if text:
                parts.append(text)
        body = "\n".join(parts)[:max_chars]
        # 标题：优先用本页字号最大的那行（deck 的 title 只是封面标题）
        title = ""
        best = 0.0
        for shape in slide.get("shapes", []):
            if shape.get("type") != "text" or not (shape.get("text") or "").strip():
                continue
            size = float(shape.get("font_pt") or 0)
            if size > best:
                best = size
                title = shape["text"].split("\n")[0].strip()
        return cls(
            index=int(slide_index),
            total=int(deck.get("slide_count") or 1),
            title=title[:60] or str(deck.get("title") or ""),
            text=body,
        )

    @property
    def empty(self) -> bool:
        return not self.text.strip()


@dataclass(frozen=True)
class SceneChoice:
    """判定结果 + 依据。reason 进日志，排查「为什么它按 PPT 回」时用。"""

    scene: str
    reason: str


def detect_scene(
    question: str,
    *,
    presenting: bool = False,
    has_deck: bool = False,
    last_scene: str | None = None,
) -> SceneChoice:
    """判断这一句属于日常闲聊还是 PPT 工作。

    优先级（高 -> 低）：
    1. 日常强信号 -> daily（寒暄不该被按页回，讲解中也一样）
    2. **纯语气词** -> daily（「嗯」「哦」没有指向，手上有 PPT 也不算工作场景）
    3. 正在讲解 -> work
    4. 页面强信号 -> work
    5. 极短句且没有信号 -> 沿用上一轮
    6. 手上有 PPT **且这句像在问材料**（疑问/祈使词）-> work
    7. 其余 -> daily

    第 2、6 条是 2026-11-15 补的：之前「手上有 PPT 就默认工作」，导致刚导入、
    **既没打开也没放映**时随口一句「嗯」，它也会拿第 1 页内容作答（§13.60）。
    """
    q = (question or "").strip()
    if not q:
        return SceneChoice(SCENE_DAILY, "空问题")

    if _DAILY_RE.search(q):
        return SceneChoice(SCENE_DAILY, "日常信号")

    # 纯「嗯/哦/好」：没有任何指向，讲解中也不按页答（用户只是在应声）
    if _FILLER_RE.match(re.sub(r"[\s，。！？、,.!?~～…]+", "", q)):
        return SceneChoice(SCENE_DAILY, "语气词/无指向")

    if presenting:
        return SceneChoice(SCENE_WORK, "讲解中")

    if _WORK_RE.search(q):
        return SceneChoice(SCENE_WORK, "页面信号")

    if len(q) <= _MAX_CONTEXT_CHARS and last_scene:
        return SceneChoice(last_scene, "短句沿用上一轮")

    # 手上有 PPT 只说明「材料在手边」，**不等于正在讲**。只有这句确实在问东西
    # （有疑问/祈使词）才按材料答；否则宁可闲聊，也别自称在演示。
    if has_deck and len(q) >= 3 and _ASK_RE.search(q):
        return SceneChoice(SCENE_WORK, "手上有 PPT 且在问材料")

    return SceneChoice(SCENE_DAILY, "无指向，默认闲聊")


# ---------------------------------------------------------------- prompt
# 问法：默认按页面答（ask）；辅助演讲里还要「先答页面，再补一句页面之外」（expand）；
# 讲完一页要「只补页面之外」（supplement）。三套只差一段规则，其他完全共用。
INTENT_ASK = "ask"
INTENT_EXPAND = "expand"
INTENT_SUPPLEMENT = "supplement"

_WORK_RULES = """规则（必须遵守）：
1. 回答 30–60 字，口语，像坐在旁边说话的人；不要分点、不要 Markdown、不要编号。
2. 只能依据「当前页内容」和常识回答；页面上没有的数字、结论、人名一律不编。
3. 页面上找不到答案时，直接说「这页没写，我不敢瞎猜」，可以顺带提示该看哪一页。
4. 不要复述整页，只回答被问到的那个点。
5. 如果对方只是随口闲聊（问候、情绪、跟这页无关的话题），就像朋友一样自然接一句，
   不要硬扯回页面内容。
6. 不说「根据上下文」「作为一个 AI」「希望这个回答对你有帮助」这类话。"""

# 语音提问的识别噪声（§13.61）：用户是按住说话的，转写里常有同音错字，
# 英文专有名词尤其容易被中文声学模型听成音译（实测「Neuro-sama」→「油肉沙漠」）。
# 这条只加在 work 场景：日常闲聊里硬去纠正会把天聊死。
_ASR_RULES = """关于语音输入（重要）：
用户多半是按住说话提问的，转写里可能有同音错字，英文专有名词常被听成中文音译
（例如页面上的「Neuro-sama」被识别成「油肉沙漠」「牛肉丧满」）。先按读音和当前页上下文
猜他指的是页面上的哪个词：猜得到就当作那个词回答，开头用半句话确认（「你是说 Neuro-sama 吧」）；
实在对不上，再说这页没看到，并问一句是不是说错了。不要咬着被听错的字面意思回答「这页没写」。"""

# 辅助演讲·拓展讲解：用户当众问一句，回答要能直接念出口。
_EXPAND_RULES = """规则（必须遵守）：
1. 80–140 字，口语，两到三句；不要分点、不要 Markdown、不要编号。
2. 第一句说清「页面上怎么写的」，第二句起再补页面之外的背景、例子或类比；
   让人听得出哪半句是补充。
3. 页面之外只讲你有把握的常识；不确定就说「这点我不太确定」，别编数字和人名。
4. 不要复述整页，只讲被问到的那一个点。
5. 不说「根据上下文」「作为一个 AI」「希望这个回答对你有帮助」这类话。"""

# 辅助演讲·讲完补充：用户刚讲完这一页，别再重复他讲过的内容。
_SUPPLEMENT_RULES = """规则（必须遵守）：
1. 60–120 字，口语，最多三句；不要分点、不要 Markdown、不要编号。
2. 只补「页面之外」的东西：背景、常见误区、一个具体例子，挑一到两个说。
3. 不要复述页面，也不要总结刚才讲过的话 —— 用户已经讲过了。
4. 不确定就不说，绝不编数字；宁可只说一句有把握的。
5. 不要用「补充一下」「另外」这种串场话开头，直接说内容。"""

_DAILY_RULES = """规则（必须遵守）：
1. 像朋友聊天：一到两句话，口语，可以有语气词；不要分点、不要 Markdown、不要编号。
2. 现在没有在讲 PPT。不要主动提 PPT、页面、讲稿；除非对方先提到。
3. 如果对方问起手头那份 PPT 或页面上的东西，你手边看不到页面，直说「我这边看不到页面」，
   不要猜内容。
4. 不知道就直说不知道，不编事实、不编数字。
5. 称呼不用每句都带，自然点。
6. 不说「作为一个 AI」「根据上下文」「希望这个回答对你有帮助」这类话。"""


def _persona_block(persona) -> str:
    if persona is None:
        return ""
    try:
        return persona.prompt_block()
    except Exception:  # 人设配置写坏不能拖垮对话
        return ""


def build_system(persona, ctx: SlideContext, scene: str = SCENE_WORK,
                 intent: str = INTENT_ASK, presenting: bool = True) -> str:
    """按场景拼 system prompt。daily 版本**不含任何页面内容**（这就是修复的核心）。

    `intent` 只在 work 场景里起作用（辅助演讲用）：
    - `ask`：默认，按页面回答
    - `expand`：先答页面，再补一两句页面之外的背景/例子（「拓展讲解」）
    - `supplement`：只补页面之外的东西，不复述页面（「补充这一页」）
    """
    block = _persona_block(persona)
    if scene == SCENE_DAILY:
        head = "你平时陪着用户，现在没有在讲 PPT，就是随便聊天。"
        parts = [head]
        if block:
            parts.append(block)
        parts.append(_DAILY_RULES)
        return "\n\n".join(parts)

    if presenting:
        head = "你正在给用户讲这份 PPT，现在是自由问答。"
    else:
        # 材料在手边 ≠ 正在放映。以前这里写死「你正在讲」，模型就会顺着演下去，
        # 说什么「这页现在放的就是…」——用户明确报过这个（§13.60）。
        head = (
            "用户手边有这份 PPT，但现在没有在放映、也没有在讲。"
            "他问的是其中某一页，你就按那一页回答；不要自称正在演示，也不要催他翻页。"
        )
    if intent == INTENT_SUPPLEMENT:
        head = "用户刚讲完这一页，让你补两句。"
    elif intent == INTENT_EXPAND:
        head = "用户正在讲这份 PPT，临时问你一个点，你要给出能直接说出口的拓展讲解。"

    page = ctx.text or "（这一页没有可读的文字，可能是一张图）"
    parts = [head]
    if block:
        parts.append(block)
    parts.append(f"当前页：第 {ctx.index}/{ctx.total} 页，标题「{ctx.title}」")
    parts.append(f"当前页内容：\n{page}")
    parts.append(_ASR_RULES)
    parts.append({
        INTENT_SUPPLEMENT: _SUPPLEMENT_RULES,
        INTENT_EXPAND: _EXPAND_RULES,
    }.get(intent, _WORK_RULES))
    return "\n\n".join(parts)


def clean_answer(raw: str) -> str:
    """把模型可能带出来的 Markdown / 引号清掉，只留一句人话。"""
    text = (raw or "").strip()
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)  # 标题
    text = re.sub(r"(?m)^\s*[-*·]\s+", "", text)       # 项目符号
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)       # 粗体
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip("\"'“”‘’「」『』")
    if len(text) > MAX_ANSWER_CHARS:
        # 优先在句末收尾，读起来不会半句话断掉；实在没有句号就截断 + 省略号，
        # 绝不把结尾留在「，」上 —— 那看着像话被切了一半。
        window = text[:MAX_ANSWER_CHARS]
        cut = max(window.rfind("。"), window.rfind("！"), window.rfind("？"))
        text = window[: cut + 1] if cut >= 20 else window.rstrip("，、,;； ") + "…"
    return text


# 日常兜底：没配模型时，至少把寒暄接住，别沉默也别装懂。
_DAILY_FALLBACK = (
    (re.compile(r"你好|您好|在吗|在不在|哈喽|嗨|hi|hello|早上好|早安|晚上好", re.I), "在呢，今天想聊点什么？"),
    (re.compile(r"谢谢|谢了|多谢|辛苦了"), "不客气～"),
    (re.compile(r"再见|拜拜|bye|先这样|下次聊", re.I), "好，随时喊我。"),
    (re.compile(r"累|困|饿|烦|难过|郁闷"), "嗯，先缓口气。我在旁边待着。"),
)


def _fallback(ctx: SlideContext, scene: str, reason: str = "") -> Reply:
    """没有 LLM 时的保底：work 念本页第一句 + 说明，daily 用一句日常话接住。绝不编造。"""
    if scene == SCENE_DAILY:
        return Reply("我这会儿脑子有点转不动，等我一下？", source="fallback", scene=SCENE_DAILY)

    if ctx.empty:
        return Reply("这页我没读出文字，也连不上大脑，先跳过吧。", source="fallback", scene=scene)
    first = re.split(r"[。！？\n]", ctx.text.strip())[0][:60]
    tail = "（我连不上大脑，只能照念页面）"
    note = f"（{reason}）" if reason else tail
    return Reply(f"{first}。{note}", source="fallback", scene=scene)


def _daily_fallback(question: str) -> Reply:
    for pattern, answer in _DAILY_FALLBACK:
        if pattern.search(question or ""):
            return Reply(answer, source="fallback", scene=SCENE_DAILY)
    return _fallback(SlideContext(), SCENE_DAILY)


# ---------------------------------------------------------------- 引擎
@dataclass
class Reply:
    """一条对话回答。`kind` 固定 chat：气泡靠它跟三种讲稿类型区分开。"""

    text: str
    kind: str = "chat"
    source: str = "llm"  # llm / fallback
    tokens: int = 0
    scene: str = SCENE_WORK  # 这条回答走的是哪套场景


@dataclass
class History:
    """最近若干轮，只在内存里。换页不清空（「刚才那个公式」还能对上）。"""

    turns: list[dict] = field(default_factory=list)
    max_turns: int = MAX_HISTORY_TURNS

    def append(self, role: str, content: str) -> None:
        content = (content or "").strip()
        if not content:
            return
        self.turns.append({"role": role, "content": content})
        overflow = len(self.turns) - self.max_turns * 2
        if overflow > 0:
            del self.turns[:overflow]

    def messages(self) -> list[dict]:
        return list(self.turns)

    def clear(self) -> None:
        self.turns.clear()

    def __len__(self) -> int:
        return len(self.turns)


class DialogEngine:
    """一次问答的执行者。无状态：历史由调用方（app）持有。"""

    def __init__(self, client: llm.LLMClient | None = None, persona=None, max_tokens: int = 1200):
        self.client = client
        self.persona = persona
        self.max_tokens = int(max_tokens)

    @property
    def available(self) -> bool:
        return bool(self.client and self.client.available)

    def ask(
        self,
        question: str,
        ctx: SlideContext,
        history: History | None = None,
        *,
        presenting: bool = False,
        last_scene: str | None = None,
        intent: str = INTENT_ASK,
    ) -> Reply:
        """问一句，拿一条回答。**不抛异常**：出任何问题都降级成 fallback。

        `intent` 只影响 work 场景的规则段（ask / expand / supplement）——
        辅助演讲靠它区分「问一个点」「要拓展」「讲完补充」。
        """
        question = (question or "").strip()
        if not question:
            return Reply("你想问哪一点？", source="fallback", scene=SCENE_DAILY)

        choice = detect_scene(
            question,
            presenting=presenting,
            has_deck=not ctx.empty or ctx.total > 1,
            last_scene=last_scene,
        )
        scene = choice.scene
        # 补充/拓展是明确的指令，不走日常判定：用户说了「补充」就一定是在讲 PPT
        if intent in (INTENT_EXPAND, INTENT_SUPPLEMENT):
            scene = SCENE_WORK
        log.info(
            "对话场景：%s（%s / %s / 放映中=%s）| %s",
            scene, choice.reason, intent, presenting, question[:40],
        )

        if not self.available:
            return _daily_fallback(question) if scene == SCENE_DAILY else _fallback(ctx, scene, "没配模型")

        messages = [
            {"role": "system", "content": build_system(self.persona, ctx, scene, intent, presenting)}
        ]
        if history is not None:
            messages.extend(history.messages())
        messages.append({"role": "user", "content": question})

        try:
            reply = self.client.chat_messages(messages, max_tokens=self.max_tokens)
        except llm.LLMError as exc:
            # 对话要即时：不重试（重试只会让用户多等一倍）。直接降级。
            log.warning("对话失败：%s", exc)
            return _daily_fallback(question) if scene == SCENE_DAILY else _fallback(ctx, scene, "模型没响应")
        except Exception as exc:  # 兜底：任何意外都不能让提问变成崩溃
            log.exception("对话异常")
            return _daily_fallback(question) if scene == SCENE_DAILY else _fallback(ctx, scene, str(exc)[:20])

        text = clean_answer(reply.content)
        if not text:
            return _daily_fallback(question) if scene == SCENE_DAILY else _fallback(ctx, scene, "模型返回空话")
        return Reply(text=text, source="llm", tokens=reply.completion_tokens, scene=scene)
