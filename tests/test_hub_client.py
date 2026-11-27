"""主系统侧的接入契约：HttpLLM 必须把中台的头带上，并把中台的头读回来。

这四个头各自对应一个具体问题：
- X-Trace-Id / X-Hub-Agent：中台流水能不能归到"这次运行 / 这个 Agent"；
- X-Hub-Provider：治理页上"这次是谁家模型写的"会不会全变成 local；
- X-Hub-Overage：降档了但业务侧完全不知道，结论变差就没有线索。
"""

from __future__ import annotations

import json

import httpx

from core.agents.llm import HttpLLM


def _ok(headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        headers=headers or {},
        json={
            "model": "deepseek-chat",
            "choices": [{"message": {"role": "assistant", "content": "约 6 天"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        },
    )


def test_http_llm_sends_hub_headers_and_reads_meta():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.headers))
        return _ok(
            {
                "X-Hub-Provider": "deepseek",
                "X-Hub-Overage": "degraded",
                "X-Hub-Request-Id": "01ABC",
                "X-Hub-Token-Source": "usage",
            }
        )

    llm = HttpLLM(
        "http://127.0.0.1:8088/v1",
        "deepseek-chat",
        "hk_test_key",
        extra_headers={"X-Trace-Id": "trace-1", "X-Hub-Agent": "inventory_risk"},
        transport=httpx.MockTransport(handler),
    )
    result = llm.complete("系统", "问题", fallback="兜底")

    assert seen["x-trace-id"] == "trace-1"
    assert seen["x-hub-agent"] == "inventory_risk"
    assert seen["authorization"] == "Bearer hk_test_key"
    assert result.text == "约 6 天"
    assert result.provider == "deepseek", "中台域名不该被识别成 local"
    assert result.overage == "degraded"
    assert result.hub_request_id == "01ABC"
    assert result.token_source == "usage"
    assert result.attempts[0]["provider"] == "deepseek"
    assert result.tokens_in == 12 and result.tokens_out == 4


def test_http_llm_uses_provider_hint_without_header():
    llm = HttpLLM(
        "http://127.0.0.1:8088/v1",
        "deepseek-chat",
        "k",
        provider_hint="deepseek",
        transport=httpx.MockTransport(lambda request: _ok()),
    )
    result = llm.complete("s", "u", fallback="f")
    assert result.provider == "deepseek"
    assert result.overage is None


def test_http_llm_keeps_working_when_hub_is_down():
    """中台不可用时，现有重试与 fallback 必须照旧：业务只降级，不中断。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"error": {"message": "hub down"}})

    llm = HttpLLM(
        "http://127.0.0.1:8088/v1", "deepseek-chat", "k",
        retries=1,
        transport=httpx.MockTransport(handler),
    )
    result = llm.complete("s", "u", fallback="模板结论")
    assert result.degraded is True
    assert result.text == "模板结论"
    assert len(result.attempts) == 2, "5xx 应该按既有策略重试一次"
    assert json.dumps(result.attempts, ensure_ascii=False).count("502") >= 2
