"""LLM 网关 —— 所有对大模型的调用都从这里走。

为什么必须有这一层（而不是各处直接调 SDK）：
    1. 重试/超时/降级策略统一，不用每个调用点写一遍
    2. 测试时可以整体替换成假客户端（不花钱）
    3. 能统一统计 token 消耗、按模块归因

⚠️ 本模块即设计文档 §5.8 的 LLMGateway，接口规格见 §6。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from contractnet.core.types import LLMResponse, ToolCall

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover

    def load_dotenv(*args, **kwargs):  # type: ignore[misc]
        return False


logger = logging.getLogger(__name__)

_DEFAULT_SESSION_ID = "contractnet-default"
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
        budget_tokens: int | None = None,
        record_path: str | Path | None = None,
        replay_path: str | Path | None = None,
        module: str = "default",
        timeout: float | None = None,
        session_id: str | None = None,
    ) -> None:
        load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
        self.api_key = api_key or os.environ.get("CONTRACTNET_API_KEY", "")
        self.base_url = base_url or os.environ.get("CONTRACTNET_BASE_URL", "")
        self.model = model or os.environ.get("CONTRACTNET_MODEL", "")
        env_session_id = os.environ.get("CONTRACTNET_SESSION_ID", "")
        self._session_explicit = bool(session_id or env_session_id)
        self.session_id = session_id or env_session_id or _DEFAULT_SESSION_ID
        self._client = client
        self.max_retries = max(0, max_retries)
        self.base_delay = max(0.0, base_delay)
        self.budget_tokens = budget_tokens
        self.record_path = Path(record_path) if record_path else None
        self.replay_path = Path(replay_path) if replay_path else None
        self.module = module
        # 超时：默认 120s。长输出（整段代码 / 文档）实测 30~50s，30s 会把正常响应判成超时。
        # 可用 CONTRACTNET_TIMEOUT 覆盖；设 0 或负数表示不设超时（交给 SDK）。
        # 回退到旧行为：CONTRACTNET_TIMEOUT=30
        if timeout is None:
            timeout = float(os.environ.get("CONTRACTNET_TIMEOUT", "120") or 120)
        self.timeout = timeout if timeout > 0 else None

        self._cache: dict[str, Any] = {}
        self._replay: dict[str, Any] = self._load_replay()
        self._used_tokens = 0
        self.usage_by_module: dict[str, dict[str, int]] = {}

    def complete(self, prompt: str, **opts) -> str:
        """单轮补全，返回纯文本。失败抛 LLMError。"""
        messages = [{"role": "user", "content": prompt}]
        key = self._key(messages, None, opts, mode="complete")

        if key in self._cache:
            value = self._cache[key]
            if not isinstance(value, str):
                raise LLMError("缓存类型异常：complete 命中非文本响应")
            return value
        if self.replay_path is not None:
            if key in self._replay:
                value = self._replay[key]
                if not isinstance(value, str):
                    raise LLMError("回放类型异常：complete 命中非文本响应")
                self._cache[key] = value
                return value
            raise LLMError("回放未命中：录制里没有这条 prompt")

        self._check_budget()
        response = self._request(messages, tools=None, **opts)
        content = self._content_of(response)
        self._account(response)
        self._cache[key] = content
        self._record(key, content)
        return content

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        **opts,
    ) -> LLMResponse:
        """多轮对话 + 工具定义，返回 LLMResponse，供 ReAct 循环使用。"""
        key = self._key(messages, tools, opts, mode="chat")

        if key in self._cache:
            payload = self._cache[key]
            if not isinstance(payload, dict):
                raise LLMError("缓存类型异常：chat 命中非响应对象")
            cached = LLMResponse.model_validate(payload)
            return cached.model_copy(update={"cached": True, "latency_ms": 0})

        if self.replay_path is not None:
            if key not in self._replay:
                raise LLMError("回放未命中：录制里没有这条 messages")
            payload = self._replay[key]
            if not isinstance(payload, dict):
                raise LLMError("回放类型异常：chat 命中非响应对象")
            replayed = LLMResponse.model_validate(payload)
            self._cache[key] = replayed.model_dump()
            return replayed.model_copy(update={"cached": True, "latency_ms": 0})

        self._check_budget()
        started = time.perf_counter()
        raw = self._request(messages, tools=tools, **opts)
        latency_ms = int(round((time.perf_counter() - started) * 1000))
        response = self._to_llm_response(raw, latency_ms=latency_ms)
        self._account(raw)
        payload = response.model_dump()
        self._cache[key] = payload
        self._record(key, payload)
        return response

    def _client_or_create(self):
        if self._client is None:
            from openai import OpenAI

            kwargs: dict[str, Any] = {
                "api_key": self.api_key or None,
                "base_url": self.base_url or None,
            }
            if self.timeout is not None:
                kwargs["timeout"] = self.timeout
            # SDK 自带重试会和网关重试叠加（默认 2 次 × 网关 4 次 = 同一请求最多 12 次 HTTP），
            # 由网关统一负责重试。回退到旧行为：CONTRACTNET_SDK_RETRIES=2
            kwargs["max_retries"] = int(os.environ.get("CONTRACTNET_SDK_RETRIES", "0") or 0)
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
        if self._session_explicit or self._is_opencode():
            headers = kwargs.get("extra_headers")
            merged = dict(headers) if isinstance(headers, dict) else {}
            merged.setdefault("x-opencode-session", self.session_id)
            kwargs["extra_headers"] = merged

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
                    "LLM 调用失败（attempt %d/%d）%s: %s",
                    attempt + 1,
                    self.max_retries + 1,
                    type(exc).__name__,
                    exc,
                )
                if delay:
                    time.sleep(delay)
        raise LLMError(f"重试 {self.max_retries} 次仍失败: {last}") from last

    def _is_opencode(self) -> bool:
        return "opencode.ai" in self.base_url.lower()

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

    def _to_llm_response(self, raw: Any, *, latency_ms: int) -> LLMResponse:
        try:
            choice = raw.choices[0]
        except (AttributeError, IndexError, TypeError) as exc:
            raise LLMError(f"响应结构异常: {exc}") from exc

        message = getattr(choice, "message", None)
        if message is None:
            raise LLMError("响应缺少 message")

        content = getattr(message, "content", None) or ""
        raw_calls = getattr(message, "tool_calls", None) or []
        tool_calls = [self._tool_call_of(item) for item in raw_calls]
        prompt_tokens, completion_tokens, total_tokens = self._usage_of(raw)
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=getattr(choice, "finish_reason", None) or "",
            model=getattr(raw, "model", None) or self.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            raw_message=self._raw_message_of(message, content, tool_calls),
            latency_ms=latency_ms,
            cached=False,
        )

    @staticmethod
    def _tool_call_of(item: Any) -> ToolCall:
        if isinstance(item, dict):
            call_id = item.get("id", "")
            function = item.get("function", {}) or {}
            name = function.get("name", "")
            raw_args = function.get("arguments", "{}")
        else:
            call_id = getattr(item, "id", "")
            function = getattr(item, "function", None)
            name = getattr(function, "name", "") if function is not None else ""
            raw_args = getattr(function, "arguments", "{}") if function is not None else "{}"

        args: dict = {}
        args_error: str | None = None
        if isinstance(raw_args, dict):
            args = raw_args
        elif raw_args is None or raw_args == "":
            args = {}
        else:
            try:
                parsed = json.loads(raw_args)
            except (TypeError, json.JSONDecodeError) as exc:
                args_error = f"参数 JSON 解析失败: {exc}"
            else:
                if isinstance(parsed, dict):
                    args = parsed
                else:
                    args_error = "参数 JSON 不是对象"
        return ToolCall(id=call_id, name=name, args=args, args_error=args_error)

    @staticmethod
    def _raw_message_of(message: Any, content: str, tool_calls: list[ToolCall]) -> dict:
        dump = getattr(message, "model_dump", None)
        if callable(dump):
            dumped: Any = dump()
            if isinstance(dumped, dict):
                dumped.setdefault("role", "assistant")
                return dumped

        raw: dict[str, Any] = {"role": "assistant", "content": content}
        original = getattr(message, "tool_calls", None) or []
        raw_calls: list[dict] = []
        for item in original:
            if isinstance(item, dict):
                raw_calls.append(item)
                continue
            function = getattr(item, "function", None)
            raw_calls.append(
                {
                    "id": getattr(item, "id", ""),
                    "type": getattr(item, "type", "function"),
                    "function": {
                        "name": getattr(function, "name", "") if function is not None else "",
                        "arguments": (
                            getattr(function, "arguments", "{}") if function is not None else "{}"
                        ),
                    },
                }
            )
        if raw_calls:
            raw["tool_calls"] = raw_calls
        elif tool_calls:
            raw["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.args, ensure_ascii=False),
                    },
                }
                for call in tool_calls
            ]
        return raw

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

    def _check_budget(self) -> None:
        if self.budget_tokens is not None and self._used_tokens >= self.budget_tokens:
            raise LLMError(f"预算超限：已用 {self._used_tokens} >= {self.budget_tokens}")

    def _key(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        opts: dict,
        *,
        mode: str,
    ) -> str:
        payload = json.dumps(
            {
                "mode": mode,
                "model": self.model,
                "messages": messages,
                "tools": tools,
                "opts": opts,
            },
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _record(self, key: str, payload: Any) -> None:
        if self.record_path is None:
            return
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        item: dict[str, Any] = {
            "key": key,
            "payload": payload,
            "module": self.module,
            "ts": time.time(),
        }
        if isinstance(payload, str):
            item["content"] = payload
        with self.record_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")

    def _load_replay(self) -> dict[str, Any]:
        if self.replay_path is None or not self.replay_path.exists():
            return {}
        records: dict[str, Any] = {}
        for line in self.replay_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "key" not in item:
                continue
            if "payload" in item:
                records[item["key"]] = item["payload"]
            elif "content" in item:
                records[item["key"]] = item["content"]
        return records
