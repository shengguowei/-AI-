"""上游供应商调用。

只做一件事：把 OpenAI 兼容请求发出去，把"能判断的结果"带回来。
重试策略放在网关层（`gateway.py`），因为每次尝试都要落 `hub_attempt`——
如果重试藏在客户端里，尝试链就只剩一条"最终成功"，"为什么换模型"就查不清了。
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

import httpx

from apps.hub.config import Settings, Upstream

log = logging.getLogger("hub.upstream")


class OverloadedError(RuntimeError):
    """排队超时：中台没有能力在可接受时间内把请求送出去。

    刻意不做"无限排队"：那会把延迟堆到上游超时，然后所有请求一起失败，
    还占着连接。快速失败 + 明确 Retry-After 才有恢复的可能。
    """


class UpstreamResponse:
    __slots__ = ("status", "body", "text", "error", "latency_ms", "retryable", "unmetered")

    def __init__(
        self,
        *,
        status: int,
        body: dict | None,
        text: str = "",
        error: str | None = None,
        latency_ms: int = 0,
        retryable: bool = False,
        unmetered: bool = False,
    ) -> None:
        self.status = status
        self.body = body
        self.text = text
        self.error = error
        self.latency_ms = latency_ms
        self.retryable = retryable
        self.unmetered = unmetered

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and self.body is not None


class UpstreamPool:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._stream_semaphores: dict[str, asyncio.Semaphore] = {}

    def _client(self, upstream: Upstream) -> httpx.AsyncClient:
        client = self._clients.get(upstream.name)
        if client is None:
            timeout = httpx.Timeout(
                connect=self._settings.connect_timeout_ms / 1000,
                read=upstream.timeout_ms / 1000,
                write=10.0,
                pool=5.0,
            )
            client = httpx.AsyncClient(
                base_url=upstream.base_url,
                timeout=timeout,
                transport=self._transport,
                limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
                headers={"Content-Type": "application/json"},
            )
            self._clients[upstream.name] = client
        return client

    def _semaphore(self, cache: dict[str, asyncio.Semaphore], name: str, limit: int) -> asyncio.Semaphore:
        sem = cache.get(name)
        if sem is None:
            sem = asyncio.Semaphore(max(limit, 1))
            cache[name] = sem
        return sem

    async def _acquire(self, upstream: Upstream, *, stream: bool = False) -> None:
        limit = self._settings.stream_max_concurrency if stream else self._settings.upstream_max_concurrency
        cache = self._stream_semaphores if stream else self._semaphores
        sem = self._semaphore(cache, upstream.name, limit)
        try:
            await asyncio.wait_for(sem.acquire(), self._settings.queue_timeout_ms / 1000)
        except TimeoutError as exc:
            raise OverloadedError(
                f"{upstream.name} 在途请求已满（{limit}），排队超过 {self._settings.queue_timeout_ms}ms"
            ) from exc

    def _release(self, upstream: Upstream, *, stream: bool = False) -> None:
        cache = self._stream_semaphores if stream else self._semaphores
        sem = cache.get(upstream.name)
        if sem is not None:
            sem.release()

    async def chat(self, upstream: Upstream, payload: dict) -> UpstreamResponse:
        headers = {}
        if upstream.api_key:
            headers["Authorization"] = f"Bearer {upstream.api_key}"
        await self._acquire(upstream)
        started = time.perf_counter()
        try:
            response = await self._client(upstream).post("/chat/completions", json=payload, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            self._release(upstream)
            return UpstreamResponse(
                status=0,
                body=None,
                error=f"{type(exc).__name__}: {exc}"[:200],
                latency_ms=_ms(started),
                retryable=True,
                unmetered=True,
            )
        except Exception as exc:  # noqa: BLE001 - 未知异常不能让整个网关 500
            log.exception("上游调用异常：%s", upstream.name)
            self._release(upstream)
            return UpstreamResponse(
                status=0,
                body=None,
                error=f"{type(exc).__name__}: {exc}"[:200],
                latency_ms=_ms(started),
                retryable=False,
                unmetered=True,
            )
        self._release(upstream)

        latency = _ms(started)
        text = response.text[:2000]
        status = response.status_code
        if status >= 400:
            return UpstreamResponse(
                status=status,
                body=_safe_json(response),
                text=text,
                error=f"upstream_{status}",
                latency_ms=latency,
                retryable=status >= 500 or status == 429,
                unmetered=True,
            )
        body = _safe_json(response)
        if body is None:
            return UpstreamResponse(
                status=status,
                body=None,
                text=text,
                error="upstream_invalid_json",
                latency_ms=latency,
                retryable=False,
            )
        return UpstreamResponse(status=status, body=body, text=text, latency_ms=latency)

    async def close(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()

    @asynccontextmanager
    async def stream(self, upstream: Upstream, payload: dict):
        """流式转发：返回上游的 `httpx.Response`，由调用方逐块读取。

        注意：一旦开始输出就不能重试。已推送的 token 收不回来，重试会让客户端
        收到两段内容——这比失败更糟，因为它看起来是成功的。
        """
        headers = {}
        if upstream.api_key:
            headers["Authorization"] = f"Bearer {upstream.api_key}"
        await self._acquire(upstream, stream=True)
        try:
            request = self._client(upstream).build_request("POST", "/chat/completions", json=payload, headers=headers)
            response = await self._client(upstream).send(request, stream=True)
        except Exception:
            self._release(upstream, stream=True)
            raise
        try:
            yield response
        finally:
            await response.aclose()
            self._release(upstream, stream=True)



def _safe_json(response: httpx.Response) -> dict | None:
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
