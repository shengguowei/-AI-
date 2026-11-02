"""孤儿任务回收：把「卡在 running 却永远不会结束」的运行判为超时。

为什么需要它：Agent 是同步执行的，进程一旦被杀（重启、崩溃、断电），
那条 `status=running` 的记录就永远留在库里。前端看到它一直在转，
运维看到成功率永远差一口气，而真相是这次运行早就死了。

这不是"真异步队列"，但对当前同步架构是诚实的兜底：
- 状态不再撒谎（running 变成 timeout）；
- 卡住的任务进入可重试集合（RETRYABLE 含 timeout），用户能自己重试；
- 每一次回收都留一条告警，能被监控看到，而不是静悄悄抹掉。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import AgentRun
from core.obs.alerts import raise_alert
from core.obs.metrics import record_metric

# 判死线：卡住超过这个时长就认定进程已经没了。
# 取默认超时预算的 2 倍——跑得慢是慢，卡死是卡死，不能把慢任务误杀。
STALE_MULTIPLIER = 2


def reap_stale_runs(
    session: Session,
    clock,
    *,
    default_timeout_ms: int = 60_000,
    stale_multiplier: int = STALE_MULTIPLIER,
) -> dict[str, Any]:
    """扫描并结算卡住的运行。

    判据用**墙钟**（created_at）：业务时钟可以被 Mock 拨到几个月前，
    用它判断"卡了多久"会把时间旅行后的正常任务全判死。
    created_at 为空的老数据回落到 started_at，宁可漏判也不误判新任务。
    """
    now_wall = datetime.now(UTC)
    rows = session.execute(
        select(AgentRun).where(AgentRun.status.in_(["queued", "running"]))
    ).scalars().all()
    reaped: list[str] = []
    for row in rows:
        budget_ms = int(row.timeout_ms or default_timeout_ms)
        deadline_ms = budget_ms * max(int(stale_multiplier), 1)
        anchor = row.created_at or row.started_at
        if anchor is None:
            continue
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=UTC)
        elapsed_ms = (now_wall - anchor).total_seconds() * 1000
        if elapsed_ms <= deadline_ms:
            continue
        row.status = "timeout"
        row.error_code = "WH-504-RUN_TIMEOUT"
        row.finished_at = clock.now()
        row.duration_ms = int(elapsed_ms)
        reaped.append(row.run_id)
        raise_alert(
            session,
            code="RUN_STALE_REAPED",
            detail=(
                f"{row.agent} 运行 {row.run_id} 卡在 {row.status} 超过 {deadline_ms} ms"
                f"（第 {row.attempt_no}/{row.max_attempts} 次），判定为超时，可重试"
            ),
            ref_type="run",
            ref_id=row.run_id,
            dedup_key=f"RUN_STALE_REAPED:{row.run_id}",
        )
        record_metric(
            session,
            name="run.count",
            labels={"agent": row.agent, "status": "stale_reaped"},
            ok=False,
        )
    if reaped:
        session.flush()
    return {"scanned": len(rows), "reaped": len(reaped), "run_ids": reaped}
