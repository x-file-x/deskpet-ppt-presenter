"""辅助演讲（assist）：用户自己讲，桌宠负责补位。

刻意 **不 import PySide6、不碰 PresenterEngine** —— 这里只有「时间预算 + 页码 +
提醒门限」的纯逻辑，输入输出都是普通数据，谁来驱动（QTimer / 测试 / 以后的语音）
由调用方决定。这样辅助演讲坏了也不会把自主演讲拖下水。

三种能力，三个入口：

| 能力 | 谁做 |
|---|---|
| 就某页的知识点提问、要拓展讲解 | `dialog.DialogEngine(intent="expand")` |
| 提前下达指令（比如「只有 5 分钟」）并按时提醒 | 本模块 `parse_instruction()` + `Session.tick()` |
| 某页讲完后要补充 | `dialog.DialogEngine(intent="supplement")` |
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field

MODE_AUTO = "auto"      # 现有的：喂 PPT，桌宠自己讲
MODE_ASSIST = "assist"  # 新增的：用户讲，桌宠补位

# ---------------------------------------------------------------- 提醒时机（§13.62）
# 用户报过：13 页的片子讲到第 4 页（前面是目录/开场，本来就快），
# 却收到「讲得比计划快，这会儿才到第 4 页」。所以**前半段一律不判快慢**。
#
# 闸门：讲完的页数占比 > 0.5 才开（13 页 → 第 8 页起；第 7 页 6/13=46% 还不算过半）
PROGRESS_GATE = 0.5
# 落后多少页才算「落后」：取 max(2, 15% 总页数)。13 页 → 2 页
BEHIND_MIN_PAGES = 2
BEHIND_RATIO = 0.15
# 超前多少页才值得说：取 max(3, 25% 总页数)。13 页 → 3 页（差一页不啰嗦）
AHEAD_MIN_PAGES = 3
AHEAD_RATIO = 0.25
# 两条进度提醒之间至少隔这么久（秒）——翻页快的时候别每页都念
PACE_COOLDOWN_S = 90.0
# 剩下的页均摊下来不足这么多秒 → 「后面得快点了」
TIGHT_PER_PAGE_S = 45.0
# 超时之后每隔多久再催一次（秒），最多催几次 —— 别变成夺命连环 call
OVERTIME_EVERY_S = 120.0
OVERTIME_MAX = 3


# ---------------------------------------------------------------- 指令解析
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
             "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_NUM = r"(\d+(?:\.\d+)?|[零〇一二两三四五六七八九十半]+)"
_UNIT = r"(小时|钟头|分钟|分|秒|h|min)"

# 「只有 5 分钟」这类句子一定要有时长 + 一点限定语气，避免把「这页 3 个要点」当指令
_LIMIT_HINT = re.compile(r"只有|只剩|还有|就|限时|一共|总共|控制|不超过|最多|时长|"
                         r"讲.{0,4}分钟|结束|给我|留")
_CANCEL_RE = re.compile(r"不限时|取消限时|不用计时|别计时|随便讲|不赶时间|时间随意")
# 注意：这里**不能用 f-string 写 `.{0,4}`** —— f-string 会把 `{0,4}` 当成表达式，
# 编译出来是字面量 "(0, 4)"（踩过）。拼字符串最稳。
_PER_PAGE_RE = re.compile("每页" + ".{0,4}" + _NUM + r"\s*" + _UNIT)
_TIME_RE = re.compile(_NUM + r"\s*" + _UNIT)
_SUPPLEMENT_RE = re.compile(r"补充|扩展一下|展开说说|再补|多说点|加点背景|举个例子")

# ---- 翻页指令（§13.57）：STT 同音误写要一起认
# `页` 在 whisper 输出里经常变成同音的 耶/夜/野/业/叶/爷（「下一耶」实测出现过）
_PAGE = r"[页張张屏篇耶夜野业叶爷]"
_NEXT_RE = re.compile(
    "|".join(
        [
            r"下一?" + _PAGE,                    # 下一页 / 下页 / 下一耶
            r"下一[个张]",                        # 下一个 / 下一张（张已在上面，兼容）
            r"翻(?:一|两|个|下)?(?:到)?(?:下一?)?" + _PAGE,  # 翻页 / 翻一页 / 翻到下一页
            r"翻过去|往后翻|往下翻|后一" + _PAGE,
            r"next",
        ]
    )
)
_PREV_RE = re.compile(
    "|".join(
        [
            r"上一?" + _PAGE,                    # 上一页 / 上页
            r"前一" + _PAGE,
            r"翻(?:回)?(?:到)?上一?" + _PAGE,     # 翻到上一页
            r"翻回去|往回翻|往前翻|回一" + _PAGE,
            r"back|previous|prev",
        ]
    )
)
# 带这些词的是**提问**（「下一页讲什么」「怎么翻页」），不能当命令执行
_QUESTION_RE = re.compile(r"怎么|为什么|为何|如何|什么|啥|哪|多少|多久")
# 否定句：「先别翻页」「不要翻」——反着听会现场翻错页
_NEGATIVE_RE = re.compile(r"别翻|不要翻|不用翻|甭翻|先别|先不翻|stop")
# 口语前缀：剥掉之后「帮我翻到下一页」才等价于「翻到下一页」
_CMD_FILLERS = (
    "嗯", "呃", "额", "那个", "这个", "老板", "麻烦你", "麻烦", "请你", "请",
    "你帮我", "帮我", "帮忙", "给我", "然后", "现在",
)
_CMD_PUNCT = re.compile(r"[\s，。！？、,.!?;；:：…~～\"'“”‘’（）()《》<>\[\]【】\-—]+")


def _normalize_command(text: str) -> str:
    """翻页/指令共用归一化：小写、去标点空格、剥口语前缀。"""
    q = _CMD_PUNCT.sub("", (text or "").strip().lower())
    changed = True
    while changed and q:
        changed = False
        for filler in _CMD_FILLERS:
            if q.startswith(filler):
                q = q[len(filler):]
                changed = True
    return q


def _cn_number(raw: str) -> float | None:
    """把「五 / 十五 / 二十五 / 半 / 3.5」转成数字。只处理 0–99，够用了。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw == "半":          # 半小时 / 半分钟
        return 0.5
    try:
        return float(raw)
    except ValueError:
        pass
    if "十" not in raw:
        if len(raw) == 1 and raw in _CN_DIGIT:
            return float(_CN_DIGIT[raw])
        return None
    head, _, tail = raw.partition("十")
    tens = _CN_DIGIT.get(head, 1) if head else 1
    ones = _CN_DIGIT.get(tail, 0) if tail else 0
    return float(tens * 10 + ones)


