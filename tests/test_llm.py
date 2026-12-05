"""LLM 请求体组装 + 空返回守卫：全部脱网，不发真实请求。

这几个用例守的是接入当天踩出来的两个坑：
1. `enable_thinking` 不能无脑下发 —— OpenAI 官方接口遇到不认识的字段直接 400；
2. 思考型模型会把 `max_tokens` 花在 reasoning 上，正文返回空字符串，
   必须当错误抛出去让上层重试/降级，不能当成功往下传。
"""
from __future__ import annotations

import json

import pytest


def _client(**llm_kwargs):
    from infra.llm import LLMClient, LLMConfig

    return LLMClient(LLMConfig(base_url="https://example.com/v1", model="m", api_key="k", **llm_kwargs))


class _FakeResp:
    def __init__(self, body: dict):
        self._data = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_body(content: str, reasoning: str = "", finish: str = "stop") -> dict:
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": content, "reasoning_content": reasoning},
                "finish_reason": finish,
            }
        ]
    }


# ---------------------------------------------------------------- 请求体
def test_no_thinking_field_by_default():
    """没显式配置就不下发 enable_thinking，否则 OpenAI 会 400。"""
    body = _client().payload("sys", "user")
    assert "enable_thinking" not in body
    assert body["model"] == "m"
    assert body["messages"][0]["role"] == "system"


def test_thinking_false_is_sent():
    body = _client(enable_thinking=False).payload("sys", "user")
    assert body["enable_thinking"] is False


def test_max_tokens_comes_from_config_and_can_override():
    assert _client(max_tokens=3000).payload("s", "u")["max_tokens"] == 3000
    assert _client(max_tokens=3000).payload("s", "u", max_tokens=500)["max_tokens"] == 500


def test_from_settings_reads_new_keys_and_ignores_bad_values():
    from infra.llm import LLMConfig

    cfg = LLMConfig.from_settings(
        {"llm": {"base_url": "https://x/v1", "model": "m", "api_key": "k",
                 "max_tokens": 800, "enable_thinking": "false"}}   # 字符串不是 bool
    )
    assert cfg.max_tokens == 800
    assert cfg.enable_thinking is None, "非 bool 一律当「不下发」，别把字符串塞进请求体"

    cfg2 = LLMConfig.from_settings(
        {"llm": {"base_url": "https://x/v1/", "model": "m", "api_key": "k", "enable_thinking": False}}
    )
    assert cfg2.base_url == "https://x/v1", "结尾斜杠要去掉，否则拼出 //chat/completions"
    assert cfg2.enable_thinking is False


def test_available_needs_all_three():
    from infra.llm import LLMClient, LLMConfig

    assert not LLMClient(LLMConfig(base_url="https://x/v1", model="m")).available
    assert _client().available


# ---------------------------------------------------------------- 空返回
def test_empty_content_raises(monkeypatch):
    """思考吃光预算时的真实返回：content 空、reasoning 一堆。必须报错，不能返回空串。"""
    import urllib.request

    from infra.llm import LLMError

    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda *a, **k: _FakeResp(_fake_body("", reasoning="想了很多" * 100, finish="length")),
    )
    with pytest.raises(LLMError) as exc:
        _client().chat("sys", "user")
    msg = str(exc.value)
    assert "空内容" in msg and "max_tokens" in msg


def test_normal_content_is_returned(monkeypatch):
    import urllib.request

    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda *a, **k: _FakeResp(_fake_body('{"slides":[]}', reasoning="想一想")),
    )
    assert _client().chat("sys", "user") == '{"slides":[]}'
