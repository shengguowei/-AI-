"""人工修订接口：查看、提交、比对、驳回。

设计要点：修订是「追加」不是「覆盖」——原始输出永远留在 output_revision.before_output 里，
任何一版都能回放到当时的完整七段式内容。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.db.models import AgentRun, OutputRevision
from core.errors import not_found
from core.hitl.revision import apply_revision, current_revision_no, diff_between, list_revisions, to_dict

router = APIRouter(tags=["revisions"])


class RevisionOp(BaseModel):
    op: str
    value: dict[str, Any] = Field(default_factory=dict)


class RevisionRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(ge=0)
    ops: list[RevisionOp] = Field(min_length=1, max_length=50)


class RejectRequest(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post("/runs/{run_id}/revisions")
def create_revision(ctx: Ctx, run_id: str, payload: RevisionRequest) -> dict:
    ctx.require("revise_output")
    revision = apply_revision(
        ctx.session,
        run_id=run_id,
        ops=[op.model_dump() for op in payload.ops],
        reason=payload.reason,
        editor=ctx.actor,
        role=ctx.role,
        expected_revision=payload.expected_revision,
        now=ctx.clock.now(),
    )
    run = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one()
    return respond(
        ctx,
        {
            "revision": to_dict(revision),
            "output": revision.after_output,
            "revision_no": revision.revision_no,
            "run_status": run.status,
        },
        degraded=run.degraded,
        extra={"affected_actions": len(revision.affected_actions)},
    )


@router.get("/runs/{run_id}/revisions")
def get_revisions(ctx: Ctx, run_id: str, include_output: bool = False) -> dict:
    ctx.require("read")
    run = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one_or_none()
    if run is None:
        raise not_found("运行记录", run_id)
    rows = list_revisions(ctx.session, run_id)
    return respond(
        ctx,
        {
            "run_id": run_id,
            "current_revision": max((row.revision_no for row in rows), default=0),
            "original_output": (rows[0].before_output if rows else run.output) if include_output else None,
            "items": [to_dict(row, include_output=include_output) for row in rows],
        },
    )


@router.get("/runs/{run_id}/revisions/{revision_no}")
def get_revision(ctx: Ctx, run_id: str, revision_no: int) -> dict:
    ctx.require("read")
    row = ctx.session.execute(
        select(OutputRevision).where(OutputRevision.run_id == run_id, OutputRevision.revision_no == revision_no)
    ).scalar_one_or_none()
    if row is None:
        raise not_found("修订版本", f"r{revision_no}")
    return respond(ctx, to_dict(row, include_output=True))


@router.get("/runs/{run_id}/diff")
def get_diff(ctx: Ctx, run_id: str, from_no: int = Query(0, ge=0), to_no: int | None = None) -> dict:
    ctx.require("read")
    target = to_no if to_no is not None else current_revision_no(ctx.session, run_id)
    return respond(ctx, diff_between(ctx.session, run_id, from_no, target))


@router.post("/runs/{run_id}/revisions/{revision_no}/reject")
def reject_revision(ctx: Ctx, run_id: str, revision_no: int, payload: RejectRequest) -> dict:
    """审批人驳回一次人工修订：把输出回退到该修订之前的版本，并留痕。"""
    ctx.require("decide")
    row = ctx.session.execute(
        select(OutputRevision).where(OutputRevision.run_id == run_id, OutputRevision.revision_no == revision_no)
    ).scalar_one_or_none()
    if row is None:
        raise not_found("修订版本", f"r{revision_no}")
    if row.status != "applied":
        raise not_found("可驳回的修订", f"r{revision_no}({row.status})")

    latest = current_revision_no(ctx.session, run_id)
    run = ctx.session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one()

    row.status = "rejected"
    # 只回退到被驳回版本的前一个状态，后续修订若已存在则不动（避免静默丢弃他人工作）
    if revision_no == latest:
        run.output = row.before_output
    ctx.session.flush()

    return respond(
        ctx,
        {
            "run_id": run_id,
            "revision_no": revision_no,
            "status": row.status,
            "reverted": revision_no == latest,
            "note": payload.reason,
            "current_revision": current_revision_no(ctx.session, run_id),
        },
    )
