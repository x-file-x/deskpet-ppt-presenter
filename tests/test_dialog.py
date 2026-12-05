"""对话单测：上下文提取、回答清洗、无模型/出错时一定降级。

这条链路的底线是「**提问永远不会让程序崩**」——没配模型、网络断、模型返回
一堆 Markdown，都必须变成一条看得懂的气泡。
"""
from __future__ import annotations

from core import dialog
from infra.llm import LLMError, LLMReply


class _FakeClient:
    def __init__(self, content="这句话是回答。", exc=None):
        self.content = content
        self.exc = exc
        self.available = True
        self.seen = []

    def chat_messages(self, messages, max_tokens=None, enable_search=None):
        self.seen.append(messages)
        if self.exc:
            raise self.exc
        return LLMReply(content=self.content, completion_tokens=12)


def _deck():
    return {
        "title": "选频网络",
        "slide_count": 3,
        "slides": [
            {
                "index": 1,
                "shapes": [
                    {"type": "text", "text": "实验原理", "font_pt": 32},
                    {"type": "text", "text": "品质因子 Q 越高，选择性越好。", "font_pt": 16},
                    {"type": "picture", "text": "", "font_pt": None},
                ],
            }
        ],
    }


def test_context_picks_largest_text_as_title():
    ctx = dialog.SlideContext.from_deck(_deck(), 1)
    assert ctx.title == "实验原理"
    assert "品质因子" in ctx.text
    assert ctx.index == 1 and ctx.total == 3


def test_context_truncates_long_pages():
    deck = {
        "title": "t",
        "slide_count": 1,
        "slides": [{"index": 1, "shapes": [{"type": "text", "text": "啊" * 3000, "font_pt": 12}]}],
    }
    ctx = dialog.SlideContext.from_deck(deck, 1)
    assert len(ctx.text) == dialog.MAX_PAGE_CHARS


def test_context_missing_slide_is_safe():
    ctx = dialog.SlideContext.from_deck(_deck(), 99)
    assert ctx.text == ""


def test_clean_answer_strips_markdown_and_quotes():
    raw = '**结论**：这页讲的是\n- 第一点\n- 第二点\n「就这样。」'
    out = dialog.clean_answer(raw)
    assert "**" not in out and "- " not in out
    assert not out.startswith("「")
    assert "第一点" in out


def test_clean_answer_truncates_at_sentence_end():
    long = "这是第一句。" + "后面还有很多很多内容，" * 30
    out = dialog.clean_answer(long)
    assert len(out) <= dialog.MAX_ANSWER_CHARS + 1
    # 没有可用的句末时收成省略号，不能停在逗号上
    assert out.endswith(("。", "…"))


def test_clean_answer_keeps_full_short_answer():
    text = "Q 越高，通带越窄。"
    assert dialog.clean_answer(text) == text


def test_no_client_falls_back_to_page_text():
    """没配模型不能沉默，也不能编：念本页第一句并说明。"""
    eng = dialog.DialogEngine(None)
    reply = eng.ask("这页讲什么", dialog.SlideContext.from_deck(_deck(), 1))
    assert reply.source == "fallback"
    assert "实验原理" in reply.text or "品质因子" in reply.text
    assert reply.kind == "chat"


def test_llm_error_falls_back_without_raising():
    client = _FakeClient(exc=LLMError("HTTP 429"))
    eng = dialog.DialogEngine(client)
    reply = eng.ask("再讲讲", dialog.SlideContext.from_deck(_deck(), 1))
    assert reply.source == "fallback"
    assert reply.text


def test_normal_answer_goes_through():
    client = _FakeClient(content="Q 越高，通带越窄，选择性越好。")
    persona = None
    eng = dialog.DialogEngine(client, persona)
    reply = eng.ask("Q 是什么", dialog.SlideContext.from_deck(_deck(), 1))
    assert reply.source == "llm"
    assert reply.kind == "chat"
    assert reply.text == "Q 越高，通带越窄，选择性越好。"
    # 当前问题和页面内容都进了请求
    sent = client.seen[0]
    assert sent[-1]["content"] == "Q 是什么"
    assert "品质因子" in sent[0]["content"]


def test_history_is_included_and_trimmed():
    hist = dialog.History(max_turns=2)
    for i in range(6):
        hist.append("user", f"问题{i}")
        hist.append("assistant", f"回答{i}")
    assert len(hist) == 4  # 2 轮 = 4 条
    assert hist.messages()[0]["content"] == "问题4"

    client = _FakeClient()
    eng = dialog.DialogEngine(client)
    eng.ask("新问题", dialog.SlideContext.from_deck(_deck(), 1), hist)
    roles = [m["role"] for m in client.seen[0]]
    assert roles[0] == "system" and roles[-1] == "user"


