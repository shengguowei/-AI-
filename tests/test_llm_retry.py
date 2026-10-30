"""LLM 客户端的重试边界。

措辞生成是可以重试的（幂等），但只该重试「可能自愈」的失败。
重试 4xx 只会把同一个错误再犯一次，还多花一倍时间——线上表现为"一个配置错误拖慢整批请求"。
"""

from __future__ import annotations

import httpx
import pytest

from core.agents.llm import HttpLLM


class _FakeResponse:
    def __init__(self, status: int = 200, content: str = "可售 300 件") -> None:
        self.status_code = status
        self._content = content

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"status {self.status_code}",
                request=httpx.Request("POST", "http://llm.local/chat/completions"),
                response=httpx.Response(self.status_code),
            )

    def json(self) -> dict:
        return {
            "choices": [{"message": {"content": self._content}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 22},
        }


class _ScriptedClient:
    """按脚本依次抛异常或返回响应。"""

    script: list[object] = []
    calls = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False

    def post(self, *args, **kwargs):
        index = type(self).calls
        type(self).calls += 1
        action = type(self).script[index] if index < len(type(self).script) else _FakeResponse()
        if isinstance(action, Exception):
            raise action
        return action


@pytest.fixture()
def fake_http(monkeypatch):
    def _install(script: list[object]) -> type[_ScriptedClient]:
        _ScriptedClient.script = script
        _ScriptedClient.calls = 0
        monkeypatch.setattr(httpx, "Client", _ScriptedClient)
        return _ScriptedClient

    return _install


def _llm(**kwargs) -> HttpLLM:
    return HttpLLM("http://llm.local", "test-model", "sk-test", timeout_ms=1000, **kwargs)


def test_retry_once_on_timeout_then_success(fake_http):
    client = fake_http([httpx.ConnectTimeout("timeout"), _FakeResponse()])
    result = _llm().complete("sys", "user", "fallback")
    assert result.degraded is False
    assert result.text == "可售 300 件"
    assert result.tokens_in == 11 and result.tokens_out == 22
    assert client.calls == 2


def test_retry_on_5xx_then_give_up(fake_http):
    client = fake_http([_FakeResponse(503), _FakeResponse(502)])
    result = _llm().complete("sys", "user", "fallback")
    assert result.degraded is True
    assert result.text == "fallback"
    assert "HTTPStatusError" in (result.error or "")
    assert client.calls == 2  # 一次原始 + 一次重试


def test_no_retry_on_4xx(fake_http):
    """401/400 是请求本身有问题，重试没有意义。"""
    client = fake_http([_FakeResponse(401), _FakeResponse()])
    result = _llm().complete("sys", "user", "fallback")
    assert result.degraded is True
    assert client.calls == 1


def test_no_retry_on_empty_response(fake_http):
    client = fake_http([_FakeResponse(200, content="   "), _FakeResponse()])
    result = _llm().complete("sys", "user", "fallback")
    assert result.degraded is True
    assert result.error == "empty_response"
    assert client.calls == 1


def test_retries_disabled(fake_http):
    client = fake_http([httpx.ConnectTimeout("timeout"), _FakeResponse()])
    result = _llm(retries=0).complete("sys", "user", "fallback")
    assert result.degraded is True
    assert client.calls == 1


def test_retryable_classification():
    request = httpx.Request("POST", "http://llm.local")
    assert HttpLLM._retryable(httpx.ConnectTimeout("t")) is True
    assert HttpLLM._retryable(httpx.ReadTimeout("t")) is True
    assert HttpLLM._retryable(httpx.ConnectError("c")) is True
    assert (
        HttpLLM._retryable(
            httpx.HTTPStatusError("e", request=request, response=httpx.Response(500, request=request))
        )
        is True
    )
    assert (
        HttpLLM._retryable(
            httpx.HTTPStatusError("e", request=request, response=httpx.Response(429, request=request))
        )
        is True
    )
    assert (
        HttpLLM._retryable(
            httpx.HTTPStatusError("e", request=request, response=httpx.Response(400, request=request))
        )
        is False
    )
    assert HttpLLM._retryable(ValueError("boom")) is False
