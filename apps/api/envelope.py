"""统一响应封套：`{data, meta, error}`。前端只解析这一层。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from core.domain import snapshot as snapshot_service
from core.errors import ApiError


def build_meta(
    *,
    trace_id: str,
    session=None,
    degraded: bool = False,
    elapsed_ms: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    version = None
    as_of = None
    if session is not None:
        snapshot = snapshot_service.current_snapshot(session)
        if snapshot is not None:
            version = snapshot.snapshot_version
            as_of = (snapshot.as_of if snapshot.as_of.tzinfo else snapshot.as_of.replace(tzinfo=UTC)).isoformat()
    meta = {
        "trace_id": trace_id,
        "snapshot_version": version,
        "as_of": as_of,
        "degraded": degraded,
        "elapsed_ms": elapsed_ms,
    }
    if extra:
        meta.update(extra)
    return meta


def ok(data: Any, meta: dict[str, Any]) -> dict[str, Any]:
    return {"data": data, "meta": meta, "error": None}


def error_payload(exc: ApiError, trace_id: str, degraded: bool = False) -> dict[str, Any]:
    return {
        "data": None,
        "meta": {"trace_id": trace_id, "degraded": degraded},
        "error": exc.to_payload(),
    }


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def respond(ctx, data: Any, *, degraded: bool = False, extra: dict[str, Any] | None = None, elapsed_ms: int | None = None) -> dict[str, Any]:
    """路由内统一出口，保证每个响应都带 snapshot_version 与 trace_id。"""
    return ok(
        data,
        build_meta(
            trace_id=ctx.trace_id,
            session=ctx.session,
            degraded=degraded or not ctx.settings.llm_enabled,
            elapsed_ms=elapsed_ms,
            extra=extra,
        ),
    )
