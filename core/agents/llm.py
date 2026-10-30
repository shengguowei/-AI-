"""LLM 客户端。无 Key 时用 NullLLM：只算不解释，输出 degraded=true。

关键约束：LLM 只做措辞，不参与任何数值计算。因此 `complete()` 一定带 fallback，
模型不可用/超时/返回空串时，业务结论仍然完整。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Protocol

from core.config import Settings


@dataclass
class LLMResult:
    text: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    degraded: bool = False
    error: str | None = None


class LLMClient(Protocol):
    name: str

    def complete(self, system: str, user: str, fallback: str) -> LLMResult: ...


class NullLLM:
    name = "null"

    def complete(self, system: str, user: str, fallback: str) -> LLMResult:
        return LLMResult(text=fallback, model="null", tokens_in=0, tokens_out=0, degraded=True)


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
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key or ""
        self.timeout = timeout_ms / 1000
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
        last_error = ""
        for attempt in range(self.retries + 1):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.post(f"{self.base_url}/chat/completions", json=payload, headers=headers)
                    response.raise_for_status()
                    data = response.json()
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                usage = data.get("usage") or {}
                if not text.strip():
                    # 空响应不值得重试：模型这次就是没说话，再来一次大概率还是空
                    return LLMResult(text=fallback, model=self.model, degraded=True, error="empty_response")
                return LLMResult(
                    text=text.strip(),
                    model=self.model,
                    tokens_in=int(usage.get("prompt_tokens") or 0),
                    tokens_out=int(usage.get("completion_tokens") or 0),
                    degraded=False,
                )
            except Exception as exc:  # noqa: BLE001 - 降级是设计行为
                last_error = f"{type(exc).__name__}: {exc}"[:200]
                if not self._retryable(exc) or attempt >= self.retries:
                    break
                time.sleep(0.3 * (attempt + 1))
        return LLMResult(text=fallback, model=self.model, degraded=True, error=last_error)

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


def get_llm(settings: Settings, mode: str = "auto") -> LLMClient:
    if mode == "off" or not settings.llm_enabled:
        return NullLLM()
    assert settings.llm_base_url and settings.llm_model
    return HttpLLM(settings.llm_base_url, settings.llm_model, settings.llm_api_key, settings.llm_timeout_ms)


def brief(payload: dict[str, Any]) -> str:
    """把结构化事实序列化成稳定文本，避免模型自己编数字。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
