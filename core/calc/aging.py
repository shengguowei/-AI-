"""库龄矩阵与持有成本。

口径（写进 formula_version，避免答辩被问住）：
- 库龄按批次首次入库日计算，调拨/退货不重置 `first_received_at`；
- 数量加权：批次在库量 × 单价 = 占用金额；
- 持有成本 = 金额 × 年化率 × 天数 / 365，**向下取整到 10**（与文档 30 天 210 USD 对齐）。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

from core.calc.base import CalcResult, formula
from core.money import dec, floor_to, money, q4


class BatchLine(BaseModel):
    batch_id: str
    qty: int
    available_qty: int = 0
    reserved_qty: int = 0
    unsellable_qty: int = 0
    amount: Decimal = Decimal("0")
    age_days: int = 0
    first_received_at: date | None = None


class AgingBucket(BaseModel):
    key: str
    qty: int
    available_qty: int
    unsellable_qty: int
    amount: str
    batch_ids: list[str] = Field(default_factory=list)


class AgingRow(BaseModel):
    batch_id: str
    sku: str | None = None
    qty: int
    available_qty: int
    unsellable_qty: int
    age_days: int
    amount: str
    bucket: str


class AgingMatrix(BaseModel):
    as_of: date
    threshold_days: int
    buckets: list[AgingBucket]
    rows: list[AgingRow]
    over_threshold_qty: int
    over_threshold_amount: str
    over_threshold_available: int
    over_threshold_unsellable: int
    total_qty: int
    total_available: int
    total_unsellable: int
    total_amount: str


def _bucket_keys(edges: list[int]) -> list[str]:
    """桶键只在一个地方生成，避免"生成用 31-60、查表用 30-60"这种错位。"""
    keys = [f"0-{edges[0]}"]
    keys += [f"{edges[index - 1] + 1}-{edges[index]}" for index in range(1, len(edges))]
    keys += [f"{edges[-1]}+"]
    return keys


def _bucket_key(age_days: int, edges: list[int]) -> str:
    keys = _bucket_keys(edges)
    for index, edge in enumerate(edges):
        if age_days <= edge:
            return keys[index]
    return keys[-1]


@formula("aging_buckets")
def calc_aging_buckets(
    batches: list[BatchLine],
    as_of: date,
    buckets: list[int] | None = None,
    threshold_days: int = 90,
) -> AgingMatrix:
    edges = buckets or [30, 60, 90]
    keys = _bucket_keys(edges)

    agg: dict[str, AgingBucket] = {
        key: AgingBucket(key=key, qty=0, available_qty=0, unsellable_qty=0, amount="0.0000") for key in keys
    }
    amounts: dict[str, Decimal] = {key: Decimal("0") for key in keys}
    rows: list[AgingRow] = []
    for line in batches:
        key = _bucket_key(line.age_days, edges)
        bucket = agg[key]
        bucket.qty += line.qty
        bucket.available_qty += line.available_qty
        bucket.unsellable_qty += line.unsellable_qty
        bucket.batch_ids.append(line.batch_id)
        amounts[key] += dec(line.amount)
        rows.append(
            AgingRow(
                batch_id=line.batch_id,
                qty=line.qty,
                available_qty=line.available_qty,
                unsellable_qty=line.unsellable_qty,
                age_days=line.age_days,
                amount=f"{q4(line.amount):.4f}",
                bucket=key,
            )
        )

    for key in keys:
        agg[key].amount = f"{q4(amounts[key]):.4f}"

    over = [line for line in batches if line.age_days > threshold_days]
    total_amount = sum((dec(line.amount) for line in batches), Decimal("0"))
    return AgingMatrix(
        as_of=as_of,
        threshold_days=threshold_days,
        buckets=[agg[key] for key in keys],
        rows=rows,
        over_threshold_qty=sum(line.qty for line in over),
        over_threshold_amount=f"{q4(sum((dec(line.amount) for line in over), Decimal('0'))):.4f}",
        over_threshold_available=sum(line.available_qty for line in over),
        over_threshold_unsellable=sum(line.unsellable_qty for line in over),
        total_qty=sum(line.qty for line in batches),
        total_available=sum(line.available_qty for line in batches),
        total_unsellable=sum(line.unsellable_qty for line in batches),
        total_amount=f"{q4(total_amount):.4f}",
    )


@formula("holding_cost")
def calc_holding_cost(amount: Decimal | float | str, rate_annual: float, days: int, *, round_step: int = 10) -> CalcResult:
    raw = dec(amount) * dec(rate_annual) * dec(days) / dec(365)
    value = floor_to(raw, round_step)
    return CalcResult(
        value=float(value),
        unit="USD",
        inputs={"amount": f"{q4(amount):.4f}", "rate_annual": rate_annual, "days": days, "round_step": round_step},
        formula_id="holding_cost",
        formula_version="1.0-floor10",
        steps=[
            {"expr": "amount × rate_annual × days / 365", "value": f"{q4(raw):.4f}"},
            {"expr": f"向下取整到 {round_step}", "value": float(value)},
        ],
        parts={"raw": float(q4(raw)), "rounded": float(value)},
        note="口径：向下取整到 10 USD，与需求文档 30 天 210 USD 对齐",
    )


def holding_cost_money(amount: Decimal | float | str, rate_annual: float, days: int) -> dict[str, str]:
    return money(calc_holding_cost(amount, rate_annual, days).value, "USD")
