"""P1b-3 第一段：日聚合 `comp_daily`。

这组用例守的是四件**算错了也不会报错**的事：

1. **缺口不许被填平。** 中间断了一天就少一行，而不是补一行前一天的价格。
   补出来的曲线看起来更完整，但它描述的是不存在的观测。
2. **`review_delta` 只在紧邻的两天之间算。** 断了三天后给一个"这三天涨了 20 条"
   的数，会被读成"每天涨 20 条"。跨缺口必须是 `None`。
3. **重算是整只覆盖。** 作废一条快照后，那天必须从日表里**消失**；upsert 只会覆盖，
   于是"作废了但看板还画着"这种没法解释的现象就出现了。
4. **一只竞品的数据有问题，不能连累别只。** 与采集作业同一个道理：混了币种的那只
   保留旧行并点名，另一只照常更新。

纯函数用例直接构造 `SnapshotPoint`（不碰库）；落库与端点用例走 `session_scope` /
HTTP，验证的是"这套口径在真实表与真实路由上成立"。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, func, select

from core.clock import DbClock
from core.competitors import daily
from core.competitors.collect import jobs, registry
from core.competitors.collect.base import (
    COLLECTOR_OK,
    CollectorHealth,
    CollectRequest,
    CollectResult,
    RawCapture,
)
from core.competitors.metrics import SnapshotPoint
from core.config import get_settings, override_settings
from core.db.models import (
    ActionLog,
    CompetitorCollectJob,
    CompetitorCollectRun,
    CompetitorCollectRunItem,
    CompetitorDaily,
    CompetitorMetric,
    CompetitorReport,
    CompetitorSnapshot,
    CompetitorTarget,
)
from core.db.session import session_scope
from core.errors import ApiError
from core.ids import ulid

DAY1 = date(2026, 11, 1)


def _p(
    day: date,
    price: str,
    *,
    review: int | None = None,
    rating: str | None = None,
    currency: str = "USD",
    sid: str | None = None,
) -> SnapshotPoint:
    return SnapshotPoint(
        id=sid or f"S{day.isoformat()}-{price}",
        capture_date=day,
        price=Decimal(price),
        currency=currency,
        review_count=review,
        rating=Decimal(rating) if rating is not None else None,
    )


# --------------------------------------------------------------- 纯函数：折一天


def test_single_sample_day_is_its_own_distribution():
    rows = daily.aggregate_points([_p(DAY1, "29.99", review=100, rating="4.5")])
    assert len(rows) == 1
    row = rows[0]
    assert row.price_p50 == Decimal("29.99")
    assert row.price_min == Decimal("29.99")
    assert row.price_max == Decimal("29.99")
    assert row.sample_count == 1
    assert row.review_count_eod == 100
    assert row.rating_eod == Decimal("4.5")
    assert row.snapshot_id == "S2026-11-01-29.99"


def test_p50_uses_linear_interpolation_across_samples():
    """当天两个点 10 / 20 → P50 = 15。这不是"给缺失日期插值"，是在两个真实
    观测之间取估计位置——两者混为一谈的话，缺日补值就会被当成合理操作。"""
    rows = daily.aggregate_points(
        [
            _p(DAY1, "10.00", sid="A"),
            _p(DAY1, "20.00", review=50, sid="B"),
        ]
    )
    assert rows[0].price_p50 == Decimal("15")
    assert rows[0].price_min == Decimal("10.00")
    assert rows[0].price_max == Decimal("20.00")
    assert rows[0].sample_count == 2
    # 日终取当天最后一条：评论数来自 B，不是 A。
    assert rows[0].review_count_eod == 50
    assert rows[0].snapshot_id == "B"


def test_p50_of_three_samples_is_the_middle_one():
    rows = daily.aggregate_points([_p(DAY1, "30.00"), _p(DAY1, "10.00"), _p(DAY1, "20.00")])
    assert rows[0].price_p50 == Decimal("20")


def test_missing_day_produces_no_row():
    """缺口不是"价格为 0 的一行"，是"没有这一天"。"""
    rows = daily.aggregate_points(
        [_p(DAY1, "19.99"), _p(DAY1 + timedelta(days=2), "21.99")]
    )
    assert [row.day for row in rows] == [DAY1, DAY1 + timedelta(days=2)]


def test_rows_are_sorted_by_day_regardless_of_input_order():
    rows = daily.aggregate_points(
        [_p(DAY1 + timedelta(days=2), "21.00"), _p(DAY1, "19.00")]
    )
    assert [row.day for row in rows] == [DAY1, DAY1 + timedelta(days=2)]


def test_money_rounds_to_column_precision():
    """`Decimal(float)` 会带出 29.990000000000000213…，落进 Numeric(18,4) 再读回来
    与原始值不等，用例里 `== Decimal("29.99")` 就会莫名其妙地红。"""
    rows = daily.aggregate_points([_p(DAY1, "29.99"), _p(DAY1, "29.99")])
    assert rows[0].price_p50 == Decimal("29.99")
    assert str(rows[0].price_p50) == "29.99"


# --------------------------------------------------------------- 纯函数：增量


def test_review_delta_only_between_adjacent_days():
    rows = daily.aggregate_points(
        [
            _p(DAY1, "19.99", review=100),
            _p(DAY1 + timedelta(days=1), "19.99", review=130),
        ]
    )
    assert rows[0].review_delta is None  # 首行没有"前一天"
    assert rows[1].review_delta == 30


def test_review_delta_is_none_across_a_gap():
    """断了三天后给一个总量差额，会被读成"每天涨 X"。"""
    rows = daily.aggregate_points(
        [
            _p(DAY1, "19.99", review=100),
            _p(DAY1 + timedelta(days=3), "19.99", review=160),
        ]
    )
    assert rows[1].review_delta is None


def test_review_delta_is_none_when_endpoint_missing():
    rows = daily.aggregate_points(
        [
            _p(DAY1, "19.99", review=None),
            _p(DAY1 + timedelta(days=1), "19.99", review=130),
        ]
    )
    assert rows[0].review_count_eod is None
    assert rows[1].review_delta is None


def test_negative_review_delta_is_kept():
    """评论数下降是真实存在的（平台清理违规评论、变体合并）。指标层归零并标原因，
    日表保留原值——"这天掉了 60 条"本身是要能查到的。"""
    rows = daily.aggregate_points(
        [
            _p(DAY1, "19.99", review=100),
            _p(DAY1 + timedelta(days=1), "19.99", review=40),
        ]
    )
    assert rows[1].review_delta == -60


def test_rating_eod_takes_last_sample_of_the_day():
    rows = daily.aggregate_points(
        [
            _p(DAY1, "19.99", rating="4.1", sid="morning"),
            _p(DAY1, "19.99", rating="4.6", sid="evening"),
        ]
    )
    assert rows[0].rating_eod == Decimal("4.6")
    assert rows[0].snapshot_id == "evening"


def test_evidence_points_at_the_last_snapshot():
    rows = daily.aggregate_points([_p(DAY1, "19.99", sid="SNAP-1")])
    assert rows[0].evidence == "snapshot:SNAP-1"


# --------------------------------------------------------------- 纯函数：拒绝


def test_mixed_currency_is_rejected():
    with pytest.raises(ApiError) as caught:
        daily.aggregate_points([_p(DAY1, "19.99", currency="USD"), _p(DAY1, "18.00", currency="EUR")])
    assert caught.value.details["rule"] == "COMP-DAILY-CURRENCY-MIXED"
    assert caught.value.details["day"] == DAY1.isoformat()


def test_nonpositive_price_is_rejected():
    """0 进聚合会让 P50 变成 0，曲线看起来像"这天免费了"，而实际是漏填。"""
    with pytest.raises(ApiError) as caught:
        daily.aggregate_points([_p(DAY1, "19.99"), _p(DAY1, "0")])
    assert caught.value.details["rule"] == "COMP-DAILY-PRICE-NONPOSITIVE"


def test_guard_series_rejects_reversed_and_overlong_windows():
    with pytest.raises(ApiError) as caught:
        daily.guard_series(DAY1, DAY1 - timedelta(days=1))
    assert caught.value.details["rule"] == "COMP-DAILY-PERIOD-INVALID"

    with pytest.raises(ApiError) as caught:
        daily.guard_series(DAY1, DAY1 + timedelta(days=daily.MAX_SERIES_DAYS))
    assert caught.value.details["rule"] == "COMP-DAILY-PERIOD-TOO-LONG"

    assert daily.guard_series(DAY1, DAY1 + timedelta(days=29)) == 30


# --------------------------------------------------------------- 落库


@pytest.fixture(autouse=True)
def _clean_comp(client):
    """每个用例从空的竞品域开始。先让 `client` 把测试库建出来（见 jobs 用例的说明）。"""
    with session_scope() as session:
        # 外键方向决定顺序：日表引用快照，指标/报告引用目标。
        session.execute(delete(CompetitorDaily))
        session.execute(delete(CompetitorSnapshot))
        session.execute(delete(CompetitorMetric))
        session.execute(delete(CompetitorReport))
        session.execute(delete(CompetitorCollectRunItem))
        session.execute(delete(CompetitorCollectRun))
        session.execute(delete(CompetitorCollectJob))
        session.execute(delete(CompetitorTarget))
    yield


def _seed_target(session, code: str = "B0DAILY01", marketplace: str = "US") -> CompetitorTarget:
    now = DbClock(session).now()
    target = CompetitorTarget(
        id=ulid(),
        target_code=code,
        marketplace=marketplace,
        store_name="",
        title="",
        own_sku="SKU-A",
        match_status="confirmed",
        created_at=now,
        updated_at=now,
    )
    session.add(target)
    session.flush()
    return target


def _seed_snapshot(
    session,
    target: CompetitorTarget,
    day: date,
    price: str = "19.99",
    *,
    review: int | None = 100,
    currency: str = "USD",
) -> CompetitorSnapshot:
    row = CompetitorSnapshot(
        id=ulid(),
        target_id=target.id,
        capture_date=day,
        price=Decimal(price),
        currency=currency,
        review_count=review,
        rating=Decimal("4.5"),
        imported_by="pytest",
        imported_at=DbClock(session).now(),
        source="manual_csv",
    )
    session.add(row)
    session.flush()
    return row


def _daily_rows(target_id: str) -> list[CompetitorDaily]:
    with session_scope() as session:
        return list(
            session.scalars(
                select(CompetitorDaily)
                .where(CompetitorDaily.target_id == target_id)
                .order_by(CompetitorDaily.day)
            ).all()
        )


def test_rebuild_writes_one_row_per_observed_day():
    with session_scope() as session:
        target = _seed_target(session)
        _seed_snapshot(session, target, DAY1, "19.99", review=100)
        _seed_snapshot(session, target, DAY1 + timedelta(days=1), "20.99", review=120)
        result = daily.rebuild_target(session, DbClock(session), target)
        assert result["days"] == 2
        assert result["deleted"] == 0
        assert result["first_day"] == DAY1.isoformat()

    rows = _daily_rows(target.id)
    assert [row.day for row in rows] == [DAY1, DAY1 + timedelta(days=1)]
    assert rows[1].review_delta == 20
    assert rows[0].review_delta is None
    assert rows[0].price_p50 == Decimal("19.99")


def test_rebuild_is_idempotent():
    with session_scope() as session:
        target = _seed_target(session)
        for offset in range(3):
            _seed_snapshot(session, target, DAY1 + timedelta(days=offset))
        clock = DbClock(session)
        first = daily.rebuild_target(session, clock, target)
        second = daily.rebuild_target(session, clock, target)
    assert first["days"] == second["days"] == 3
    assert second["deleted"] == 3
    assert len(_daily_rows(target.id)) == 3


def test_superseded_snapshot_removes_the_day():
    """作废一条快照 → 那天必须从日表里消失。upsert 只会覆盖，不会删除。"""
    with session_scope() as session:
        target = _seed_target(session)
        keep = _seed_snapshot(session, target, DAY1)
        drop = _seed_snapshot(session, target, DAY1 + timedelta(days=1))
        clock = DbClock(session)
        daily.rebuild_target(session, clock, target)
        drop.superseded_at = clock.now()
        drop.superseded_reason = "抄错了"
        session.flush()
        daily.rebuild_target(session, clock, target)

    rows = _daily_rows(target.id)
    assert [row.day for row in rows] == [DAY1]
    assert rows[0].primary_snapshot_id == keep.id


def test_rebuild_isolates_targets():
    with session_scope() as session:
        a = _seed_target(session, "B0DAILYA")
        b = _seed_target(session, "B0DAILYB")
        _seed_snapshot(session, a, DAY1)
        _seed_snapshot(session, b, DAY1)
        _seed_snapshot(session, b, DAY1 + timedelta(days=1))
        result = daily.rebuild_targets(session, DbClock(session), [a, b])
    assert result["ok"] == 2
    assert result["days"] == 3
    assert len(_daily_rows(a.id)) == 1
    assert len(_daily_rows(b.id)) == 2


def test_one_broken_target_does_not_block_the_others():
    """一只竞品的数据有问题时保留旧行并在 failed 里点名，另一只照常更新。

    与采集作业同一个口径：一只的问题不能回滚别只，否则"修一只"要等"修完所有只"。
    这里用"价格为 0"来制造故障——同一天混币种在库层面根本存不下来（部分唯一索引
    只允许一天一条有效快照），所以那个分支只能用纯函数用例去逼。
    """
    with session_scope() as session:
        good = _seed_target(session, "B0GOOD001")
        bad = _seed_target(session, "B0BAD0001")
        _seed_snapshot(session, good, DAY1)
        broken = _seed_snapshot(session, bad, DAY1, "0")
        # 先给 bad 造一行"上次重算"的结果，验证失败时旧行不会被打包带走。
        session.add(
            CompetitorDaily(
                id=ulid(),
                target_id=bad.id,
                day=DAY1,
                price_p50=Decimal("19.9900"),
                price_min=Decimal("19.9900"),
                price_max=Decimal("19.9900"),
                currency="USD",
                sample_count=1,
                primary_snapshot_id=broken.id,
                computed_at=DbClock(session).now(),
            )
        )
        session.flush()

        result = daily.rebuild_targets(session, DbClock(session), [good, bad])

    assert result["ok"] == 1
    assert [item["target_code"] for item in result["failed"]] == ["B0BAD0001"]
    assert "COMP-DAILY-PRICE-NONPOSITIVE" in result["failed"][0]["error"]
    assert len(_daily_rows(good.id)) == 1
    # 失败的那只保留旧行：旧行至少对应"上次成功重算"，比写一半的假数据好。
    stale = _daily_rows(bad.id)
    assert len(stale) == 1
    assert stale[0].price_p50 == Decimal("19.9900")


def test_unexpected_error_is_captured_per_target(monkeypatch):
    """非业务异常（代码 bug、连接抖动）也不能把整批带走。

    这不是"防一手"——批量重算是修复入口，它自己挂在某一只上时，其余几只
    必须还能被修好，否则一次 bug 会让全部曲线停在旧值上等下一次发版。
    """
    with session_scope() as session:
        boom = _seed_target(session, "B0BOOM001")
        fine = _seed_target(session, "B0FINE001")
        _seed_snapshot(session, boom, DAY1)
        _seed_snapshot(session, fine, DAY1)

    original = daily.load_points

    def flaky(session, target_id, start=None, end=None):
        if target_id == boom.id:
            raise RuntimeError("模拟一次意外中断")
        return original(session, target_id, start, end)

    monkeypatch.setattr(daily, "load_points", flaky)
    with session_scope() as session:
        result = daily.rebuild_targets(
            session,
            DbClock(session),
            [session.get(CompetitorTarget, boom.id), session.get(CompetitorTarget, fine.id)],
        )

    assert result["ok"] == 1
    assert [item["target_code"] for item in result["failed"]] == ["B0BOOM001"]
    assert "RuntimeError" in result["failed"][0]["error"]
    assert len(_daily_rows(fine.id)) == 1
    assert _daily_rows(boom.id) == []


def test_load_series_returns_only_existing_days():
    with session_scope() as session:
        target = _seed_target(session)
        _seed_snapshot(session, target, DAY1)
        _seed_snapshot(session, target, DAY1 + timedelta(days=4))
        daily.rebuild_target(session, DbClock(session), target)
        rows = daily.load_series(session, target.id, DAY1, DAY1 + timedelta(days=4))
        assert len(rows) == 2
        assert daily.coverage(rows, DAY1, DAY1 + timedelta(days=4)) == {
            "days": 5,
            "present": 2,
            "missing": 3,
            "ratio": 0.4,
        }


def test_serialize_keeps_price_as_string():
    """JSON 里的 float 会丢精度（`29.99` → `29.990000000000002`），
    报价上不可接受，所以价格一律给字符串（与 `/snapshots` 同一口径）。"""
    with session_scope() as session:
        target = _seed_target(session)
        _seed_snapshot(session, target, DAY1, "29.99")
        daily.rebuild_target(session, DbClock(session), target)
        rows = daily.load_series(session, target.id, DAY1, DAY1)
    payload = daily.serialize(rows[0])
    assert isinstance(payload["price_p50"], str)
    assert Decimal(payload["price_p50"]) == Decimal("29.99")
    assert payload["price_min"] == payload["price_max"] == payload["price_p50"]
    assert payload["evidence_id"].startswith("snapshot:")
    assert payload["sample_count"] == 1
    assert payload["promo_flag"] is False


# --------------------------------------------------------------- 端点


def test_daily_endpoint_defaults_to_latest_data(client):
    """默认窗口以"最新有数据的那天"为终点，不是浏览器当天——演示库常停在两周前，
    按今天算会让整条曲线空掉，看起来像聚合坏了（与指标面板同一口径）。"""
    with session_scope() as session:
        target = _seed_target(session)
        for offset in range(5):
            _seed_snapshot(session, target, DAY1 + timedelta(days=offset))
        daily.rebuild_target(session, DbClock(session), target)

    response = client.get(f"/api/v1/competitors/targets/{target.id}/daily")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["period"]["end"] == (DAY1 + timedelta(days=4)).isoformat()
    assert data["period"]["start"] == (DAY1 + timedelta(days=4) - timedelta(days=29)).isoformat()
    assert data["coverage"]["present"] == 5
    assert data["rebuilt"] is True
    assert [item["day"] for item in data["items"]][-1] == (DAY1 + timedelta(days=4)).isoformat()


def test_daily_endpoint_reports_never_built(client):
    """没算过与算过但全空要分得开：前者要去点重算，后者要去查采集。"""
    with session_scope() as session:
        target = _seed_target(session)
        _seed_snapshot(session, target, DAY1)

    response = client.get(f"/api/v1/competitors/targets/{target.id}/daily")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["items"] == []
    assert data["rebuilt"] is False


def test_rebuild_endpoint_is_draft_only(client):
    with session_scope() as session:
        target = _seed_target(session)
        _seed_snapshot(session, target, DAY1)

    read_only = client.post(
        "/api/v1/competitors/daily/rebuild", json={}, headers={"X-Role": "viewer"}
    )
    assert read_only.status_code == 403, read_only.text

    ok = client.post("/api/v1/competitors/daily/rebuild", json={"target_ids": [target.id]})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["days"] == 1


def test_rebuild_endpoint_writes_audit(client):
    with session_scope() as session:
        target = _seed_target(session)
        _seed_snapshot(session, target, DAY1)

    client.post("/api/v1/competitors/daily/rebuild", json={})
    with session_scope() as session:
        rows = session.scalars(
            select(ActionLog)
            .where(ActionLog.decision == "competitor_daily_rebuilt")
            .order_by(ActionLog.created_at.desc())
        ).all()
    assert rows, "重算必须留下审计痕迹"
    # 审计只记"重算了几只、几行"，不记逐只明细——那是派生数据，
    # 要回答的是"谁把整段曲线重排了一遍"。
    assert rows[0].evidence["days"] >= 1


# --------------------------------------------------------------- 与采集作业接线


class _DailyFakeCollector:
    """离线假适配器：只为验证"写完快照会顺手重算日表"这条接线。"""

    name = "dailyfake"
    requires_network = False

    def probe(self) -> CollectorHealth:
        return CollectorHealth(name=self.name, status=COLLECTOR_OK, detail="测试替身")

    def collect(self, request: CollectRequest) -> CollectResult:
        day = request.window_start
        captures: list[RawCapture] = []
        while day <= request.window_end:
            captures.append(
                RawCapture(
                    capture_date=day,
                    captured_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC),
                    price=Decimal("23.50"),
                    currency="USD",
                    review_count=200 + (day - request.window_start).days,
                )
            )
            day += timedelta(days=1)
        return CollectResult(source=self.name, captures=tuple(captures))


@pytest.fixture()
def daily_fake(monkeypatch):
    base = get_settings()
    monkeypatch.setitem(registry.COLLECTORS, "dailyfake", _DailyFakeCollector)
    override_settings(replace(base, competitor_collectors=("dailyfake",)))
    try:
        yield _DailyFakeCollector
    finally:
        override_settings(base)


def test_collect_run_refreshes_daily_table(daily_fake):
    """采集写入新快照后，日表必须同步更新。

    等下一个 tick 才重算，页面上会出现"快照有了、曲线没动"的十分钟，而人第一反应
    是"采集没成功"，接着就会去重跑一次花配额的采集。
    """
    with session_scope() as session:
        target = _seed_target(session, "B0WIRE001")
        now = DbClock(session).now()
        job = CompetitorCollectJob(
            id=ulid(),
            job_no="CJB202611010001",
            name="接线用例",
            target_codes=[target.target_code],
            window_days=3,
            interval_hours=24,
            collector="dailyfake",
            active=True,
            last_status="",
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        session.flush()

        payload = jobs.run_job(session, DbClock(session), get_settings(), job, actor="pytest")
        assert payload["snapshots_new"] == 3

        rows = session.scalars(
            select(CompetitorDaily)
            .where(CompetitorDaily.target_id == target.id)
            .order_by(CompetitorDaily.day)
        ).all()
        assert len(rows) == 3
        # 日表与快照必须同源：同一天两边看到的价格是一个数。
        snapshot_days = session.scalar(
            select(func.count())
            .select_from(CompetitorSnapshot)
            .where(CompetitorSnapshot.target_id == target.id)
        )
        assert snapshot_days == 3
        assert rows[0].price_p50 == Decimal("23.5000")
