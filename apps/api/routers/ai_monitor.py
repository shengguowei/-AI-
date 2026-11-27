"""AI 中台监测面板的接口层。

读走库、写走中台 HTTP——这个分工是必需的，不是图省事：

- **读**：面板要按模型算分位延迟、要拉单次调用的 attempt 瀑布，中台的
  `/admin/usage/*` 只给聚合结果，这两样都给不了；而 `mode=ro` 的只读连接
  不参与写锁，对中台写入零干扰。
- **写**：必须让中台自己处理。中台的模型表在进程内有缓存，从外部直接写库
  不会让缓存失效，表现就是"加了模型但调不通"——这看起来完全像一个
  "模型名写错了"的配置问题，排查成本极高。

数据源（`source`）是**查询参数而不是全局开关**：全局开关会被一个人改掉、
影响所有正在看盘的人；查询参数让"演示"与"真实"各自独立、可同时打开。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core import hub_monitor
from core.errors import ApiError

router = APIRouter(tags=["ai-monitor"], dependencies=[Depends(require_any("ai:govern"))])

Source = Query(default="live", pattern="^(live|demo)$")


@contextmanager
def _reader(ctx: Ctx, source: str) -> Iterator[sqlite3.Connection]:
    path = (
        hub_monitor.ensure_demo(ctx.settings.hub_demo_db_path)
        if source == "demo"
        else ctx.settings.hub_db_path
    )
    conn = hub_monitor.open_readonly(path)
    if conn is None:
        raise ApiError(
            404,
            "WH-404-NOT-FOUND",
            f"中台流水库不存在（source={source}）：{path}",
            {"path": str(path), "source": source, "hint": "确认 WH_HUB_DB_PATH，或改用 source=demo"},
        )
    try:
        yield conn
    finally:
        conn.close()


def _hub_call(ctx: Ctx, method: str, path: str, payload: dict | None = None) -> dict:
    """调中台控制面。未配置令牌时直接拒绝，并说清缺哪个变量。"""
    base = ctx.settings.hub_control_base
    token = ctx.settings.hub_admin_token
    if not base or not token:
        raise ApiError(
            503,
            "WH-503-HUB-NOT-CONFIGURED",
            "未配置中台控制地址或管理令牌",
            {"need": ["LLM_BASE_URL", "HUB_ADMIN_TOKEN"], "base": base or None},
        )
    url = f"{base}{path}"
    try:
        resp = httpx.request(
            method,
            url,
            json=payload,
            headers={"X-Hub-Admin-Token": token},
            timeout=5.0,
        )
    except httpx.HTTPError as exc:
        raise ApiError(503, "WH-503-HUB-UNREACHABLE", f"中台不可达：{exc}", {"url": url}) from exc

    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        message = (body.get("error") or {}).get("message") if isinstance(body, dict) else ""
        raise ApiError(
            400 if resp.status_code < 500 else 503,
            "WH-400-HUB-REJECTED" if resp.status_code < 500 else "WH-503-HUB-ERROR",
            message or f"中台返回 {resp.status_code}",
            {"status": resp.status_code, "url": url},
        )
    return body


# --------------------------------------------------------------------------- #
# 读
# --------------------------------------------------------------------------- #


@router.get("/ai/monitor/overview")
def monitor_overview(
    ctx: Ctx,
    hours: int = Query(24, ge=1, le=168),
    source: str = Source,
) -> dict:
    with _reader(ctx, source) as conn:
        data = hub_monitor.overview(conn, hours)
    data["source"] = source
    # degraded 显式置 False：面板本身不产生 AI 结论，未配模型时它照样有数据可看。
    # 跟着默认值走会让整页挂上"降级"提示，反而误导。
    return respond(ctx, data, degraded=False)


@router.get("/ai/monitor/models")
def monitor_models(
    ctx: Ctx,
    hours: int = Query(24, ge=1, le=168),
    source: str = Source,
) -> dict:
    rows: list[dict] = []
    upstreams: list[dict] = []
    try:
        catalog = _hub_call(ctx, "GET", "/admin/models").get("data") or {}
        rows = catalog.get("items") or []
        upstreams = catalog.get("upstreams") or []
    except ApiError:
        # 中台没起或没配令牌时，仍然用库里的动态表兜底：矩阵照常能看，
        # 只是"补零流量行"少掉了 env 声明的那些。
        pass

    with _reader(ctx, source) as conn:
        if not rows:
            rows = hub_monitor.registered_models(conn)
        items = hub_monitor.model_matrix(conn, hours, rows)

    return respond(
        ctx,
        {
            "items": items,
            "upstreams": upstreams,
            "source": source,
            "can_write": bool(ctx.settings.hub_control_base and ctx.settings.hub_admin_token),
        },
        degraded=False,
    )


@router.get("/ai/monitor/trend")
def monitor_trend(
    ctx: Ctx,
    hours: int = Query(24, ge=1, le=168),
    source: str = Source,
) -> dict:
    with _reader(ctx, source) as conn:
        data = hub_monitor.trend(conn, hours)
    return respond(ctx, {**data, "source": source}, degraded=False)


@router.get("/ai/monitor/cost")
def monitor_cost(
    ctx: Ctx,
    hours: int = Query(24, ge=1, le=168),
    source: str = Source,
) -> dict:
    with _reader(ctx, source) as conn:
        data = hub_monitor.cost_attribution(conn, hours)
    return respond(ctx, {**data, "source": source}, degraded=False)


@router.get("/ai/monitor/traces")
def monitor_traces(
    ctx: Ctx,
    limit: int = Query(30, ge=1, le=200),
    model: str | None = Query(None),
    source: str = Source,
) -> dict:
    with _reader(ctx, source) as conn:
        items = hub_monitor.traces(conn, limit, model)
    return respond(ctx, {"items": items, "source": source}, degraded=False)


@router.get("/ai/monitor/quota")
def monitor_quota(ctx: Ctx, source: str = Source) -> dict:
    with _reader(ctx, source) as conn:
        items = hub_monitor.quotas(conn)
    return respond(ctx, {"items": items, "source": source}, degraded=False)


@router.get("/ai/monitor/health")
def monitor_health(ctx: Ctx) -> dict:
    """两个数据源是否可用。前端用它决定"演示"按钮能不能点。"""
    live = ctx.settings.hub_db_path
    items = []
    for name, path in (("live", live), ("demo", ctx.settings.hub_demo_db_path)):
        conn = hub_monitor.open_readonly(path)
        calls = 0
        if conn is not None:
            try:
                calls = int(conn.execute("SELECT COUNT(*) FROM hub_request").fetchone()[0])
            except sqlite3.Error:
                calls = 0
            finally:
                conn.close()
        items.append({"source": name, "path": str(path), "exists": path.exists(), "calls": calls})
    return respond(
        ctx,
        {
            "sources": items,
            "default": "live",
            "control_base": ctx.settings.hub_control_base or None,
            "can_write": bool(ctx.settings.hub_control_base and ctx.settings.hub_admin_token),
        },
        degraded=False,
    )


# --------------------------------------------------------------------------- #
# 写：模型增删（转给中台，不直接写库）
# --------------------------------------------------------------------------- #


class ModelIn(BaseModel):
    model_id: str = Field(min_length=1, max_length=64)
    provider: str = Field(min_length=1, max_length=32)
    upstream_model: str = Field(default="", max_length=128)
    display_name: str = Field(default="", max_length=64)
    context_window: int = Field(default=0, ge=0, le=10_000_000)
    note: str = Field(default="", max_length=200)
    input_usd_per_m: float | None = Field(default=None, ge=0, le=10_000)
    output_usd_per_m: float | None = Field(default=None, ge=0, le=10_000)
    enabled: bool = True


@router.post("/ai/monitor/models")
def monitor_add_model(ctx: Ctx, payload: ModelIn) -> dict:
    body = _hub_call(ctx, "POST", "/admin/models", payload.model_dump())
    data = body.get("data") or {}
    audit.record(
        ctx,
        "hub_model_added",
        {
            "target": f"model:{payload.model_id}",
            "reason": f"新增长台模型 {payload.model_id}（provider={payload.provider}）",
            "model_id": payload.model_id,
            "provider": payload.provider,
            "upstream_model": data.get("upstream_model") or payload.upstream_model,
            "priced": payload.input_usd_per_m is not None and payload.output_usd_per_m is not None,
        },
    )
    return respond(ctx, data, degraded=False)


@router.delete("/ai/monitor/models/{model_id}")
def monitor_delete_model(ctx: Ctx, model_id: str) -> dict:
    body = _hub_call(ctx, "DELETE", f"/admin/models/{model_id}")
    audit.record(
        ctx,
        "hub_model_deleted",
        {"target": f"model:{model_id}", "reason": f"删除中台模型 {model_id}", "model_id": model_id},
    )
    return respond(ctx, body.get("data") or {}, degraded=False)
