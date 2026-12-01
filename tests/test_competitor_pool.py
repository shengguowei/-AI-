"""P1b-3 第二段：竞品池排序。

这组用例守的是五件**排错了也不会报错**的事：

1. **标尺是绝对的。** 满分锚点是固定的物理量（价格动 10%），不是"本池最高分"。
   若改成池内排名，加一只竞品会让所有人的分数一起变，"上周 82 这周 74"就无从归因。
2. **算不出来的信号摘权重，不计 0 分。** 缺评论序列的一只不该因为"没有这一项"被压到
   队尾——那是把"没抓到"读成"没威胁"。可用权重不足一半时整只进 `unranked`。
3. **价格看幅度不看方向。** 降价是威胁、涨价是机会，两者都要人看一眼；做成有符号的
   就等于替运营决定了"涨价不值得看"。
4. **窗口终点取最新数据那天，不是今天。** 演示库与 staging 的数据常停在两周前，
   按今天算会让整个池子空掉，看起来像排序坏了。
5. **排序是只读的。** 同一份日表、同一个窗口反复算必须得到同一个榜单；写审计或落表
   都会让"刷新两次结果不同"变成可能。

纯函数用例直接构造 `DailyRow`（不碰库）；`rank_pool` 与端点用例走 `session_scope` / HTTP，
验证的是"这套口径在真实表与真实路由上成立"。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from core.clock import DbClock
from core.competitors import pool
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


@pytest.fixture(scope="session", autouse=True)
def _schema():
    """单独跑本文件时也得有表。`create_all` 幂等，且只补缺表。

    正常全量跑时 app 的 lifespan 已经建过，这里是给"只跑这一个文件"兜底——
    少了它，纯 DB 用例会在第一个 `DELETE FROM comp_collect_run_item` 上炸，
    而报错信息（no such table）看起来像是忘了写迁移。
    """
    from core.db.init import create_all

    create_all()
    yield


@pytest.fixture(autouse=True)
def _isolate():
    """排序的窗口终点是全库 `max(day)`，跨用例共享库时会取到别人的数据。

    所以这里按外键反序清空整个竞品域：不清的话，"我造了 30 天的 A"可能因为上一个
    用例留下的更晚日期而只覆盖一半窗口，失败信息还会指向一个无关的断言。
    """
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


def _row(day: date, price: str, *, reviews: int | None = None, rating: str | None = None) -> pool.DailyRow:
    return pool.DailyRow(
        day=day,
        price_p50=Decimal(price),
        snapshot_id=f"S{day.isoformat()}",
        review_count_eod=reviews,
        rating_eod=Decimal(rating) if rating is not None else None,
    )


def _flat(days: int, price: str = "29.99", *, reviews: bool = True, rating: bool = True) -> list[pool.DailyRow]:
    """价格完全不动的一段。用来把某一项单独归零，看其它项怎么给分。"""
    return [
        _row(
            DAY1 + timedelta(days=index),
            price,
            reviews=1000 + index * 3 if reviews else None,
            rating="4.5" if rating else None,
        )
        for index in range(days)
    ]


def _two_levels(days: int, early: str, late: str) -> list[pool.DailyRow]:
    """前一半一个价、后一半另一个价：`price_move` 的锚点计算就能精确到百分点。"""
    half = days // 2
    return [
        _row(DAY1 + timedelta(days=index), early if index < half else late, reviews=1000, rating="4.5")
        for index in range(days)
    ]


def _part(score: pool.TargetScore, key: str) -> pool.Part:
    return next(part for part in score.parts if part.key == key)


# ---------------------------------------------------------------- 标尺与权重


def test_weights_sum_to_one_so_score_is_a_percentage():
    """权重和必须是 1：`score` 会被当成百分制读，和不为 1 时它就不是 0–100 的标尺。"""
    assert abs(pool.TOTAL_WEIGHT - 1.0) < 1e-9
    assert [signal.key for signal in pool.SIGNALS] == [
        pool.PRICE_MOVE,
        pool.REVIEW_MOMENTUM,
        pool.PRICE_VOLATILITY,
        pool.RATING_SHIFT,
    ]
    # 价格动作权重最高：调价是对我们最直接的动作，这一点是有意的排序而不是随手写的。
    assert pool.SIGNAL_BY_KEY[pool.PRICE_MOVE].weight == max(
        signal.weight for signal in pool.SIGNALS
    )


def test_score_never_exceeds_hundred_even_when_price_triples():
    """锚点是 10%，价格翻三倍时比值会到 30——夹到 100 分而不是 3000 分。"""
    score = pool.score_points(_two_levels(30, "10.00", "40.00"))
    assert score.score <= 100.0
    assert _part(score, pool.PRICE_MOVE).score == 100.0
    for part in score.parts:
        assert part.contribution <= part.weight * 100 + 1e-9


def test_flat_price_gets_zero_and_says_why():
    score = pool.score_points(_flat(30))
    move = _part(score, pool.PRICE_MOVE)
    assert move.status == pool.STATUS_OK
    assert move.score == 0.0
    assert move.reason == "price-flat"
    assert move.value["direction"] == "flat"


# ---------------------------------------------------------------- 价格动作


def test_ten_percent_drop_hits_the_anchor():
    score = pool.score_points(_two_levels(30, "30.00", "27.00"))
    move = _part(score, pool.PRICE_MOVE)
    assert move.score == pytest.approx(100.0)
    assert move.value["direction"] == "down"
    assert move.value["change"] == pytest.approx(-0.10)


def test_price_rise_is_scored_like_a_drop():
    """涨价与降价同样"值得跟进"：一个是机会、一个是威胁，都要人看。

    如果这里改成有符号计算，涨价那只会拿 0 分，而运营永远看不到"对手在提价"
    这件事——那是本模块最容易犯、也最难被发现的错。
    """
    drop = _part(pool.score_points(_two_levels(30, "30.00", "27.00")), pool.PRICE_MOVE)
    rise = _part(pool.score_points(_two_levels(30, "30.00", "33.00")), pool.PRICE_MOVE)
    assert rise.score == pytest.approx(drop.score)
    assert rise.value["direction"] == "up"
    assert rise.value["change"] == pytest.approx(0.10)


def test_sub_one_percent_noise_is_flat():
    """1% 以下算"没动"：那是划线价与优惠券展示差异（与指标层同一阈值）。"""
    score = pool.score_points(_two_levels(30, "30.00", "29.90"))
    move = _part(score, pool.PRICE_MOVE)
    assert move.value["direction"] == "flat"
    assert move.reason == "price-flat"
    assert move.score == pytest.approx(3.33, abs=0.02)


def test_price_move_compares_medians_of_halves_not_endpoints():
    """单个尖峰不该决定整项分数：中位价对比把"某天录错一个 9.99"挡在外面。"""
    rows = _flat(30, "30.00")
    rows[0] = _row(DAY1, "9.99", reviews=1000, rating="4.5")
    move = _part(pool.score_points(rows), pool.PRICE_MOVE)
    assert move.value["early_p50"] == pytest.approx(30.00)
    assert move.score == 0.0


# ---------------------------------------------------------------- 波动与评论


def test_stable_price_has_zero_volatility():
    assert _part(pool.score_points(_flat(30)), pool.PRICE_VOLATILITY).score == 0.0


def test_volatility_reaches_anchor_at_fifteen_percent_cv():
    """两段价 30/27 的价格序列，CV ≈ 5%，得分约 33 分而不是满分。"""
    score = pool.score_points(_two_levels(30, "30.00", "27.00"))
    vol = _part(score, pool.PRICE_VOLATILITY)
    assert vol.value["cv"] == pytest.approx(0.05, abs=0.005)
    assert 25 < vol.score < 45


def test_review_growth_is_relative_so_small_targets_can_lead():
    """相对增速：从 100 涨到 120 的小竞品，应该比 5000 涨到 5100 的大竞品更"值得跟进"。

    用绝对增量的话大竞品恒居首，排序就退化成了"谁的盘子大"。
    """
    small = [_row(DAY1 + timedelta(days=index), "20.00", reviews=100 + index * 10 // 29, rating="4.5") for index in range(30)]
    big = [_row(DAY1 + timedelta(days=index), "20.00", reviews=5000 + index * 100 // 29, rating="4.5") for index in range(30)]
    small_part = _part(pool.score_points(small), pool.REVIEW_MOMENTUM)
    big_part = _part(pool.score_points(big), pool.REVIEW_MOMENTUM)
    # 小竞品 30 天涨约 10%，大竞品涨约 2%
    assert small_part.value["growth"] == pytest.approx(0.10, abs=0.01)
    assert big_part.value["growth"] == pytest.approx(0.02, abs=0.01)
    assert small_part.score > big_part.score


def test_review_decline_scores_zero_but_keeps_the_real_delta():
    """评论掉 200 条：打分归零并标原因，但 `delta` 保留负值——"掉了 200 条"是要能查到的。"""
    rows = [
        _row(DAY1 + timedelta(days=index), "20.00", reviews=1200 - index * 10, rating="4.5")
        for index in range(30)
    ]
    part = _part(pool.score_points(rows), pool.REVIEW_MOMENTUM)
    assert part.score == 0.0
    assert part.reason == "review-count-decreased"
    assert part.value["delta"] < 0


def test_target_starting_at_zero_reviews_is_insufficient():
    """评论从 0 起：算不出相对增速，标 insufficient 而不是拿绝对增量顶上去。"""
    rows = [
        _row(DAY1 + timedelta(days=index), "20.00", reviews=index * 5, rating="4.5") for index in range(30)
    ]
    part = _part(pool.score_points(rows), pool.REVIEW_MOMENTUM)
    assert part.status == pool.STATUS_INSUFFICIENT
    assert part.score is None
    assert part.reason == "起点评论数非正"


def test_rating_drop_of_third_of_a_star_hits_anchor():
    rows = [
        _row(DAY1 + timedelta(days=index), "20.00", reviews=1000, rating="4.6" if index < 15 else "4.3")
        for index in range(30)
    ]
    part = _part(pool.score_points(rows), pool.RATING_SHIFT)
    assert part.score == pytest.approx(100.0)
    assert part.value["direction"] == "down"


# ---------------------------------------------------------------- 缺数据怎么处理


def test_missing_reviews_lowers_confidence_not_the_price_score():
    """缺评论序列：价格项照常给分，`confidence` 掉到 0.70，而不是把这项当 0 分。

    这条与日聚合"缺口不写行"是同一条原则的两面：缺口要在置信度里体现，
    不能在数值里假装成"零"。
    """
    rows = _flat(30, "29.99", reviews=False, rating=False)
    score = pool.score_points(rows)
    assert _part(score, pool.PRICE_MOVE).status == pool.STATUS_OK
    assert score.available_weight == pytest.approx(0.60)
    assert score.rankable is True
    assert set(score.missing) == {pool.REVIEW_MOMENTUM, pool.RATING_SHIFT}


def test_three_days_of_data_is_not_rankable():
    score = pool.score_points(_flat(3))
    assert score.available_weight == 0.0
    assert score.rankable is False
    # 四项都是"没算出来"，不是"0 分"：`score is None` 才能让页面显示"未算出"。
    assert all(part.status == pool.STATUS_INSUFFICIENT for part in score.parts)
    assert all(part.score is None for part in score.parts)


def test_gap_in_the_first_half_makes_only_that_signal_missing():
    """前段只有 1 天、后段 1 天时，价格动作算不出，但其它三项照常——缺一项不影响其它。"""
    rows = [
        _row(DAY1 + timedelta(days=index), "20.00", reviews=1000 + index * 5, rating="4.5")
        for index in range(7)
    ] + [_row(DAY1 + timedelta(days=19), "20.00", reviews=1100, rating="4.5")]
    score = pool.score_points(rows)
    assert _part(score, pool.PRICE_MOVE).status == pool.STATUS_INSUFFICIENT
    assert _part(score, pool.PRICE_VOLATILITY).status == pool.STATUS_OK
    assert score.missing == (pool.PRICE_MOVE,)
    assert score.rankable is True


def test_every_ok_part_carries_evidence_ids():
    """每项分数都要能指回快照：页面"点开看来源"点开的就是这些 id。"""
    score = pool.score_points(_two_levels(30, "30.00", "27.00"))
    for part in score.parts:
        if part.status == pool.STATUS_OK:
            assert part.evidence_ids, f"{part.key} 没有证据"
            assert all(item.startswith("S") for item in part.evidence_ids)


# ---------------------------------------------------------------- 落库/排序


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


def _add_daily(session, target: CompetitorTarget, rows: list[tuple[date, str, int | None, str | None]]) -> None:
    """插日表行，同时插它引用的快照。

    `comp_daily.primary_snapshot_id` 是指向 `comp_snapshot.id` 的**外键**——造一个
    "S..." 假 id 会直接 FOREIGN KEY constraint failed。用真快照还有一个好处：
    端点返回的 `evidence_ids` 能在库里查到，而不是一串查无此行的字符串。

    快照与日表**分两次 flush**：两张表之间没有配 relationship，SQLAlchemy 的 unit of
    work 不保证"先插被引用者"，同一次 flush 会稳定地踩 FOREIGN KEY failed。生产代码
    不受影响（重算时快照早已落库），但测试里构造数据必须按真实顺序来。
    """
    now = DbClock(session).now()
    snapshots: list[CompetitorSnapshot] = []
    for day, price, reviews, rating in rows:
        snapshot = CompetitorSnapshot(
            id=ulid(),
            target_id=target.id,
            capture_date=day,
            price=Decimal(price),
            currency="USD",
            review_count=reviews,
            rating=Decimal(rating) if rating is not None else None,
            source="manual_csv",
            imported_at=now,
        )
        session.add(snapshot)
        snapshots.append(snapshot)
    session.flush()

    for snapshot, (day, price, reviews, rating) in zip(snapshots, rows, strict=True):
        session.add(
            CompetitorDaily(
                id=ulid(),
                target_id=target.id,
                day=day,
                price_p50=Decimal(price),
                price_min=Decimal(price),
                price_max=Decimal(price),
                currency="USD",
                sample_count=1,
                primary_snapshot_id=snapshot.id,
                review_count_eod=reviews,
                review_delta=None,
                rating_eod=Decimal(rating) if rating is not None else None,
                promo_flag=False,
                computed_at=now,
            )
        )
    session.flush()


def _series(start: date, days: int, price: str, *, reviews_base: int = 1000, step: int = 3) -> list:
    return [
        (start + timedelta(days=index), price, reviews_base + index * step, "4.5")
        for index in range(days)
    ]


def test_rank_orders_by_score_descending():
    with session_scope() as session:
        hot = _target(session, "B0HOT0001")
        cold = _target(session, "B0COLD001")
        _add_daily(session, hot, [(DAY1 + timedelta(days=index), "20.00" if index < 15 else "17.00", 1000 + index * 20, "4.5") for index in range(30)])
        _add_daily(session, cold, _series(DAY1, 30, "20.00"))
        result = pool.rank_pool(session, window_days=30)

    codes = [item["target_code"] for item in result["items"]]
    assert codes == ["B0HOT0001", "B0COLD001"]
    assert result["items"][0]["rank"] == 1
    assert result["items"][0]["score"] > result["items"][1]["score"]


def test_equal_scores_tie_break_by_code():
    """同分按编码排：榜单要可复现，"两只都 61.5 分谁在前"不该看数据库脸色。"""
    with session_scope() as session:
        for code in ("B0ZZZ0001", "B0AAA0001"):
            target = _target(session, code)
            _add_daily(session, target, _series(DAY1, 30, "20.00"))
        result = pool.rank_pool(session, window_days=30)

    assert [item["target_code"] for item in result["items"]] == ["B0AAA0001", "B0ZZZ0001"]


def test_limit_truncates_items_but_keeps_the_real_counts():
    with session_scope() as session:
        for code in ("B0A000001", "B0B000001", "B0C000001"):
            target = _target(session, code)
            _add_daily(session, target, _series(DAY1, 30, "20.00"))
        result = pool.rank_pool(session, window_days=30, limit=2)

    assert len(result["items"]) == 2
    # 只看到两只时，页面还要能说"共 3 只"——否则翻页与"就这么多"分不清。
    assert result["counts"]["ranked"] == 3


def test_pending_targets_are_excluded_by_default():
    """默认只排 confirmed：pending 连"是不是对手"都没确认，不该占优先级。

    注意 confirmed 那只没有日表数据，会进 `unranked`（提示去采集）——所以这里断言的是
    "pending 不出现"，而不是"两段都空"。
    """
    with session_scope() as session:
        _target(session, "B0CONF001", status="confirmed")
        pending = _target(session, "B0PEND001", status="pending")
        _add_daily(session, pending, _series(DAY1, 30, "20.00"))
        result = pool.rank_pool(session, window_days=30)

    codes = [item["target_code"] for item in result["items"] + result["unranked"]]
    assert "B0PEND001" not in codes
    assert result["counts"]["targets"] == 1
    assert [item["target_code"] for item in result["unranked"]] == ["B0CONF001"]


def test_match_status_all_includes_pending():
    with session_scope() as session:
        pending = _target(session, "B0PEND001", status="pending")
        _add_daily(session, pending, _series(DAY1, 30, "20.00"))
        result = pool.rank_pool(session, window_days=30, match_status="all")

    assert [item["target_code"] for item in result["items"]] == ["B0PEND001"]


def test_marketplace_filter():
    with session_scope() as session:
        us = _target(session, "B0US00001")
        de = _target(session, "B0DE00001", marketplace="DE")
        _add_daily(session, us, _series(DAY1, 30, "20.00"))
        _add_daily(session, de, _series(DAY1, 30, "20.00"))
        result = pool.rank_pool(session, window_days=30, marketplace="DE")

    assert [item["target_code"] for item in result["items"]] == ["B0DE00001"]


def test_empty_daily_returns_hint_instead_of_failing():
    with session_scope() as session:
        target = _target(session, "B0NODATA1")
        session.flush()
        result = pool.rank_pool(session, window_days=30)
    assert result["items"] == []
    assert "rebuild" in result["hint"]
    assert result["window"]["latest_day"] is None
    assert target.id


def test_window_end_follows_latest_day_not_today():
    """数据停在 10 月底、今天是 12-01：窗口必须落在 10 月，否则整个池子是空的。"""
    with session_scope() as session:
        target = _target(session, "B0OCT0001")
        _add_daily(session, target, _series(date(2026, 10, 1), 30, "20.00"))
        result = pool.rank_pool(session, window_days=30)

    assert result["window"]["end"] == "2026-10-30"
    assert result["window"]["start"] == "2026-10-01"
    assert len(result["items"]) == 1


def test_stale_target_is_flagged_but_not_penalized():
    """停更的竞品标 stale，分数**不扣**：采集断了是运维问题，算成"没威胁"正好反了。"""
    with session_scope() as session:
        live = _target(session, "B0LIVE001")
        stale = _target(session, "B0STALE01")
        _add_daily(session, live, _series(DAY1, 30, "20.00"))
        stale_rows = _series(DAY1, 20, "20.00")
        _add_daily(session, stale, stale_rows)
        result = pool.rank_pool(session, window_days=30)

    items = {item["target_code"]: item for item in result["items"]}
    stale_item = items["B0STALE01"]
    assert "stale" in stale_item["flags"]
    assert stale_item["stale_days"] == 10
    # 分数与"直接拿这 20 行算"完全一致 —— 证明 stale 只标不扣。
    expected = pool.score_points(
        [pool.DailyRow(day=day, price_p50=Decimal(price), snapshot_id=f"S{day}", review_count_eod=reviews, rating_eod=Decimal(rating))
         for day, price, reviews, rating in stale_rows],
        window_days=30,
    )
    assert stale_item["score"] == expected.score


def test_thin_target_goes_to_unranked_with_a_reason():
    with session_scope() as session:
        thin = _target(session, "B0THIN001")
        _add_daily(session, thin, _series(DAY1, 3, "20.00"))
        result = pool.rank_pool(session, window_days=30)

    assert result["items"] == []
    assert len(result["unranked"]) == 1
    item = result["unranked"][0]
    assert item["target_code"] == "B0THIN001"
    assert "可用权重" in item["unranked_reason"]
    assert "rank" not in item
    assert item["missing_signals"]


def test_window_and_match_status_guards():
    with session_scope() as session:
        with pytest.raises(ApiError) as short:
            pool.rank_pool(session, window_days=3)
        with pytest.raises(ApiError) as long:
            pool.rank_pool(session, window_days=5000)
        with pytest.raises(ApiError) as bad:
            pool.rank_pool(session, window_days=30, match_status="rejected")

    assert short.value.details["rule"] == "COMP-POOL-WINDOW-TOO-SHORT"
    assert long.value.details["rule"] == "COMP-POOL-WINDOW-TOO-LONG"
    assert bad.value.details["rule"] == "COMP-POOL-MATCH-INVALID"


def test_split_handles_empty_and_single_day():
    """切片函数自己要能扛住空与单点：它是唯一按日期切的地方，越界会静默算出错误的对比。"""
    assert pool._split([]) == ([], [])
    one = [_row(DAY1, "20.00")]
    assert pool._split(one) == (one, [])
    same_day = [_row(DAY1, "20.00"), _row(DAY1, "21.00")]
    early, late = pool._split(same_day)
    assert len(early) == 2
    assert late == []


def test_nonpositive_price_is_insufficient_not_a_zero_score():
    """价格 0 不该被当成"便宜"：中位价非正时这一项算不出，标 insufficient。

    聚合层已经拒绝非正价格，这里守的是"有人绕过聚合直接写日表"的情形——
    那种情况下 0 会被算成"降了 100%"，一只竞品就白拿 35 分。
    """
    mixed = [_row(DAY1 + timedelta(days=index), "0.00" if index < 15 else "20.00") for index in range(30)]
    move = _part(pool.score_points(mixed), pool.PRICE_MOVE)
    assert move.status == pool.STATUS_INSUFFICIENT
    assert move.reason == "前半段中位价非正"

    zeros = [_row(DAY1 + timedelta(days=index), "0.00") for index in range(30)]
    assert _part(pool.score_points(zeros), pool.PRICE_VOLATILITY).reason == "中位价均值为零"


def test_partial_signals_flag_when_one_signal_is_missing():
    """能排但缺一项时打 `partial-signals`：页面据此把分数显示成"仅供参考"。"""
    with session_scope() as session:
        target = _target(session, "B0PARTIAL")
        _add_daily(
            session,
            target,
            [(DAY1 + timedelta(days=index), "20.00", None, None) for index in range(30)],
        )
        result = pool.rank_pool(session, window_days=30)

    item = result["items"][0]
    assert "partial-signals" in item["flags"]
    assert "stale" not in item["flags"]
    assert item["confidence"] == pytest.approx(0.60)
    assert set(item["missing_signals"]) == {pool.REVIEW_MOMENTUM, pool.RATING_SHIFT}


def test_no_matching_target_returns_hint_instead_of_empty_page():
    """有日表但没有匹配的竞品：返回 hint 说明是筛选条件的问题，不是排序坏了。"""
    with session_scope() as session:
        pending = _target(session, "B0ONLYPEND", status="pending")
        _add_daily(session, pending, _series(DAY1, 30, "20.00"))
        result = pool.rank_pool(session, window_days=30, match_status="confirmed")

    assert result["items"] == []
    assert result["unranked"] == []
    assert "confirmed" in result["hint"]
    # 窗口仍然给出了：否则看页面的人会以为是数据停了。
    assert result["window"]["end"] == "2026-11-30"


# ---------------------------------------------------------------- 端点


def _seed_for_api(code: str = "B0APIPOOL", *, days: int = 30) -> str:
    with session_scope() as session:
        target = _target(session, code)
        _add_daily(
            session,
            target,
            [(DAY1 + timedelta(days=index), "20.00" if index < 15 else "18.00", 1000 + index * 6, "4.5") for index in range(days)],
        )
        return target.id


def test_pool_endpoint_shape(client):
    _seed_for_api()
    response = client.get("/api/v1/competitors/pool")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [signal["key"] for signal in data["weights"]] == [
        pool.PRICE_MOVE,
        pool.REVIEW_MOMENTUM,
        pool.PRICE_VOLATILITY,
        pool.RATING_SHIFT,
    ]
    # 权重表要带 "为什么是这个权重"：运营看到 0.35 时唯一会问的就是这句。
    assert all(signal["why"] for signal in data["weights"])
    item = data["items"][0]
    assert item["rank"] == 1
    assert item["confidence"] == pytest.approx(1.0)
    parts = {part["key"]: part for part in item["parts"]}
    assert parts[pool.PRICE_MOVE]["value"]["direction"] == "down"
    assert parts[pool.PRICE_MOVE]["evidence_ids"]
    # 四项贡献之和 == 总分（两位小数内）：页面上的拆解必须能加得回来。
    assert sum(part["contribution"] for part in item["parts"]) == pytest.approx(item["score"], abs=0.02)


def test_pool_endpoint_is_read_only(client):
    """GET 不许写审计：写了两件事都会坏——"刷新就等于一次操作"，
    以及审计表被只读页面灌满。"""
    _seed_for_api("B0READONLY")
    with session_scope() as session:
        before = len(
            session.scalars(select(ActionLog).where(ActionLog.decision.like("competitor_%"))).all()
        )
    client.get("/api/v1/competitors/pool")
    client.get("/api/v1/competitors/pool", params={"window": 60})
    with session_scope() as session:
        after = len(
            session.scalars(select(ActionLog).where(ActionLog.decision.like("competitor_%"))).all()
        )
    assert before == after


def test_pool_endpoint_rejects_short_window(client):
    response = client.get("/api/v1/competitors/pool", params={"window": 3})
    assert response.status_code == 422
    assert response.json()["error"]["details"]["rule"] == "COMP-POOL-WINDOW-TOO-SHORT"


def test_pool_endpoint_permissions(client, as_role):
    _seed_for_api("B0PERM001")

    as_role("exec")  # 管理层：只读竞品，能看池
    assert client.get("/api/v1/competitors/pool").status_code == 200

    as_role("fin_analyst")  # 财务：没有 competitor:read
    assert client.get("/api/v1/competitors/pool").status_code == 403