def _to_seconds(num: float, unit: str) -> float:
    unit = unit.lower()
    if unit in ("小时", "钟头", "h"):
        return num * 3600
    if unit == "秒":
        return num
    return num * 60  # 分钟 / 分 / min


def _fmt(seconds: float) -> str:
    """把秒数说成人话：「45 秒」「1 分钟」「5 分钟」。

    一分钟以上**按分钟取整**：299 秒说成「4 分 59 秒」听着像报数，
    说「5 分钟」才是人在提醒时间。
    """
    seconds = max(0.0, float(seconds))
    total = int(round(seconds))
    if total < 60:
        return f"{total} 秒"
    if total < 90:
        return "1 分钟"
    return f"{int(round(total / 60.0))} 分钟"


@dataclass(frozen=True)
class Instruction:
    """一条「演讲指令」的解析结果。

    kind:
    - `budget`    本次一共多少时间（从现在开始算）
    - `remaining` 只剩多少（等于 deadline = now + X）
    - `pace`      每页大致多少时间
    - `cancel`    取消限时
    """

    kind: str
    seconds: float = 0.0
    text: str = ""   # 直接可以念出来的确认语
    raw: str = ""


def parse_instruction(text: str) -> Instruction | None:
    """从一句话里识别「演讲指令」。识别不出返回 None（交给正常对话）。

    宁可漏判也别误判：误判会把用户真正的问题吞掉，漏判最多是不设限时。
    """
    q = (text or "").strip()
    if not q or len(q) > 40:
        return None

    if _CANCEL_RE.search(q):
        return Instruction("cancel", text="行，不限时，你讲你的。", raw=q)

    per_page = _PER_PAGE_RE.search(q)
    if per_page:
        num = _cn_number(per_page.group(1))
        if num:
            secs = _to_seconds(num, per_page.group(2))
            return Instruction("pace", secs,
                               f"好，每页按 {_fmt(secs)} 算，我帮你打拍子。", q)

    match = _TIME_RE.search(q)
    if not match:
        return None
    num = _cn_number(match.group(1))
    if not num or num <= 0:
        return None

    # 「5 分钟」这种光秃秃的短句直接当限时；长句必须有限定语气
    bare = len(q) <= len(match.group(0)) + 4
    if not bare and not _LIMIT_HINT.search(q):
        return None

    secs = _to_seconds(num, match.group(2))
    if secs < 30 or secs > 8 * 3600:  # 30 秒以下 / 8 小时以上，八成不是限时
        return None

    if re.search(r"只剩|还有|剩下|剩", q):
        return Instruction("remaining", secs,
                           f"还剩 {_fmt(secs)}，我盯着表。", q)
    return Instruction("budget", secs, f"好，{_fmt(secs)}，我盯着表。", q)


