"""账实差异矩阵与假设打分。

**假设排序的唯一来源是这里**，LLM 只负责把结论写成话，不得改分数与顺序。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

from core.calc.base import CalcResult, formula
from core.money import dec, q4


class DiffMatrix(CalcResult):
    book_qty: int = 0
    actual_qty: int = 0
    diff_qty: int = 0
    diff_amount: Decimal = Decimal("0")
    unit_cost: Decimal = Decimal("0")
    currency: str = "USD"
    duration_days: int = 0
    direction: str = "none"


@formula("diff_matrix")
def calc_diff_matrix(
    book_qty: int,
    actual_qty: int,
    as_of: date,
    unit_cost: Decimal | float | str = 0,
    currency: str = "USD",
    duration_days: int = 0,
) -> DiffMatrix:
    diff = int(actual_qty) - int(book_qty)
    amount = q4(dec(unit_cost) * diff)
    direction = "none" if diff == 0 else ("short" if diff < 0 else "over")
    return DiffMatrix(
        value=diff,
        unit="件",
        inputs={
            "book_qty": book_qty,
            "actual_qty": actual_qty,
            "as_of": as_of.isoformat(),
            "unit_cost": f"{q4(unit_cost):.4f}",
            "duration_days": duration_days,
        },
        formula_id="diff_matrix",
        book_qty=book_qty,
        actual_qty=actual_qty,
        diff_qty=diff,
        diff_amount=amount,
        unit_cost=q4(unit_cost),
        currency=currency,
        duration_days=duration_days,
        direction=direction,
        steps=[
            {"expr": "actual_qty − book_qty", "value": diff},
            {"expr": "diff_qty × unit_cost", "value": f"{amount:.4f}"},
        ],
        parts={"diff_qty": diff, "diff_amount": float(amount)},
    )


class HypothesisCandidate(BaseModel):
    code: str
    statement: str
    base: float
    signals: list[str] = Field(default_factory=list)
    falsify_if: str = ""
    support: list[str] = Field(default_factory=list)


class ScoredHypothesis(BaseModel):
    code: str
    statement: str
    score: float
    rank: int
    support: list[str] = Field(default_factory=list)
    falsify_if: str
    # 不认识的信号名：权重表里没有就直接按 0 算会把分数悄悄压低，
    # 而"分低了"看起来完全正常，没人会发现信号名打错了。这里显式回传。
    unknown_signals: list[str] = Field(default_factory=list)


SIGNAL_WEIGHTS: dict[str, float] = {
    "count_negative": 0.25,
    "receipt_gap": 0.16,
    "duplicate_event": 0.32,
    "scan_missing": 0.15,
    "reserved_stale": 0.30,
    "sync_no_receipt": 0.22,
    "negative_stock": 0.50,
    "cross_wh_transfer": 0.12,
}


@formula("score_hypotheses")
def score_hypotheses(candidates: list[HypothesisCandidate], window_days: int = 7) -> list[ScoredHypothesis]:
    scored: list[ScoredHypothesis] = []
    for candidate in candidates:
        unknown = [sig for sig in candidate.signals if sig not in SIGNAL_WEIGHTS]
        score = float(candidate.base) + sum(SIGNAL_WEIGHTS.get(sig, 0.0) for sig in candidate.signals)
        scored.append(
            ScoredHypothesis(
                code=candidate.code,
                statement=candidate.statement,
                score=round(min(max(score, 0.01), 0.99), 2),
                rank=0,
                unknown_signals=unknown,
                support=list(candidate.support),
                falsify_if=candidate.falsify_if or "若证据链中不存在支持该假设的记录"
                + (f"（窗口 {window_days} 天）" if window_days else ""),
            )
        )
    scored.sort(key=lambda item: (-item.score, item.code))
    for index, item in enumerate(scored, start=1):
        item.rank = index
    return scored


def top_hypotheses(candidates: list[HypothesisCandidate], window_days: int = 7, limit: int = 5) -> list[ScoredHypothesis]:
    return score_hypotheses(candidates, window_days)[:limit]
