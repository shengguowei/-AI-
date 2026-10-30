"""覆盖天数与可供天数。"""

from __future__ import annotations

from core.calc.base import CalcResult, formula


@formula("coverage_days")
def calc_coverage_days(available_qty: int, daily_qty: float, *, window_days: int = 7) -> CalcResult:
    """可售 ÷ 日均 = 覆盖天数。日均必须来自窗口，禁止用全期均值。"""
    inputs = {"available_qty": available_qty, "daily_qty": daily_qty, "window_days": window_days}
    if daily_qty <= 0:
        return CalcResult(
            value=None,
            unit="天",
            inputs=inputs,
            formula_id="coverage_days",
            note="日均需求为 0，覆盖天数无定义（不得按无限大处理）",
        )
    if available_qty < 0:
        # 负库存（故障注入/跨系统不同步）会让「可售 ÷ 日均」算出负数天数，
        # 前端排序时负数会被当成"最紧急"排到最前，把真正的风险挤下去。
        return CalcResult(
            value=0.0,
            unit="天",
            inputs=inputs,
            formula_id="coverage_days",
            note=f"可售为负（{available_qty}），属数据异常，覆盖天数按 0 处理",
        )
    days = available_qty / daily_qty
    return CalcResult(
        value=round(days, 2),
        unit="天",
        inputs=inputs,
        formula_id="coverage_days",
        steps=[{"expr": "available_qty / daily_qty", "value": round(days, 4)}],
    )


@formula("days_of_supply")
def calc_days_of_supply(available_qty: int, in_transit_qty: int, daily_qty: float, *, window_days: int = 7) -> CalcResult:
    """含在途的可供天数，用于工作台排序（与覆盖天数分开，避免口径混淆）。"""
    inputs = {
        "available_qty": available_qty,
        "in_transit_qty": in_transit_qty,
        "daily_qty": daily_qty,
        "window_days": window_days,
    }
    if daily_qty <= 0:
        return CalcResult(value=None, unit="天", inputs=inputs, formula_id="days_of_supply", note="日均需求为 0")
    total_qty = available_qty + in_transit_qty
    if total_qty < 0:
        return CalcResult(
            value=0.0,
            unit="天",
            inputs=inputs,
            formula_id="days_of_supply",
            note=f"可售 + 在途为负（{total_qty}），属数据异常，可供天数按 0 处理",
        )
    days = total_qty / daily_qty
    return CalcResult(
        value=round(days, 2),
        unit="天",
        inputs=inputs,
        formula_id="days_of_supply",
        steps=[
            {"expr": "(available_qty + in_transit_qty) / daily_qty", "value": round(days, 4)},
        ],
    )
