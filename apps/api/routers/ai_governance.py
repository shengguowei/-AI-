"""AI 治理接口：Prompt 版本、模型成本、离线评测与回归门禁。

对外要能回答三个问题：
1. 这次结果是谁写的 → `/ai/prompts`、`/ai/models`
2. 花了多少钱、值不值 → `/ai/models`（成本与预算）
3. 改了模型或提示词之后，有没有变差 → `/ai/eval/*`
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.agents import eval as eval_service
from core.agents import governance
from core.agents import routing as routing_service
from core.agents.pricing import pricing_table
from core.agents.prompts import catalog as prompt_catalog
from core.db.models import AgentRun
from core.errors import ApiError, not_found

router = APIRouter(tags=["ai-governance"], dependencies=[Depends(require_any("ai:govern"))])


class EvalRunRequest(BaseModel):
    case_nos: list[str] | None = None
    note: str | None = Field(default=None, max_length=200)


class CompareRequest(BaseModel):
    base_run_no: str
    candidate_run_no: str


@router.get("/ai/prompts")
def ai_prompts(ctx: Ctx) -> dict:
    """Prompt 版本清单：当前版本、历史版本、指纹、适用模型与变更记录。"""
    ctx.require("read")
    items = prompt_catalog()
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "agents": len(items),
                "with_meta": sum(1 for item in items if item["has_meta"]),
                # 没有变更记录的模板等于不可治理：提示词改了什么没人知道
                "missing_meta": [item["agent"] for item in items if not item["has_meta"]],
            },
        },
    )


@router.get("/ai/models")
def ai_models(ctx: Ctx, window_minutes: int = Query(1440, ge=5, le=10080)) -> dict:
    """模型调用与成本视图：用了哪些模型、花了多少、成本来自估算还是账单口径。"""
    ctx.require("read")
    rows = ctx.session.execute(select(AgentRun).where(AgentRun.model.isnot(None)).limit(500)).scalars().all()
    by_model: dict[str, dict[str, Any]] = {}
    for row in rows:
        bucket = by_model.setdefault(
            row.model or "null",
            {"model": row.model or "null", "provider": row.model_provider, "runs": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "degraded": 0},
        )
        bucket["runs"] += 1
        bucket["tokens_in"] += int(row.tokens_in or 0)
        bucket["tokens_out"] += int(row.tokens_out or 0)
        bucket["cost_usd"] += float(row.cost_usd or 0)
        if row.degraded:
            bucket["degraded"] += 1
    items = sorted(by_model.values(), key=lambda item: item["cost_usd"], reverse=True)
    return respond(
        ctx,
        {
            "items": items,
            "pricing": pricing_table(),
            "budget": {
                "cost_budget_usd": ctx.settings.llm_cost_budget_usd,
                "token_budget": ctx.settings.llm_token_budget,
                # 预算为 0 时要说清楚是"没设限"，否则页面会显示"预算 0 美元"这种假告警
                "enabled": bool(ctx.settings.llm_cost_budget_usd or ctx.settings.llm_token_budget),
            },
            "window_minutes": window_minutes,
        },
    )


@router.post("/ai/eval/run")
def ai_eval_run(ctx: Ctx, payload: EvalRunRequest | None = None) -> dict:
    """跑一遍固定样本集。

    会真实触发 Agent 运行并产生模型成本，所以走 run_agent 能力闸门——
    只读角色能看报告，但不能靠点一下就把钱花出去。
    """
    ctx.require("run_agent")
    case_nos = payload.case_nos if payload else None
    if case_nos:
        unknown = [no for no in case_nos if no not in eval_service.CASES_BY_NO]
        if unknown:
            raise ApiError(400, "WH-400-EVAL_CASE_UNKNOWN", f"未知评测用例：{', '.join(unknown)}", {"unknown": unknown})
    report = eval_service.run_eval(
        ctx.session,
        ctx.clock,
        ctx.settings,
        case_nos=case_nos,
        actor=ctx.actor,
        trigger="manual",
    )
    if payload and payload.note:
        report["note"] = payload.note
    return respond(ctx, report)


@router.get("/ai/eval/runs")
def ai_eval_runs(ctx: Ctx, limit: int = Query(20, ge=1, le=100)) -> dict:
    ctx.require("read")
    return respond(ctx, {"items": eval_service.list_runs(ctx.session, limit=limit)})


@router.get("/ai/eval/runs/{run_no}")
def ai_eval_run_detail(ctx: Ctx, run_no: str) -> dict:
    ctx.require("read")
    data = eval_service.get_run(ctx.session, run_no)
    if data is None:
        raise not_found("评测记录", run_no)
    return respond(ctx, data)


@router.post("/ai/eval/compare")
def ai_eval_compare(ctx: Ctx, payload: CompareRequest) -> dict:
    """与基线对比，给出上线门禁建议（pass / warn / block）。"""
    ctx.require("read")
    return respond(ctx, eval_service.compare_runs(ctx.session, payload.base_run_no, payload.candidate_run_no))


@router.get("/ai/routing")
def ai_routing(ctx: Ctx, lookback_hours: int = Query(24, ge=1, le=720)) -> dict:
    """模型路由视图：每个任务用什么档位、上限多少、候选模型现在健康不健康。

    与 `/ai/models` 的分工：那个回答"花了多少"，这个回答"为什么花在这个模型上"。
    """
    ctx.require("read")
    return respond(ctx, routing_service.routing_view(ctx.session, ctx.settings, lookback_hours=lookback_hours))


@router.get("/ai/routing/plan")
def ai_routing_plan(ctx: Ctx, agent: str = Query(..., min_length=2)) -> dict:
    """预演一次路由：不改任何状态，只回答"现在跑这个 Agent 会用哪个模型、为什么"。

    排查"为什么今天变慢/变贵"时最有价值的一步——不用真跑一次就能看到淘汰结果。
    """
    ctx.require("read")
    plan = routing_service.resolve_plan(ctx.session, ctx.settings, agent, {})
    return respond(ctx, plan.to_dict())


@router.get("/ai/eval/cases")
def ai_eval_cases(ctx: Ctx) -> dict:
    """样本集清单：跑之前能先看清要验什么。

    包含两部分：代码里固定的基线样本（`CASES`）与人工沉淀的回归样本
    （`ai_eval_sample`）。只列前者会让"这次为什么跑了 14 条"变成一个谜。
    """
    ctx.require("read")
    dynamic = eval_service.db_samples(ctx.session)
    rows = [
        {
            "case_no": case.case_no,
            "agent": case.agent,
            "kind": case.kind,
            "title": case.title,
            "input": case.input,
            "expect": case.expect,
            "note": case.note,
            "source": "baseline",
        }
        for case in eval_service.CASES
    ] + [
        {
            "case_no": case.case_no,
            "agent": case.agent,
            "kind": case.kind,
            "title": case.title,
            "input": case.input,
            "expect": case.expect,
            "note": case.note,
            "source": "sample",
        }
        for case in dynamic
    ]
    return respond(
        ctx,
        {
            "items": rows,
            "summary": {"baseline": len(eval_service.CASES), "samples": len(dynamic)},
        },
    )


# ---------------------------------------------------------------------------
# 闭环：门禁 / 发布台账 / 修订转样本 / 闭环视图
#
# 这三组端点补的是原来断掉的三根线，说明见 core/agents/governance.py 模块头。
# ---------------------------------------------------------------------------


class ReleaseRequest(BaseModel):
    agent: str = Field(min_length=2, max_length=32)
    prompt_version: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=64)
    reason: str | None = Field(default=None, max_length=300)


class SampleRequest(BaseModel):
    run_id: str = Field(min_length=4, max_length=32)
    revision_no: int | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=500)


@router.get("/ai/gate")
def ai_gate(ctx: Ctx) -> dict:
    """当前发布门禁：最近一次评测的判定，以及它是否拦住发布。"""
    ctx.require("read")
    return respond(ctx, governance.gate_status(ctx.session))


@router.post("/ai/releases")
def ai_release(ctx: Ctx, payload: ReleaseRequest) -> dict:
    """登记一次 AI 能力发布。评测 block 时返回 409，并带回那次评测单号。"""
    ctx.require("read")
    result = governance.request_release(
        ctx.session,
        ctx.clock,
        actor=ctx.username or ctx.actor,
        agent=payload.agent,
        prompt_version=payload.prompt_version,
        model=payload.model,
        reason=payload.reason,
    )
    audit.record(
        ctx,
        "ai_released",
        {
            "release_no": result["release_no"],
            "agent": payload.agent,
            "prompt_version": payload.prompt_version,
            "model": payload.model,
            "eval_run_no": result["eval_run_no"],
            "verdict": result["verdict"],
        },
    )
    return respond(ctx, result)


@router.get("/ai/releases")
def ai_releases(ctx: Ctx, limit: int = Query(20, ge=1, le=100)) -> dict:
    ctx.require("read")
    rows = governance.list_releases(ctx.session, limit=limit)
    return respond(ctx, {"items": rows, "summary": {"total": len(rows)}})


@router.post("/ai/samples")
def ai_create_sample(ctx: Ctx, payload: SampleRequest) -> dict:
    """把一次人工修订沉淀成回归样本。样本的输入取自那次运行，而不是修订后的结论。"""
    ctx.require("read")
    result = governance.add_sample_from_revision(
        ctx.session,
        ctx.clock,
        actor=ctx.username or ctx.actor,
        run_id=payload.run_id,
        revision_no=payload.revision_no,
        note=payload.note,
    )
    audit.record(
        ctx,
        "ai_sample_created",
        {"case_no": result["case_no"], "agent": result["agent"], "source_ref": result["source_ref"]},
    )
    return respond(ctx, result)


@router.get("/ai/samples")
def ai_samples(ctx: Ctx, limit: int = Query(50, ge=1, le=200)) -> dict:
    ctx.require("read")
    rows = governance.list_samples(ctx.session, limit=limit)
    return respond(
        ctx,
        {
            "items": rows,
            "summary": {
                "total": len(rows),
                "from_revision": sum(1 for row in rows if row["source"] == "revision"),
                "enabled": sum(1 for row in rows if row["enabled"]),
            },
        },
    )


@router.get("/ai/closure")
def ai_closure(ctx: Ctx, days: int = Query(30, ge=1, le=365)) -> dict:
    """闭环视图：运行 → 采纳 → 修订 → 评测 → 发布。`gaps` 列出没在真正使用的那一环。"""
    ctx.require("read")
    return respond(ctx, governance.closure_summary(ctx.session, days=days))
