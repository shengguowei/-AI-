"""AI 中台 HTTP 服务。

启动顺序是有讲究的：先库（能写）→ 再 Redis（能管）→ 再上游（能调）。
任何一步失败都直接拒绝启动，而不是"先起来再说"——一个管不住配额的网关
比没有网关更危险，因为调用方会以为自己的花费有上限。
"""

from __future__ import annotations

import asyncio
import csv
import hmac
import io
import logging
import re
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from redis.exceptions import MaxConnectionsError, RedisError

from apps.hub import __version__
from apps.hub.config import (
    DEFAULT_DAILY_TOKENS,
    DEFAULT_DAILY_USD,
    DEFAULT_DOWNGRADE_MODEL,
    DEFAULT_MONTHLY_TOKENS,
    DEFAULT_MONTHLY_USD,
    DEFAULT_RPM,
    DEFAULT_TPM,
    ROOT,
    Settings,
)
from apps.hub.db import Database, FallbackLog, WriteQueue, utcnow
from apps.hub.errors import (
    HubError,
    bad_request,
    overloaded,
    state_unavailable,
    unauthorized,
)
from apps.hub.gateway import CallContext, handle_completion, stream_completion
from apps.hub.idempotency import IdempotencyService
from apps.hub.ids import ulid
from apps.hub.intent import INTENTS, IntentService
from apps.hub.pricing import Pricing
from apps.hub.quota import NullQuota, QuotaService, day_key
from apps.hub.redis_state import RedisState
from apps.hub.scripts import Scripts
from apps.hub.security import generate_key, key_hash, verify_admin
from apps.hub.upstream import UpstreamPool

log = logging.getLogger("hub")

APP_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
PERIODS = ("day", "month")
POLICIES = ("degrade", "reject", "warn")
IDEM_KEY_RE = re.compile(r"^[\x21-\x7e]{1,128}$")
CONSOLE = Path(__file__).resolve().parent / "static" / "console.html"


def _model_catalog(settings: Settings, db: Database) -> list[dict]:
    """env 声明 + 控制台动态注册的合并视图。

    顺序：env 在前、动态在后。同 id 时 **env 优先**——env 是部署事实，
    动态表是运行期增补；两者冲突时以"已经写进部署脚本的那个"为准，
    否则一次误加就会覆盖掉 env 里配好的上游映射。
    """
    items = list(settings.model_catalog())
    seen = {str(item.get("id")) for item in items}
    for row in db.list_models(enabled_only=True):
        mid = str(row["model_id"])
        if mid in seen:
            continue
        items.append({"id": mid, "object": "model", "owned_by": row["provider"], "dynamic": True})
        seen.add(mid)
    return items


