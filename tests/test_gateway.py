"""LLMGateway 基础能力的测试（R5）：配置、重试、超时、统计。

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


class _Message:
    def __init__(self, content: str | None) -> None:
        self.content = content


class _Choice:
    def __init__(self, content: str | None) -> None:
        self.message = _Message(content)


class _Response:
    def __init__(
        self,
        content: str | None,
        usage: tuple[int, int, int] | None = (10, 5, 15),
    ) -> None:
        self.choices = [_Choice(content)]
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


def test_type_error_is_not_retried():
    client = FakeClient([TypeError("programming bug"), _Response("ok")])
    gw = make_gateway(client)

    with pytest.raises(LLMError):
        gw.complete("x")
    assert len(client.completions.calls) == 1


def test_default_timeout_is_sent():
    client = FakeClient([_Response("hi")])
    gw = make_gateway(client)
    gw.complete("x")
    assert client.completions.calls[0]["timeout"] == 30.0


def test_timeout_can_be_overridden_by_opts():
    client = FakeClient([_Response("hi")])
    gw = make_gateway(client)
    gw.complete("x", timeout=1.5)
    assert client.completions.calls[0]["timeout"] == 1.5


def test_unknown_usage_is_counted_not_zero():
    gw = make_gateway(FakeClient([_Response("a", usage=None)]))
    gw.complete("x")
    bucket = gw.usage_by_module["default"]
    assert bucket["unknown_usage"] == 1
    assert bucket["total_tokens"] == 0


def test_usage_attribution_by_module():
    gw = make_gateway(FakeClient([_Response("a", usage=(1, 2, 3))]), module="planner")
    gw.complete("x")
    assert gw.usage_by_module["planner"]["total_tokens"] == 3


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
