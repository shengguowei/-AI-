"""网关核心：认证之后的全部处理。

固定顺序（顺序本身是设计的一部分）：
    校验 → 幂等 → 缓存 → 限流 → 预扣配额 → 调上游 → 结算 → 落流水 → 关闭幂等

两处顺序不能反：
1. 幂等必须在预扣之前——否则"回放"也会扣额度，月底对账永远差一截；
2. 结算必须在 finally 里——无论成功、失败、超时，预留都要释放。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

import httpx
from redis.exceptions import MaxConnectionsError, RedisError

from apps.hub.config import Settings
from apps.hub.db import Database, WriteQueue, utcnow
from apps.hub.errors import (
    HubError,
    bad_request,
    idempotency_mismatch,
    in_flight,
    overloaded,
    quota_exceeded,
    rate_limited,
    replay_unavailable,
    state_unavailable,
    upstream_unavailable,
)
from apps.hub.idempotency import IdempotencyService, request_hash
from apps.hub.pricing import Pricing
from apps.hub.quota import QuotaService, day_key, month_key
from apps.hub.upstream import OverloadedError, UpstreamPool, UpstreamResponse

log = logging.getLogger("hub.gateway")

MAX_CACHE_BYTES = 256 * 1024


@dataclass
class CallContext:
    request_id: str
    trace_id: str
    app_code: str
    agent: str | None
    client_ip: str
    idempotency_key: str | None = None
    cache_mode: str | None = None
    # 调用方显式声明的意图（X-Hub-Intent 原值）。判定结果写进下面三个字段。
    intent_declared: str | None = None
    intent: str = "chat"
    intent_source: str = "fallback"
    intent_confidence: float = 0.0
    intent_evidence: str = ""


def prompt_fingerprint(messages: list[dict]) -> tuple[str, int]:
    """返回 (指纹, 字符数)。

    与主系统 `prompt_digest` 同算法（sha256 前 12 位）但输入不同：这里算的是
    **实际发给模型的 system+user 全文**，主系统算的是模板正文。两者同时存在，
    才能区分"模板没变但注入的事实变了"。
    """
    system: list[str] = []
    user: list[str] = []
    other: list[str] = []
    for message in messages:
        role = str(message.get("role") or "")
        content = message.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        if role == "system":
            system.append(text)
        elif role == "user":
            user.append(text)
        else:
            other.append(text)
    joined = "\n".join(system) + "\n" + "\n".join(user + other)
    return hashlib.sha256(joined.encode()).hexdigest()[:12], len(joined)


def estimate_tokens(chars: int) -> int:
    """中文偏保守：2.5 字符 ≈ 1 token，宁可多扣一点，也不要在月底发现超发。"""
    return max(math.ceil(chars / 2.5), 1)


def validate_payload(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须是 JSON 对象")
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise bad_request("缺少 model")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise bad_request("messages 必须是非空数组")
    for message in messages:
        if not isinstance(message, dict) or "role" not in message:
            raise bad_request("messages 每一项都要有 role")
        if not isinstance(message.get("content"), (str, list)):
            raise bad_request("messages.content 必须是字符串或数组")


def usage_of(body: dict | None) -> tuple[int, int] | None:
    """兼容 OpenAI（prompt/completion）与部分国产网关（input/output）的字段名。"""
    if not body:
        return None
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None
    tin = usage.get("prompt_tokens", usage.get("input_tokens"))
    tout = usage.get("completion_tokens", usage.get("output_tokens"))
    if tin is None and tout is None:
        return None
    return int(tin or 0), int(tout or 0)


def apply_intent(intent_svc, *, payload: dict, ctx: CallContext, est_tokens: int) -> dict:
    """判定意图、执行单请求天花板，返回该意图的策略。

    天花板检查必须早于预扣：一个预估 3 万 token 的误发请求如果先占了额度，
    这笔 reserved 要挂到超时才释放，期间它会一直挤占别人的可用额度。
    确定性拒绝就该在花钱之前发生。

    拒绝时也会落一条 rejected 流水（调用方负责），否则运维只看到调用方报错、
    看不到"有多少请求被自己的策略挡住了"——这类静默拦截最难查。
    """
    if intent_svc is None:
        return {}
    result = intent_svc.resolve(payload, declared=ctx.intent_declared, agent=ctx.agent)
    ctx.intent = result.intent
    ctx.intent_source = result.source
    ctx.intent_confidence = result.confidence
    ctx.intent_evidence = result.evidence
    policy = intent_svc.policy_of(result.intent)
    cap = int(policy.get("max_tokens_per_call") or 0)
    if cap > 0 and est_tokens > cap:
        raise HubError(
            "WH-400-INTENT_TOKEN_CAP",
            f"预估 {est_tokens} token 超过意图 {result.intent} 的单请求上限 {cap}。"
            f"判定依据：{result.evidence or '无'}。"
            f"若判定有误，请用 X-Hub-Intent 显式声明，或由管理员调整该意图策略",
            400,
        )
    return policy


# ---------------------------------------------------------------------------
# 非流式
# ---------------------------------------------------------------------------


def resolve_target(settings: Settings, db: Database | None, model: str) -> tuple[Any, str]:
    """把「调用方要的模型名」解析成 (上游, 实际发给上游的模型)。

    两条来源，**动态注册优先**：运维刚在控制台加的模型必须立刻能路由，
    否则"加了但没生效"会被误判成"加错了"，而这类误判的排查成本极高
    （要去翻 env、翻重启记录）。

    动态表查不到时回落到 env 声明，语义与改造前完全一致——这是保证
    "已有部署零行为变化"的前提。
    """
    if db is not None:
        try:
            row = db.get_model(model)
        except Exception:  # noqa: BLE001 - 模型表不可用不该让整条网关挂掉
            log.warning("动态模型表查询失败，回落到 env 声明：model=%s", model, exc_info=True)
            row = None
        if row and row.get("enabled"):
            upstream = settings.upstreams.get(str(row.get("provider") or ""))
            if upstream is not None:
                return upstream, str(row.get("upstream_model") or model)
            # provider 写错比模型写错更常见（大小写、别名），必须留痕。
            log.warning(
                "动态模型 %s 指向未知上游 %s，回落到 env 声明",
                model,
                row.get("provider"),
            )
    return settings.resolve_upstream(model)


async def handle_completion(
    *,
    settings: Settings,
    db: Database,
    queue: WriteQueue,
    pool: UpstreamPool,
    pricing: Pricing,
    quota: QuotaService,
    idem: IdempotencyService,
    ctx: CallContext,
    payload: dict,
    intent_svc: Any = None,
) -> tuple[dict, dict[str, str], int]:
    started = time.perf_counter()
    validate_payload(payload)
    messages = payload["messages"]
    digest, chars = prompt_fingerprint(messages)
    model_requested = str(payload["model"])
    est = estimate_tokens(chars)
    idem_claimed = False

    try:
        policy = apply_intent(intent_svc, payload=payload, ctx=ctx, est_tokens=est)
    except HubError as exc:
        # 天花板拒绝也要留痕：否则这类拦截在中台侧完全不可见。
        await _reject(queue, ctx, digest, chars, model_requested, exc.code, exc.message, None, exc.http_status)
        raise

    try:
        if ctx.idempotency_key:
            begun = await idem.begin(ctx.app_code, ctx.idempotency_key, request_hash(payload), ctx.request_id)
            if begun.status == "mismatch":
                raise idempotency_mismatch()
            if begun.status == "in_flight":
                raise in_flight()
            if begun.status == "replay":
                record = begun.record or {}
                if not record.get("response_json"):
                    raise replay_unavailable("该幂等键的结果过大或为流式，无法回放；请更换 Idempotency-Key")
                body = json.loads(record["response_json"])
                return body, _replay_headers(ctx, record.get("hub_request_id") or ctx.request_id, "idempotent"), 200
            idem_claimed = True

        # 缓存只在调用方显式声明时使用：自动缓存会把"两次独立运行"悄悄合并成一次。
        if ctx.cache_mode == "reuse" and quota.redis is not None:
            cached = await quota.redis.client.get(f"hub:cache:{ctx.app_code}:{digest}")
            if cached:
                body = json.loads(cached)
                meta = body.get("hub", {}) if isinstance(body, dict) else {}
                await _persist(
                    queue=queue,
                    ctx=ctx,
                    digest=digest,
                    chars=chars,
                    attempts=[],
                    result={
                        "status": "cache_hit",
                        "model_requested": model_requested,
                        "model_used": meta.get("model_used"),
                        "provider": meta.get("provider"),
                        "http_status": 200,
                        "tokens_in": 0,
                        "tokens_out": 0,
                        "cost_usd": 0.0,
                        "token_source": "none",
                        "latency_ms": int((time.perf_counter() - started) * 1000),
                        "error_code": None,
                        "overage": None,
                        "counted": False,
                        "stream": 0,
                    },
                )
                return body, _replay_headers(ctx, ctx.request_id, "cache"), 200

        quotas = await quota.quotas(ctx.app_code)
        allowed, reason = await quota.rate_limit(ctx.app_code, quotas, est)
        if not allowed:
            await _reject(queue, ctx, digest, chars, model_requested, "WH-429-RATE_LIMITED", reason, None, 429)
            raise rate_limited(reason)

        decision = await quota.reserve(ctx.app_code, model_requested, est, intent=ctx.intent, policy=policy)
        if not decision.allowed:
            await _reject(
                queue,
                ctx,
                digest,
                chars,
                model_requested,
                "WH-429-QUOTA_EXCEEDED",
                decision.reason or "",
                decision.overage,
                429,
            )
            raise quota_exceeded(decision.reason or "配额已用尽")

        upstream, upstream_model = resolve_target(settings, db, decision.model)
        upstream_payload = {**payload, "model": upstream_model}
        try:
            last, attempts = await _call_upstream(settings, pool, upstream, upstream_model, upstream_payload, ctx)
        except OverloadedError as exc:
            await _settle_quietly(quota, ctx.app_code, ctx.request_id, decision, 0, 0, 0.0)
            await _reject(
                queue, ctx, digest, chars, model_requested, "WH-503-OVERLOADED", str(exc), decision.overage, 503
            )
            raise overloaded() from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        if last.ok:
            body = dict(last.body or {})
            usage = usage_of(body)
            if usage is None:
                tokens_in, tokens_out = est, _estimate_output(body)
                token_source = "estimate"
            else:
                tokens_in, tokens_out = usage
                token_source = "usage"
            cost, cost_source = pricing.cost(upstream_model, tokens_in, tokens_out)
            body["hub"] = {
                "request_id": ctx.request_id,
                "trace_id": ctx.trace_id,
                "app": ctx.app_code,
                "model_requested": model_requested,
                "model_used": upstream_model,
                "provider": upstream.name,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "cost_usd": cost,
                "cost_source": cost_source,
                "token_source": token_source,
                "latency_ms": latency_ms,
                "attempts": len(attempts),
                "overage": decision.overage,
            }
            await _settle_quietly(quota, ctx.app_code, ctx.request_id, decision, tokens_in, tokens_out, cost)
            await _persist(
                queue=queue,
                ctx=ctx,
                digest=digest,
                chars=chars,
                attempts=attempts,
                result={
                    "status": "ok",
                    "model_requested": model_requested,
                    "model_used": upstream_model,
                    "provider": upstream.name,
                    "http_status": last.status,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cost_usd": cost,
                    "token_source": token_source,
                    "latency_ms": latency_ms,
                    "error_code": None,
                    "overage": decision.overage,
                    "counted": True,
                    "stream": 0,
                },
                quotas=quotas,
            )
            if idem_claimed:
                await idem.finish(ctx.app_code, ctx.idempotency_key or "", ctx.request_id, body)
                idem_claimed = False
            if ctx.cache_mode == "reuse":
                await _store_cache(quota, ctx.app_code, digest, body)
            hint = await _duplicate_hint(quota, ctx.app_code, digest, ctx.request_id)
            headers = _headers(
                ctx, upstream_model, upstream.name, token_source, len(attempts), latency_ms, decision.overage
            )
            if hint:
                headers["X-Hub-Duplicate-Hint"] = hint
            return body, headers, last.status

        status = last.status if 400 <= last.status < 500 else 502
        error_code = f"WH-{status}-UPSTREAM_REJECTED" if status < 500 else "WH-502-UPSTREAM_UNAVAILABLE"
        detail = last.error or "上游未返回可用结果"
        await _settle_quietly(quota, ctx.app_code, ctx.request_id, decision, 0, 0, 0.0)
        await _persist(
            queue=queue,
            ctx=ctx,
            digest=digest,
            chars=chars,
            attempts=attempts,
            result={
                "status": "failed",
                "model_requested": model_requested,
                "model_used": upstream_model,
                "provider": upstream.name,
                "http_status": status,
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "token_source": "none",
                "latency_ms": latency_ms,
                "error_code": error_code,
                "overage": decision.overage,
                "counted": True,
                "stream": 0,
            },
            quotas=quotas,
        )
        if idem_claimed:
            await _safe_fail(idem, ctx)
            idem_claimed = False
        raise HubError(error_code, f"{upstream.name} 调用失败（{len(attempts)} 次尝试）：{detail}", status)

    except MaxConnectionsError as exc:
        # 连接池耗尽属于本机背压：换个可重试的错误码，别让调用方以为配额存储故障。
        log.warning("Redis 连接池已满（请求路径）：request=%s %r", ctx.request_id, exc)
        if idem_claimed:
            await _safe_fail(idem, ctx)
        raise overloaded() from exc
    except RedisError as exc:
        # 幂等/配额任何一步的 Redis 异常都在这里兜底：与"ping 不通"要能区分开，
        # 前者是状态存储整体不可用，后者可能是某个脚本参数不合法的 bug。
        log.warning("请求路径上的 Redis 异常（fail-closed）：request=%s %r", ctx.request_id, exc)
        if idem_claimed:
            await _safe_fail(idem, ctx)
        raise state_unavailable(f"配额状态存储不可用，已拒绝本次调用：{type(exc).__name__}") from exc
    except HubError:
        if idem_claimed:
            await _safe_fail(idem, ctx)
        raise


# ---------------------------------------------------------------------------
# 流式
# ---------------------------------------------------------------------------


async def stream_completion(
    *,
    settings: Settings,
    db: Database,
    queue: WriteQueue,
    pool: UpstreamPool,
    pricing: Pricing,
    quota: QuotaService,
    idem: IdempotencyService | None = None,
    ctx: CallContext,
    payload: dict,
    intent_svc: Any = None,
):
    """返回 (字节流生成器, 响应头, 状态码)。错误在建立连接阶段就抛出。"""
    started = time.perf_counter()
    validate_payload(payload)
    if ctx.idempotency_key:
        # SSE 无法回放：已经推给客户端的内容收不回来，别假装能重放。
        raise replay_unavailable("流式响应不可回放；请改用非流式，或换一个新的 Idempotency-Key")

    messages = payload["messages"]
    digest, chars = prompt_fingerprint(messages)
    model_requested = str(payload["model"])
    est = estimate_tokens(chars)

    try:
        policy = apply_intent(intent_svc, payload=payload, ctx=ctx, est_tokens=est)
    except HubError as exc:
        await _reject(queue, ctx, digest, chars, model_requested, exc.code, exc.message, None, exc.http_status)
        raise

    quotas = await quota.quotas(ctx.app_code)
    allowed, reason = await quota.rate_limit(ctx.app_code, quotas, est)
    if not allowed:
        await _reject(queue, ctx, digest, chars, model_requested, "WH-429-RATE_LIMITED", reason, None, 429)
        raise rate_limited(reason)

    decision = await quota.reserve(ctx.app_code, model_requested, est, intent=ctx.intent, policy=policy)
    if not decision.allowed:
        await _reject(
            queue,
            ctx,
            digest,
            chars,
            model_requested,
            "WH-429-QUOTA_EXCEEDED",
            decision.reason or "",
            decision.overage,
            429,
        )
        raise quota_exceeded(decision.reason or "配额已用尽")

    upstream, upstream_model = resolve_target(settings, db, decision.model)
    upstream_payload = {**payload, "model": upstream_model, "stream": True}

    try:
        context = pool.stream(upstream, upstream_payload)
        response = await context.__aenter__()
    except OverloadedError as exc:
        await _settle_quietly(quota, ctx.app_code, ctx.request_id, decision, 0, 0, 0.0)
        await _reject(
            queue, ctx, digest, chars, model_requested, "WH-503-OVERLOADED", str(exc), decision.overage, 503
        )
        raise overloaded() from exc
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        await _settle_quietly(quota, ctx.app_code, ctx.request_id, decision, 0, 0, 0.0)
        await _persist_stream(
            queue, ctx, digest, chars, model_requested, upstream.name, 502,
            "WH-502-UPSTREAM_UNAVAILABLE", 0, 0, "none", "failed",
            model_used=upstream_model,
        )
        raise upstream_unavailable(f"{upstream.name} 流式连接失败：{type(exc).__name__}") from exc

    if response.status_code >= 400:
        raw = await response.aread()
        await context.__aexit__(None, None, None)
        await _settle_quietly(quota, ctx.app_code, ctx.request_id, decision, 0, 0, 0.0)
        status = response.status_code if response.status_code < 500 else 502
        code = f"WH-{status}-UPSTREAM_REJECTED" if status < 500 else "WH-502-UPSTREAM_UNAVAILABLE"
        await _persist_stream(
            queue, ctx, digest, chars, model_requested, upstream.name, status, code, 0, 0, "none", "failed",
            model_used=upstream_model,
        )
        raise HubError(code, f"上游拒绝流式请求：{raw[:200].decode('utf-8', 'ignore')}", status)

    async def generate():
        buffer = ""
        usage: tuple[int, int] | None = None
        content_chars = 0
        completed = False
        try:
            async for chunk in response.aiter_bytes():
                yield chunk
                buffer += chunk.decode("utf-8", "ignore")
                while "\n\n" in buffer:
                    event, buffer = buffer.split("\n\n", 1)
                    for line in event.splitlines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data or data == "[DONE]":
                            continue
                        try:
                            obj = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(obj.get("usage"), dict):
                            parsed = usage_of(obj)
                            if parsed:
                                usage = parsed
                        for choice in obj.get("choices") or []:
                            content_chars += len((choice.get("delta") or {}).get("content") or "")
            completed = True
        finally:
            try:
                await context.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            if usage:
                tokens_in, tokens_out = usage
                token_source = "usage"
            else:
                tokens_in, tokens_out = est, max(math.ceil(content_chars / 2.5), 0)
                token_source = "estimate"
            cost, _ = pricing.cost(upstream_model, tokens_in, tokens_out)
            latency_ms = int((time.perf_counter() - started) * 1000)
            await _settle_quietly(quota, ctx.app_code, ctx.request_id, decision, tokens_in, tokens_out, cost)
            await _persist_stream(
                queue,
                ctx,
                digest,
                chars,
                model_requested,
                upstream.name,
                200,
                None if completed else "WH-502-STREAM_INTERRUPTED",
                tokens_in,
                tokens_out,
                token_source,
                "ok" if completed else "partial",
                model_used=upstream_model,
                cost=cost,
                latency_ms=latency_ms,
                overage=decision.overage,
                counted=True,
            )

    headers = _headers(ctx, upstream_model, upstream.name, "usage_or_estimate", 1, 0, decision.overage)
    headers["X-Hub-Stream"] = "1"
    return generate(), headers, 200


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


async def _call_upstream(
    settings: Settings,
    pool: UpstreamPool,
    upstream,
    upstream_model: str,
    upstream_payload: dict,
    ctx: CallContext,
) -> tuple[UpstreamResponse, list[dict]]:
    attempts: list[dict[str, Any]] = []
    last: UpstreamResponse | None = None
    max_attempts = settings.retries + 1
    for seq in range(1, max_attempts + 1):
        response = await pool.chat(upstream, upstream_payload)
        last = response
        attempt_usage = usage_of(response.body) or (0, 0)
        attempts.append(
            {
                "request_id": ctx.request_id,
                "seq": seq,
                "model": upstream_model,
                "provider": upstream.name,
                "status": _attempt_status(response),
                "http_status": response.status or None,
                "error_code": response.error,
                "latency_ms": response.latency_ms,
                "tokens_in": attempt_usage[0],
                "tokens_out": attempt_usage[1],
                "unmetered": 1 if response.unmetered else 0,
                "created_at": utcnow(),
            }
        )
        if response.ok or not response.retryable or seq >= max_attempts:
            break
        await asyncio.sleep(settings.retry_backoff_ms / 1000 * seq)
    assert last is not None
    return last, attempts


async def _persist(
    *,
    queue: WriteQueue,
    ctx: CallContext,
    digest: str,
    chars: int,
    attempts: list[dict],
    result: dict,
    quotas: dict[str, dict] | None = None,
) -> None:
    row = {
        "request_id": ctx.request_id,
        "trace_id": ctx.trace_id,
        "app_code": ctx.app_code,
        "agent": ctx.agent,
        "model_requested": result.get("model_requested"),
        "model_used": result.get("model_used"),
        "provider": result.get("provider"),
        "status": result["status"],
        "http_status": result.get("http_status"),
        "tokens_in": result.get("tokens_in", 0),
        "tokens_out": result.get("tokens_out", 0),
        "cost_usd": result.get("cost_usd", 0.0),
        "token_source": result.get("token_source", "none"),
        "latency_ms": result.get("latency_ms", 0),
        "overage": result.get("overage"),
        "intent": ctx.intent,
        "intent_source": ctx.intent_source,
        "intent_confidence": ctx.intent_confidence,
        "intent_evidence": ctx.intent_evidence,
        "prompt_digest": digest,
        "prompt_chars": chars,
        "client_ip": ctx.client_ip,
        "error_code": result.get("error_code"),
        "stream": result.get("stream", 0),
        "idem_replay": 0,
        "created_at": utcnow(),
    }
    await queue.submit("request", row)
    for attempt in attempts:
        await queue.submit("attempt", attempt)
    if result.get("counted"):
        for period_key in (day_key(), month_key()):
            await queue.submit(
                "counter",
                {
                    "app_code": ctx.app_code,
                    "period_key": period_key,
                    "tokens_in": int(result.get("tokens_in", 0)),
                    "tokens_out": int(result.get("tokens_out", 0)),
                    "cost_usd": float(result.get("cost_usd", 0.0)),
                    "requests": 1,
                    "updated_at": utcnow(),
                },
            )


async def _persist_stream(
    queue: WriteQueue,
    ctx: CallContext,
    digest: str,
    chars: int,
    model_requested: str,
    provider: str,
    http_status: int,
    error_code: str | None,
    tokens_in: int,
    tokens_out: int,
    token_source: str,
    status: str,
    *,
    model_used: str | None = None,
    cost: float = 0.0,
    latency_ms: int = 0,
    overage: str | None = None,
    counted: bool = False,
) -> None:
    attempts = [
        {
            "request_id": ctx.request_id,
            "seq": 1,
            "model": model_used or model_requested,
            "provider": provider,
            "status": "ok" if status == "ok" else "partial",
            "http_status": http_status,
            "error_code": error_code,
            "latency_ms": latency_ms,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "unmetered": 1 if token_source != "usage" else 0,
            "created_at": utcnow(),
        }
    ]
    await _persist(
        queue=queue,
        ctx=ctx,
        digest=digest,
        chars=chars,
        attempts=attempts,
        result={
            "status": status,
            "model_requested": model_requested,
            "model_used": model_used or model_requested,
            "provider": provider,
            "http_status": http_status,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": cost,
            "token_source": token_source,
            "latency_ms": latency_ms,
            "error_code": error_code,
            "overage": overage,
            "counted": counted,
            "stream": 1,
        },
    )


async def _reject(
    queue: WriteQueue,
    ctx: CallContext,
    digest: str,
    chars: int,
    model_requested: str,
    error_code: str,
    reason: str,
    overage: str | None,
    http_status: int,
) -> None:
    await _persist(
        queue=queue,
        ctx=ctx,
        digest=digest,
        chars=chars,
        attempts=[],
        result={
            "status": "rejected",
            "model_requested": model_requested,
            "model_used": None,
            "provider": None,
            "http_status": http_status,
            "tokens_in": 0,
            "tokens_out": 0,
            "cost_usd": 0.0,
            "token_source": "none",
            "latency_ms": 0,
            "error_code": error_code,
            "overage": overage,
            "counted": False,
            "stream": 0,
        },
    )


async def _settle_quietly(
    quota: QuotaService,
    app_code: str,
    request_id: str,
    decision,
    tokens_in: int,
    tokens_out: int,
    cost: float,
) -> None:
    """结算失败不能把已经拿到的结果丢掉：记日志，交给 60s 对账与流水重建。"""
    try:
        await quota.settle(
            app_code,
            request_id,
            decision.reserved,
            tokens_in,
            tokens_out,
            cost,
            intent_budget=getattr(decision, "intent_budget", None),
        )
    except Exception:  # noqa: BLE001
        log.exception("结算失败 request=%s", request_id)


async def _safe_fail(idem: IdempotencyService, ctx: CallContext) -> None:
    try:
        await idem.fail(ctx.app_code, ctx.idempotency_key or "")
    except Exception:  # noqa: BLE001
        pass


async def _store_cache(quota: QuotaService, app_code: str, digest: str, body: dict) -> None:
    try:
        serialized = json.dumps(body, ensure_ascii=False)
        if len(serialized.encode()) <= MAX_CACHE_BYTES:
            await quota.redis.client.set(
                f"hub:cache:{app_code}:{digest}", serialized, ex=quota.settings.cache_ttl_seconds
            )
    except Exception:  # noqa: BLE001
        pass


async def _duplicate_hint(quota: QuotaService, app_code: str, digest: str, request_id: str) -> str | None:
    """业务级重复只给信号，不替业务做决定（方案 §5.5 ③）。"""
    try:
        key = f"hub:seen:{app_code}:{digest}"
        stored = await quota.redis.client.set(key, request_id, nx=True, ex=quota.settings.cache_ttl_seconds)
        if stored:
            return None
        return await quota.redis.client.get(key)
    except Exception:  # noqa: BLE001
        return None


def _headers(
    ctx: CallContext,
    model_used: str,
    provider: str,
    token_source: str,
    attempts: int,
    latency_ms: int,
    overage: str | None,
) -> dict[str, str]:
    headers = {
        "X-Hub-Request-Id": ctx.request_id,
        "X-Hub-Trace-Id": ctx.trace_id,
        "X-Hub-Model": model_used,
        "X-Hub-Provider": provider,
        "X-Hub-Token-Source": token_source,
        "X-Hub-Attempts": str(attempts),
        "X-Hub-Latency-Ms": str(latency_ms),
        # 意图要回给调用方：否则它永远不知道中台把它归到哪一档、为什么被限额。
        "X-Hub-Intent": ctx.intent,
        "X-Hub-Intent-Source": ctx.intent_source,
        "X-Hub-Intent-Confidence": f"{ctx.intent_confidence:.2f}",
    }
    if overage:
        headers["X-Hub-Overage"] = overage
    return headers


def _replay_headers(ctx: CallContext, request_id: str, kind: str) -> dict[str, str]:
    headers = {
        "X-Hub-Request-Id": request_id,
        "X-Hub-Trace-Id": ctx.trace_id,
        "X-Hub-Token-Source": "none",
        "X-Hub-Attempts": "0",
        "X-Hub-Intent": ctx.intent,
        "X-Hub-Intent-Source": ctx.intent_source,
    }
    if kind == "idempotent":
        headers["X-Hub-Idempotent-Replay"] = "true"
    else:
        headers["X-Hub-Cache"] = "hit"
    return headers


def _attempt_status(response: UpstreamResponse) -> str:
    if response.ok:
        return "ok"
    if response.status == 0:
        return "error"
    return "upstream_error"


def _estimate_output(body: dict) -> int:
    try:
        text = str(body["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        return 0
    return max(math.ceil(len(text) / 2.5), 0) if text else 0
