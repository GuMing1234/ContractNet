"""LLMGateway.complete 的重试 / 快速失败 / 缓存 / 回放 / 预算测试（R5）。

用假客户端替代真实 SDK，全程不发网络请求。
"""

from __future__ import annotations

import pytest

from contractnet.llm.gateway import LLMError, LLMGateway


class StatusError(Exception):
    def __init__(self, status: int, message: str = "boom") -> None:
        super().__init__(message)
        self.status_code = status


class _Usage:
    def __init__(self, prompt: int, completion: int, total: int) -> None:
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = total


class _Function:
    def __init__(self, name: str, arguments: str) -> None:
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, call_id: str, name: str, arguments: str) -> None:
        self.id = call_id
        self.type = "function"
        self.function = _Function(name, arguments)


class _Message:
    def __init__(self, content: str | None, tool_calls=None) -> None:
        self.content = content
        self.tool_calls = tool_calls


class _Choice:
    def __init__(self, content: str | None, tool_calls=None, finish_reason: str = "stop") -> None:
        self.message = _Message(content, tool_calls)
        self.finish_reason = finish_reason


class _Response:
    def __init__(
        self,
        content: str | None,
        tool_calls=None,
        finish_reason: str = "stop",
        usage: tuple[int, int, int] | None = (10, 5, 15),
    ) -> None:
        self.choices = [_Choice(content, tool_calls, finish_reason)]
        self.usage = _Usage(*usage) if usage is not None else None
        self.model = "fake"


class _Completions:
    def __init__(self, script) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.script:
            raise AssertionError("假客户端没有更多预设响应")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _Chat:
    def __init__(self, completions: _Completions) -> None:
        self.completions = completions


class FakeClient:
    def __init__(self, script) -> None:
        self.completions = _Completions(script)
        self.chat = _Chat(self.completions)


def make_gateway(client, **kwargs) -> LLMGateway:
    kwargs.setdefault("base_delay", 0.0)
    kwargs.setdefault("model", "fake")
    return LLMGateway(client=client, **kwargs)


def test_complete_success_and_usage():
    gw = make_gateway(FakeClient([_Response("hi")]))
    assert gw.complete("x") == "hi"
    assert gw.usage_by_module["default"]["calls"] == 1
    assert gw.usage_by_module["default"]["total_tokens"] == 15


def test_retry_on_429_then_success():
    client = FakeClient([StatusError(429), _Response("ok")])
    gw = make_gateway(client, max_retries=3)
    assert gw.complete("x") == "ok"
    assert len(client.completions.calls) == 2


def test_fatal_401_fails_fast_without_retry():
    client = FakeClient([StatusError(401)])
    gw = make_gateway(client, max_retries=3)
    with pytest.raises(LLMError):
        gw.complete("x")
    assert len(client.completions.calls) == 1


def test_retry_exhausted_raises():
    client = FakeClient([StatusError(429), StatusError(429)])
    gw = make_gateway(client, max_retries=1)
    with pytest.raises(LLMError):
        gw.complete("x")
    assert len(client.completions.calls) == 2


def test_same_prompt_hits_cache():
    client = FakeClient([_Response("cached")])
    gw = make_gateway(client)
    assert gw.complete("same") == "cached"
    assert gw.complete("same") == "cached"
    assert len(client.completions.calls) == 1


def test_record_then_replay_without_network(tmp_path):
    record = tmp_path / "rec.jsonl"
    gw1 = make_gateway(FakeClient([_Response("recorded")]), record_path=record)
    assert gw1.complete("p") == "recorded"
    assert record.exists()

    client2 = FakeClient([])
    gw2 = make_gateway(client2, replay_path=record)
    assert gw2.complete("p") == "recorded"
    assert len(client2.completions.calls) == 0


def test_replay_miss_raises(tmp_path):
    gw = make_gateway(FakeClient([]), replay_path=tmp_path / "missing.jsonl")
    with pytest.raises(LLMError):
        gw.complete("p")


def test_budget_exceeded():
    client = FakeClient([_Response("a"), _Response("b")])
    gw = make_gateway(client, budget_tokens=1)
    assert gw.complete("1") == "a"
    with pytest.raises(LLMError):
        gw.complete("2")
    assert len(client.completions.calls) == 1