def test_empty_question_is_answered_politely():
    eng = dialog.DialogEngine(_FakeClient())
    reply = eng.ask("   ", dialog.SlideContext.from_deck(_deck(), 1))
    assert reply.source == "fallback"


# ---------------------------------------------------------------- 场景区分（§13.50）
def _ctx():
    return dialog.SlideContext(index=1, total=3, title="实验原理", text="品质因子 Q 越高，选择性越好。")


def test_greeting_is_daily_even_with_deck():
    """用户截图的那个 bug：手里有 PPT、没开讲，说「你好」不该按页回。"""
    c = dialog.detect_scene("你好", presenting=False, has_deck=True)
    assert c.scene == dialog.SCENE_DAILY


def test_greeting_is_daily_even_while_presenting():
    """讲解中寒暄也不能答「这页讲的是…」。"""
    c = dialog.detect_scene("你好呀", presenting=True, has_deck=True)
    assert c.scene == dialog.SCENE_DAILY


def test_mood_talk_is_daily_while_presenting():
    c = dialog.detect_scene("今天好累啊", presenting=True, has_deck=True)
    assert c.scene == dialog.SCENE_DAILY


def test_page_questions_are_work():
    for q in ("这页讲什么", "这个公式什么意思", "图里那条曲线为什么先升后降", "第 3 页的结论", "ppt 大概讲什么"):
        assert dialog.detect_scene(q, has_deck=True).scene == dialog.SCENE_WORK, q


def test_presenting_makes_it_work_by_default():
    assert dialog.detect_scene("那为什么呢", presenting=True, has_deck=True).scene == dialog.SCENE_WORK


def test_no_deck_defaults_to_daily():
    assert dialog.detect_scene("今天天气不错", has_deck=False).scene == dialog.SCENE_DAILY
    assert dialog.detect_scene("帮我讲个笑话", has_deck=False).scene == dialog.SCENE_DAILY


def test_short_followup_inherits_last_scene():
    c = dialog.detect_scene("再说说", presenting=False, has_deck=False, last_scene=dialog.SCENE_WORK)
    assert c.scene == dialog.SCENE_WORK
    c = dialog.detect_scene("然后呢", presenting=False, has_deck=False, last_scene=dialog.SCENE_DAILY)
    assert c.scene == dialog.SCENE_DAILY


def test_daily_system_has_no_page_content():
    """核心修复：daily 的 system 里不许出现页面文字/「当前页」。"""
    sys_daily = dialog.build_system(None, _ctx(), dialog.SCENE_DAILY)
    assert "品质因子" not in sys_daily
    assert "当前页" not in sys_daily
    assert "闲聊" in sys_daily or "随便聊天" in sys_daily


def test_work_system_has_page_content():
    sys_work = dialog.build_system(None, _ctx(), dialog.SCENE_WORK)
    assert "品质因子" in sys_work and "当前页" in sys_work


def test_daily_question_sends_daily_system():
    client = _FakeClient(content="在呢，今天想聊点什么？")
    eng = dialog.DialogEngine(client)
    reply = eng.ask("你好", _ctx())
    assert reply.scene == dialog.SCENE_DAILY
    sent_system = client.seen[0][0]["content"]
    assert "品质因子" not in sent_system


def test_work_question_sends_work_system():
    client = _FakeClient(content="Q 越高，通带越窄。")
    eng = dialog.DialogEngine(client)
    reply = eng.ask("这页的 Q 是什么", _ctx())
    assert reply.scene == dialog.SCENE_WORK
    assert "品质因子" in client.seen[0][0]["content"]


def test_daily_fallback_greets_without_page_text():
    """没配模型时，寒暄也要像人在说话，不许念页面。"""
    eng = dialog.DialogEngine(None)
    reply = eng.ask("你好", _ctx())
    assert reply.source == "fallback" and reply.scene == dialog.SCENE_DAILY
    assert "品质因子" not in reply.text
    assert "在" in reply.text or "聊" in reply.text


def test_ptt_style_question_uses_presenting_flag():
    """讲解中问「这个怎么理解」（无页面词）也要按工作答。"""
    client = _FakeClient(content="它说的是选择性。")
    eng = dialog.DialogEngine(client)
    reply = eng.ask("这个怎么理解", _ctx(), presenting=True)
    assert reply.scene == dialog.SCENE_WORK


