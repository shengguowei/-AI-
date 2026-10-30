"""计算边界：负数、极值、显式参数与默认值的区别。

计算层最容易出事的不是公式写错，而是"看起来算出来了、其实口径错了"：
负库存算出负天数、显式不打折被默认值覆盖、信号名写错导致分数悄悄变低。
这些都不会抛异常，只会让结论错，所以必须逐条钉住。
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from core.calc.coverage import calc_coverage_days, calc_days_of_supply
from core.calc.diff import HypothesisCandidate, score_hypotheses
from core.calc.recovery import DispositionOption, calc_disposition_value, simulate_disposition

# ---------------------------------------------------------------- 负库存


def test_negative_available_gives_zero_days_not_negative():
    """负库存不能算出负的覆盖天数。

    负天数在前端升序里会排到最前面，把真正快断货的 SKU 挤下去——
    等于用"数据错误"顶替了"业务风险"。
    """
    result = calc_coverage_days(available_qty=-40, daily_qty=25)
    assert result.value == 0.0
    assert result.note and "负" in result.note


def test_negative_available_plus_inbound_still_guarded():
    result = calc_days_of_supply(available_qty=-100, in_transit_qty=30, daily_qty=10)
    assert result.value == 0.0
    assert result.note


def test_days_of_supply_records_steps():
    """可供天数也要有推导步骤，否则前端「怎么算的」是空的。"""
    result = calc_days_of_supply(available_qty=300, in_transit_qty=100, daily_qty=25)
    assert result.value == 16.0
    assert result.steps and result.steps[0]["expr"].startswith("(available_qty")


def test_zero_demand_is_undefined_not_infinity():
    assert calc_coverage_days(available_qty=300, daily_qty=0).value is None
    assert calc_days_of_supply(available_qty=300, in_transit_qty=0, daily_qty=0).value is None


# ---------------------------------------------------------------- 折价口径


def test_explicit_full_price_is_not_replaced_by_grade_default():
    """显式传 discount_ratio=1 必须真的按原价算。

    旧实现把 1 当成"没传"，liquidate 的默认折价 0.25 会覆盖它：
    用户明确要求按原价清，系统却按 25% 算净回收。
    """
    explicit = calc_disposition_value("liquidate", cost=10, resale_price=100, qty=1, discount_ratio=1)
    assert explicit.value == 90.0

    default = calc_disposition_value("liquidate", cost=10, resale_price=100, qty=1)
    assert default.value == 15.0  # 100 × 0.25 − 10


def test_zero_discount_is_allowed():
    """折价 0 是合法输入（比如报废），不能被当成"没传"。"""
    result = calc_disposition_value("sellable", cost=5, resale_price=100, qty=2, discount_ratio=0)
    assert result.value == -5.0


def test_option_grade_drives_default_ratio():
    """方案自带 grade 时，默认折价要按该 grade 走。"""
    options = [
        DispositionOption(code="liquidate", label="清货", qty=10, resale_price=Decimal("100"), cost=Decimal("50"), grade="liquidate"),
        DispositionOption(
            code="promo",
            label="促销",
            qty=10,
            resale_price=Decimal("100"),
            cost=Decimal("50"),
            discount_ratio=Decimal("1"),
        ),
    ]
    result = simulate_disposition(options)
    by_code = {item.code: item for item in result.options}
    assert by_code["liquidate"].net_recovery == "200.0000"  # 10×100×0.25 − 50
    assert by_code["promo"].net_recovery == "950.0000"  # 10×100×1 − 50
    assert by_code["promo"].rank == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"code": "x", "label": "x", "qty": -1},
        {"code": "x", "label": "x", "qty": 1, "cost": -5},
        {"code": "x", "label": "x", "qty": 1, "resale_price": -100},
        {"code": "x", "label": "x", "qty": 1, "discount_ratio": 1.5},
        {"code": "x", "label": "x", "qty": 1, "days": -3},
    ],
)
def test_option_rejects_impossible_values(payload):
    """负数数量/负成本算出来的净回收看着像正常数字，必须在入口就拦掉。"""
    with pytest.raises(ValidationError):
        DispositionOption(**payload)


# ---------------------------------------------------------------- 假设评分


def test_unknown_signal_is_reported_not_silently_dropped():
    """信号名写错时分数会悄悄变低，但表面完全正常——必须显式回传。"""
    scored = score_hypotheses(
        [
            HypothesisCandidate(
                code="H1",
                statement="重复入库",
                base=0.2,
                signals=["duplicate_event", "duplicat_event"],  # 第二个是拼错的
            )
        ]
    )
    assert scored[0].unknown_signals == ["duplicat_event"]
    assert scored[0].score == 0.52  # 只有已知信号生效


def test_known_signals_leave_unknown_empty():
    scored = score_hypotheses([HypothesisCandidate(code="H1", statement="s", base=0.1, signals=["negative_stock"])])
    assert scored[0].unknown_signals == []
    assert scored[0].score == 0.6


def test_score_stays_bounded_and_deterministic():
    candidates = [
        HypothesisCandidate(code="B", statement="s", base=0.9, signals=["negative_stock", "duplicate_event"]),
        HypothesisCandidate(code="A", statement="s", base=0.9, signals=["negative_stock"]),
    ]
    first = score_hypotheses(candidates)
    second = score_hypotheses(candidates)
    assert [item.code for item in first] == [item.code for item in second]
    assert all(0 < item.score < 1 for item in first)
    assert [item.rank for item in first] == [1, 2]
