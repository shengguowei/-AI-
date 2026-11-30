"""结论门禁的纯函数用例：不建库、不起客户端。

重点不是"能通过"，而是"该拒的必须拒、该降级的必须降级"，以及两者的边界不要互相越界——
门禁写松了等于没有，写紧了运营会绕过它。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from core.competitors.guard import (
    BLOCK_METRIC_INSUFFICIENT,
    BLOCK_NO_EVIDENCE,
    BLOCK_UNVERIFIED_WORDING,
    CONFIDENCE_HYPOTHESIS,
    CONFIDENCE_VERIFIED,
    guard_claims,
    ungrounded_numbers,
    unverified_words,
)
from core.competitors.metrics import SnapshotPoint, compute_from_snapshots
from core.errors import ApiError

BASE = date(2026, 11, 1)
EVIDENCE = {"snapshot:S00", "snapshot:S01"}


def _points(prices: list[str]) -> list[SnapshotPoint]:
    return [
        SnapshotPoint(
            id=f"S{index:02d}",
            capture_date=BASE + timedelta(days=index),
            price=Decimal(price),
        )
        for index, price in enumerate(prices)
    ]


def _results(prices: tuple[str, ...] = ("19.99",) * 10, own: str | None = "21.99"):
    return compute_from_snapshots(
        _points(list(prices)), own_price=Decimal(own) if own is not None else None
    )


def _claim(
    text: str,
    keys: tuple[str, ...] = ("price_gap",),
    evidence: tuple[str, ...] = ("snapshot:S00",),
) -> dict:
    # confidence 故意一律写成 verified：门禁若不采信自称，这条就会被改写成真实结论
    return {
        "text": text,
        "metric_keys": list(keys),
        "evidence_ids": list(evidence),
        "confidence": CONFIDENCE_VERIFIED,
    }


def test_three_numbers_from_price_gap_pass():
    # 竞品中位价 19.99、自家 21.99、差 10.0%：三个数全在 price_gap.value 里
    guarded, stats = guard_claims(
        [_claim("竞品中位价 19.99，自家 21.99，高出 10.0%", keys=("price_band", "price_gap"))],
        _results(),
        EVIDENCE,
    )
    assert guarded[0]["confidence"] == CONFIDENCE_VERIFIED
    assert guarded[0]["blocked_reason"] is None
    assert stats.verified_ratio == 1.0


def test_fabricated_number_rejects_whole_report():
    with pytest.raises(ApiError) as err:
        guard_claims([_claim("高出 37%")], _results(), EVIDENCE)
    assert err.value.status_code == 422
    assert err.value.code == "WH-422-RULE_VIOLATION"
    assert err.value.details["rule"] == "COMP-UNGROUNDED-NUMBER"
    assert "37%" in err.value.details["offending"]


def test_direction_flip_is_rejected():
    # 自家 17.99 比竞品 19.99 低，说成"高出 10.0%"是把结论说反了。
    # 门禁不取绝对值兜底，所以它会被拒——这正是要的效果。
    with pytest.raises(ApiError) as err:
        guard_claims(
            [_claim("竞品中位价 19.99，自家 17.99，高出 10.0%", keys=("price_band", "price_gap"))],
            _results(own="17.99"),
            EVIDENCE,
        )
    assert err.value.details["rule"] == "COMP-UNGROUNDED-NUMBER"


def test_qualitative_claim_passes_without_numbers():
    guarded, _ = guard_claims([_claim("价格略高于竞品中位")], _results(), EVIDENCE)
    assert guarded[0]["confidence"] == CONFIDENCE_VERIFIED


def test_missing_evidence_downgrades_and_overrides_self_declaration():
    guarded, _ = guard_claims([_claim("价格略高于竞品中位", evidence=())], _results(), EVIDENCE)
    assert guarded[0]["confidence"] == CONFIDENCE_HYPOTHESIS
    assert guarded[0]["blocked_reason"] == BLOCK_NO_EVIDENCE


def test_evidence_pointing_at_unknown_snapshot_downgrades():
    guarded, _ = guard_claims(
        [_claim("价格略高于竞品中位", evidence=("snapshot:GONE",))], _results(), EVIDENCE
    )
    assert guarded[0]["blocked_reason"] == BLOCK_NO_EVIDENCE


def test_malformed_evidence_prefix_downgrades():
    guarded, _ = guard_claims(
        [_claim("价格略高于竞品中位", evidence=("S00",))], _results(), EVIDENCE
    )
    assert guarded[0]["blocked_reason"] == BLOCK_NO_EVIDENCE


def test_insufficient_metric_downgrades_not_rejects():
    # 6 天样本：指标算不出来，但报告仍应生成，这条结论降级为假设
    result = _results(prices=("19.99",) * 6)
    guarded, _ = guard_claims(
        [_claim("竞品价格带暂时无法判定", keys=("price_band",))], result, EVIDENCE
    )
    assert guarded[0]["confidence"] == CONFIDENCE_HYPOTHESIS
    assert guarded[0]["blocked_reason"] == BLOCK_METRIC_INSUFFICIENT


def test_unknown_metric_key_downgrades():
    guarded, _ = guard_claims(
        [_claim("竞品份额约为三成", keys=("share_estimate",))], _results(), EVIDENCE
    )
    assert guarded[0]["blocked_reason"] == BLOCK_METRIC_INSUFFICIENT


def test_unverified_wording_downgrades():
    # 证据齐全、指标也够，但"据悉"让它只能算假设
    guarded, _ = guard_claims([_claim("据悉竞品将在下月调整策略")], _results(), EVIDENCE)
    assert guarded[0]["confidence"] == CONFIDENCE_HYPOTHESIS
    assert guarded[0]["blocked_reason"] == BLOCK_UNVERIFIED_WORDING


def test_evidence_gate_outranks_wording():
    guarded, _ = guard_claims([_claim("据悉竞品将调整策略", evidence=())], _results(), EVIDENCE)
    assert guarded[0]["blocked_reason"] == BLOCK_NO_EVIDENCE


def test_dates_are_not_read_as_numbers():
    assert ungrounded_numbers("2026-11-30 价格为 19.99", {Decimal("19.99")}) == []
    guarded, _ = guard_claims([_claim("2026 年 11 月价格持平于竞品中位")], _results(), EVIDENCE)
    assert guarded[0]["confidence"] == CONFIDENCE_VERIFIED


def test_coverage_numbers_must_be_declared():
    # 模板句里的"5 项指标中 4 项可用"不在任何指标 value 里，必须由报告层显式传入
    with pytest.raises(ApiError):
        guard_claims([_claim("5 项指标中 4 项可用")], _results(), EVIDENCE)
    guarded, _ = guard_claims(
        [_claim("5 项指标中 4 项可用")], _results(), EVIDENCE, extra_numbers=[5, 4]
    )
    assert guarded[0]["confidence"] == CONFIDENCE_VERIFIED


def test_unverified_words_lists_all_hits():
    assert unverified_words("据悉竞品可能涨价") == ["据悉", "可能"]
    assert unverified_words("竞品中位价 19.99") == []


def test_stats_count_both_buckets():
    guarded, stats = guard_claims(
        [
            _claim("价格略高于竞品中位"),
            _claim("据悉竞品将调整策略", evidence=()),
        ],
        _results(),
        EVIDENCE,
    )
    assert [item["confidence"] for item in guarded] == [
        CONFIDENCE_VERIFIED,
        CONFIDENCE_HYPOTHESIS,
    ]
    assert stats.as_dict() == {
        "claims": 2,
        "verified": 1,
        "hypothesis": 1,
        "verified_ratio": 0.5,
    }
