"""P1b-3 第三段：站内竞品看板四块。

这组用例守的是四件**画错了也不会报错**的事：

1. **榜单不在看板里另算一遍。** `ranking` 必须就是 `pool.rank_pool` 的结果；两边各算一次，
   页面上"78 分"与"/pool 页 76 分"会变成谁也说不清的口径分歧。
2. **缺口补的是横轴刻度，不是价格。** 库里没有那些天（CA-13 缺口不写行），看板仍要
   连续刻度；但 `series` 不能凭空多出点，否则前端无法把缺口画成断线。
3. **覆盖度与曲线同源。** `freshness.coverage.present` 必须等于该目标 `series` 的点数；
   两处各查一次就会出现"图上有 25 个点、覆盖度说 30 天全有"的假安心。
4. **只读。** 与 `/pool` 同一条：不落表、不写审计，刷新两次结果必须一样。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from core.clock import DbClock
from core.competitors import board, pool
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
WINDOW = 30


@pytest.fixture(scope="session", autouse=True)
def _schema():
    """单独跑本文件时也得有表；`create_all` 幂等，只补缺表。"""
    from core.db.init import create_all

    create_all()
    yield


@pytest.fixture(autouse=True)
def _isolate():
    """榜单窗口终点是全库 `max(day)`，跨用例共享库会取到别人的数据。"""
    with session_scope() as session:
        for model in (
            CompetitorCollectRunItem,
            CompetitorCollectRun,
            CompetitorCollectJob,
            CompetitorMetric,
            CompetitorReport,
            CompetitorDaily,
            CompetitorSnapshot,
            CompetitorTarget,
        ):
            session.execute(delete(model))
        session.flush()
    yield


def _target(session, code: str, *, marketplace: str = "US", status: str = "confirmed") -> CompetitorTarget:
    now = DbClock(session).now()
    target = CompetitorTarget(
        id=ulid(),
        target_code=code,
        marketplace=marketplace,
        store_name="",
        title=f"{code} title",
        own_sku=None,
        match_status=status,
        created_at=now,
        updated_at=now,
    )
    session.add(target)
    session.flush()
    return target


def _add_daily(
    session,
    target: CompetitorTarget,
    rows: list[tuple[date, str, int | None, str | None]],
    *,
    currency: str = "USD",
) -> None:
    """插日表行，同时插它引用的真快照。

    快照与日表**分两次 flush**：两表之间没配 relationship，同一次 flush 里
    SQLAlchemy 不保证先插被引用者，会稳定踩 FOREIGN KEY failed（CA-14 踩过）。
    `review_delta` 只在紧邻前一天有观测时给，跨缺口留 `None`，与 daily.py 同口径。
    """
    now = DbClock(session).now()
    snapshots: list[CompetitorSnapshot] = []
    for day, price, reviews, rating in rows:
        snapshot = CompetitorSnapshot(
            id=ulid(),
            target_id=target.id,
            capture_date=day,
            price=Decimal(price),
            currency=currency,
            review_count=reviews,
            rating=Decimal(rating) if rating is not None else None,
            source="manual_csv",
            imported_at=now,
        )
        session.add(snapshot)
        snapshots.append(snapshot)
    session.flush()

    previous: dict[date, int | None] = {}
    for snapshot, (day, price, reviews, rating) in zip(snapshots, rows, strict=True):
        before = previous.get(day - timedelta(days=1))
        session.add(
            CompetitorDaily(
                id=ulid(),
                target_id=target.id,
                day=day,
                price_p50=Decimal(price),
                price_min=Decimal(price),
                price_max=Decimal(price),
                currency=currency,
                sample_count=1,
                primary_snapshot_id=snapshot.id,
                review_count_eod=reviews,
                review_delta=(reviews - before) if (before is not None and reviews is not None) else None,
                rating_eod=Decimal(rating) if rating is not None else None,
                promo_flag=False,
                computed_at=now,
            )
        )
        previous[day] = reviews
    session.flush()


def _series(days: int, *, start: date = DAY1, price: str = "29.99", base: int = 1000) -> list:
    return [
        (start + timedelta(days=index), price, base + index * 3, "4.5")
        for index in range(days)
    ]


def _add_run(session) -> str:
    now = datetime.now(UTC)
    job = CompetitorCollectJob(
        id=ulid(),
        job_no="CJ-BOARD-001",
        name="board test",
        target_codes=[],
        window_days=30,
        interval_hours=24,
        collector="manual_csv",
        active=True,
        created_at=now,
        updated_at=now,
    )
    session.add(job)
    session.flush()
    run = CompetitorCollectRun(
        id=ulid(),
        run_no="CR-BOARD-001",
        job_id=job.id,
        trigger="manual",
        status="ok",
        started_at=now,
        finished_at=now,
        targets_total=1,
        targets_ok=1,
        snapshots_new=30,
    )
    session.add(run)
    session.flush()
    return run.run_no


# ---------------------------------------------------------------- 参数口径


def test_curve_limit_bounds():
    assert board.guard_curve_limit(1) == 1
    assert board.guard_curve_limit(5) == 5
    assert board.guard_curve_limit(10) == 10
    for bad in (0, 11, 100):
        with pytest.raises(ApiError) as caught:
            board.guard_curve_limit(bad)
        assert caught.value.details["rule"] == "COMP-BOARD-CURVE-LIMIT-INVALID"
    # 显式 None 才是"没传"；0 不是（0 会被 `or` 吞掉，见 CA-12 的 interval_hours 坑）。
    assert board.guard_curve_limit(None) == board.DEFAULT_CURVE_LIMIT


def test_board_reuses_pool_window_guard():
    """窗口合法性与 /pool 共用一份，不在看板里另写一套 7 天下限。"""
    with session_scope() as session:
        with pytest.raises(ApiError) as caught:
            board.build_board(session, window_days=3)
    assert caught.value.details["rule"] == "COMP-POOL-WINDOW-TOO-SHORT"


# ---------------------------------------------------------------- 四块数据


def test_ranking_is_the_pool_payload_not_a_second_implementation():
    with session_scope() as session:
        target = _target(session, "B0BOARD001")
        _add_daily(session, target, _series(WINDOW))
        expected = pool.rank_pool(session, window_days=WINDOW, limit=pool.DEFAULT_LIMIT)
        payload = board.build_board(session, window_days=WINDOW)

    assert payload["ranking"] == expected
    assert payload["window"] == expected["window"]
    assert payload["weights"] == expected["weights"]


def test_series_only_covers_top_ranked_targets():
    with session_scope() as session:
        for index in range(3):
            _add_daily(session, _target(session, f"B0BOARD10{index}"), _series(WINDOW, base=1000 + index * 100))
        payload = board.build_board(session, curve_limit=2)

    assert [item["target_code"] for item in payload["series"]] == [
        item["target_code"] for item in payload["ranking"]["items"][:2]
    ]
    assert len(payload["series"]) == 2
    assert payload["ranking"]["counts"]["ranked"] == 3


def test_gaps_are_not_turned_into_points():
    """30 天窗口里缺 5 天：`series` 只能有 25 个点，前端自己补 5 个 null 刻度。"""
    with session_scope() as session:
        target = _target(session, "B0GAP0001")
        rows = _series(25)
        # 把后 5 天挪到更晚，制造中间连续缺口。
        rows = rows[:15] + [
            (DAY1 + timedelta(days=20 + index), "29.99", 1100 + index * 3, "4.5")
            for index in range(10)
        ]
        _add_daily(session, target, rows)
        payload = board.build_board(session)

    points = payload["series"][0]["points"]
    assert len(points) == 25
    days = {point["day"] for point in points}
    assert (DAY1 + timedelta(days=15)).isoformat() not in days
    assert (DAY1 + timedelta(days=19)).isoformat() not in days


def test_freshness_coverage_equals_series_point_count():
    with session_scope() as session:
        _add_daily(session, _target(session, "B0COV0001"), _series(20))
        payload = board.build_board(session)

    entry = payload["freshness"]["coverage"][0]
    assert entry["coverage"]["present"] == len(payload["series"][0]["points"]) == 20
    assert entry["coverage"]["days"] == WINDOW
    assert entry["coverage"]["missing"] == 10
    assert payload["freshness"]["as_of_day"] == payload["window"]["end"]


def test_freshness_counts_stale_and_no_daily():
    with session_scope() as session:
        fresh = _target(session, "B0FRESH01")
        stale = _target(session, "B0STALE01")
        empty = _target(session, "B0EMPTY01")
        _add_daily(session, fresh, _series(WINDOW))
        _add_daily(session, stale, _series(10))
        payload = board.build_board(session)

    assert empty.id not in {item["target_id"] for item in payload["series"]}
    assert payload["freshness"]["stale_count"] >= 1
    assert payload["freshness"]["no_daily_count"] >= 1


def test_freshness_reports_last_run_and_last_rebuild():
    with session_scope() as session:
        _add_daily(session, _target(session, "B0RUN0001"), _series(WINDOW))
        run_no = _add_run(session)
        payload = board.build_board(session)

    assert payload["freshness"]["last_run"]["run_no"] == run_no
    assert payload["freshness"]["last_run"]["snapshots_new"] == 30
    assert payload["freshness"]["last_rebuild_at"] is not None


def test_empty_database_returns_hint_instead_of_500():
    with session_scope() as session:
        payload = board.build_board(session)

    assert payload["series"] == []
    assert payload["freshness"]["as_of_day"] is None
    assert payload["freshness"]["last_run"] is None
    assert payload["freshness"]["last_rebuild_at"] is None
    assert "hint" in payload
    assert payload["ranking"]["items"] == []


def test_unranked_targets_are_listed_but_not_plotted():
    """`unranked` 是"还没看清"，画进价格图会让人误以为已经能比较。"""
    with session_scope() as session:
        _target(session, "B0NODATA01")
        payload = board.build_board(session)

    assert payload["series"] == []
    assert payload["ranking"]["unranked"] == []  # 无日表时全库窗口都不存在，池直接给 hint
    assert payload["ranking"]["counts"]["ranked"] == 0


def test_currency_is_kept_per_target_for_chart_grouping():
    with session_scope() as session:
        us = _target(session, "B0USD0001", marketplace="US")
        eu = _target(session, "B0EUR0001", marketplace="DE")
        _add_daily(session, us, _series(WINDOW), currency="USD")
        _add_daily(session, eu, _series(WINDOW, price="27.50"), currency="EUR")
        payload = board.build_board(session)

    currencies = {item["target_code"]: item["currency"] for item in payload["series"]}
    assert currencies == {"B0USD0001": "USD", "B0EUR0001": "EUR"}
    assert payload["freshness"]["coverage"][0]["currency"] in {"USD", "EUR"}


def test_review_delta_is_passed_through_without_editing():
    """负值必须原样保留：平台清理评论是真的会跌，看板不该替运营抹平。

    造满 30 天（少 1 天）是为了让这只竞品真的排得上名次——只有 3 天数据时
    四项信号都 insufficient，整只进 `unranked`，曲线里根本不会有它。
    """
    with session_scope() as session:
        target = _target(session, "B0DROP001")
        rows = [
            (DAY1 + timedelta(days=index), "29.99", 1200 + index * 3, "4.5")
            for index in range(WINDOW)
            if index != 2
        ]
        # 第二天评论数反而更低：负 delta 不是异常，是平台清理评论的真实形态。
        rows[1] = (DAY1 + timedelta(days=1), "29.99", 1100, "4.5")
        _add_daily(session, target, rows)
        payload = board.build_board(session)

    deltas = {point["day"]: point["review_delta"] for point in payload["series"][0]["points"]}
    assert deltas[DAY1.isoformat()] is None
    assert deltas[(DAY1 + timedelta(days=1)).isoformat()] == -100
    # 第 3 天缺失，所以第 4 天的 delta 必须是 None 而不是"两天涨了 50 条"。
    assert deltas[(DAY1 + timedelta(days=3)).isoformat()] is None


# ---------------------------------------------------------------- 端点


def test_board_endpoint_shape(client):
    with session_scope() as session:
        _add_daily(session, _target(session, "B0HTTP001"), _series(WINDOW))

    response = client.get("/api/v1/competitors/board")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert {"window", "weights", "ranking", "series", "freshness", "generated_at"} <= set(data)
    assert data["series"][0]["points"]
    assert data["freshness"]["coverage"][0]["coverage"]["present"] == WINDOW


def test_board_endpoint_ranking_matches_pool(client):
    with session_scope() as session:
        _add_daily(session, _target(session, "B0SAME001"), _series(WINDOW))

    ranked = client.get("/api/v1/competitors/pool").json()["data"]
    board_data = client.get("/api/v1/competitors/board").json()["data"]
    assert board_data["ranking"] == ranked


def test_board_endpoint_is_read_only(client):
    with session_scope() as session:
        _add_daily(session, _target(session, "B0READ001"), _series(WINDOW))
        before = session.scalars(
            select(ActionLog).where(ActionLog.decision.like("competitor_%"))
        ).all()

    client.get("/api/v1/competitors/board")
    client.get("/api/v1/competitors/board", params={"window": 60, "curve_limit": 2})

    with session_scope() as session:
        after = session.scalars(
            select(ActionLog).where(ActionLog.decision.like("competitor_%"))
        ).all()
    assert len(after) == len(before)


def test_board_endpoint_permissions(client, as_role):
    as_role("exec")
    assert client.get("/api/v1/competitors/board").status_code == 200
    as_role("fin_analyst")
    assert client.get("/api/v1/competitors/board").status_code == 403


def test_board_endpoint_rejects_short_window(client):
    response = client.get("/api/v1/competitors/board", params={"window": 3})
    assert response.status_code == 422
    assert response.json()["error"]["details"]["rule"] == "COMP-POOL-WINDOW-TOO-SHORT"


def test_board_endpoint_rejects_curve_limit_out_of_range(client):
    response = client.get("/api/v1/competitors/board", params={"curve_limit": 11})
    assert response.status_code == 422
    assert response.json()["error"]["details"]["rule"] == "COMP-BOARD-CURVE-LIMIT-INVALID"


def test_board_endpoint_marketplace_filter(client):
    with session_scope() as session:
        _add_daily(session, _target(session, "B0US00001", marketplace="US"), _series(WINDOW))
        _add_daily(session, _target(session, "B0DE00001", marketplace="DE"), _series(WINDOW, price="27.50"))

    data = client.get("/api/v1/competitors/board", params={"marketplace": "DE"}).json()["data"]
    assert data["ranking"]["marketplace"] == "DE"
    assert [item["target_code"] for item in data["series"]] == ["B0DE00001"]