def is_supplement_request(text: str) -> bool:
    """「补充一下这页」这类请求（走补充链路，不当普通提问）。"""
    q = (text or "").strip()
    return bool(q) and len(q) <= 20 and bool(_SUPPLEMENT_RE.search(q))


def parse_page_command(text: str) -> str | None:
    """语音/文字翻页：返回 "next" / "prev" / None。

    **为什么不能只按关键词硬匹配**（§13.57）：STT 会把「下一页」听成
    「下一耶 / 下一夜 / 下一野」（同音），把「翻到」听成「放到」。
    所以三层：
    1. 归一化 —— 去标点空格、剥掉「嗯 / 那个 / 老板 / 帮我」这类前缀；
    2. 同音字词表 —— `页` 的常见误写直接算进模式（耶夜野业叶爷）；
    3. 反例闸 —— 带「怎么 / 为什么 / 什么 / 哪」的是提问，绝不能翻页。
    """
    q = _normalize_command(text)
    if not q or len(q) > 14:
        return None
    if _QUESTION_RE.search(q):   # 「下一页讲什么」是问题，不是命令
        return None
    if _NEGATIVE_RE.search(q):   # 「先别翻页」是叫你别翻，不是叫你翻
        return None
    # 「下一页是目录」是在**描述**下一页，不是让你翻；只有祈使句才算命令。
    # 有人会对着麦克风念稿，认错一次就是现场翻错页，这条闸宁严勿松。
    if "是" in q and not q.startswith(("翻", "换", "切", "来", "往", "回")):
        return None
    if _PREV_RE.search(q):
        return "prev"
    if _NEXT_RE.search(q):
        return "next"
    return None


# ---------------------------------------------------------------- 会话状态
@dataclass
class Cue:
    """一条该说出来的提醒。`text` 已经是可以直接念的口语。"""

    kind: str          # budget / pace / overtime
    text: str
    urgent: bool = False


