"""全片背景检索：把「网上查到的」变成一段**代码确知来源**的资料。

为什么不直接把 `enable_search` 挂在讲稿生成的请求上？实测过，不行：

| 场景 | 输入 tokens | 检索发生了吗 |
|---|---|---|
| 问「2026-11-06 上证收盘多少」 | 21 → **1984** | 是 |
| 问「这个行业的常见统计口径」 | 31 → **1632** | 是 |
| 让它「给这页 PPT 写讲解词」 | 345 | **否** |

服务端自己判断搜不搜，而且**不搜的时候模型照样会写「（网上查的）」**。
所以这里把「检索」和「写讲稿」拆成两次调用：

1. 单独问一句「这主题最近有什么新情况」——这类问题实测必触发检索；
2. 用 `prompt_tokens` 和 prompt 字符数的比值反过来验证「这次到底搜没搜」；
3. 搜到了才把资料拼进讲稿 prompt，搜不到就退化成「只讲常识」。

代价：全片多一次调用（约 1600–2000 输入 tokens、2–5 秒），导入时发生，讲的时候零延迟。
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field

from infra import log
from infra.llm import LLMClient, LLMError

log = log.get("web")

# 检索结果最多留多少字进 prompt。太长会把一批 4 页的讲稿请求撑到几千 tokens。
MAX_CONTEXT_CHARS = 900

# 判定阈值：prompt_tokens 超过「字符数 × 2.5 + 300」才认为服务端真的注入了网页内容。
# 校准依据（实测）：44 字符的提问基线 31 tokens（比值 0.7），检索后 1632（比值 37）。
# 中文大致 1 字 ≈ 1 token，所以「2.5 倍 + 300」留了充足余量，不会把没搜的判成搜了。
TOKEN_RATIO = 2.5
TOKEN_SLACK = 300
TOKEN_FLOOR = 400

QUERY_TEMPLATE = """我在给人讲一份 PPT，标题是《{title}》。
全片章节：
{outline}

请查一下这个主题**最近半年**有没有新情况，重点看：新数据、新政策、新口径、行业变化、
以及常见的误解。只写你确实查到的内容，每条一句话，并说明大概是什么时候的信息。
查不到就直接说「没有查到」，不要用常识补，不要评论，不要写建议。"""


@dataclass
class WebContext:
    """一次检索的全部结果。空对象 = 没查（关着 / 失败 / 判定为没搜）。"""

    text: str = ""
    searched: bool = False
    prompt_tokens: int = 0
    chars: int = 0
    fetched_at: str = ""
    query: str = ""
    error: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        """只有「真的检索到了内容」才算可用。"""
        return self.searched and bool(self.text.strip())

    def block(self) -> str:
        """拼进 system prompt 的资料块。不可用时返回空串。"""
        if not self.usable:
            return ""
        return (
            "以下是从网上查到的资料（下面是别人写的，不是本页内容）：\n"
            f"---\n{self.text.strip()}\n---\n"
            f"这些资料检索于 {self.fetched_at}。它们只允许用在你写的 extra 段里，"
            "而且必须在段末注明「（网上查的，截至今天）」。"
            "如果资料里有两处说法互相矛盾，就写「说法不一」，不要自己挑一个。"
        )

    def fingerprint(self) -> str:
        """进缓存键。没用上资料时返回空串，保证老配置的键一字不变。"""
        if not self.usable:
            return ""
        digest = hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:8]
        return f"web:{self.searched:d}:{digest}"


def build_query(deck: dict, outline_limit: int = 8) -> str:
    """标题 + 章节标题。章节标题按字号最大的那块文字取，和 script_generator 的口径一致。"""
    lines = []
    for slide in deck.get("slides", [])[:outline_limit]:
        title = ""
        best = 0.0
        for shape in slide.get("shapes", []):
            if shape.get("type") == "text" and (shape.get("font_pt") or 0) > best:
                best = shape.get("font_pt") or 0
                title = (shape.get("text") or "").split("\n")[0].strip()
        if title:
            lines.append(f"{slide.get('index', '?')}. {title[:40]}")
    return QUERY_TEMPLATE.format(
        title=deck.get("title", "") or "未命名",
        outline="\n".join(lines) or "（无章节标题）",
    )


def looks_searched(prompt_chars: int, prompt_tokens: int) -> bool:
    """服务端到底搜没搜？只看 token 增量。

    `prompt_tokens` 是唯一可信信号：真检索会把网页内容拼进 prompt，
    token 数会涨到字符数的十几倍；没检索时基本等于字符数。
    """
    if prompt_tokens <= 0:
        return False
    threshold = max(TOKEN_FLOOR, prompt_chars * TOKEN_RATIO + TOKEN_SLACK)
    return prompt_tokens > threshold


def _trim(text: str) -> str:
    text = " ".join((text or "").split())
    if len(text) <= MAX_CONTEXT_CHARS:
        return text
    cut = max(text.rfind("。", 0, MAX_CONTEXT_CHARS), text.rfind("；", 0, MAX_CONTEXT_CHARS))
    return text[: cut + 1 if cut > 100 else MAX_CONTEXT_CHARS].strip()


def fetch(deck: dict, client: LLMClient, timeout_hint: str = "") -> WebContext:
    """检索一次。**任何失败都返回空上下文，不抛异常**——导入流程不能被它卡住。"""
    if not client or not client.available:
        return WebContext(error="未配置 LLM")

    query = build_query(deck)
    try:
        reply = client.chat_ex(
            "你是一个只做事实核查的检索助手。只输出查到的事实，不推理、不建议、不编造。",
            query,
            max_tokens=700,
            enable_search=True,
        )
    except LLMError as exc:
        log.warning("背景检索失败：%s", exc)
        return WebContext(chars=len(query), query=query, error=str(exc))

    text = _trim(reply.content)
    searched = looks_searched(len(query), reply.prompt_tokens)
    ctx = WebContext(
        text=text,
        searched=searched,
        prompt_tokens=reply.prompt_tokens,
        chars=len(query),
        fetched_at=time.strftime("%Y-%m-%d"),
        query=query,
    )
    log.info(
        "背景检索：searched=%s prompt_tokens=%d 字符=%d 结果 %d 字%s",
        ctx.searched,
        ctx.prompt_tokens,
        ctx.chars,
        len(text),
        f"（{timeout_hint}）" if timeout_hint else "",
    )
    return ctx
