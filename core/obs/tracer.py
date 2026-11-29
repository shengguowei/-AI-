"""调用链埋点。

一个 trace 是一次外部请求；一次请求里可能包含 Agent 运行、若干工具调用。
span 树用于回答「这一次为什么慢」，而不是只看一个总耗时。
"""

from __future__ import annotations

import logging
import os
import socket
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import TraceSpan
from core.ids import ulid

log = logging.getLogger("wh.trace")

MAX_ATTRIBUTE_ITEMS = 24


def _trim(attributes: dict[str, Any] | None) -> dict[str, Any]:
    """属性只留诊断需要的部分，避免把整份证据塞进 span 把库撑爆。"""
    if not attributes:
        return {}
    out: dict[str, Any] = {}
    for key, value in list(attributes.items())[:MAX_ATTRIBUTE_ITEMS]:
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value[:300] if isinstance(value, str) else value
        elif isinstance(value, (list, tuple)):
            out[key] = f"list[{len(value)}]"
        elif isinstance(value, dict):
            out[key] = f"dict[{len(value)}]"
        else:
            out[key] = str(value)[:120]
    return out


def record_span(
    session: Session,
    *,
    trace_id: str,
    name: str,
    kind: str = "internal",
    started_at: datetime | None = None,
    duration_ms: int = 0,
    status: str = "ok",
    error_code: str | None = None,
    run_id: str | None = None,
    parent_span_id: str | None = None,
    seq: int = 0,
    attributes: dict[str, Any] | None = None,
    span_id: str | None = None,
) -> TraceSpan:
    span = TraceSpan(
        id=ulid(),
        trace_id=trace_id,
        span_id=span_id or ulid(),
        parent_span_id=parent_span_id,
        run_id=run_id,
        seq=seq,
        name=name[:96],
        kind=kind,
        status=status,
        started_at=started_at or datetime.now(UTC),
        duration_ms=max(int(duration_ms), 0),
        error_code=error_code,
        attributes=_trim(attributes),
        created_at=datetime.now(UTC),
    )
    session.add(span)
    session.flush()
    return span


def safe_record_span(**kwargs: Any) -> None:
    """无业务事务的场景（HTTP 中间件）用：独立短事务 + 重试 + 落文件兜底。

    SQLite 单写者模型下，后台任务与业务事务并发是常态。宁可多等几百毫秒，
    也不能丢 span——丢了就等于这段链路没发生过。
    """
    import time as _time

    from core.db.session import get_session

    attempts = (0, 0.12, 0.4)
    for index, delay in enumerate(attempts):
        if delay:
            _time.sleep(delay)
        try:
            with get_session() as session:
                record_span(session, **kwargs)
                session.commit()
            return
        except Exception as exc:  # noqa: BLE001
            if index == len(attempts) - 1:
                _spill_span(kwargs, exc)
            continue


def _spill_span(kwargs: dict[str, Any], exc: Exception) -> None:
    """写库彻底失败时落 JSONL：由采集器或 scripts/replay_spans.py 补录。"""
    import json
    from pathlib import Path

    try:
        from core.config import get_settings

        # 按主机名分文件：prod 的 data 卷是共享 RWX，多副本往同一个 JSONL 追加会交错。
        # 交错出来的半行 JSON 在补录时只能整行丢弃，等于把失败期间的 span 丢了一半。
        host = (os.getenv("HOSTNAME") or socket.gethostname() or "local").replace(".", "_")
        path = Path(get_settings().data_dir) / f"spans_spill-{host}.jsonl"
        payload = dict(kwargs)
        for key, value in list(payload.items()):
            if hasattr(value, "isoformat"):
                payload[key] = value.isoformat()
        payload["_error"] = f"{type(exc).__name__}: {exc}"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        log.warning("span 写库失败，已落文件 %s name=%s", path, kwargs.get("name"))
    except Exception:  # noqa: BLE001
        log.warning("span 写入失败 name=%s", kwargs.get("name"), exc_info=True)


def span_tree(session: Session, trace_id: str) -> dict[str, Any]:
    """把扁平的 span 列表还原成树，前端直接渲染瀑布图。"""
    rows = session.execute(
        select(TraceSpan).where(TraceSpan.trace_id == trace_id).order_by(TraceSpan.started_at, TraceSpan.seq, TraceSpan.id)
    ).scalars().all()
    if not rows:
        return {"trace_id": trace_id, "spans": [], "tree": [], "summary": {}}

    nodes: dict[str, dict[str, Any]] = {}
    for row in rows:
        nodes[row.span_id] = {
            "span_id": row.span_id,
            "parent_span_id": row.parent_span_id,
            "name": row.name,
            "kind": row.kind,
            "status": row.status,
            "error_code": row.error_code,
            "run_id": row.run_id,
            "seq": row.seq,
            "started_at": row.started_at.isoformat(),
            "duration_ms": row.duration_ms,
            "attributes": row.attributes or {},
            "children": [],
        }

    roots: list[dict[str, Any]] = []
    for node in nodes.values():
        parent = nodes.get(node["parent_span_id"]) if node["parent_span_id"] else None
        if parent is None:
            roots.append(node)
        else:
            parent["children"].append(node)

    total = max((item["duration_ms"] for item in nodes.values()), default=0)
    slowest = max(nodes.values(), key=lambda item: item["duration_ms"], default=None)
    # 只有 error 算失败。degraded 是「能力受损但走通了」（典型：LLM 不可用回落模板），
    # 把它算进失败，链路上就永远有一条红线，运维会习惯性无视它。
    failed = [item for item in nodes.values() if item["status"] == "error"]
    degraded = [item for item in nodes.values() if item["status"] == "degraded"]
    return {
        "trace_id": trace_id,
        "spans": list(nodes.values()),
        "tree": roots,
        "summary": {
            "span_count": len(nodes),
            "total_duration_ms": total,
            "slowest_span": slowest["name"] if slowest else None,
            "slowest_ms": slowest["duration_ms"] if slowest else 0,
            "failed_count": len(failed),
            "degraded_count": len(degraded),
            "kinds": sorted({item["kind"] for item in nodes.values()}),
        },
    }