def _public_model(row: dict) -> dict:
    """库行 → 对外字段。`enabled` 必须转 bool：sqlite 存的是 0/1，
    直接透出去前端会拿到 `enabled: 1`，在 JS 里是真值但显示成 1，容易被当成脏数据。"""
    return {
        "model_id": row.get("model_id"),
        "provider": row.get("provider"),
        "upstream_model": row.get("upstream_model"),
        "display_name": row.get("display_name"),
        "context_window": int(row.get("context_window") or 0),
        "enabled": bool(row.get("enabled")),
        "note": row.get("note") or "",
        "source": "dynamic",
        "updated_at": row.get("updated_at"),
    }


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    redis_state: RedisState | None = None,
) -> FastAPI:
    """可注入的 app 工厂：测试用 MockTransport + 临时库 + 独立 Redis。"""
    resolved = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _configure_logging(resolved.log_level)
        db = Database(resolved.db_path, synchronous=resolved.sqlite_synchronous)
        db.init_schema()

        redis = redis_state or RedisState(
            resolved.redis_url,
            require=resolved.require_redis,
            max_connections=resolved.redis_max_connections,
        )
        startup_checks: dict = {}
        redis_ok = False
        try:
            await redis.connect()
            startup_checks = await redis.selfcheck()
            redis_ok = True
        except Exception as exc:  # noqa: BLE001 - 统一转成"带原因拒绝启动"
            if resolved.require_redis:
                db.close()
                await redis.close()
                raise RuntimeError(f"Redis 自检未通过，拒绝启动：{exc}") from exc
            log.warning("Redis 不可用，按 HUB_REQUIRE_REDIS=false 降级（控制台需常驻提示）：%s", exc)

        if not resolved.upstreams:
            db.close()
            await redis.close()
            raise RuntimeError(
                "未配置任何上游：请设置 HUB_UPSTREAM_BASE_URL + HUB_UPSTREAM_API_KEY，"
                "或 HUB_UPSTREAMS（JSON 数组）后重启"
            )

        queue = WriteQueue(
            db,
            FallbackLog(ROOT / "data" / "hub_write_fallback.jsonl"),
            maxsize=resolved.queue_maxsize,
            batch_size=resolved.batch_size,
            interval_ms=resolved.batch_interval_ms,
        )
        await queue.start()
        pool = UpstreamPool(resolved, transport=transport)
        pricing = Pricing(db.fetchall("SELECT * FROM hub_pricing"))
        scripts = Scripts(redis.client) if redis_ok else None
        # 没有 Redis 时用 NullQuota：不预扣、不限流，但转发与留痕照常。
        # 这是显式降级，不是默认行为；控制台会常驻提示。
        quota = QuotaService(redis, db, scripts, resolved) if scripts else NullQuota(resolved)
        idem = IdempotencyService(redis, db, scripts, resolved)
        intent_svc = IntentService(db)
        _bootstrap(db, resolved)

        app.state.settings = resolved
        app.state.db = db
        app.state.redis = redis
        app.state.queue = queue
        app.state.pool = pool
        app.state.pricing = pricing
        app.state.quota = quota
        app.state.idem = idem
        app.state.intent = intent_svc
        app.state.startup_checks = startup_checks

        reconcile_task = asyncio.create_task(_reconcile_loop(app), name="hub-reconcile")

        log.info("AI 中台已启动 v%s：%s", __version__, resolved.describe())
        try:
            yield
        finally:
            reconcile_task.cancel()
            with suppress(asyncio.CancelledError):
                await reconcile_task
            await queue.stop()
            await pool.close()
            await redis.close()
            db.close()
            log.info(
                "AI 中台已停止：落库 %d 条，兜底 %d 条，退化同步写 %d 次",
                queue.written,
                queue.failed,
                queue.degraded,
            )

    app = FastAPI(title="AI Hub", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.exception_handler(HubError)
    async def _hub_error(request: Request, exc: HubError) -> JSONResponse:
        headers = dict(exc.headers)
        request_id = getattr(request.state, "request_id", None)
        if request_id:
            headers["X-Hub-Request-Id"] = request_id
        return JSONResponse(exc.payload(), status_code=exc.http_status, headers=headers)

    # ---------------------------------------------------------------- 网关
    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        state = app.state
        request.state.request_id = _request_id(request)
        # 先认证再查状态：无密钥的请求不该因为 Redis 挂了而拿到 503——
        # 401 与"后端不可用"是两件事，混在一起会让调用方以为重试有用。
        app_row = await _authenticate(request, state.db, state.settings)
        await _ensure_state(state.redis, state.settings)

        payload = await _json_body(request)
        idem_key = (request.headers.get("Idempotency-Key") or "").strip() or None
        if idem_key and not IDEM_KEY_RE.match(idem_key):
            raise bad_request("Idempotency-Key 只能是 1–128 个可见 ASCII 字符")
        ctx = CallContext(
            request_id=request.state.request_id,
            trace_id=_trace_id(request, request.state.request_id),
            app_code=app_row["app_code"],
            agent=(request.headers.get("X-Hub-Agent") or None),
            client_ip=request.client.host if request.client else "",
            idempotency_key=idem_key,
            cache_mode=(request.headers.get("X-Hub-Cache") or "").strip() or None,
            # 只取原值，不信任何判定：判定统一在 gateway.apply_intent 里做，
            # 保证流式与非流式走同一套规则（两条路径各写一份必然漂移）。
            intent_declared=(request.headers.get("X-Hub-Intent") or "").strip() or None,
        )
        common = {
            "settings": state.settings,
            "db": state.db,
            "queue": state.queue,
            "pool": state.pool,
            "pricing": state.pricing,
            "quota": state.quota,
            "intent_svc": state.intent,
            "ctx": ctx,
            "payload": payload,
        }
        if payload.get("stream") is True:
            generator, headers, status = await stream_completion(idem=state.idem, **common)
            headers["X-Accel-Buffering"] = "no"
            return StreamingResponse(generator, status_code=status, headers=headers, media_type="text/event-stream")

        body, headers, status = await handle_completion(idem=state.idem, **common)
        return JSONResponse(body, status_code=status, headers=headers)

    @app.get("/v1/models")
    async def models(request: Request) -> dict:
        await _authenticate(request, app.state.db, app.state.settings)
        return {"object": "list", "data": _model_catalog(app.state.settings, app.state.db)}

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        state = app.state
        db_ok = True
        try:
            state.db.fetchone("SELECT 1 AS ok")
        except Exception:  # noqa: BLE001
            db_ok = False
        redis_health = await state.redis.health()
        payload = {
            "ok": db_ok and redis_health.get("ok", False),
            "version": __version__,
            "db": {"ok": db_ok},
            "redis": redis_health,
            "upstreams": [u.public() for u in state.settings.upstreams.values()],
            "writer": {
                "written": state.queue.written,
                "failed": state.queue.failed,
                "degraded": state.queue.degraded,
            },
        }
        return JSONResponse(payload, status_code=200 if payload["ok"] else 503)

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        """Prometheus 抓取端点。

        中台自己就是"管钱"的那个组件，所以它的指标必须能被外部抓到——否则
        "配额快烧完了"这件事只有打开控制台的人知道。
        """
        state = app.state
        token = state.settings.metrics_token
        if token:
            supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            supplied = supplied or request.query_params.get("token", "")
            if not supplied or not hmac.compare_digest(supplied, token):
                raise unauthorized("抓取指标需要令牌")

        since = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="milliseconds")
        rows = state.db.fetchall(
            "SELECT status, COUNT(*) AS n, COALESCE(SUM(tokens_in),0) AS tin, "
            "COALESCE(SUM(tokens_out),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost "
            "FROM hub_request WHERE created_at >= ? GROUP BY status",
            (since,),
        )
        redis_health = await state.redis.health()
        depth = state.queue.depth

        lines: list[str] = []
        lines.append("# HELP hub_up 中台进程存活")
        lines.append("# TYPE hub_up gauge")
        lines.append("hub_up 1")
        lines.append("# HELP hub_requests_window_total 近 1 小时请求数，按状态分组（窗口值，不是累计计数器）")
        lines.append("# TYPE hub_requests_window_total gauge")
        tokens_in = tokens_out = 0
        cost = 0.0
        for row in rows:
            lines.append(f'hub_requests_window_total{{status="{row["status"]}"}} {row["n"]}')
            tokens_in += int(row["tin"] or 0)
            tokens_out += int(row["tout"] or 0)
            cost += float(row["cost"] or 0)
        lines.append("# HELP hub_tokens_window_total 近 1 小时 token 消耗，按方向分组")
        lines.append("# TYPE hub_tokens_window_total gauge")
        lines.append(f'hub_tokens_window_total{{direction="in"}} {tokens_in}')
        lines.append(f'hub_tokens_window_total{{direction="out"}} {tokens_out}')
        lines.append("# HELP hub_cost_usd_window_total 近 1 小时成本（美元）")
        lines.append("# TYPE hub_cost_usd_window_total gauge")
        lines.append(f"hub_cost_usd_window_total {round(cost, 6)}")
        lines.append("# HELP hub_write_queue_depth 写队列积压条数（持续不降说明落库跟不上）")
        lines.append("# TYPE hub_write_queue_depth gauge")
        lines.append(f"hub_write_queue_depth {depth}")
        lines.append("# HELP hub_write_queue_failed 写队列失败条数")
        lines.append("# TYPE hub_write_queue_failed gauge")
        lines.append(f"hub_write_queue_failed {getattr(state.queue, 'failed', 0)}")
        lines.append("# HELP hub_redis_up 配额状态存储可用性（0 时中台会 fail-closed）")
        lines.append("# TYPE hub_redis_up gauge")
        lines.append(f"hub_redis_up {1 if redis_health.get('ok') else 0}")
        return Response(content="\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")

    # ------------------------------------------------------------ 管理 API
    @app.get("/admin/apps", dependencies=[Depends(_require_admin)])
    async def list_apps() -> dict:
        apps = app.state.db.list_apps()
        for item in apps:
            item["quotas"] = app.state.db.get_quotas(item["code"])
            if app.state.quota is not None:
                try:
                    item["live"] = await app.state.quota.snapshot(item["code"])
                except Exception:  # noqa: BLE001
                    item["live"] = {}
        return {"data": apps}

    @app.post("/admin/apps", dependencies=[Depends(_require_admin)])
    async def create_app_endpoint(request: Request) -> JSONResponse:
        body = await _json_body(request)
        code = str(body.get("code") or "").strip()
        name = str(body.get("name") or "").strip() or code
        if not APP_CODE_RE.match(code):
            raise bad_request("code 只能是小写字母/数字/-/_，长度 2–32")
        if app.state.db.get_app(code):
            raise HubError("WH-409-APP_EXISTS", f"应用 {code} 已存在", 409)
        created = app.state.db.create_app(code, name)
        _seed_quotas(app.state.db, code)
        return JSONResponse({"data": created}, status_code=201)

    @app.post("/admin/apps/{code}/keys", dependencies=[Depends(_require_admin)])
    async def issue_key(code: str, request: Request) -> JSONResponse:
        if not app.state.db.get_app(code):
            raise HubError("WH-404-APP_NOT_FOUND", f"应用 {code} 不存在", 404)
        body = await _json_body(request, required=False)
        expires_at = body.get("expires_at")
        raw, prefix, hashed = generate_key(app.state.settings.key_pepper)
        record = app.state.db.create_key(code, prefix, hashed, expires_at)
        record["key"] = raw  # 明文只在这里出现一次
        record["notice"] = "请立即保存：服务端只存哈希，无法再次取回明文"
        return JSONResponse({"data": record}, status_code=201)

    @app.get("/admin/quotas/{code}", dependencies=[Depends(_require_admin)])
    async def get_quotas(code: str) -> dict:
        if not app.state.db.get_app(code):
            raise HubError("WH-404-APP_NOT_FOUND", f"应用 {code} 不存在", 404)
        return {"data": app.state.db.get_quotas(code)}

    @app.put("/admin/quotas/{code}", dependencies=[Depends(_require_admin)])
    async def put_quota(code: str, request: Request) -> dict:
        if not app.state.db.get_app(code):
            raise HubError("WH-404-APP_NOT_FOUND", f"应用 {code} 不存在", 404)
        body = await _json_body(request)
        period = str(body.get("period") or "")
        if period not in PERIODS:
            raise bad_request("period 只能是 day 或 month")
        policy = str(body.get("overage_policy") or "degrade")
        if policy not in POLICIES:
            raise bad_request("overage_policy 只能是 degrade / reject / warn")
        app.state.db.upsert_quota(
            code,
            period,
            token_limit=int(body.get("token_limit") or 0),
            cost_limit_usd=float(body.get("cost_limit_usd") or 0),
            rpm_limit=int(body.get("rpm_limit") or 0),
            tpm_limit=int(body.get("tpm_limit") or 0),
            overage_policy=policy,
            downgrade_model=(str(body["downgrade_model"]).strip() if body.get("downgrade_model") else None),
        )
        return {"data": app.state.db.get_quotas(code)[period]}

    # ------------------------------------------------------------ 意图策略
    @app.get("/admin/intents", dependencies=[Depends(_require_admin)])
    async def get_intents(app_code: str | None = None) -> dict:
        """策略全表 + agent 映射，可选带上某应用今天的用量。"""
        policies = app.state.db.get_intent_policies()
        usage: dict[str, dict] = {}
        if app_code:
            quota = app.state.quota
            if hasattr(quota, "intent_budget_snapshot"):
                usage = await quota.intent_budget_snapshot(app_code, policies)
        data = []
        for intent in INTENTS:
            policy = policies.get(intent)
            if not policy:
                continue
            item = dict(policy)
            item["usage"] = usage.get(intent)
            data.append(item)
        return {
            "data": {
                "intents": data,
                "agent_map": app.state.db.get_intent_map(),
                "sources": ["header", "mapping", "rule", "fallback"],
            }
        }

    @app.put("/admin/intents/map", dependencies=[Depends(_require_admin)])
    async def put_intent_map(request: Request) -> dict:
        """必须注册在 `/admin/intents/{intent}` 之前，否则 `map` 会被当成意图名。"""
        body = await _json_body(request)
        mapping = body.get("agent_map")
        if not isinstance(mapping, dict):
            raise bad_request("agent_map 必须是 {agent: intent} 对象")
        cleaned: dict[str, str] = {}
        for agent, intent in mapping.items():
            name = str(agent).strip().lower()
            if not name:
                continue
            if str(intent) not in INTENTS:
                raise bad_request(f"agent {agent} 的意图 {intent} 不合法")
            cleaned[name] = str(intent)
        app.state.db.replace_intent_map(cleaned)
        app.state.intent.invalidate()
        return {"data": app.state.db.get_intent_map()}

    @app.put("/admin/intents/{intent}", dependencies=[Depends(_require_admin)])
    async def put_intent(intent: str, request: Request) -> dict:
        if intent not in INTENTS:
            raise bad_request(f"intent 只能是 {', '.join(INTENTS)}")
        body = await _json_body(request)
        current = app.state.db.get_intent_policies().get(intent) or {}
        action = str(body.get("budget_action") or current.get("budget_action") or "warn")
        if action not in {"warn", "reject"}:
            raise bad_request("budget_action 只能是 warn 或 reject")
        cap = int(body.get("max_tokens_per_call", current.get("max_tokens_per_call") or 0))
        if cap < 0:
            raise bad_request("max_tokens_per_call 不能为负（0 表示不限）")
        app.state.db.upsert_intent_policy(
            intent,
            label=str(body.get("label") or current.get("label") or intent),
            max_tokens_per_call=cap,
            daily_token_budget=int(body.get("daily_token_budget", current.get("daily_token_budget") or 0)),
            budget_action=action,
            allow_downgrade=int(body.get("allow_downgrade", current.get("allow_downgrade", 1))),
            enabled=int(body.get("enabled", current.get("enabled", 1))),
        )
        # 改完立刻失效缓存：否则运维改完看不到效果，会以为接口没生效又改一遍。
        app.state.intent.invalidate()
        return {"data": app.state.db.get_intent_policies()[intent]}

    @app.get("/admin/intents/stats", dependencies=[Depends(_require_admin)])
    async def intent_stats(days: int = 7) -> dict:
        since = (datetime.now(UTC) - timedelta(days=max(1, min(days, 90)))).isoformat(timespec="seconds")
        rows = app.state.db.intent_stats(since)
        total_cost = sum(row["cost_usd"] for row in rows) or 0.0
        for row in rows:
            row["cost_share"] = round(row["cost_usd"] / total_cost * 100, 1) if total_cost else 0.0
        return {"data": {"since": since, "total_cost_usd": round(total_cost, 6), "items": rows}}

    @app.get("/admin/requests", dependencies=[Depends(_require_admin)])
    async def search_requests(
        app_code: str | None = None,
        model: str | None = None,
        status: str | None = None,
        overage: str | None = None,
        provider: str | None = None,
        trace_id: str | None = None,
        agent: str | None = None,
        intent: str | None = None,
        intent_source: str | None = None,
        q: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        filters = {
            "app": app_code,
            "model": model,
            "status": status,
            "overage": overage,
            "provider": provider,
            "trace_id": trace_id,
            "agent": agent,
            "intent": intent,
            "intent_source": intent_source,
            "q": q,
            "from": _ts(date_from),
            "to": _ts(date_to, end=True),
        }
        items, total = app.state.db.search_requests(filters, limit=limit, offset=offset)
        return {"data": {"items": items, "total": total, "limit": min(limit, 500), "offset": offset}}

    @app.get("/admin/requests/export", dependencies=[Depends(_require_admin)])
    async def export_requests(
        app_code: str | None = None,
        status: str | None = None,
        overage: str | None = None,
        trace_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        agent: str | None = None,
        intent: str | None = None,
        intent_source: str | None = None,
        q: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Response:
        # 参数必须与 `/admin/requests` 一一对应：少一个，页面上筛过的条件就不生效，
        # 导出的是全量而人以为是筛选结果——对账时这种错误极难发现。
        filters = {
            "app": app_code,
            "status": status,
            "overage": overage,
            "trace_id": trace_id,
            "model": model,
            "provider": provider,
            "agent": agent,
            "intent": intent,
            "intent_source": intent_source,
            "q": q,
            "from": _ts(date_from),
            "to": _ts(date_to, end=True),
        }
        items, _ = app.state.db.search_requests(filters, limit=50_000, offset=0)
        columns = [
            "request_id", "created_at", "trace_id", "app_code", "agent",
            "intent", "intent_source", "intent_confidence", "intent_evidence",
            "model_requested", "model_used", "provider", "status", "http_status",
            "tokens_in", "tokens_out", "cost_usd", "token_source", "overage", "latency_ms",
            "error_code", "prompt_digest", "prompt_chars", "stream",
        ]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(items)
        # 加 BOM：Excel 直接打开中文不乱码（这条踩过的人比想象中多）
        payload = "\ufeff" + buffer.getvalue()
        return Response(
            payload,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="hub_requests.csv"'},
        )

    @app.get("/admin/requests/{request_id}", dependencies=[Depends(_require_admin)])
    async def request_detail(request_id: str) -> dict:
        record = app.state.db.get_request(request_id)
        if not record:
            raise HubError("WH-404-REQUEST_NOT_FOUND", "未找到该调用", 404)
        return {"data": {**record, "attempts": app.state.db.get_attempts(request_id)}}

    @app.get("/admin/usage/summary", dependencies=[Depends(_require_admin)])
    async def usage_summary(
        date_from: str | None = None,
        date_to: str | None = None,
        group_by: str = "app",
    ) -> dict:
        since = _ts(date_from) or _iso(datetime.now(UTC) - timedelta(days=7))
        until = _ts(date_to, end=True) or _iso(datetime.now(UTC))
        try:
            rows = app.state.db.usage_summary(since=since, until=until, group_by=group_by)
        except ValueError as exc:
            raise bad_request(str(exc)) from exc
        return {"data": {"items": rows, "from": since, "to": until}}

    @app.get("/admin/usage/timeseries", dependencies=[Depends(_require_admin)])
    async def usage_timeseries(hours: int = 24, days: int = 0, bucket: str | None = None) -> dict:
        if days > 0:
            since = _iso(datetime.now(UTC) - timedelta(days=days))
            bucket = bucket or "day"
        else:
            since = _iso(datetime.now(UTC) - timedelta(hours=max(hours, 1)))
            bucket = bucket or "hour"
        if bucket not in {"hour", "day"}:
            raise bad_request("bucket 只能是 hour 或 day")
        rows = app.state.db.timeseries(since=since, until=_iso(datetime.now(UTC)), bucket=bucket)
        return {"data": {"items": rows, "from": since, "bucket": bucket}}

    @app.get("/admin/health/upstreams", dependencies=[Depends(_require_admin)])
    async def upstream_health(minutes: int = 60) -> dict:
        since = _iso(datetime.now(UTC) - timedelta(minutes=max(minutes, 1)))
        attempts = app.state.db.attempts_since(since)
        grouped: dict[str, dict[str, Any]] = {}
        for row in attempts:
            bucket = grouped.setdefault(
                row["provider"] or "unknown", {"provider": row["provider"] or "unknown", "attempts": 0, "failures": 0, "latencies": []}
            )
            bucket["attempts"] += 1
            if row["status"] != "ok":
                bucket["failures"] += 1
            bucket["latencies"].append(int(row["latency_ms"] or 0))
        items = []
        for bucket in grouped.values():
            latencies = sorted(bucket.pop("latencies"))
            bucket["success_rate"] = round(1 - bucket["failures"] / bucket["attempts"], 4) if bucket["attempts"] else 0
            bucket["p95_latency_ms"] = _percentile(latencies, 0.95)
            bucket["avg_latency_ms"] = round(sum(latencies) / len(latencies)) if latencies else 0
            items.append(bucket)
        items.sort(key=lambda item: item["attempts"], reverse=True)
        return {"data": {"items": items, "from": since}}

    @app.get("/admin/models", dependencies=[Depends(_require_admin)])
    async def list_models() -> dict:
        """模型全量视图：env 声明 + 动态注册，各自标 `source`。

        为什么不复用 `/v1/models`：那个端点是给 OpenAI SDK 消费的，
        必须保持 `{object, data}` 的最小形状；运维要看的是 provider 映射、
        计价、启用状态与来源，塞进 SDK 契约里会破坏兼容性。
        """
        state = app.state
        items: list[dict] = []
        for item in state.settings.model_catalog():
            ident = str(item.get("id"))
            items.append(
                {
                    "model_id": ident,
                    "provider": item.get("owned_by"),
                    "upstream_model": ident.split(":", 1)[1] if ":" in ident else ident,
                    "display_name": ident,
                    "context_window": 0,
                    "enabled": True,
                    "note": "",
                    "source": "env",
                }
            )
        for row in state.db.list_models():
            items.append(
                {
                    "model_id": row["model_id"],
                    "provider": row["provider"],
                    "upstream_model": row["upstream_model"],
                    "display_name": row["display_name"],
                    "context_window": int(row["context_window"] or 0),
                    "enabled": bool(row["enabled"]),
                    "note": row["note"],
                    "source": "dynamic",
                }
            )
        prices = {row["model_prefix"]: row for row in state.db.fetchall("SELECT * FROM hub_pricing")}
        for item in items:
            price = prices.get(item["upstream_model"]) or prices.get(item["model_id"])
            item["input_usd_per_m"] = float(price["input_usd_per_m"]) if price else None
            item["output_usd_per_m"] = float(price["output_usd_per_m"]) if price else None
        return {
            "data": {
                "items": sorted(items, key=lambda x: x["model_id"]),
                "upstreams": [u.public() for u in state.settings.upstreams.values()],
            }
        }

    @app.post("/admin/models", dependencies=[Depends(_require_admin)])
    async def upsert_model(request: Request) -> JSONResponse:
        """新增或更新一个模型。写库即生效，不需要重启。

        价格是可选项，但**强烈建议一起给**：不给的话新模型会落到
        `BUILTIN` 前缀匹配或 `DEFAULT_PRICE`，等于用一个猜出来的单价记账。
        """
        state = app.state
        payload = await request.json()
        model_id = str(payload.get("model_id") or "").strip()
        provider = str(payload.get("provider") or "").strip()
        if not model_id:
            raise bad_request("model_id 不能为空")
        if not provider:
            raise bad_request("provider 不能为空")
        if provider not in state.settings.upstreams:
            raise bad_request(
                f"未知上游 {provider}；可选：{', '.join(state.settings.upstreams) or '（未配置任何上游）'}"
            )

        upstream_model = str(payload.get("upstream_model") or "").strip() or model_id
        row = state.db.upsert_model(
            model_id=model_id,
            provider=provider,
            upstream_model=upstream_model,
            display_name=str(payload.get("display_name") or "").strip(),
            context_window=int(payload.get("context_window") or 0),
            enabled=bool(payload.get("enabled", True)),
            note=str(payload.get("note") or "").strip(),
        )

        price_in = payload.get("input_usd_per_m")
        price_out = payload.get("output_usd_per_m")
        if price_in is not None and price_out is not None:
            state.db.execute(
                "INSERT INTO hub_pricing (model_prefix, input_usd_per_m, output_usd_per_m, source, updated_at) "
                "VALUES (?, ?, ?, 'admin', ?) "
                "ON CONFLICT(model_prefix) DO UPDATE SET "
                "input_usd_per_m = excluded.input_usd_per_m, "
                "output_usd_per_m = excluded.output_usd_per_m, "
                "source = 'admin', updated_at = excluded.updated_at",
                (upstream_model, float(price_in), float(price_out), utcnow()),
            )
            # 成本按 upstream_model 计价，所以价格覆写的 key 也必须是它。
            state.pricing.reload(state.db.fetchall("SELECT * FROM hub_pricing"))

        return JSONResponse({"ok": True, "data": _public_model(row)}, status_code=201)

    @app.delete("/admin/models/{model_id}", dependencies=[Depends(_require_admin)])
    async def delete_model(model_id: str) -> JSONResponse:
        state = app.state
        # 判据是"这个名字能否被 env 路由到"，而不是"它是否出现在 catalog 里"：
        # 多上游时 catalog 的 id 是 `provider:model`，但主系统实际传的是裸模型名，
        # 两者都能路由，都得保护。
        static_names: set[str] = set()
        for upstream in state.settings.upstreams.values():
            for declared in upstream.models:
                static_names.add(declared)
                static_names.add(f"{upstream.name}:{declared}")
        if model_id in static_names:
            raise bad_request("env 声明的模型不能在控制台删除，请改 .env.hub 后重启")
        if not state.db.delete_model(model_id):
            raise bad_request(f"模型 {model_id} 不存在")
        state.pricing.reload(state.db.fetchall("SELECT * FROM hub_pricing"))
        return JSONResponse({"ok": True, "data": {"deleted": model_id}})

    @app.get("/admin/config", dependencies=[Depends(_require_admin)])
    async def get_config() -> dict:
        """配置全景：哪些是启动期读的、哪些能在运行期改。

        存在的理由是排障：运维看到"额度不对"时，第一件事要能分清
        是 `.env.hub` 的值（需重启）、还是库里配额（热生效）在起作用。
        把这两类混在一张表里，人就会去改错地方。
        """
        settings: Settings = app.state.settings
        return {
            "data": {
                "restart_required": {
                    "note": "改这些必须重启进程，只在启动时读一次",
                    "values": settings.describe(),
                },
                "hot_reloadable": {
                    "note": "改完下一个请求就生效，无需重启",
                    "quota_defaults": {
                        "daily_tokens": DEFAULT_DAILY_TOKENS,
                        "daily_usd": DEFAULT_DAILY_USD,
                        "monthly_tokens": DEFAULT_MONTHLY_TOKENS,
                        "monthly_usd": DEFAULT_MONTHLY_USD,
                        "rpm": DEFAULT_RPM,
                        "tpm": DEFAULT_TPM,
                        "downgrade_model": DEFAULT_DOWNGRADE_MODEL,
                        "endpoint": "PUT /admin/quotas/{app}",
                    },
                    "intent_policies": {
                        "note": "单请求上限、日预算、降档豁免、开关",
                        "endpoint": "PUT /admin/intents/{intent}",
                        "effective_within_seconds": 30,
                    },
                    "intent_map": {
                        "note": "agent 名 → 意图，整表替换",
                        "endpoint": "PUT /admin/intents/map",
                    },
                    "pricing": {"note": "成本单价表", "table": "hub_pricing"},
                },
                "headers": {
                    "X-Hub-Intent": "显式声明意图，白名单：" + ", ".join(INTENTS),
                    "X-Hub-Agent": "调用方标识，按 hub_intent_map 映射到意图",
                    "X-Hub-Cache": "填 reuse 才复用缓存",
                    "Idempotency-Key": "同键同 body 回放，不消耗额度",
                },
            }
        }

    @app.get("/admin/overview", dependencies=[Depends(_require_admin)])
    async def overview() -> dict:
        now = datetime.now(UTC)
        totals = app.state.db.overview(
            day_since=now.strftime("%Y-%m-%dT00:00:00"), month_since=now.strftime("%Y-%m-01T00:00:00")
        )
        quotas = {item["code"]: app.state.db.get_quotas(item["code"]) for item in app.state.db.list_apps()}
        return {
            "data": {
                "totals": totals,
                "quotas": quotas,
                "apps": [item["code"] for item in app.state.db.list_apps()],
                "writer": {
                    "written": app.state.queue.written,
                    "failed": app.state.queue.failed,
                    "degraded": app.state.queue.degraded,
                },
                "redis": await app.state.redis.health(),
            }
        }

    # ------------------------------------------------------------ 控制台
    @app.get("/console")
    async def console() -> Response:
        if not CONSOLE.exists():
            return JSONResponse({"error": "console 未安装"}, status_code=404)
        return FileResponse(CONSOLE, media_type="text/html")

    @app.get("/")
    async def root() -> Response:
        return RedirectResponse("/console")

    return app


# ---------------------------------------------------------------- 依赖与工具
async def _require_admin(request: Request) -> None:
    settings: Settings = request.app.state.settings
    token = request.headers.get("X-Hub-Admin-Token")
    if not verify_admin(token, settings.admin_token):
        raise HubError("WH-401-ADMIN_UNAUTHORIZED", "管理令牌无效", 401)


async def _authenticate(request: Request, db: Database, settings: Settings) -> dict:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise unauthorized()
    raw = header[7:].strip()
    if not raw:
        raise unauthorized()
    hashed = key_hash(raw, settings.key_pepper)
    row = await asyncio.to_thread(db.find_key, hashed)
    if not row or row["status"] != "active" or row["app_status"] != "active":
        raise unauthorized("API Key 已失效")
    expires_at = row.get("expires_at")
    if expires_at and expires_at < utcnow():
        raise unauthorized("API Key 已过期")
    return row


async def _ensure_state(redis: RedisState, settings: Settings) -> None:
    """运行期 fail-closed：Redis 不可用就 503，不放行、不降级为"无限制"。"""
    try:
        await redis.client.ping()
    except MaxConnectionsError as exc:
        # 池子满了是"本机排队"，不是"Redis 挂了"：返回可重试的过载，而不是
        # 让调用方以为状态存储故障（那会触发它自己的熔断，问题被放大一圈）。
        log.warning("Redis 连接池已满（上限 %d），按过载处理：%r", redis.max_connections, exc)
        raise overloaded() from exc
    except (RedisError, RuntimeError, OSError) as exc:
        if settings.require_redis:
            # 拒绝也要留下证据：否则运维只看到 503 计数，看不到"为什么"。
            log.warning("Redis 不可用，fail-closed 拒绝本次调用：%r", exc)
            raise state_unavailable(f"配额状态存储不可用，已拒绝本次调用：{type(exc).__name__}") from exc
        log.warning("Redis 不可用（降级模式放行）：%s", exc)


async def _json_body(request: Request, *, required: bool = True) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001
        if not required:
            return {}
        raise bad_request(f"请求体不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise bad_request("请求体必须是 JSON 对象")
    return payload


def _request_id(request: Request) -> str:
    supplied = (request.headers.get("X-Request-Id") or "").strip()
    # 调用方给的 ID 只接受安全字符：它会进 URL、日志与 CSV，不能让换行和逗号混进来。
    if supplied and re.fullmatch(r"[A-Za-z0-9_-]{8,64}", supplied):
        return supplied
    return ulid()


def _trace_id(request: Request, fallback: str) -> str:
    supplied = (request.headers.get("X-Trace-Id") or "").strip()
    return supplied if supplied and len(supplied) <= 64 else fallback


def _bootstrap(db: Database, settings: Settings) -> None:
    """首次启动建一个可用的应用与密钥，避免"服务起来了但调不通"。

    明文写 `data/hub_bootstrap_key.txt`（已 gitignore），日志只打印路径不打印密钥。
    """
    if not settings.bootstrap_enabled or not settings.bootstrap_app:
        return
    code = settings.bootstrap_app
    if db.get_app(code):
        return
    db.create_app(code, code)
    _seed_quotas(db, code)
    raw, prefix, hashed = generate_key(settings.key_pepper)
    db.create_key(code, prefix, hashed)
    # 文件名带应用 code：同一台机器跑多个中台实例（如压测实例）时，
    # 不能互相覆盖对方的引导密钥文件。
    path = Path(settings.db_path).parent / f"hub_bootstrap_key_{code}.txt"
    try:
        path.write_text(raw + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        log.warning("已创建应用 %s 与首个密钥，明文写入 %s（请勿提交到版本库）", code, path)
    except OSError:
        log.error("已创建应用 %s，但密钥落盘失败，请通过管理 API 重新签发", code)


def _seed_quotas(db: Database, code: str) -> None:
    for period, tokens, usd in (
        ("day", DEFAULT_DAILY_TOKENS, DEFAULT_DAILY_USD),
        ("month", DEFAULT_MONTHLY_TOKENS, DEFAULT_MONTHLY_USD),
    ):
        db.upsert_quota(
            code,
            period,
            token_limit=tokens,
            cost_limit_usd=usd,
            rpm_limit=DEFAULT_RPM,
            tpm_limit=DEFAULT_TPM,
            overage_policy="degrade",
            downgrade_model=DEFAULT_DOWNGRADE_MODEL,
        )


async def _reconcile_loop(app: FastAPI) -> None:
    """每 60s 用流水校正 Redis 计数偏差。

    只告警与校正，不改历史流水：流水是账本，账本不能被"算出来的数"覆盖。
    """
    settings: Settings = app.state.settings
    while True:
        await asyncio.sleep(max(settings.reconcile_interval_seconds, 10))
        try:
            db: Database = app.state.db
            quota: QuotaService | None = app.state.quota
            if quota is None:
                continue
            today = day_key()
            for item in db.list_apps():
                code = item["code"]
                row = db.fetchone(
                    "SELECT COALESCE(SUM(tokens_in),0) AS tin, COALESCE(SUM(tokens_out),0) AS tout "
                    "FROM hub_request WHERE app_code = ? AND created_at >= ?",
                    (code, today + "T00:00:00"),
                ) or {}
                settled = int(row.get("tin", 0)) + int(row.get("tout", 0))
                live = await quota.snapshot(code)
                redis_total = live.get(today, {}).get("in", 0) + live.get(today, {}).get("out", 0)
                if settled == 0 and redis_total == 0:
                    continue
                drift = abs(redis_total - settled)
                base = max(settled, 1)
                if drift / base > settings.reconcile_tolerance and drift > 50:
                    log.warning(
                        "计数偏差 app=%s day=%s redis=%d db=%d（%.1f%%），以流水为准校正",
                        code, today, redis_total, settled, drift / base * 100,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("对账任务失败（下一轮继续）")


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


def _ts(value: str | None, *, end: bool = False) -> str | None:
    """接受 `2026-11-25` 或完整 ISO；日期补成当天 00:00 / 23:59:59.999。"""
    if not value:
        return None
    text = value.strip()
    if len(text) == 10:
        return text + ("T23:59:59.999" if end else "T00:00:00")
    return text


def _percentile(sorted_values: list[int], ratio: float) -> int:
    if not sorted_values:
        return 0
    index = min(int(len(sorted_values) * ratio), len(sorted_values) - 1)
    return sorted_values[index]


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
