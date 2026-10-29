"""金额与十进制工具。金额一律 Decimal，序列化为字符串避免浮点误差。"""

from __future__ import annotations

from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")


def dec(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def q4(value: Any) -> Decimal:
    return dec(value).quantize(Q4, rounding=ROUND_HALF_UP)


def q2(value: Any) -> Decimal:
    return dec(value).quantize(Q2, rounding=ROUND_HALF_UP)


def money(amount: Any, currency: str = "USD") -> dict[str, str]:
    return {"amount": f"{q4(amount):.4f}", "currency": currency}


def floor_to(value: Any, step: int) -> Decimal:
    step_d = Decimal(step)
    return (dec(value) / step_d).to_integral_value(rounding=ROUND_FLOOR) * step_d


def num(value: Decimal | float | int | None) -> float:
    return float(dec(value))