@dataclass
class Session:
    """一次辅助演讲的状态。**只读 deck/script，不改它们。**

    与自主演讲互斥：进辅助模式时 `PresenterEngine` 保持 IDLE，不跑播放循环 ——
    页面由这里（或 PowerPoint 放映窗）驱动，引擎只被当成「页面数据的持有者」。
    """

    deck: dict
    script: dict | None = None

    page: int = 1
    total: int = 1
    started_at: float = 0.0
    # 预算从哪一刻开始算：中途才说「只有 5 分钟」时，进度要按说这句话的时刻起算，
    # 否则一开口就直接跳到 40%（踩过）
    budget_started_at: float = 0.0
    # 每页开始的时间戳：算「这页讲多久了」用
    page_started_at: float = 0.0
    budget_s: float | None = None      # 总预算
    per_page_s: float | None = None    # 每页目标
    deadline: float | None = None      # 绝对截止时间（None = 不限时）

    fired: set[str] = field(default_factory=set)
    overtime_count: int = 0
    last_overtime_at: float = 0.0
    last_pace_at: float = 0.0      # 上次进度提醒的时刻（冷却用）
    pages_done: int = 0

    def __post_init__(self) -> None:
        self.total = int(self.deck.get("slide_count") or len(self.deck.get("slides") or []) or 1)
        self.total = max(1, self.total)
        if not self.started_at:
            self.started_at = time.monotonic()
        self.page_started_at = self.started_at
        if not self.budget_started_at:
            self.budget_started_at = self.started_at

    # ------------------------------------------------------------ 预算
    def set_budget(self, minutes: float | None = None, *, seconds: float | None = None,
                   now: float | None = None) -> None:
        """设总限时：从现在开始算，之前触发过的提醒重新算一遍。"""
        secs = seconds if seconds is not None else (minutes or 0) * 60
        if not secs or secs <= 0:
            return
        t = self._now(now)
        self.budget_s = float(secs)
        self.budget_started_at = t
        self.deadline = t + float(secs)
        self._reset_cues()

    def keep_remaining(self, seconds: float, now: float | None = None) -> None:
        """「只剩 3 分钟」：deadline = 现在 + 3 分钟，同时把预算按已用时间补齐。"""
        if seconds <= 0:
            return
        t = self._now(now)
        used = max(0.0, t - self.started_at)
        self.deadline = t + float(seconds)
        self.budget_s = used + float(seconds)
        self.budget_started_at = self.started_at   # 进度仍按整场算
        self._reset_cues()

    def set_pace(self, seconds: float) -> None:
        if seconds > 0:
            self.per_page_s = float(seconds)

    def cancel_budget(self) -> None:
        self.budget_s = None
        self.deadline = None
        self.per_page_s = None
        self.fired.clear()
        self.overtime_count = 0

    # ------------------------------------------------------------ 页码
    def go_page(self, index: int, now: float | None = None) -> Cue | None:
        """翻到第 index 页。返回「进度提醒」或 None。"""
        t = self._now(now)
        index = max(1, min(int(index), self.total))
        if index == self.page:
            return None
        if index > self.page:
            self.pages_done += max(0, index - self.page)
        self.page = index
        self.page_started_at = t
        return self._pace_cue(t)

    def next_page(self, now: float | None = None) -> Cue | None:
        return self.go_page(self.page + 1, now)

    def prev_page(self, now: float | None = None) -> Cue | None:
        return self.go_page(self.page - 1, now)

    def mark_page_done(self, now: float | None = None) -> None:
        """「这一页讲完了」。补充讲解前调用，统计口径才准。"""
        self.pages_done = max(self.pages_done, self.page)
        self.page_started_at = self._now(now)

    # ------------------------------------------------------------ 计时
    def tick(self, now: float | None = None) -> Cue | None:
        """每秒调一次。到点就返回一条提醒，否则 None（调用方自己决定要不要说话）。

        提醒分两类，**只有第二类受进度闸限制**（§13.62）：

        | 类别 | 什么时候说 | 前半段 |
        |---|---|---|
        | 进度类（落后 / 超前 / 时间不够分） | 讲完一半页数之后 | 一律不说 |
        | 事实类（到点 / 超时） | 真到点了 | 照说（那是事实，不是判断） |

        以前按「时间过半 / 80%」出提醒，跟页数完全脱钩：13 页的片子讲到第 4 页、
        时间刚好过半，它就会说「过半了，还剩 5 分钟，后面还有 9 页」——
        用户明确说前半段不该有任何提醒。
        """
        t = self._now(now)

        if self.deadline is None:
            # 没有总预算、只有每页目标：也只在后半段才评价「这页超时」
            if (self.per_page_s and self.past_half()
                    and t - self.page_started_at >= self.per_page_s * 1.5):
                key = f"page-{self.page}"
                if key not in self.fired:
                    self.fired.add(key)
                    return Cue("pace", f"这页讲得比计划久，已经 {_fmt(t - self.page_started_at)} 了。")
            return None

        if not self.past_half():
            # 前半段：只可能因为「真的到点」出声
            return self._deadline_cue(t)

        left = self.deadline - t
        rest = max(1, self.total - self.page + 1)   # 含当前页
        if left > 0 and left / rest <= TIGHT_PER_PAGE_S and "tight" not in self.fired:
            self.fired.add("tight")
            return Cue("pace", f"还剩 {_fmt(left)}，还有 {rest} 页，后面得快一点。", urgent=True)
        return self._deadline_cue(t)

    # ------------------------------------------------------------ 查询
    def progress_ratio(self) -> float:
        """讲完的页数占比：第 1 页 = 0，最后一页讲完 = 1。"""
        return (self.page - 1) / max(1, self.total)

    def past_half(self) -> bool:
        """是否已经讲完一半以上的页数（13 页 → 第 8 页起为真）。"""
        return self.progress_ratio() > PROGRESS_GATE

    def remaining(self, now: float | None = None) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - self._now(now))

    def expected_page(self, now: float | None = None) -> int | None:
        """按时间进度，此刻「应该」讲到第几页。"""
        if not self.budget_s or not self.deadline:
            return None
        t = self._now(now)
        frac = min(1.0, max(0.0, (t - self.budget_started_at) / max(1.0, self.budget_s)))
        return max(1, min(self.total, 1 + int(round((self.total - 1) * frac))))

    def stats(self, now: float | None = None) -> dict:
        t = self._now(now)
        return {
            "page": self.page,
            "total": self.total,
            "elapsed_s": round(t - self.started_at, 1),
            "page_elapsed_s": round(t - self.page_started_at, 1),
            "budget_s": self.budget_s,
            "remaining_s": None if self.deadline is None else round(self.deadline - t, 1),
            "expected_page": self.expected_page(t),
            "pages_done": self.pages_done,
        }

    # ------------------------------------------------------------ 内部
    def _pace_cue(self, now: float) -> Cue | None:
        """翻页时对一下进度（只在**讲完一半页数之后**）。

        判据是「页数差」而不是「单页速度」：前半段目录/开场本来就翻得快，
        按单位时间翻页数判断必然误报（用户截图那次就是）。
        落后/超前都要够一个阈值才说，且两条提醒之间至少隔 PACE_COOLDOWN_S。
        """
        if not self.past_half():
            return None
        expected = self.expected_page(now)
        if expected is None:
            return None
        if now - self.last_pace_at < PACE_COOLDOWN_S:
            return None

        behind = expected - self.page
        ahead = self.page - expected
        behind_gate = max(BEHIND_MIN_PAGES, math.ceil(self.total * BEHIND_RATIO))
        ahead_gate = max(AHEAD_MIN_PAGES, math.ceil(self.total * AHEAD_RATIO))
        left = self.remaining(now)
        rest = max(1, self.total - self.page + 1)

        if behind >= behind_gate:
            self.last_pace_at = now
            tail = f"；还剩 {_fmt(left)}、{rest} 页" if left is not None else f"；还有 {rest} 页"
            return Cue("pace", f"现在第 {self.page} 页，按时间该到第 {expected} 页{tail}。", urgent=True)
        if ahead >= ahead_gate:
            self.last_pace_at = now
            tail = f"；还剩 {_fmt(left)}、{rest} 页，可以展开讲" if left is not None else ""
            return Cue("pace", f"进度挺快，现在第 {self.page} 页{tail}。")
        return None

    def _deadline_cue(self, t: float) -> Cue | None:
        """到点 / 超时。**不受进度闸限制**：那是「时间事实」，不是「讲得快不快」。"""
        if self.deadline is None or t < self.deadline:
            return None
        if self.overtime_count == 0:
            self.overtime_count = 1
            self.last_overtime_at = t
            self.fired.add("overtime")
            return Cue("overtime", "时间到了。", urgent=True)
        if (self.overtime_count < OVERTIME_MAX
                and t - self.last_overtime_at >= OVERTIME_EVERY_S):
            self.overtime_count += 1
            self.last_overtime_at = t
            return Cue("overtime", f"已经超了 {_fmt(t - self.deadline)}。", urgent=True)
        return None

    def _reset_cues(self) -> None:
        """重设预算时把提醒状态清干净（不然改完预算还是「已经提醒过」）。"""
        self.fired = {
            k for k in self.fired
            if not k.startswith(("ratio", "overtime", "tight", "pace", "page-"))
        }
        self.overtime_count = 0
        self.last_overtime_at = 0.0
        self.last_pace_at = 0.0

    @staticmethod
    def _now(now: float | None) -> float:
        return time.monotonic() if now is None else float(now)
