"""计算服务契约测试：数值口径一旦漂移，这里必须先红。

所有期望值都直接来自 `02_需求文档_v2.md` / `03_开发计划_v1.md` 的验收基线，
不是"跑出来多少写多少"。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from core.calc.aging import BatchLine, calc_aging_buckets, calc_holding_cost
from core.calc.balance import InboundEvent, simulate_daily_balance
from core.calc.coverage import calc_coverage_days, calc_days_of_supply
from core.calc.diff import HypothesisCandidate, calc_diff_matrix, score_hypotheses
from core.calc.netreq import calc_net_requirement
from core.calc.recovery import DispositionOption, simulate_disposition
from core.calc.sourcing import Constraints, SourcingOption, compare_sourcing_options

AS_OF = date(2026, 10, 4)


def test_coverage_days_baseline():
    result = calc_coverage_days(300, 25.0, window_days=7)
    assert result.value == 12.0
    assert result.formula_id == "coverage_days"
    assert result.inputs["available_qty"] == 300


def test_coverage_days_zero_demand_is_none():
    """没有需求时不能算出"无穷覆盖"，返回 None 让上层显式处理。"""
    assert calc_coverage_days(0, 0).value is None


def test_days_of_supply_is_a_different_caliber_from_coverage():
    """可售覆盖 vs 总供应天数是两个口径，必须同时在案，不能混用。"""
    supply = calc_days_of_supply(300, 500, 25.0)
    coverage = calc_coverage_days(300, 25.0)
    assert supply.value == 32.0  # (300 + 500) / 25
    assert coverage.value == 12.0  # 只算可售
    assert supply.inputs["in_transit_qty"] == 500


def test_net_requirement_never_offsets_by_late_inbound():
    """在途 500 的可售日晚于缺口日 → 不得抵扣，净需求必须仍是 775。"""
    result = calc_net_requirement(
        daily_qty=25,
        leadtime_days=35,
        review_days=8,
        safety_qty=0,
        available_qty=300,
        confirmed_inbound_qty=0,
        box_qty=50,
    )
    assert result.parts["net_qty"] == 775
    assert result.value == 800  # 按箱规 50 向上取整


def test_net_requirement_clamps_at_zero():
    result = calc_net_requirement(25, 35, 8, 0, 5000, 0, 50)
    assert result.value == 0


def test_daily_balance_gap_on_day_13():
    result = simulate_daily_balance(
        start_qty=300,
        inbound=[InboundEvent(date=AS_OF + timedelta(days=20), qty=500, po_no="PO-2026-0712")],
        daily_demand=[25.0] * 60,
        horizon_days=60,
        as_of=AS_OF,
    )
    assert result.first_gap_date == AS_OF + timedelta(days=13)
    assert result.gap_start_offset == 13
    assert result.first_gap_qty == 25
    # 第 13–19 天缺货，第 20 天到货 500 件顶住；之后仍会再次缺（推演期共 35 天缺口）
    assert result.gap_days_pre_arrival == 7
    assert result.gap_qty_pre_arrival == 175
    assert result.next_arrival_date == AS_OF + timedelta(days=20)
    assert result.gap_days == 35
    assert result.gap_qty_total == 700


def test_aging_buckets_and_holding_cost():
    batches = [
        BatchLine(batch_id="B-0910", qty=70, available_qty=60, unsellable_qty=10, amount=Decimal("1820"), age_days=118),
        BatchLine(batch_id="B-0911", qty=70, available_qty=60, unsellable_qty=10, amount=Decimal("1820"), age_days=96),
        BatchLine(batch_id="B-0912", qty=140, available_qty=100, reserved_qty=40, amount=Decimal("3640"), age_days=45),
        BatchLine(batch_id="B-0913", qty=80, available_qty=80, amount=Decimal("2080"), age_days=18),
    ]
    matrix = calc_aging_buckets(batches, as_of=AS_OF, threshold_days=90)
    assert [bucket.key for bucket in matrix.buckets] == ["0-30", "31-60", "61-90", "90+"]
    assert matrix.over_threshold_qty == 140
    assert matrix.over_threshold_available == 120
    assert matrix.over_threshold_unsellable == 20
    assert matrix.total_amount == "9360.0000"
    # 持有成本 9360 × 28% × 30 / 365 = 215.4 → 向下取整到 10 = 210 USD
    assert calc_holding_cost(Decimal("9360"), 0.28, 30).value == 210


def test_diff_matrix_amount():
    result = calc_diff_matrix(book_qty=120, actual_qty=108, as_of=AS_OF, unit_cost=26)
    assert result.parts["diff_qty"] == -12
    assert result.parts["diff_amount"] == -312.0


def test_score_hypotheses_is_deterministic_and_bounded():
    candidates = [
        HypothesisCandidate(code="HY-01", statement="预留长期未释放", base=0.47, signals=["reserved_stale"]),
        HypothesisCandidate(code="HY-05", statement="重复扣减", base=0.40, signals=["duplicate_event", "scan_missing"]),
    ]
    scored = score_hypotheses(candidates, window_days=7)
    assert [item.code for item in scored] == ["HY-05", "HY-01"]
    assert all(0.01 <= item.score <= 0.99 for item in scored)
    assert scored[0].falsify_if  # 每条假设都带可否证条件


def test_disposition_ranks_by_net_recovery():
    options = [
        DispositionOption(code="keep", label="维持", qty=120, resale_price=Decimal("26")),
        DispositionOption(code="transfer", label="调拨", qty=120, resale_price=Decimal("26"), discount_ratio=Decimal("0.95"), cost=Decimal("1.5"), days=14),
        DispositionOption(code="discount", label="促销", qty=120, resale_price=Decimal("26"), discount_ratio=Decimal("0.80"), cost=Decimal("1.0"), days=7),
        DispositionOption(code="remove", label="移除", qty=120, resale_price=Decimal("26"), discount_ratio=Decimal("0.15"), cost=Decimal("5.17"), days=21),
    ]
    result = simulate_disposition(options)
    assert result.options[0].code == "transfer"
    assert Decimal(result.options[0].net_recovery) > Decimal(result.options[1].net_recovery)


def test_unsellable_cannot_hide_in_promotion():
    """促销方案若把不可售数量算进去，必须被标为不可行并单列，而不是悄悄少算。"""
    options = [
        DispositionOption(
            code="discount",
            label="促销",
            qty=20,
            resale_price=Decimal("26"),
            discount_ratio=Decimal("0.8"),
            includes_unsellable=True,
        ),
        DispositionOption(
            code="refurbish", label="返修", qty=20, resale_price=Decimal("26"), discount_ratio=Decimal("0.55")
        ),
    ]
    result = simulate_disposition(options)
    assert result.excluded_qty == 20
    discount = next(item for item in result.options if item.code == "discount")
    assert discount.feasible is False
    assert "不可售" in (discount.reason or "")
    assert result.recommendation == "refurbish"


def test_sourcing_moq_conflict_is_reported_not_deleted():
    options = [
        SourcingOption(code="normal", label="常规 800", qty=800, unit_cost=Decimal("26"), arrival_date=AS_OF + timedelta(days=42)),
        SourcingOption(code="air", label="空运 200", qty=200, unit_cost=Decimal("34"), arrival_date=AS_OF + timedelta(days=12), mode="air"),
    ]
    result = compare_sourcing_options(options, Constraints(moq=2000, first_gap_date=AS_OF + timedelta(days=13)))
    codes = {item["code"] for item in result.conflicts}
    assert "MOQ" in codes
    assert "TIMING" in codes
    # 冲突被记录，方案被降级，但约束本身没有被删掉
    assert any(item.code == "normal" for item in result.infeasible)
    assert result.recommended == "air"