def test_usage_attribution_by_module():
    gw = make_gateway(FakeClient([_Response("a", usage=(1, 2, 3))]), module="planner")
    gw.complete("x")
    assert gw.usage_by_module["planner"]["total_tokens"] == 3


def test_unknown_usage_is_counted_not_zero():
    gw = make_gateway(FakeClient([_Response("a", usage=None)]))
    gw.complete("x")
    bucket = gw.usage_by_module["default"]
    assert bucket["unknown_usage"] == 1
    assert bucket["total_tokens"] == 0


def test_type_error_is_not_retried():
    client = FakeClient([TypeError("programming bug"), _Response("ok")])
    gw = make_gateway(client)

    with pytest.raises(LLMError):
        gw.complete("x")
    assert len(client.completions.calls) == 1


def test_default_timeout_is_sent():
    '''默认 120s：长输出实测 30~50s，30s 会把正常响应判成超时（2026-12-04）。'''
    client = FakeClient([_Response("hi")])
    gw = make_gateway(client)
    gw.complete("x")
    assert client.completions.calls[0]["timeout"] == 120.0


def test_timeout_can_be_overridden_by_opts():
    client = FakeClient([_Response("hi")])
    gw = make_gateway(client)
    gw.complete("x", timeout=1.5)
    assert client.completions.calls[0]["timeout"] == 1.5


def test_load_dotenv_reads_key_base_url_and_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONTRACTNET_API_KEY", raising=False)
    monkeypatch.delenv("CONTRACTNET_BASE_URL", raising=False)
    monkeypatch.delenv("CONTRACTNET_MODEL", raising=False)
    (tmp_path / ".env").write_text(
        "CONTRACTNET_API_KEY=from-dotenv\n"
        "CONTRACTNET_BASE_URL=https://example.test/v1\n"
        "CONTRACTNET_MODEL=dotenv-model\n",
        encoding="utf-8",
    )

    gw = LLMGateway()

    assert gw.api_key == "from-dotenv"
    assert gw.base_url == "https://example.test/v1"
    assert gw.model == "dotenv-model"


def test_load_dotenv_does_not_override_existing_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONTRACTNET_API_KEY", "from-env")
    (tmp_path / ".env").write_text("CONTRACTNET_API_KEY=from-dotenv\n", encoding="utf-8")

    gw = LLMGateway()

    assert gw.api_key == "from-env"


# ──────────────────────────────────────────────
# chat：LLMResponse / ToolCall
# ──────────────────────────────────────────────
def test_chat_parses_tool_calls():
    calls = [_ToolCall("call_1", "file_read", '{"path": "a.txt"}')]
    gw = make_gateway(FakeClient([_Response(None, calls, "tool_calls")]))

    response = gw.chat([{"role": "user", "content": "x"}], tools=[{"type": "function"}])

    assert response.content == ""
    assert len(response.tool_calls) == 1
    call = response.tool_calls[0]
    assert call.id == "call_1"
    assert call.name == "file_read"
    assert call.args == {"path": "a.txt"}
    assert call.args_error is None
    assert response.finish_reason == "tool_calls"
    assert response.raw_message["tool_calls"][0]["id"] == "call_1"
    assert response.cached is False
    assert response.latency_ms >= 0


def test_chat_invalid_args_json_sets_error():
    calls = [_ToolCall("call_1", "file_read", "{not-json")]
    gw = make_gateway(FakeClient([_Response(None, calls)]))

    response = gw.chat([{"role": "user", "content": "x"}])

    call = response.tool_calls[0]
    assert call.args == {}
    assert call.args_error is not None
    assert "JSON" in call.args_error


def test_chat_no_tool_calls_returns_content():
    gw = make_gateway(FakeClient([_Response("done")]))

    response = gw.chat([{"role": "user", "content": "x"}])

    assert response.content == "done"
    assert response.tool_calls == []
    assert response.finish_reason == "stop"


def test_chat_cache_hit_marks_cached_and_skips_second_request():
    client = FakeClient([_Response("hi")])
    gw = make_gateway(client)

    first = gw.chat([{"role": "user", "content": "x"}])
    second = gw.chat([{"role": "user", "content": "x"}])

    assert first.cached is False
    assert second.cached is True
    assert second.latency_ms == 0
    assert len(client.completions.calls) == 1


