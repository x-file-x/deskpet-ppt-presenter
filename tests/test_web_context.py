"""联网检索与延伸科普的测试。

三条要守住的线：
1. 开关关着时，请求体与以前**逐字节一致**（老配置不受影响）；
2. 「有没有真的搜到」只能由 token 增量判定，不能听模型自己说；
3. 「延伸」段里出现的数字，必须在本页或检索资料里找得到。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from core import script_generator, script_validator, web_context  # noqa: E402
from infra.llm import LLMClient, LLMConfig, LLMError, LLMReply  # noqa: E402


def _cfg(**kw) -> LLMConfig:
    base = dict(base_url="https://example.invalid/v1", model="m", api_key="k")
    base.update(kw)
    return LLMConfig(**base)


# ------------------------------------------------------------------ 请求体
def test_payload_omits_search_by_default():
    """默认不下发 enable_search：老配置的请求与以前一字不差。"""
    body = LLMClient(_cfg()).payload("s", "u")
    assert "enable_search" not in body
    assert set(body) == {"model", "temperature", "max_tokens", "messages"}


def test_payload_sends_search_only_when_asked():
    client = LLMClient(_cfg())
    assert client.payload("s", "u", enable_search=True)["enable_search"] is True
    # 显式 False 也不下发，避免给不认这个字段的服务添麻烦
    assert "enable_search" not in client.payload("s", "u", enable_search=False)


def test_config_reads_search_flag():
    assert LLMConfig.from_settings({"llm": {"enable_search": True}}).enable_search is True
    # 非 bool 一律当没配，别让 "yes" 之类的字符串混进请求体
    assert LLMConfig.from_settings({"llm": {"enable_search": "yes"}}).enable_search is False
    assert LLMConfig.from_settings({}).enable_search is False


# ------------------------------------------------------------------ 检索判定
def test_looks_searched_uses_token_inflation():
    # 实测校准：198 字符的提问，没搜是 153 tokens，搜了是 2801
    assert not web_context.looks_searched(198, 153)
    assert web_context.looks_searched(291, 2801)
    # 没有任何 token 信息时一律判「没搜」，宁可不标来源
    assert not web_context.looks_searched(300, 0)


def test_looks_searched_rejects_short_prompt_with_few_tokens():
    """prompt 很短但 token 也不多 —— 不能因为「短」就误判成搜过。"""
    assert not web_context.looks_searched(40, 380)


# ------------------------------------------------------------------ fetch
class _FakeClient:
    available = True
    config = LLMConfig(model="fake")

    def __init__(self, reply=None, error=None):
        self._reply = reply
        self._error = error

    def chat_ex(self, system, user, max_tokens=None, enable_search=None):
        if self._error:
            raise self._error
        return self._reply


def _deck_texts():
    return {
        "title": "测试主题",
        "slides": [
            {
                "index": 1,
                "shapes": [{"id": "s1", "type": "text", "text": "标题", "font_pt": 32}],
            }
        ],
    }


def test_fetch_marks_searched_when_tokens_inflate():
    ctx = web_context.fetch(
        _deck_texts(), _FakeClient(LLMReply(content="查到一些东西", prompt_tokens=2801))
    )
    assert ctx.searched is True
    assert ctx.usable is True
    assert "网上查到" in ctx.block()
    assert ctx.fingerprint().startswith("web:1:")


def test_fetch_is_not_usable_when_no_search_happened():
    """模型说「没有查到」且 token 没涨 → 不可用，此时 block() 必须是空串。"""
    ctx = web_context.fetch(
        _deck_texts(), _FakeClient(LLMReply(content="没有查到。", prompt_tokens=153))
    )
    assert ctx.searched is False
    assert ctx.usable is False
    assert ctx.block() == ""
    assert ctx.fingerprint() == ""


def test_fetch_never_raises(data_root):
    """检索失败不能让导入流程崩，必须退化成空上下文。"""
    ctx = web_context.fetch(_deck_texts(), _FakeClient(error=LLMError("网络挂了")))
    assert ctx.usable is False
    assert "网络挂了" in ctx.error


# ------------------------------------------------------------------ 延伸段
def test_prompt_gains_extra_rules_only_when_enabled():
    plain = script_generator.system_prompt(1, None)
    with_extra = script_generator.system_prompt(1, None, extra_max=1)
    assert "extra" not in plain
    assert "extra" in with_extra
    # 没检索资料时，规则里必须明确「不许写网上查的」
    assert "不许写「网上查的」" in with_extra


def test_prompt_with_web_requires_citation():
    ctx = web_context.WebContext(text="某资料", searched=True, fetched_at="2026-11-07")
    prompt = script_generator.system_prompt(1, None, extra_max=1, web=ctx)
    assert "网上查的，截至今天" in prompt
    assert "某资料" in prompt


def test_validator_keeps_extra_kind():
    """`kind` 白名单漏了 extra 时，它会被静默当成 fact —— 这里守住。"""
    deck = {"slides": [{"index": 1, "shapes": [{"id": "s1", "type": "text", "text": "内容"}]}]}
    script = {
        "slides": [
            {
                "index": 1,
                "segments": [
                    {"text": "这是延伸说明，讲的是口径问题不是数据。", "kind": "extra", "source": "web"}
                ],
            }
        ]
    }
    cleaned, _ = script_validator.validate_script(deck, script, rate=12, min_chars=5, max_chars=60)
    seg = cleaned["slides"][0]["segments"][0]
    assert seg["kind"] == "extra"
    assert seg["source"] == "web"


def test_audit_flags_numbers_not_on_page():
    deck = {
        "slides": [
            {"index": 1, "notes": "", "shapes": [{"id": "s1", "type": "text", "text": "复购率 41%"}]}
        ]
    }
    slides = [
        {
            "index": 1,
            "segments": [
                {"text": "复购率 41%，这个数还行。", "kind": "extra"},
                {"text": "行业里普遍在 78% 左右。", "kind": "extra"},
            ],
        }
    ]
    issues = script_generator.audit_extra_numbers(deck, slides, None)
    assert issues, "编出来的 78 应该被抓到"
    assert slides[0]["segments"][0].get("warn") is None
    assert slides[0]["segments"][1]["warn"] is True
    assert "78" in issues[0]


def test_audit_allows_numbers_from_web_context():
    deck = {
        "slides": [{"index": 1, "notes": "", "shapes": [{"id": "s1", "type": "text", "text": "无数字"}]}]
    }
    web = web_context.WebContext(text="资料里提到 2024 年的口径", searched=True)
    slides = [{"index": 1, "segments": [{"text": "资料是 2024 年的口径。", "kind": "extra"}]}]
    assert script_generator.audit_extra_numbers(deck, slides, web) == []
