"""处置方案净回收比较。

净回收 = 数量 × 售价 × 折价系数 − 处置成本。按净回收降序排名。
不可售库存不得进入促销/折扣类方案，由 `simulate_disposition` 直接拒绝（接口层 422 的来源）。
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, Field

from core.calc.base import CalcResult, formula
from core.money import dec, q4


class DispositionOption(BaseModel):
    code: str
    label: str
    qty: int
    resale_price: Decimal = Decimal("0")
    discount_ratio: Decimal = Decimal("1")
    cost: Decimal = Decimal("0")
    days: int = 0
    batch_ids: list[str] = Field(default_factory=list)
    includes_unsellable: bool = False


class RankedOption(BaseModel):
    code: str
    label: str
    qty: int
    net_recovery: str
    cost: str
    days: int
    rank: int
    feasible: bool = True
    reason: str | None = None


class RecoveryCompare(BaseModel):
    options: list[RankedOption]
    recommendation: str | None
    excluded_qty: int


@formula("disposition_value")
def calc_disposition_value(
    grade: str,
    cost: Decimal | float | str,
    resale_price: Decimal | float | str,
    qty: int = 1,
    discount_ratio: Decimal | float | str = 1,
) -> CalcResult:
    """单件（或指定数量）净回收。grade 只影响默认折价，不改变公式。"""
    default_ratio = {"sellable": Decimal("0.85"), "refurbish": Decimal("0.55"), "liquidate": Decimal("0.25"), "scrap": Decimal("0")}
    ratio = dec(discount_ratio) if discount_ratio not in (1, "1", 1.0) else default_ratio.get(grade, Decimal("1"))
    revenue = dec(resale_price) * ratio * int(qty)
    net = revenue - dec(cost)
    return CalcResult(
        value=float(q4(net)),
        unit="USD",
        inputs={"grade": grade, "cost": f"{q4(cost):.4f}", "resale_price": f"{q4(resale_price):.4f}", "qty": qty, "ratio": float(ratio)},
        formula_id="disposition_value",
        steps=[
            {"expr": "resale_price × ratio × qty", "value": f"{q4(revenue):.4f}"},
            {"expr": "− cost", "value": f"{q4(net):.4f}"},
        ],
        parts={"revenue": float(q4(revenue)), "net": float(q4(net))},
    )


@formula("disposition_compare")
def simulate_disposition(
    options: list[DispositionOption],
    promotion_codes: tuple[str, ...] = ("discount", "bundle"),
) -> RecoveryCompare:
    ranked: list[RankedOption] = []
    excluded_qty = 0
    for option in options:
        if option.includes_unsellable and option.code in promotion_codes:
            excluded_qty += option.qty
            ranked.append(
                RankedOption(
                    code=option.code,
                    label=option.label,
                    qty=option.qty,
                    net_recovery="0.0000",
                    cost=f"{q4(option.cost):.4f}",
                    days=option.days,
                    rank=0,
                    feasible=False,
                    reason="不可售库存不得进入促销候选池",
                )
            )
            continue
        net = calc_disposition_value("sellable", option.cost, option.resale_price, option.qty, option.discount_ratio).value
        ranked.append(
            RankedOption(
                code=option.code,
                label=option.label,
                qty=option.qty,
                net_recovery=f"{q4(net):.4f}",
                cost=f"{q4(option.cost):.4f}",
                days=option.days,
                rank=0,
                feasible=True,
            )
        )

    feasible = [opt for opt in ranked if opt.feasible]
    feasible.sort(key=lambda item: -dec(item.net_recovery))
    for index, option in enumerate(feasible, start=1):
        option.rank = index
    for index, option in enumerate([opt for opt in ranked if not opt.feasible], start=len(feasible) + 1):
        option.rank = index
    ordered = feasible + [opt for opt in ranked if not opt.feasible]
    return RecoveryCompare(
        options=ordered,
        recommendation=feasible[0].code if feasible else None,
        excluded_qty=excluded_qty,
    )
