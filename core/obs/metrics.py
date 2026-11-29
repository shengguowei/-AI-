"""指标聚合：分钟桶 + 黄金指标汇总。

选择「自己算」而不是上 Prometheus：
- 部署只有一个进程一个 SQLite，拉一套 TSDB 反而增加交付负担；
- 但指标口径必须与业界一致（流量 / 错误 / 延迟分位 / 饱和度），否则运维看不懂。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import (
    OPEN_APPROVAL_STATUSES,
    ActionLog,
    AgentRun,
    AlertEvent,
    Approval,
    MetricPoint,
    OutputRevision,
    ToolCall,
    TraceSpan,
)
from core.ids import digest, ulid

BUCKET_SECONDS = 60


def _bucket(at: datetime | None = None) -> datetime:
    moment = at or datetime.now(UTC)
    return moment.replace(second=0, microsecond=0)


def _labels_key(labels: dict[str, Any] | None) -> str:
    if not labels:
        return ""
    return digest({k: labels[k] for k in sorted(labels)})[:16]


def record_metric(
    session: Session,
    *,
    name: str,
    value: float = 0,
    labels: dict[str, Any] | None = None,
    ok: bool = True,
    count: int = 1,
    at: datetime | None = None,
) -> MetricPoint:
    bucket_at = _bucket(at)
    key = _labels_key(labels)
    point = session.execute(
        select(MetricPoint).where(
            MetricPoint.bucket_at == bucket_at,
            MetricPoint.name == name,
            MetricPoint.labels_key == key,
        )
    ).scalar_one_or_none()
    if point is None:
        point = MetricPoint(
            id=ulid(),
            bucket_at=bucket_at,
            name=name,
            labels_key=key,
            labels=labels or {},
            count=0,
            error_count=0,
            sum_value=0,
            max_value=0,
            created_at=datetime.now(UTC),
        )
        session.add(point)
    # 金额/数量一律走 Decimal，避免浮点误差在指标里累积成假象
    amount = Decimal(str(value)) * Decimal(count)
    point.count += count
    if not ok:
        point.error_count += count
    point.sum_value = Decimal(point.sum_value or 0) + amount
    if amount > Decimal(point.max_value or 0):
        point.max_value = amount
    session.flush()
    return point


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int(round((len(ordered) - 1) * ratio)), len(ordered) - 1)
    return round(ordered[index], 1)


def summary(session: Session, window_minutes: int = 60) -> dict[str, Any]:
    """黄金指标：流量、错误、延迟、饱和度。一次查询算完，避免 N+1。"""
    now = datetime.now(UTC)
    since = now - timedelta(minutes=window_minutes)

    wall_clock = func.coalesce(AgentRun.created_at, AgentRun.started_at)
    runs = session.execute(select(AgentRun).where(wall_clock >= since)).scalars().all()
    durations = [float(run.duration_ms or 0) for run in runs]
    degraded = [run for run in runs if run.degraded]
    failed = [run for run in runs if run.status == "failed"]
    # 降级是「能力受损但可用」，不是失败。把它算成失败会让成功率永远难看，
    # 运维就会习惯性忽略这个指标——那才是真正的危险。
    succeeded = [run for run in runs if run.status not in ("failed", "cancelled")]

    tool_rows = session.execute(select(ToolCall).where(ToolCall.created_at >= since)).scalars().all()
    tool_elapsed = [float(row.elapsed_ms or 0) for row in tool_rows]
    tool_failed = [row for row in tool_rows if not row.ok]

    by_tool: dict[str, dict[str, Any]] = {}
    for row in tool_rows:
        bucket = by_tool.setdefault(row.tool_name, {"calls": 0, "failed": 0, "total_ms": 0, "max_ms": 0})
        bucket["calls"] += 1
        bucket["total_ms"] += int(row.elapsed_ms or 0)
        bucket["max_ms"] = max(bucket["max_ms"], int(row.elapsed_ms or 0))
        if not row.ok:
            bucket["failed"] += 1
    slowest_tools = sorted(
        (
            {
                "tool": name,
                "calls": item["calls"],
                "failed": item["failed"],
                "avg_ms": round(item["total_ms"] / max(item["calls"], 1), 1),
                "max_ms": item["max_ms"],
            }
            for name, item in by_tool.items()
        ),
        key=lambda item: item["max_ms"],
        reverse=True,
    )[:5]

    pending = session.execute(
        select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
    ).scalar_one()
    overdue = session.execute(
        select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES), Approval.expires_at < now)
    ).scalar_one()
    approved = session.execute(
        select(func.count(Approval.id)).where(Approval.status == "approved", Approval.decided_at >= since)
    ).scalar_one()
    rejected = session.execute(
        select(func.count(Approval.id)).where(Approval.status == "rejected", Approval.decided_at >= since)
    ).scalar_one()

    alerts = session.execute(select(AlertEvent).where(AlertEvent.status != "closed")).scalars().all()
    alert_by_severity: dict[str, int] = {}
    for item in alerts:
        alert_by_severity[item.severity] = alert_by_severity.get(item.severity, 0) + 1

    spans = session.execute(select(TraceSpan).where(TraceSpan.started_at >= since)).scalars().all()
    # 同 span_tree 的口径：degraded 单独计数，不混进 failed
    span_failed = [span for span in spans if span.status == "error"]
    span_degraded = [span for span in spans if span.status == "degraded"]
    span_by_kind: dict[str, int] = {}
    for span in spans:
        span_by_kind[span.kind] = span_by_kind.get(span.kind, 0) + 1

    revision_clock = func.coalesce(OutputRevision.recorded_at, OutputRevision.created_at)
    revisions = session.execute(
        select(func.count(OutputRevision.id)).where(revision_clock >= since)
    ).scalar_one()

    return {
        "window_minutes": window_minutes,
        "as_of": now.isoformat(),
        "runs": {
            "total": len(runs),
            "succeeded": len(succeeded),
            "failed": len(failed),
            "degraded": len(degraded),
            "success_rate": round(len(succeeded) / len(runs), 4) if runs else None,
            "failure_rate": round(len(failed) / len(runs), 4) if runs else None,
            "degrade_rate": round(len(degraded) / len(runs), 4) if runs else None,
            "p50_ms": _percentile(durations, 0.5),
            "p95_ms": _percentile(durations, 0.95),
            "p99_ms": _percentile(durations, 0.99),
            "max_ms": max(durations) if durations else 0,
            "by_agent": _by_agent(runs),
        },
        "tools": {
            "total": len(tool_rows),
            "failed": len(tool_failed),
            "fail_rate": round(len(tool_failed) / len(tool_rows), 4) if tool_rows else None,
            "p95_ms": _percentile(tool_elapsed, 0.95),
            "slowest": slowest_tools,
        },
        "approvals": {
            "pending": int(pending),
            "overdue": int(overdue),
            "approved": int(approved),
            "rejected": int(rejected),
        },
        "alerts": {
            "open": len([item for item in alerts if item.status == "open"]),
            "acked": len([item for item in alerts if item.status == "ack"]),
            "by_severity": alert_by_severity,
        },
        "spans": {
            "total": len(spans),
            "failed": len(span_failed),
            "degraded": len(span_degraded),
            "by_kind": span_by_kind,
        },
        "revisions": int(revisions),
        "saturation": _saturation(session),
    }


def _by_agent(runs: list[AgentRun]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for run in runs:
        item = grouped.setdefault(run.agent, {"agent": run.agent, "runs": 0, "failed": 0, "degraded": 0, "total_ms": 0})
        item["runs"] += 1
        item["total_ms"] += int(run.duration_ms or 0)
        if run.status == "failed":
            item["failed"] += 1
        if run.degraded:
            item["degraded"] += 1
    return [
        {
            "agent": item["agent"],
            "runs": item["runs"],
            "failed": item["failed"],
            "degraded": item["degraded"],
            "avg_ms": round(item["total_ms"] / max(item["runs"], 1), 1),
        }
        for item in sorted(grouped.values(), key=lambda x: x["runs"], reverse=True)
    ]


def _saturation(session: Session) -> dict[str, Any]:
    """饱和度：待处理审批、未收敛告警、平均调用深度，超阈值就是系统在堆积。"""
    open_alerts = session.execute(
        select(func.count(AlertEvent.id)).where(AlertEvent.status == "open")
    ).scalar_one()
    pending = session.execute(
        select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
    ).scalar_one()
    queued = session.execute(
        select(func.count(AgentRun.id)).where(AgentRun.status.in_(("queued", "running")))
    ).scalar_one()
    suggestions = session.execute(
        select(func.count(ActionLog.id)).where(ActionLog.decision == "suggested")
    ).scalar_one()
    return {
        "open_alerts": int(open_alerts),
        "pending_approvals": int(pending),
        "queued_runs": int(queued),
        "unactioned_suggestions": int(suggestions),
        "level": "high" if open_alerts > 10 or int(pending) > 20 else ("medium" if open_alerts or pending else "low"),
    }


def timeseries(
    session: Session,
    *,
    name: str | None = None,
    window_minutes: int = 180,
    step_minutes: int = 5,
) -> dict[str, Any]:
    """按 step 二次聚合分钟桶，返回趋势序列（前端画折线）。"""
    now = datetime.now(UTC)
    since = now - timedelta(minutes=window_minutes)
    stmt = select(MetricPoint).where(MetricPoint.bucket_at >= since)
    if name:
        stmt = stmt.where(MetricPoint.name == name)
    rows = session.execute(stmt.order_by(MetricPoint.bucket_at, MetricPoint.id)).scalars().all()

    step_seconds = max(step_minutes, 1) * 60
    series: dict[str, dict[int, dict[str, float]]] = {}
    for row in rows:
        bucket_ts = int(row.bucket_at.timestamp() // step_seconds) * step_seconds
        slot = series.setdefault(row.name, {}).setdefault(
            bucket_ts, {"count": 0, "error_count": 0, "sum": 0.0, "max": 0.0}
        )
        slot["count"] += row.count
        slot["error_count"] += row.error_count
        slot["sum"] += float(row.sum_value or 0)
        slot["max"] = max(slot["max"], float(row.max_value or 0))

    out = []
    for metric_name, buckets in sorted(series.items()):
        points = []
        for ts in sorted(buckets):
            item = buckets[ts]
            points.append(
                {
                    "ts": datetime.fromtimestamp(ts, tz=UTC).isoformat(),
                    "count": item["count"],
                    "error_count": item["error_count"],
                    "avg": round(item["sum"] / item["count"], 2) if item["count"] else 0,
                    "max": round(item["max"], 2),
                }
            )
        out.append({"name": metric_name, "step_minutes": step_minutes, "points": points})
    return {"window_minutes": window_minutes, "step_minutes": step_minutes, "series": out}


def dump_labels(labels: dict[str, Any] | None) -> str:
    return json.dumps(labels or {}, ensure_ascii=False, sort_keys=True)
