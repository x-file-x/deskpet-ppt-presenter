"""LLM 客户端：OpenAI 兼容的 /chat/completions，用标准库 urllib，不引第三方 SDK。

MVP 允许「没有 key」：调用方自行降级到本地规则脚本生成（见 core/script_generator.py）。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from infra import log

log = log.get("llm")


class LLMError(RuntimeError):
    pass


@dataclass
class LLMReply:
    """一次调用的完整结果。

    `prompt_tokens` 是判定「联网检索到底有没有发生」的唯一可靠依据，见
    `core/web_context.py`：服务端自己决定搜不搜，光看请求参数看不出来。
    """

    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str = ""


@dataclass
class LLMConfig:
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    temperature: float = 0.3
    timeout: int = 60
    max_tokens: int = 3000
    # 思考型模型（DeepSeek/Qwen3 这类）会先吐一大段 reasoning_content，
    # 它和正文字共用一个 max_tokens 预算：预算给小了，正文就是空字符串。
    # False = 要求服务端跳过思考；None = 不下发这个字段（OpenAI 等不认它的服务会报 400）。
    enable_thinking: bool | None = None
    # 联网搜索。False 时**完全不进请求体**，保证老配置的请求与以前逐字节一致。
    enable_search: bool = False

    @classmethod
    def from_settings(cls, settings: dict) -> "LLMConfig":
        llm = settings.get("llm", {})
        # 环境变量优先，方便临时换 key 而不改配置文件
        key = os.environ.get("DESKPET_LLM_KEY") or llm.get("api_key", "")
        base = os.environ.get("DESKPET_LLM_BASE_URL") or llm.get("base_url", "")
        model = os.environ.get("DESKPET_LLM_MODEL") or llm.get("model", "")
        thinking = llm.get("enable_thinking", None)
        if not isinstance(thinking, bool):
            thinking = None
        search = llm.get("enable_search", False)
        if not isinstance(search, bool):
            search = False
        return cls(
            base_url=base.rstrip("/"),
            model=model,
            api_key=key,
            temperature=float(llm.get("temperature", 0.3)),
            max_tokens=int(llm.get("max_tokens") or 3000),
            enable_thinking=thinking,
            enable_search=search,
        )

    @property
    def usable(self) -> bool:
        return bool(self.base_url and self.model and self.api_key)


class LLMClient:
    def __init__(self, config: LLMConfig):
        self.config = config

    @property
    def available(self) -> bool:
        return self.config.usable

    def payload(
        self, system: str, user: str, max_tokens: int | None = None, enable_search: bool | None = None
    ) -> dict:
        """组装请求体。抽出来是为了能脱网单测（见 tests/test_llm.py）。

        `enable_search` 传 None 时取配置值；只有 True 才进请求体 ——
        关着的时候请求与「没有这个功能」时完全一样，老配置的缓存与行为都不受影响。
        """
        return self.payload_messages(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens,
            enable_search,
        )

    def payload_messages(
        self, messages: list[dict], max_tokens: int | None = None, enable_search: bool | None = None
    ) -> dict:
        """多轮对话用的请求体。`payload()` 就是它的两条消息特例。"""
        body = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "max_tokens": int(max_tokens or self.config.max_tokens),
            "messages": messages,
        }
        # 只有显式配置了才下发：OpenAI 官方接口遇到不认识的字段会直接 400
        if self.config.enable_thinking is not None:
            body["enable_thinking"] = self.config.enable_thinking
        search = self.config.enable_search if enable_search is None else enable_search
        if search:
            body["enable_search"] = True
        return body

    def chat(
        self, system: str, user: str, max_tokens: int | None = None, enable_search: bool | None = None
    ) -> str:
        return self.chat_ex(system, user, max_tokens, enable_search).content

    def chat_ex(
        self, system: str, user: str, max_tokens: int | None = None, enable_search: bool | None = None
    ) -> LLMReply:
        """跟 `chat()` 一样，但把 usage 一起带回来。"""
        return self._post(self.payload(system, user, max_tokens, enable_search))

    def chat_messages(
        self, messages: list[dict], max_tokens: int | None = None, enable_search: bool | None = None
    ) -> LLMReply:
        """多轮对话。老路径（`chat` / `chat_ex`）一行没动 —— 讲稿生成不受影响。"""
        return self._post(self.payload_messages(messages, max_tokens, enable_search))

    def _post(self, body: dict) -> LLMReply:
        """发一次请求并校验响应。所有网络/结构问题都转成 LLMError。"""
        if not self.available:
            raise LLMError("未配置 LLM（base_url/model/api_key 任一为空）")

        url = f"{self.config.base_url}/chat/completions"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            raise LLMError(f"HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise LLMError(f"请求失败：{exc}") from exc

        try:
            choice = data["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError) as exc:
            raise LLMError(f"响应结构不符合预期：{str(data)[:200]}") from exc

        content = message.get("content") or ""
        if not content.strip():
            # 思考型模型的典型故障：reasoning 把 token 吃光，正文是空的。
            # 这里明确报错，让上层重试/降级，别把空字符串当成功往下传。
            reason = choice.get("finish_reason", "?")
            think = len(message.get("reasoning_content") or "")
            raise LLMError(
                f"模型返回空内容（finish_reason={reason}，思考 {think} 字）；"
                f"多半是 max_tokens 不够，调大或设 enable_thinking=false"
            )
        usage = data.get("usage") or {}
        return LLMReply(
            content=content,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            finish_reason=str(choice.get("finish_reason") or ""),
        )
