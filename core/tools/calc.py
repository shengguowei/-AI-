"""计算类工具：只做参数整形，计算逻辑全部在 core.calc（便于单测与复算）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from core.calc import (
    Constraints,
    InboundEvent,
    SourcingOption,
    calc_aging_buckets,
    calc_coverage_days,
    calc_diff_matrix,
    calc_disposition_value,
    calc_holding_cost,
    calc_net_requirement,
    compare_sourcing_options,
    score_hypotheses,
    simulate_daily_balance,
    simulate_disposition,
)
from core.calc.aging import BatchLine
from core.calc.diff import HypothesisCandidate
from core.calc.recovery import DispositionOption
from core.tools.spec import SourceMeta, ToolContext


def _src(ctx: ToolContext) -> SourceMeta:
    from core.domain import snapshot as snapshot_service

    return SourceMeta(
        source_system="calc:local",
        snapshot_version=snapshot_service.current_version(ctx.session),
        as_of=ctx.clock.now(),
        quality_flag="ok",
    )


def tool_coverage_days(
    ctx: ToolContext, available_qty: int, daily_qty: float, window_days: int = 7
) -> tuple[dict, SourceMeta]:
    result = calc_coverage_days(available_qty, daily_qty, window_days=window_days)
    return result.model_dump(mode="json"), _src(ctx)


def tool_net_requirement(
    ctx: ToolContext,
    daily_qty: float,
    leadtime_days: float,
    review_days: float,
    safety_qty: float,
    available_qty: int,
    confirmed_inbound_qty: int,
    box_qty: int,
) -> tuple[dict, SourceMeta]:
    result = calc_net_requirement(
        daily_qty,
        leadtime_days,
        review_days,
        safety_qty,
        available_qty,
        confirmed_inbound_qty,
        box_qty,
    )
    payload = result.model_dump(mode="json")
    payload.update(result.parts)
    return payload, _src(ctx)


def tool_simulate_balance(
    ctx: ToolContext,
    start_qty: int,
    inbound: list[dict[str, Any]] | None = None,
    demand: list[float] | None = None,
    horizon_days: int = 60,
    as_of: str | None = None,
) -> tuple[dict, SourceMeta]:
    start_date = date.fromisoformat(as_of) if as_of else ctx.clock.today()
    events = [InboundEvent(**item) for item in (inbound or [])]
    series_input = demand or []
    result = simulate_daily_balance(start_qty, events, series_input, horizon_days, as_of=start_date)
    return result.model_dump(mode="json"), _src(ctx)


def tool_compare_sourcing(
    ctx: ToolContext,
    options: list[dict[str, Any]],
    constraints: dict[str, Any] | None = None,
) -> tuple[dict, SourceMeta]:
    parsed_options = [SourcingOption(**item) for item in options]
    parsed_constraints = Constraints(**(constraints or {}))
    result = compare_sourcing_options(parsed_options, parsed_constraints)
    return result.model_dump(mode="json"), _src(ctx)


def tool_diff_matrix(
    ctx: ToolContext,
    book_qty: int,
    actual_qty: int,
    unit_cost: float = 0,
    duration_days: int = 0,
    as_of: str | None = None,
) -> tuple[dict, SourceMeta]:
    result = calc_diff_matrix(
        book_qty,
        actual_qty,
        date.fromisoformat(as_of) if as_of else ctx.clock.today(),
        unit_cost=unit_cost,
        duration_days=duration_days,
    )
    payload = result.model_dump(mode="json")
    payload["diff_amount"] = f"{result.diff_amount:.4f}"
    return payload, _src(ctx)


def tool_score_hypotheses(
    ctx: ToolContext, candidates: list[dict[str, Any]], window_days: int = 7
) -> tuple[list[dict], SourceMeta]:
    parsed = [HypothesisCandidate(**item) for item in candidates]
    scored = score_hypotheses(parsed, window_days)
    return [item.model_dump(mode="json") for item in scored], _src(ctx)


def tool_aging_buckets(
    ctx: ToolContext,
    batches: list[dict[str, Any]],
    threshold_days: int = 90,
    as_of: str | None = None,
) -> tuple[dict, SourceMeta]:
    lines = [
        BatchLine(
            batch_id=item["batch_id"],
            qty=item["qty"],
            available_qty=item.get("available_qty", 0),
            reserved_qty=item.get("reserved_qty", 0),
            unsellable_qty=item.get("unsellable_qty", 0),
            amount=Decimal(str(item.get("amount", 0))),
            age_days=item.get("age_days", 0),
        )
        for item in batches
    ]
    matrix = calc_aging_buckets(
        lines,
        date.fromisoformat(as_of) if as_of else ctx.clock.today(),
        threshold_days=threshold_days,
    )
    return matrix.model_dump(mode="json"), _src(ctx)


def tool_holding_cost(
    ctx: ToolContext, amount: float, rate_annual: float, days: int
) -> tuple[dict, SourceMeta]:
    return calc_holding_cost(amount, rate_annual, days).model_dump(mode="json"), _src(ctx)


def tool_disposition_compare(
    ctx: ToolContext, options: list[dict[str, Any]]
) -> tuple[dict, SourceMeta]:
    parsed = [DispositionOption(**item) for item in options]
    return simulate_disposition(parsed).model_dump(mode="json"), _src(ctx)


def tool_disposition_value(
    ctx: ToolContext,
    grade: str,
    cost: float,
    resale_price: float,
    qty: int = 1,
    discount_ratio: float | None = None,
) -> tuple[dict, SourceMeta]:
    """单方案净回收。discount_ratio 省略时才用 grade 的默认折价。"""
    return (
        calc_disposition_value(grade, cost, resale_price, qty, discount_ratio).model_dump(mode="json"),
        _src(ctx),
    )
