"""逐日净库存推演 B(t)。

as_of 为 day 0（余额 = 当前可售），第 n 天余额 = 前一日余额 + 当日到货 − 当日需求。
缺口日 = 首次余额 < 0 的日期；缺口量 = 该窗口内最大累计赤字（不是首日缺口的累加）。
"""

from __future__ import annotations

from datetime import date, timedelta

from pydantic import BaseModel, Field

from core.calc.base import CalcResult, formula


class InboundEvent(BaseModel):
    date: date
    qty: int
    po_no: str | None = None
    note: str | None = None


class BalancePoint(BaseModel):
    date: date
    demand: float
    inbound: int
    balance: float


class BalanceResult(CalcResult):
    series: list[BalancePoint] = Field(default_factory=list)
    first_gap_date: date | None = None
    first_gap_qty: float = 0
    gap_days: int = 0
    gap_qty_total: float = 0
    gap_start_offset: int | None = None
    # 首次缺口 → 下一次到货前的累计缺口（结论里「等下一批货来之前要缺多少」就是它）
    gap_qty_pre_arrival: float = 0
    gap_days_pre_arrival: int = 0
    next_arrival_date: date | None = None


@formula("daily_balance")
def simulate_daily_balance(
    start_qty: int,
    inbound: list[InboundEvent],
    daily_demand: list[float],
    horizon_days: int,
    as_of: date | None = None,
) -> BalanceResult:
    as_of = as_of or date.today()
    inbound_by_date: dict[date, int] = {}
    for ev in inbound:
        inbound_by_date[ev.date] = inbound_by_date.get(ev.date, 0) + int(ev.qty)

    series: list[BalancePoint] = [
        BalancePoint(date=as_of, demand=0, inbound=0, balance=float(start_qty))
    ]
    balance = float(start_qty)
    first_gap: date | None = None
    first_gap_qty = 0.0
    gap_days = 0
    max_deficit = 0.0
    gap_start_offset: int | None = None
    gap_qty_pre_arrival = 0.0
    gap_days_pre_arrival = 0
    next_arrival: date | None = None

    for offset in range(1, horizon_days + 1):
        day = as_of + timedelta(days=offset)
        demand = float(daily_demand[offset - 1]) if offset - 1 < len(daily_demand) else (daily_demand[-1] if daily_demand else 0.0)
        arrive = inbound_by_date.get(day, 0)
        balance = balance + arrive - demand
        series.append(BalancePoint(date=day, demand=demand, inbound=arrive, balance=round(balance, 2)))
        if balance < 0:
            gap_days += 1
            if first_gap is None:
                first_gap = day
                first_gap_qty = abs(balance)
                gap_start_offset = offset
            if next_arrival is None:
                gap_days_pre_arrival += 1
                gap_qty_pre_arrival += demand
            max_deficit = max(max_deficit, abs(balance))
        elif arrive and first_gap is not None and next_arrival is None and day > first_gap:
            next_arrival = day

    return BalanceResult(
        value=round(balance, 2),
        unit="件",
        inputs={
            "start_qty": start_qty,
            "horizon_days": horizon_days,
            "as_of": as_of.isoformat(),
            "inbound": [ev.model_dump(mode="json") for ev in inbound],
            "daily_demand_sample": daily_demand[:5],
        },
        formula_id="daily_balance",
        series=series,
        first_gap_date=first_gap,
        first_gap_qty=round(first_gap_qty, 2),
        gap_days=gap_days,
        gap_qty_total=round(max_deficit, 2),
        gap_start_offset=gap_start_offset,
        gap_qty_pre_arrival=round(gap_qty_pre_arrival, 2),
        gap_days_pre_arrival=gap_days_pre_arrival,
        next_arrival_date=next_arrival,
        parts={
            "first_gap_date": first_gap.isoformat() if first_gap else "",
            "first_gap_qty": round(first_gap_qty, 2),
            "gap_days": gap_days,
            "gap_qty_total": round(max_deficit, 2),
            "gap_qty_pre_arrival": round(gap_qty_pre_arrival, 2),
            "gap_days_pre_arrival": gap_days_pre_arrival,
            "next_arrival_date": next_arrival.isoformat() if next_arrival else "",
        },
    )
