"""LLM 网关 —— 所有对大模型的调用都从这里走。

为什么必须有这一层（而不是各处直接调 SDK）：
    1. 重试/超时/降级策略统一，不用每个调用点写一遍
    2. 测试时可以整体替换成假客户端（不花钱）
    3. 能统一统计 token 消耗、按模块归因

⚠️ 本模块即设计文档 §5.8 的 LLMGateway，接口规格见 §6。
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from contractnet.core.types import LLMResponse

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover

    def load_dotenv(*args, **kwargs):
        return False


logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = {408, 409, 425, 429}
_RETRYABLE_NAMES = {
    "APIConnectionError",
    "APITimeoutError",
    "ConnectTimeout",
    "ReadTimeout",
    "TimeoutException",
    "InternalServerError",
    "ServiceUnavailableError",
}


class LLMError(Exception):
    """LLM 调用失败。"""


class LLMGateway:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        *,
        client: Any = None,
        max_retries: int = 3,
        base_delay: float = 0.5,
        module: str = "default",
        timeout: float | None = 30.0,
    ) -> None:
        load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
        self.api_key = api_key or os.environ.get("CONTRACTNET_API_KEY", "")
        self.base_url = base_url or os.environ.get("CONTRACTNET_BASE_URL", "")
        self.model = model or os.environ.get("CONTRACTNET_MODEL", "")
        self._client = client
        self.max_retries = max(0, max_retries)
        self.base_delay = max(0.0, base_delay)
        self.module = module
        self.timeout = timeout
        self._used_tokens = 0
        self.usage_by_module: dict[str, dict[str, int]] = {}

    def complete(self, prompt: str, **opts) -> str:
        """单轮补全，返回纯文本。失败抛 LLMError。"""
        messages = [{"role": "user", "content": prompt}]
        response = self._request(messages, tools=None, **opts)
        content = self._content_of(response)
        self._account(response)
        return content

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        **opts,
    ) -> LLMResponse:
        """多轮对话 + 工具定义，供 ReAct 循环使用。"""
        raise NotImplementedError("chat 在后续 PR 实现")

    def _client_or_create(self):
        if self._client is None:
            from openai import OpenAI

            kwargs: dict[str, Any] = {
                "api_key": self.api_key or None,
                "base_url": self.base_url or None,
            }
            if self.timeout is not None:
                kwargs["timeout"] = self.timeout
            self._client = OpenAI(**kwargs)
        return self._client

    def _request(self, messages: list[dict], tools: list[dict] | None = None, **opts):
        kwargs = dict(opts)
        if self.model:
            kwargs.setdefault("model", self.model)
        kwargs.setdefault("messages", messages)
        if tools is not None:
            kwargs.setdefault("tools", tools)
        if self.timeout is not None:
            kwargs.setdefault("timeout", self.timeout)

        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return self._client_or_create().chat.completions.create(**kwargs)
            except Exception as exc:
                if not self._is_retryable(exc):
                    raise LLMError(f"非可重试错误，快速失败: {exc}") from exc
                last = exc
                if attempt >= self.max_retries:
                    break
                delay = self.base_delay * (2**attempt)
                logger.warning(
                    "LLM 调用失败（第 %s 次），%.2fs 后重试: %s", attempt + 1, delay, exc
                )
                if delay:
                    time.sleep(delay)
        raise LLMError(f"重试 {self.max_retries} 次仍失败: {last}") from last

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(exc, "status", None)
        if status in _RETRYABLE_STATUS:
            return True
        if isinstance(status, int) and 500 <= status < 600:
            return True
        if type(exc).__name__ in _RETRYABLE_NAMES:
            return True
        return isinstance(exc, (TimeoutError, ConnectionError))

    @staticmethod
    def _content_of(response: Any) -> str:
        try:
            return response.choices[0].message.content or ""
        except (AttributeError, IndexError, TypeError) as exc:
            raise LLMError(f"响应结构异常: {exc}") from exc

    @staticmethod
    def _usage_of(response: Any) -> tuple[int | None, int | None, int | None]:
        usage = getattr(response, "usage", None)
        if usage is None:
            return None, None, None
        return (
            getattr(usage, "prompt_tokens", None),
            getattr(usage, "completion_tokens", None),
            getattr(usage, "total_tokens", None),
        )

    def _account(self, response: Any) -> None:
        prompt_tokens, completion_tokens, total_tokens = self._usage_of(response)
        if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
            total_tokens = prompt_tokens + completion_tokens
        bucket = self.usage_by_module.setdefault(
            self.module,
            {
                "calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "unknown_usage": 0,
            },
        )
        bucket["calls"] += 1
        if prompt_tokens is None or completion_tokens is None or total_tokens is None:
            bucket["unknown_usage"] += 1
        for name, value in (
            ("prompt_tokens", prompt_tokens),
            ("completion_tokens", completion_tokens),
            ("total_tokens", total_tokens),
        ):
            if value is not None:
                bucket[name] += value
        if total_tokens is not None:
            self._used_tokens += total_tokens
        elif prompt_tokens is not None and completion_tokens is not None:
            self._used_tokens += prompt_tokens + completion_tokens