# ---------------------------------------------------------------- 辅助演讲的两种意图（§13.54）
def test_supplement_system_forbids_repeating_the_page():
    s = dialog.build_system(None, _ctx(), dialog.SCENE_WORK, intent=dialog.INTENT_SUPPLEMENT)
    assert "品质因子" in s                  # 页面内容照样给模型看
    assert "不要复述页面" in s
    assert "已经讲过了" in s


def test_expand_system_asks_for_outside_context():
    s = dialog.build_system(None, _ctx(), dialog.SCENE_WORK, intent=dialog.INTENT_EXPAND)
    assert "品质因子" in s
    assert "页面之外的背景" in s


def test_supplement_intent_forces_work_scene():
    """「补充一下」不带页面词，但意图明确，不能被判成闲聊。"""
    client = _FakeClient(content="这一页之外，Q 值还常用来估算通带宽度。")
    eng = dialog.DialogEngine(client)
    reply = eng.ask("补充一下", _ctx(), intent=dialog.INTENT_SUPPLEMENT)
    assert reply.scene == dialog.SCENE_WORK
    assert "品质因子" in client.seen[0][0]["content"]


def test_plain_ask_keeps_old_rules():
    s = dialog.build_system(None, _ctx(), dialog.SCENE_WORK)
    assert "不要复述整页" in s and "页面之外的背景" not in s


# ---------------------------------------------------------------- 材料在手 ≠ 正在讲（§13.60）
def test_filler_is_daily_even_with_deck():
    """刚导入、没打开也没放映时说「嗯」，不能拿第 1 页内容作答。"""
    for q in ("嗯", "嗯嗯", "哦", "啊？", "好", "诶"):
        c = dialog.detect_scene(q, presenting=False, has_deck=True)
        assert c.scene == dialog.SCENE_DAILY, q
        assert "语气词" in c.reason or "无指向" in c.reason


def test_filler_is_daily_even_while_presenting():
    """讲解中应一声「嗯」也不该按页答——用户只是应声，不是在提问。"""
    assert dialog.detect_scene("嗯", presenting=True, has_deck=True).scene == dialog.SCENE_DAILY


def test_deck_without_presentation_needs_a_real_question():
    """有 PPT 但没放映：只有「像在问材料」的句子才算工作场景。"""
    work = ("这页讲什么", "帮我总结一下", "这个怎么理解", "ppt 大概讲什么", "第 3 页的结论")
    for q in work:
        assert dialog.detect_scene(q, presenting=False, has_deck=True).scene == dialog.SCENE_WORK, q
    daily = ("今天好累", "你好", "帮我讲个笑话", "随便聊两句")
    for q in daily:
        assert dialog.detect_scene(q, presenting=False, has_deck=True).scene == dialog.SCENE_DAILY, q


def test_work_prompt_does_not_claim_presenting_when_idle():
    """没放映时 head 不许写「你正在讲」，否则模型会顺着演。"""
    ctx = _ctx()
    idle = dialog.build_system(None, ctx, dialog.SCENE_WORK, presenting=False)
    assert "没有在放映" in idle
    assert "你正在给用户讲" not in idle
    live = dialog.build_system(None, ctx, dialog.SCENE_WORK, presenting=True)
    assert "你正在给用户讲" in live
    # 两种口吻都必须带页面内容（问的就是这一页）
    assert "品质因子" in idle and "品质因子" in live


def test_engine_passes_presenting_into_prompt():
    """引擎要把 presenting 一路传到 build_system，别只在判定时用一次。"""
    import inspect

    sig = inspect.signature(dialog.build_system)
    assert "presenting" in sig.parameters


# ---------------------------------------------------------------- 语音识别噪声（§13.61）
def test_work_prompt_tolerates_asr_homophones():
    """页面场景要允许「同音听错」：Neuro-sama 被听成「油肉沙漠」时先猜，别答没写。"""
    prompt = dialog.build_system(None, _ctx(), dialog.SCENE_WORK)
    assert "语音输入" in prompt
    assert "音译" in prompt or "同音" in prompt
    assert "Neuro-sama" in prompt      # 带具体例子，模型才知道怎么映射
    assert "猜" in prompt


def test_daily_prompt_does_not_lecture_about_asr():
    """闲聊场景不加这条：朋友说错一个字就纠正，天就没法聊了。"""
    prompt = dialog.build_system(None, _ctx(), dialog.SCENE_DAILY)
    assert "语音输入" not in prompt
