"""补货方案对比与约束求解。

约束不可行时**必须返回冲突项**，不允许删掉约束后给一个"可行"结论（WH-FR-018）。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

from core.calc.base import formula
from core.money import dec, q4


class SourcingOption(BaseModel):
    code: str
    label: str
    qty: int
    unit_cost: Decimal = Decimal("0")
    arrival_date: date
    mode: str = "normal"  # normal / air / transfer / demand
    supplier_id: str | None = None
    source_warehouse: str | None = None
    note: str | None = None


class Constraints(BaseModel):
    moq: int = 0
    budget: Decimal = Decimal("0")
    capacity: int = 0
    first_gap_date: date | None = None
    currency: str = "USD"


class OptionResult(BaseModel):
    code: str
    label: str
    qty: int
    arrival_date: date
    mode: str
    cost: str
    cash_occupancy: str
    feasible: bool
    covers_gap: bool
    conflicts: list[str] = Field(default_factory=list)
    note: str | None = None


class CompareResult(BaseModel):
    feasible: list[OptionResult]
    infeasible: list[OptionResult]
    conflicts: list[dict]
    recommended: str | None
    currency: str = "USD"


@formula("compare_sourcing")
def compare_sourcing_options(options: list[SourcingOption], constraints: Constraints) -> CompareResult:
    feasible: list[OptionResult] = []
    infeasible: list[OptionResult] = []
    conflicts: list[dict] = []

    for option in options:
        cost = q4(dec(option.unit_cost) * option.qty)
        issues: list[str] = []
        if option.mode == "normal" and constraints.moq and option.qty < constraints.moq:
            issues.append(f"数量 {option.qty} 低于 MOQ {constraints.moq}")
            conflicts.append(
                {
                    "code": "MOQ",
                    "option": option.code,
                    "detail": f"供应商 MOQ {constraints.moq} 件，方案数量 {option.qty} 件",
                    "suggestion": "按 MOQ 下单，或与其它 SKU 拼单",
                }
            )
        if constraints.budget and cost > dec(constraints.budget):
            issues.append(f"采购金额 {cost} 超预算 {q4(constraints.budget)}")
            conflicts.append(
                {
                    "code": "BUDGET",
                    "option": option.code,
                    "detail": f"本方案占用现金 {cost} USD，超过可用预算 {q4(constraints.budget)} USD",
                    "suggestion": "分批下单或改用调拨",
                }
            )
        if option.mode == "transfer" and constraints.capacity and option.qty > constraints.capacity:
            issues.append(f"调拨量 {option.qty} 超过可调出 {constraints.capacity}")
            conflicts.append(
                {
                    "code": "CAPACITY",
                    "option": option.code,
                    "detail": f"可调出上限 {constraints.capacity} 件，方案请求 {option.qty} 件",
                    "suggestion": "下调调拨量或改空运补位",
                }
            )
        covers_gap = bool(
            option.mode != "demand" and constraints.first_gap_date and option.arrival_date <= constraints.first_gap_date
        )
        # 只拿"到货日 vs 缺口日"比较，不引入 date.today()：
        # 同一个数据集在不同日期跑必须给出同一结论，否则回归用例会随日历漂移
        # （到货日一过，TIMING 冲突就凭空消失）。时钟由数据集/仿真时钟决定。
        if constraints.first_gap_date and option.arrival_date > constraints.first_gap_date:
            if "TIMING" not in [item["code"] for item in conflicts if item["option"] == option.code]:
                conflicts.append(
                    {
                        "code": "TIMING",
                        "option": option.code,
                        "detail": f"到货日 {option.arrival_date} 晚于缺口日 {constraints.first_gap_date}",
                        "suggestion": "该方案无法覆盖首次缺口，只能缓解后续",
                    }
                )
        result = OptionResult(
            code=option.code,
            label=option.label,
            qty=option.qty,
            arrival_date=option.arrival_date,
            mode=option.mode,
            cost=f"{cost:.4f}",
            cash_occupancy=f"{cost:.4f}",
            feasible=not issues,
            covers_gap=covers_gap,
            conflicts=issues,
            note=option.note,
        )
        (feasible if not issues else infeasible).append(result)

    feasible.sort(key=lambda item: (not item.covers_gap, dec(item.cost)))
    return CompareResult(
        feasible=feasible,
        infeasible=infeasible,
        conflicts=conflicts,
        recommended=feasible[0].code if feasible else None,
        currency=constraints.currency,
    )