def test_chat_record_then_replay(tmp_path):
    record = tmp_path / "chat.jsonl"
    calls = [_ToolCall("call_1", "file_read", '{"path": "a.txt"}')]
    gw1 = make_gateway(FakeClient([_Response(None, calls, "tool_calls")]), record_path=record)
    first = gw1.chat([{"role": "user", "content": "x"}])
    assert record.exists()

    client2 = FakeClient([])
    gw2 = make_gateway(client2, replay_path=record)
    second = gw2.chat([{"role": "user", "content": "x"}])

    assert second.cached is True
    assert second.tool_calls[0].name == first.tool_calls[0].name
    assert second.tool_calls[0].args == {"path": "a.txt"}
    assert len(client2.completions.calls) == 0


def test_chat_usage_attribution_by_module():
    gw = make_gateway(FakeClient([_Response("a", usage=(2, 3, 5))]), module="agent")
    gw.chat([{"role": "user", "content": "x"}])
    assert gw.usage_by_module["agent"]["total_tokens"] == 5


# ──────────────────────────────────────────────
# OpenCode Go session 自动注入
# ──────────────────────────────────────────────
_OPENCODE_BASE = "https://opencode.ai/inference/go/openai/v1"


def test_opencode_session_header_is_injected_for_complete():
    client = FakeClient([_Response("ok")])
    gw = make_gateway(client, base_url=_OPENCODE_BASE, session_id="sess-1")

    gw.complete("x")

    assert client.completions.calls[0]["extra_headers"] == {
        "x-opencode-session": "sess-1"
    }


def test_opencode_session_header_is_injected_for_chat():
    client = FakeClient([_Response("ok")])
    gw = make_gateway(client, base_url=_OPENCODE_BASE, session_id="sess-1")

    gw.chat([{"role": "user", "content": "x"}])

    assert client.completions.calls[0]["extra_headers"]["x-opencode-session"] == "sess-1"


def test_explicit_session_header_wins():
    client = FakeClient([_Response("ok")])
    gw = make_gateway(client, base_url=_OPENCODE_BASE, session_id="sess-1")

    gw.complete("x", extra_headers={"x-opencode-session": "caller"})

    assert client.completions.calls[0]["extra_headers"]["x-opencode-session"] == "caller"


