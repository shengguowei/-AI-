"""净需求与箱规取整。

关键规则（A1 最容易演示翻车的点）：
`confirmed_inbound_qty` 只能传入 **预计可售日 ≤ 首次缺口日** 的在途。
否则 500 件在途会把净需求从 775 抹到 275，恰好掩盖第 13–19 天的断货。
"""

from __future__ import annotations

from core.calc.base import CalcResult, ceil_to_step, formula


@formula("net_requirement")
def calc_net_requirement(
    daily_qty: float,
    leadtime_days: float,
    review_days: float,
    safety_qty: float,
    available_qty: int,
    confirmed_inbound_qty: int,
    box_qty: int,
) -> CalcResult:
    inputs = {
        "daily_qty": daily_qty,
        "leadtime_days": leadtime_days,
        "review_days": review_days,
        "safety_qty": safety_qty,
        "available_qty": available_qty,
        "confirmed_inbound_qty": confirmed_inbound_qty,
        "box_qty": box_qty,
    }
    protection_days = float(leadtime_days) + float(review_days)
    gross = float(daily_qty) * protection_days + float(safety_qty)
    net = gross - float(available_qty) - float(confirmed_inbound_qty)
    net_qty = max(0.0, net)
    rounded = ceil_to_step(net_qty, int(box_qty)) if net_qty > 0 else 0
    return CalcResult(
        value=rounded,
        unit="件",
        inputs=inputs,
        formula_id="net_requirement",
        steps=[
            {"expr": "daily_qty × (leadtime + review)", "value": round(gross, 2)},
            {"expr": "− available − confirmed_inbound", "value": round(net, 2)},
            {"expr": "max(0, net) 按箱规上取整", "value": rounded},
        ],
        parts={
            "gross_qty": round(gross, 2),
            "net_qty": round(net_qty, 2),
            "rounded_qty": rounded,
            "protection_days": protection_days,
            "box_qty": int(box_qty),
        },
    )
