"""LLM 客户端。无 Key 时用 NullLLM：只算不解释，输出 degraded=true。

关键约束：LLM 只做措辞，不参与任何数值计算。因此 `complete()` 一定带 fallback，
模型不可用/超时/返回空串时，业务结论仍然完整。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlparse

from core.agents.pricing import estimate_cost
from core.config import Settings

# 供应商识别：用于回答"这次结果是谁家的模型写的"。
# 只知道 model 名不够——同一个模型名在不同网关上价格、可用性和 JSON 稳定性都不一样。
_PROVIDER_HOSTS: tuple[tuple[str, str], ...] = (
    ("api.deepseek.com", "deepseek"),
    ("deepseek", "deepseek"),
    ("dashscope", "aliyun-qwen"),
    ("bigmodel.cn", "zhipu"),
    ("openai.com", "openai"),
    ("openai.azure.com", "azure-openai"),
    ("ark.cn-beijing", "volcengine"),
    ("volcengine", "volcengine"),
    ("siliconflow", "siliconflow"),
    ("moonshot", "moonshot"),
    ("anthropic", "anthropic"),
    ("ollama", "local"),
    ("localhost", "local"),
    ("127.0.0.1", "local"),
)


def provider_of(base_url: str | None) -> str:
    if not base_url:
        return "none"
    host = urlparse(base_url).netloc.lower() or base_url.lower()
    for key, name in _PROVIDER_HOSTS:
        if key in host:
            return name
    return "custom"


@dataclass
class LLMResult:
    text: str
    model: str
    provider: str = "none"
    tokens_in: int = 0
    tokens_out: int = 0
    degraded: bool = False
    error: str | None = None
    # 模型回退不能只记"成功"（PDF 9.3）：尝试顺序、每次失败原因、最终延迟、成本
    # 都要留下来，否则"这次为什么是这个模型写的"永远答不上来。
    attempts: list[dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0
    cost: dict[str, Any] | None = None
    # 走 AI 中台时，这三项让"这次为什么换档/花了多少"在业务侧也能看见，
    # 而不是必须打开中台控制台才知道。
    overage: str | None = None
    hub_request_id: str | None = None
    token_source: str | None = None


class LLMClient(Protocol):
    name: str

    def complete(self, system: str, user: str, fallback: str) -> LLMResult: ...


class NullLLM:
    name = "null"
    provider = "none"

    def complete(self, system: str, user: str, fallback: str) -> LLMResult:
        return LLMResult(
            text=fallback,
            model="null",
            provider="none",
            tokens_in=0,
            tokens_out=0,
            degraded=True,
            attempts=[{"attempt": 1, "model": "null", "provider": "none", "status": "skipped", "error": "llm_disabled", "duration_ms": 0}],
            cost=estimate_cost("null", 0, 0),
        )


class HttpLLM:
    """OpenAI 兼容 /chat/completions。任何异常都回落 fallback，不让解释失败拖垮业务。"""

    name = "http"

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None,
        timeout_ms: int = 20000,
        retries: int = 1,
        extra_headers: dict[str, str] | None = None,
        provider_hint: str | None = None,
        transport: Any | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.provider = provider_hint or provider_of(base_url)
        self.api_key = api_key or ""
        self.timeout = timeout_ms / 1000
        self.extra_headers = dict(extra_headers or {})
        # transport 只给测试用：真实调用保持默认（连接池由 httpx 自己管）。
        self.transport = transport
        # 只重试"可能自愈"的失败（超时/连接/5xx）。4xx 是我们自己请求写错了，
        # 重试只会把同一个错误再犯一次，还多花一倍时间。
        self.retries = max(int(retries), 0)

    def complete(self, system: str, user: str, fallback: str) -> LLMResult:
        import httpx

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        headers.update(self.extra_headers)
        last_error = ""
        attempts: list[dict[str, Any]] = []
        started_perf = time.perf_counter()
        for attempt in range(self.retries + 1):
            attempt_started = time.perf_counter()
            try:
                with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                    response = client.post(f"{self.base_url}/chat/completions", json=payload, headers=headers)
                    response.raise_for_status()
                    data = response.json()
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                usage = data.get("usage") or {}
                tokens_in = int(usage.get("prompt_tokens") or 0)
                tokens_out = int(usage.get("completion_tokens") or 0)
                # 中台域名会被 provider_of 识别成 local/custom；以响应头为准，
                # 否则治理页上"这次是谁家模型写的"会全部变成 local。
                response_headers = getattr(response, "headers", None) or {}
                provider = response_headers.get("X-Hub-Provider") or self.provider
                meta = {
                    "provider": provider,
                    "overage": response_headers.get("X-Hub-Overage"),
                    "hub_request_id": response_headers.get("X-Hub-Request-Id"),
                    "token_source": response_headers.get("X-Hub-Token-Source"),
                }
                attempts.append(
                    {
                        "attempt": attempt + 1,
                        "model": data.get("model") or self.model,
                        "provider": provider,
                        "status": "empty" if not text.strip() else "ok",
                        "error": "empty_response" if not text.strip() else None,
                        "duration_ms": int((time.perf_counter() - attempt_started) * 1000),
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    }
                )
                if not text.strip():
                    # 空响应不值得重试：模型这次就是没说话，再来一次大概率还是空
                    return self._result(fallback, degraded=True, error="empty_response", tokens=(tokens_in, tokens_out), attempts=attempts, started=started_perf, meta=meta)
                return self._result(text.strip(), degraded=False, error=None, tokens=(tokens_in, tokens_out), attempts=attempts, started=started_perf, meta=meta)
            except Exception as exc:  # noqa: BLE001 - 降级是设计行为
                last_error = f"{type(exc).__name__}: {exc}"[:200]
                attempts.append(
                    {
                        "attempt": attempt + 1,
                        "model": self.model,
                        "provider": self.provider,
                        "status": "error",
                        "error": last_error,
                        "retryable": self._retryable(exc),
                        "duration_ms": int((time.perf_counter() - attempt_started) * 1000),
                    }
                )
                if not self._retryable(exc) or attempt >= self.retries:
                    break
                time.sleep(0.3 * (attempt + 1))
        return self._result(fallback, degraded=True, error=last_error, tokens=(0, 0), attempts=attempts, started=started_perf)

    def _result(
        self,
        text: str,
        *,
        degraded: bool,
        error: str | None,
        tokens: tuple[int, int],
        attempts: list[dict[str, Any]],
        started: float,
        meta: dict[str, Any] | None = None,
    ) -> LLMResult:
        extra = meta or {}
        return LLMResult(
            text=text,
            model=self.model,
            provider=extra.get("provider") or self.provider,
            tokens_in=tokens[0],
            tokens_out=tokens[1],
            degraded=degraded,
            error=error,
            attempts=attempts,
            duration_ms=int((time.perf_counter() - started) * 1000),
            cost=estimate_cost(self.model, tokens[0], tokens[1]),
            overage=extra.get("overage"),
            hub_request_id=extra.get("hub_request_id"),
            token_source=extra.get("token_source"),
        )

    @staticmethod
    def _retryable(exc: Exception) -> bool:
        """超时、连接中断、5xx、429 才重试；4xx 参数错误重试无意义。"""
        import httpx

        if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return status >= 500 or status == 429
        return False


class ModelChainLLM:
    """按候选顺序换模型：主模型失败就换下一个，全挂才回落 fallback。

    与 HttpLLM 内部重试的分工：单个模型内的可自愈失败（超时、429、5xx）由它自己重试，
    链级只负责"这个模型整体不可用"时换一个。两层混在一起会让"换了模型"这件事
    在尝试链里看不出来——而换模型意味着换了输出风格，必须可见。
    """

    name = "chain"

    def __init__(self, clients: list[Any]) -> None:
        self.clients = list(clients)

    @property
    def provider(self) -> str:
        return self.clients[0].provider if self.clients else "none"

    def complete(self, system: str, user: str, fallback: str) -> LLMResult:
        attempts: list[dict[str, Any]] = []
        total_duration = 0
        last_error = ""
        last_model = self.clients[-1].model if self.clients else "null"
        last_provider = self.clients[-1].provider if self.clients else "none"
        for index, client in enumerate(self.clients, start=1):
            result = client.complete(system, user, fallback)
            for attempt in result.attempts:
                merged = dict(attempt)
                merged["attempt"] = len(attempts) + 1
                merged["chain_index"] = index
                attempts.append(merged)
            total_duration += int(result.duration_ms or 0)
            last_error = result.error or last_error
            last_model = result.model or last_model
            last_provider = result.provider or last_provider
            if not result.degraded:
                return LLMResult(
                    text=result.text,
                    model=result.model,
                    provider=result.provider,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    degraded=False,
                    error=None,
                    attempts=attempts,
                    duration_ms=total_duration,
                    cost=result.cost,
                )
        return LLMResult(
            text=fallback,
            model=last_model,
            provider=last_provider,
            tokens_in=0,
            tokens_out=0,
            degraded=True,
            error=last_error or "all_candidates_failed",
            attempts=attempts,
            duration_ms=total_duration,
            cost=estimate_cost(last_model, 0, 0),
        )


def get_llm(
    settings: Settings,
    mode: str = "auto",
    extra_headers: dict[str, str] | None = None,
) -> LLMClient:
    if mode == "off" or not settings.llm_enabled:
        return NullLLM()
    assert settings.llm_base_url and settings.llm_model
    headers = dict(settings.llm_extra_headers)
    headers.update(extra_headers or {})
    return HttpLLM(
        settings.llm_base_url,
        settings.llm_model,
        settings.llm_api_key,
        settings.llm_timeout_ms,
        extra_headers=headers,
        provider_hint=settings.llm_provider_hint,
    )


def brief(payload: dict[str, Any]) -> str:
    """把结构化事实序列化成稳定文本，避免模型自己编数字。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
