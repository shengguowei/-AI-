"""指标引擎的纯函数用例：不建库、不起客户端。

这五个数会进报告、进调价讨论，边界比"能跑通"重要得多。所以这里的断言全部写成
"给定这串输入，输出必须精确等于多少"，而不是"结果非空"。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from core.competitors.metrics import (
    LISTING_QUALITY,
    PRICE_BAND,
    PRICE_CHANGE_RATE,
    PRICE_GAP,
    REVIEW_VELOCITY,
    SEVERITY_SUSPECT,
    WARN_FROZEN_COPY,
    WARN_PRICE_JUMP,
    SnapshotPoint,
    compute_from_snapshots,
    detect_warnings,
    guard_period,
)
from core.errors import ApiError

BASE = date(2026, 11, 1)


def _points(prices: list[str], reviews: list[int | None] | None = None) -> list[SnapshotPoint]:
    points = []
    for index, price in enumerate(prices):
        points.append(
            SnapshotPoint(
                id=f"S{index:02d}",
                capture_date=BASE + timedelta(days=index),
                price=Decimal(price),
                review_count=reviews[index] if reviews else None,
            )
        )
    return points


def _by_key(results):
    return {item.key: item for item in results}


def test_price_band_and_change_rate_are_exact():
    prices = ["20", "20", "18", "18", "18", "20", "20", "20", "20", "20"]
    results = _by_key(compute_from_snapshots(_points(prices)))

    band = results[PRICE_BAND]
    assert band.status == "ok"
    # 排序后 18,18,18,20×7。P50 位置 4.5 → 两侧都是 20，插值仍为 20；
    # P25 位置 2.25 → 落在第 3 个 18 与第 4 个 20 之间 = 18.5
    assert band.value["p50"] == 20.0
    assert band.value["p25"] == 18.5
    assert band.value["p75"] == 20.0
    assert band.value["sample_days"] == 10

    # 变价两次：20→18、18→20；间隔 9 段。比率输出按 6 位小数收敛，
    # 避免 float 长尾让 JSON 每次序列化都不同。
    change = results[PRICE_CHANGE_RATE]
    assert change.value["changes"] == 2
    assert change.value["intervals"] == 9
    assert change.value["rate"] == pytest.approx(2 / 9, abs=1e-6)
    # 证据只挂真正变价的相邻两天，不是把十条全挂上
    assert set(change.evidence_ids) == {"snapshot:S01", "snapshot:S02", "snapshot:S04", "snapshot:S05"}


def test_short_sample_returns_insufficient_not_zero():
    results = _by_key(compute_from_snapshots(_points(["20"] * 6)))

    for key in (PRICE_BAND, PRICE_CHANGE_RATE):
        item = results[key]
        assert item.status == "insufficient"
        assert item.value["reason"]
        assert item.value["sample_days"] == 6
        assert item.value["required_days"] == 7
        # 绝不能返回 0：0 是"真实值为零"，这里的事实是"样本不够"
        assert "p50" not in item.value


def test_review_count_decrease_is_clamped_to_zero():
    prices = ["20"] * 11
    reviews = [100] + [None] * 9 + [98]
    results = _by_key(compute_from_snapshots(_points(prices, reviews)))

    velocity = results[REVIEW_VELOCITY]
    assert velocity.status == "ok"
    assert velocity.value["delta"] == 0
    assert velocity.value["per_day"] == 0.0
    assert velocity.reason == "review-count-decreased"


def test_review_velocity_per_day():
    prices = ["20"] * 11
    reviews = [100] + [None] * 9 + [140]
    results = _by_key(compute_from_snapshots(_points(prices, reviews)))

    velocity = results[REVIEW_VELOCITY]
    assert velocity.value["delta"] == 40
    assert velocity.value["days"] == 10
    assert velocity.value["per_day"] == 4.0


def test_price_gap_returns_three_numbers_for_grounding():
    prices = ["19.99"] * 10
    results = _by_key(compute_from_snapshots(_points(prices), own_price=Decimal("21.99")))

    gap = results[PRICE_GAP]
    assert gap.status == "ok"
    # 三个数都要在 value 里：结论同时提到"竞品中位价/自家价/差几个点"，
    # 只给 gap 会让另外两个数字被下游门禁判成编造
    assert gap.value["own_price"] == 21.99
    assert gap.value["competitor_p50"] == 19.99
    assert gap.value["gap"] == pytest.approx((21.99 - 19.99) / 19.99, abs=1e-6)


def test_price_gap_insufficient_without_own_price():
    results = _by_key(compute_from_snapshots(_points(["19.99"] * 10), own_price=None))
    assert results[PRICE_GAP].status == "insufficient"
    assert results[PRICE_GAP].value["reason"] == "自家无价格"


def test_listing_quality_all_fields_missing_is_full_mark_with_reason():
    results = _by_key(compute_from_snapshots(_points(["20"] * 10)))
    quality = results[LISTING_QUALITY]
    assert quality.status == "ok"
    # 五项全缺给 100 分是刻意的：0 分会被读成"这个 Listing 很差"
    assert quality.value["score"] == 100
    assert quality.reason == "no-listing-fields"
    assert quality.evidence_ids == ("snapshot:S09",)


def test_listing_quality_deductions_are_itemised():
    points = _points(["20"] * 10)
    points[-1] = SnapshotPoint(
        id="S09",
        capture_date=points[-1].capture_date,
        price=Decimal("20"),
        image_count=5,
        has_video=False,
        has_aplus=False,
        title_len=60,
        rating=Decimal("3.8"),
    )
    quality = _by_key(compute_from_snapshots(points))[LISTING_QUALITY]

    assert quality.value["score"] == 30
    items = {item["item"] for item in quality.value["deductions"]}
    assert items == {"images", "video", "aplus", "title", "rating"}


def test_period_guard_rejects_reverse_and_too_long():
    with pytest.raises(ApiError) as reverse:
        guard_period(date(2026, 11, 10), date(2026, 11, 1))
    assert reverse.value.status_code == 422
    assert reverse.value.details["rule"] == "COMP-PERIOD-INVALID"

    with pytest.raises(ApiError) as long_window:
        guard_period(date(2026, 1, 1), date(2026, 4, 1))
    assert long_window.value.details["rule"] == "COMP-PERIOD-TOO-LONG"
    assert long_window.value.details["max_days"] == 90


def test_metrics_order_and_evidence_prefix_are_stable():
    results = compute_from_snapshots(_points(["20"] * 10), own_price=Decimal("21"))
    assert [item.key for item in results] == [
        PRICE_BAND,
        PRICE_CHANGE_RATE,
        REVIEW_VELOCITY,
        PRICE_GAP,
        LISTING_QUALITY,
    ]
    for item in results:
        for evidence in item.evidence_ids:
            assert evidence.startswith("snapshot:")


# --------------------------------------------------------------- 输入质检
# 这几条守的不是算法，是"人抄错数"。所以断言看的是提示有没有出现、指对了哪几天。


def test_price_jump_is_flagged_with_both_endpoints():
    warnings = detect_warnings(_points(["20", "20", "38"]))
    assert len(warnings) == 1
    item = warnings[0]
    assert item.code == WARN_PRICE_JUMP
    assert item.severity == SEVERITY_SUSPECT
    # 两头都要指出来：只给"第 3 天异常"，人没法判断是哪一头抄错
    assert item.snapshot_ids == ("S01", "S02")
    assert item.evidence_ids == ("snapshot:S01", "snapshot:S02")


def test_price_move_below_threshold_is_silent():
    # 20 → 28 是 +40%，正常的促销调价，不该报
    assert detect_warnings(_points(["20", "20", "28"])) == []


def test_frozen_streak_is_flagged_once():
    # 8 天价格与其余字段全同：人最容易犯的错是把昨天那行复制一遍
    warnings = detect_warnings(_points(["20"] * 8))
    assert [item.code for item in warnings] == [WARN_FROZEN_COPY]
    assert len(warnings[0].snapshot_ids) == 8


def test_short_frozen_streak_is_silent():
    # 6 天不动还可能是真的淡季，门槛设在 7 天
    assert detect_warnings(_points(["20"] * 6)) == []


def test_review_growth_keeps_data_clean():
    # 价格没变但评论数在涨，说明数据是活的
    assert detect_warnings(_points(["20"] * 10, reviews=list(range(100, 110)))) == []


def test_warnings_on_empty_input_are_empty():
    assert detect_warnings([]) == []
