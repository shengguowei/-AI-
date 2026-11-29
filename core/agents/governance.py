"""AI 治理闭环：把「判定」接上「动作」。

改造前三段各自成立，但彼此不相连：

1. 评测能判 `pass / warn / block` —— 判完就躺在库里，**没有任何地方消费它**，
   发布照旧靠人记得"上次好像没过"；
2. 人工修订能全量留痕 —— 但修订完就结束了，**下次换模型时同样的错还会再犯**，
   因为评测集是写死在代码里的常量，业务侧无法往里加考点；
3. 运行数、采纳率、成本、评测都有数 —— 但没有一处把它们串成一句话：
   **这套 AI 到底在变好还是变坏。**

这个模块补的就是这三根线：

- `gate_status` / `request_release`：判定 → 发布门禁；
- `add_sample_from_revision`：修订 → 回归样本；
- `closure_summary`：把五段串成一个闭环视图。

边界要说清：本系统没有独立的模型发布流水线，"门禁"拦的是**在系统里登记一次发布**
这个动作，而不是拦住代码部署。登记即留痕，这比假装拦住了更诚实。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from core.db.models import AgentRun, AiEvalRun, AiEvalSample, AiOutcome, AiRelease, OutputRevision
from core.db.sequence import format_code, next_value
from core.errors import ApiError, not_found
from core.ids import ulid

# 门禁回看窗口：只认最近 72 小时的评测结果。
# 更长的窗口会让"两周前一次失败"永久堵死发布；更短的窗口会让"周五评测挂了、
# 周一发布"这种最常见的时序漏过去。
GATE_WINDOW_HOURS = 72


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def gate_status(session, *, window_hours: int = GATE_WINDOW_HOURS) -> dict[str, Any]:
    """当前发布门禁状态。

    评测是整套跑的（一次跑完所有 Agent 的样本），所以这里不给按 Agent 过滤——
    给了反而会误导：某个 Agent 单独 pass 不代表整体没退化。
    """
    since = _now() - timedelta(hours=window_hours)
    latest = session.execute(
        select(AiEvalRun).where(AiEvalRun.created_at >= since).order_by(AiEvalRun.created_at.desc(), AiEvalRun.id.desc()).limit(1)
    ).scalar_one_or_none()

    if latest is None:
        return {
            "verdict": "no_eval",
            "blocked": False,
            # 没有评测记录时不拦，但如实告诉调用方"这次发布没有评测依据"
            "reason": f"最近 {window_hours} 小时没有评测记录，本次发布没有回归依据",
            "run_no": None,
            "window_hours": window_hours,
            "checked_at": _now().isoformat(),
        }

    return {
        "verdict": latest.verdict,
        "blocked": latest.verdict == "block",
        "reason": (
            f"最近一次评测 {latest.run_no} 判定为 {latest.verdict}"
            f"（{latest.case_passed}/{latest.case_total} 通过）"
        ),
        "run_no": latest.run_no,
        "case_total": latest.case_total,
        "case_passed": latest.case_passed,
        "case_failed": latest.case_failed,
        "evaluated_at": _aware(latest.created_at).isoformat() if latest.created_at else None,
        "window_hours": window_hours,
        "checked_at": _now().isoformat(),
    }


def request_release(
    session,
    clock,
    *,
    actor: str,
    agent: str,
    prompt_version: str | None = None,
    model: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """登记一次 AI 能力发布。评测 block 时拒绝，并把那次评测单号带回去。"""
    gate = gate_status(session)
    if gate["blocked"]:
        raise ApiError(
            409,
            "WH-409-EVAL_BLOCKED",
            "最近一次评测未通过，禁止发布",
            {
                "eval_run_no": gate["run_no"],
                "verdict": gate["verdict"],
                "case_failed": gate.get("case_failed"),
                "hint": "先修复回归项并重跑评测，或等窗口外的旧结果失效",
            },
        )

    now = clock.now() if clock is not None else _now()
    row = AiRelease(
        id=ulid(),
        release_no=format_code("REL", next_value(session, "ai_release"), width=6),
        agent=agent,
        prompt_version=prompt_version,
        model=model,
        eval_run_no=gate["run_no"],
        verdict=gate["verdict"],
        status="approved",
        reason=reason or gate["reason"],
        requested_by=actor,
        created_at=now,
    )
    session.add(row)
    session.flush()
    return {
        "release_no": row.release_no,
        "agent": row.agent,
        "status": row.status,
        "verdict": row.verdict,
        "eval_run_no": row.eval_run_no,
        "gate": gate,
    }


def list_releases(session, limit: int = 20) -> list[dict[str, Any]]:
    rows = session.execute(select(AiRelease).order_by(AiRelease.created_at.desc(), AiRelease.id.desc()).limit(limit)).scalars()
    return [
        {
            "release_no": row.release_no,
            "agent": row.agent,
            "prompt_version": row.prompt_version,
            "model": row.model,
            "eval_run_no": row.eval_run_no,
            "verdict": row.verdict,
            "status": row.status,
            "requested_by": row.requested_by,
            "reason": row.reason,
            "created_at": _aware(row.created_at).isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def add_sample_from_revision(
    session,
    clock,
    *,
    actor: str,
    run_id: str,
    revision_no: int | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """把一次人工修订沉淀成回归样本。

    为什么用 run 的原始 input 而不是修订后的输出：评测要回答的是
    "同样的输入，模型这次会不会又判断错"，所以样本存的是**输入**；
    修订后的结论作为人工基准留在 note 里，供人对照，但不参与自动打分——
    自然语言结论无法自动判定对错，硬做只会产生一批假绿灯。
    """
    run = session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if run is None:
        raise not_found("运行", run_id)

    stmt = select(OutputRevision).where(OutputRevision.run_id == run_id)
    if revision_no is not None:
        stmt = stmt.where(OutputRevision.revision_no == revision_no)
    revision = session.execute(stmt.order_by(OutputRevision.revision_no.desc()).limit(1)).scalar_one_or_none()
    if revision is None:
        raise not_found("修订记录", f"{run_id}#{revision_no or 'latest'}")

    seq = next_value(session, "eval_sample")
    now = clock.now() if clock is not None else _now()
    sample = AiEvalSample(
        id=ulid(),
        case_no=format_code("SMP", seq, width=4),
        agent=run.agent,
        title=f"{run.agent} 人工修订回归样本（{run_id}）"[:200],
        input=run.input or {},
        expect={"min_evidence": 1, "require_human_confirm": True},
        source="revision",
        source_ref=f"{run_id}#{revision.revision_no}",
        note=(note or revision.reason or "")[:500] or None,
        enabled=True,
        created_by=actor,
        created_at=now,
    )
    session.add(sample)
    session.flush()
    return {
        "case_no": sample.case_no,
        "agent": sample.agent,
        "title": sample.title,
        "input": sample.input,
        "source": sample.source,
        "source_ref": sample.source_ref,
    }


def list_samples(session, limit: int = 50) -> list[dict[str, Any]]:
    rows = session.execute(
        select(AiEvalSample).order_by(AiEvalSample.created_at.desc(), AiEvalSample.id.desc()).limit(limit)
    ).scalars()
    return [
        {
            "case_no": row.case_no,
            "agent": row.agent,
            "title": row.title,
            "source": row.source,
            "source_ref": row.source_ref,
            "enabled": bool(row.enabled),
            "created_by": row.created_by,
            "created_at": _aware(row.created_at).isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def closure_summary(session, *, days: int = 30) -> dict[str, Any]:
    """闭环视图：运行 → 采纳 → 修订 → 评测 → 发布，五段的数与比率。

    刻意把"采纳率"和"修订率"分开：
    采纳率高说明结论可用；修订率高说明**结论方向对但细节要人补**。
    两者都高是健康状态（AI 打底、人来收口），只有一个高才需要查。
    """
    since = _now() - timedelta(days=days)

    runs = int(session.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.created_at >= since)) or 0)
    run_failed = int(
        session.scalar(
            select(func.count())
            .select_from(AgentRun)
            .where(AgentRun.created_at >= since, AgentRun.status.in_(("failed", "cancelled")))
        )
        or 0
    )
    revisions = int(
        session.scalar(select(func.count()).select_from(OutputRevision).where(OutputRevision.created_at >= since)) or 0
    )

    outcome_rows = session.execute(
        select(AiOutcome.decision, func.count()).where(AiOutcome.created_at >= since).group_by(AiOutcome.decision)
    ).all()
    outcome_counts = {decision: int(count) for decision, count in outcome_rows}
    outcomes_total = sum(outcome_counts.values())
    adopted = outcome_counts.get("adopted", 0)
    modified = outcome_counts.get("modified", 0)
    rejected = outcome_counts.get("rejected", 0)

    eval_runs = int(
        session.scalar(select(func.count()).select_from(AiEvalRun).where(AiEvalRun.created_at >= since)) or 0
    )
    releases = int(
        session.scalar(select(func.count()).select_from(AiRelease).where(AiRelease.created_at >= since)) or 0
    )
    samples = int(
        session.scalar(select(func.count()).select_from(AiEvalSample).where(AiEvalSample.enabled.is_(True))) or 0
    )
    gate = gate_status(session)

    # 闭环缺口：这几项任一为 0，说明链路有一环没在真正使用
    gaps = []
    if runs and not outcomes_total:
        gaps.append("有运行但没有采纳/拒绝记录：结论可能没人看，或看完没登记")
    if revisions and not samples:
        gaps.append("有人工修订但没有沉淀成评测样本：同样的错下次还会犯")
    if not eval_runs:
        gaps.append(f"最近 {days} 天没有跑过评测：质量变化不可见")
    if gate["verdict"] == "no_eval":
        gaps.append("发布门禁当前没有评测依据")

    return {
        "window_days": days,
        "runs": {"total": runs, "failed_or_cancelled": run_failed, "success_rate": _rate(runs - run_failed, runs)},
        "outcomes": {
            "total": outcomes_total,
            "adopted": adopted,
            "modified": modified,
            "rejected": rejected,
            "adoption_rate": _rate(adopted, outcomes_total),
            "revision_rate": _rate(modified, outcomes_total),
        },
        "revisions": {"total": revisions, "per_run": _rate(revisions, runs)},
        "evaluation": {"runs": eval_runs, "samples": samples, "gate": gate},
        "releases": releases,
        "gaps": gaps,
        "closed": not gaps,
    }
