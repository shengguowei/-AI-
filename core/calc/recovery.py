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
    """一个处置候选方案。

    字段都加了边界约束：负数数量/负成本算出来的"净回收"看起来像正常数字，
    但排序会把它顶到最前，比直接报错更危险。
    """

    code: str
    label: str
    qty: int = Field(ge=0)
    resale_price: Decimal = Field(default=Decimal("0"), ge=0)
    # None 表示"没指定，用 grade 的默认折价"；显式传 1 必须真的表示不打折。
    # 之前用 Decimal("1") 当默认值，导致"明确要求不打折"被悄悄替换成 grade 默认（liquidate 只有 0.25）。
    discount_ratio: Decimal | None = Field(default=None, ge=0, le=1)
    cost: Decimal = Field(default=Decimal("0"), ge=0)
    days: int = Field(default=0, ge=0)
    batch_ids: list[str] = Field(default_factory=list)
    includes_unsellable: bool = False
    grade: str = "sellable"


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
    discount_ratio: Decimal | float | str | None = None,
) -> CalcResult:
    """单件（或指定数量）净回收。

    `discount_ratio=None` 才用 grade 的默认折价；显式传 0 / 1 一律照办，
    不做"等于 1 就当没传"的猜测。
    """
    default_ratio = {"sellable": Decimal("0.85"), "refurbish": Decimal("0.55"), "liquidate": Decimal("0.25"), "scrap": Decimal("0")}
    ratio = default_ratio.get(grade, Decimal("1")) if discount_ratio is None else dec(discount_ratio)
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
        net = calc_disposition_value(
            option.grade, option.cost, option.resale_price, option.qty, option.discount_ratio
        ).value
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
