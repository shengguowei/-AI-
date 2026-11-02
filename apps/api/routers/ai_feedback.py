"""业务效果回流接口：AI 的建议，人怎么用、用了有没有用。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.agents import feedback

router = APIRouter(tags=["ai-feedback"])


class OutcomeIn(BaseModel):
    run_id: str
    agent: str
    entity_type: str = "sku"
    entity_key: str
    decision: str = Field(description="adopted / modified / rejected / expired")
    reason: str | None = None
    changes: list[dict[str, Any]] = Field(default_factory=list)
    entity: dict[str, Any] = Field(default_factory=dict)


@router.post("/ai/outcomes")
def create_outcome(ctx: Ctx, payload: OutcomeIn) -> dict:
    """登记一条运营结果。

    权限用 `run_agent` 而不是只读：登记反馈会触发基线抓取（读库存与销速），
    而且它是"这条建议归我处理"的业务承诺，不该让观察者账号代签。
    """
    ctx.require("run_agent")
    row = feedback.register_outcome(
        ctx.session,
        ctx.clock,
        ctx.settings,
        run_id=payload.run_id,
        agent=payload.agent,
        entity_type=payload.entity_type,
        entity_key=payload.entity_key,
        decision=payload.decision,
        actor=ctx.actor,
        reason=payload.reason,
        changes=payload.changes,
        entity=payload.entity or {"sku": payload.entity_key} if payload.entity_type == "sku" else payload.entity,
        snapshot_version=None,
    )
    return respond(
        ctx,
        feedback.view(row),
        extra={
            # 基线抓没抓到要当场说清楚：抓不到就等于这条永远判不出来，
            # 让登记的人现在就知道，好过三周后复盘时才发现是白记的
            "baseline_captured": bool(row.baseline),
            "hint": None if row.baseline else "没抓到基线指标，这条反馈只能计入采纳率，无法做效果归因",
        },
    )


@router.get("/ai/outcomes")
def list_outcomes(
    ctx: Ctx,
    agent: str | None = None,
    decision: str | None = None,
    verdict: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> dict:
    ctx.require("read")
    rows = feedback.list_outcomes(
        ctx.session, agent=agent, decision=decision, verdict=verdict, limit=limit
    )
    return respond(ctx, [feedback.view(row) for row in rows])


@router.get("/ai/outcomes/summary")
def outcome_summary(ctx: Ctx, agent: str | None = None) -> dict:
    """采纳率与有效率。

    两个率分开给，且都带样本量与"够不够"标记：
    三条数据算出的有效率会被当结论用，那比没有数据更糟。
    """
    ctx.require("read")
    return respond(ctx, feedback.summarize(ctx.session, agent=agent))


@router.post("/ai/outcomes/{outcome_no}/measure")
def measure(ctx: Ctx, outcome_no: str) -> dict:
    """复盘：抓当前实际指标，与决策当下的基线比，给出判定。"""
    ctx.require("run_agent")
    row = feedback.measure_outcome(ctx.session, ctx.clock, ctx.settings, outcome_no, ctx.actor)
    return respond(ctx, feedback.view(row))
