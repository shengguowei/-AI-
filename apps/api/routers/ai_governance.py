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

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.agents import eval as eval_service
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
    """样本集清单：跑之前能先看清要验什么。"""
    ctx.require("read")
    return respond(
        ctx,
        {
            "items": [
                {
                    "case_no": case.case_no,
                    "agent": case.agent,
                    "kind": case.kind,
                    "title": case.title,
                    "input": case.input,
                    "expect": case.expect,
                    "note": case.note,
                }
                for case in eval_service.CASES
            ]
        },
    )