def test_non_opencode_provider_does_not_get_session_header(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONTRACTNET_SESSION_ID", raising=False)
    client = FakeClient([_Response("ok")])
    gw = make_gateway(client, base_url="https://api.deepseek.com/v1")

    gw.complete("x")

    assert "extra_headers" not in client.completions.calls[0]


def test_explicit_session_is_injected_for_non_opencode_provider():
    client = FakeClient([_Response("ok")])
    gw = make_gateway(client, base_url="https://api.deepseek.com/v1", session_id="sess-1")

    gw.complete("x")

    assert client.completions.calls[0]["extra_headers"]["x-opencode-session"] == "sess-1"


def test_default_session_id_is_stable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONTRACTNET_SESSION_ID", raising=False)

    first = make_gateway(FakeClient([]), base_url=_OPENCODE_BASE)
    second = make_gateway(FakeClient([]), base_url=_OPENCODE_BASE)

    assert first.session_id == "contractnet-default"
    assert second.session_id == first.session_id


def test_session_id_can_come_from_env(monkeypatch):
    monkeypatch.setenv("CONTRACTNET_SESSION_ID", "env-session")
    client = FakeClient([_Response("ok")])
    gw = make_gateway(client, base_url=_OPENCODE_BASE)

    gw.complete("x")

    assert gw.session_id == "env-session"
    assert client.completions.calls[0]["extra_headers"]["x-opencode-session"] == "env-session"


# ──────────────────────────────────────────────
# 超时与重试层数（2026-12-04 真跑故障后补）
#
# 故障：默认 timeout=30s，而整段代码/文档的输出实测要 30~50s；
# 加上 OpenAI SDK 自带 max_retries=2 与网关 max_retries=3 叠加，
# 同一请求最多发 12 次 HTTP，单任务可卡 6 分钟。
# ──────────────────────────────────────────────
def test_default_timeout_is_120(monkeypatch):
    monkeypatch.delenv('CONTRACTNET_TIMEOUT', raising=False)
    gw = LLMGateway(api_key='k', base_url='https://example.com/v1', model='m')
    assert gw.timeout == 120


def test_timeout_can_be_overridden_by_env(monkeypatch):
    '''回退到旧行为：CONTRACTNET_TIMEOUT=30。'''
    monkeypatch.setenv('CONTRACTNET_TIMEOUT', '30')
    gw = LLMGateway(api_key='k', base_url='https://example.com/v1', model='m')
    assert gw.timeout == 30


def test_non_positive_timeout_means_no_timeout(monkeypatch):
    monkeypatch.setenv('CONTRACTNET_TIMEOUT', '0')
    gw = LLMGateway(api_key='k', base_url='https://example.com/v1', model='m')
    assert gw.timeout is None


def test_client_disables_sdk_retries(monkeypatch):
    captured: dict = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

    import openai

    monkeypatch.setattr(openai, 'OpenAI', _FakeOpenAI)
    monkeypatch.delenv('CONTRACTNET_SDK_RETRIES', raising=False)

    gw = LLMGateway(api_key='k', base_url='https://example.com/v1', model='m')
    gw._client_or_create()

    assert captured['max_retries'] == 0, 'SDK 自带重试必须关闭，否则与网关重试叠加'
    assert captured['timeout'] == 120


# ──────────────────────────────────────────────
# W6 6.4：失败反馈进入 messages 后，每次尝试形成新缓存键
# ──────────────────────────────────────────────
def test_chat_different_feedback_gets_new_response():
    client = FakeClient([_Response("attempt-1"), _Response("attempt-2")])
    gw = make_gateway(client)
    first_messages = [
        {"role": "user", "content": "task task_1 attempt=1 feedback=none"},
    ]
    second_messages = [
        {"role": "user", "content": "task task_1 attempt=2 feedback=too long"},
    ]

    first = gw.chat(first_messages)
    second = gw.chat(second_messages)

    assert first.content == "attempt-1"
    assert second.content == "attempt-2"
    assert first.cached is False
    assert second.cached is False
    assert len(client.completions.calls) == 2
    assert gw.usage_by_module["default"]["calls"] == 2


def test_chat_same_retry_message_still_hits_cache():
    client = FakeClient([_Response("first")])
    gw = make_gateway(client)
    messages = [{"role": "user", "content": "attempt=2 feedback=bad"}]

    first = gw.chat(messages)
    second = gw.chat(messages)

    assert first.cached is False
    assert second.cached is True
    assert len(client.completions.calls) == 1


def test_chat_retry_sequence_record_and_replay(tmp_path):
    record = tmp_path / "retry.jsonl"
    messages_first = [{"role": "user", "content": "attempt=1"}]
    messages_retry = [{"role": "user", "content": "attempt=2 feedback=bad"}]
    client = FakeClient([_Response("first"), _Response("second")])
    gw1 = make_gateway(client, record_path=record)

    assert gw1.chat(messages_first).content == "first"
    assert gw1.chat(messages_retry).content == "second"
    assert len(client.completions.calls) == 2

    client2 = FakeClient([])
    gw2 = make_gateway(client2, replay_path=record)
    replay_first = gw2.chat(messages_first)
    replay_retry = gw2.chat(messages_retry)

    assert replay_first.content == "first"
    assert replay_retry.content == "second"
    assert replay_first.cached is True
    assert replay_retry.cached is True
    assert client2.completions.calls == []


def test_complete_different_feedback_gets_new_response():
    client = FakeClient([_Response("first"), _Response("second")])
    gw = make_gateway(client)

    assert gw.complete("attempt 1") == "first"
    assert gw.complete("attempt 2 feedback=bad") == "second"
    assert len(client.completions.calls) == 2


def test_chat_exposes_trace_fields():
    client = FakeClient([_Response("ok", usage=(3, 4, 7))])
    gw = make_gateway(client)
    response = gw.chat([{"role": "user", "content": "x"}])

    assert response.model == "fake"
    assert response.total_tokens == 7
    assert response.latency_ms >= 0
    assert response.cached is False
