"""P1b-2：采集作业层（三张表 + 进程内 tick + 断点续采）。

这组用例守的是四件**会在真实部署里立刻出事**的事，不是"跑通了"：

1. **重跑不重复写。** 断点续采若失效，第二天的报价会被写成两条，报告的分母开始漂移，
   而页面上看不出任何异常（数字只是慢慢变大）。
2. **一只失败不拖累整轮。** 第 2 只被限速时，第 1 只刚抓到的 30 天必须留下。
   合成一个事务的话，一次 429 就毁掉一整轮，而面板只显示一条失败。
3. **采集器不合法时整轮判死，而不是空跑。** 默认部署只有 `manual_csv`，
   它需要上传文件，不可能定时跑——这时必须红，不能每天显示"成功 0 只"。
4. **预算覆盖整个窗口。** 数据源只支持"最近 N 天"，缺第 1 天也得请求 30 天。
   按缺失天数给预算会把最早那几天截掉，于是"缺的永远是那几天"，而每轮都报"已是最新"。

采集器全部用离线假适配器：这层测的是作业编排，不是 HTTP。真实适配器由
`test_competitor_collector_keepa.py` 用真响应夹具覆盖。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from core.clock import DbClock
from core.competitors.collect import jobs, registry
from core.competitors.collect.base import (
    COLLECTOR_OK,
    CollectorHealth,
    CollectRequest,
    CollectResult,
    RawCapture,
)
from core.config import get_settings, override_settings
from core.db.models import (
    ActionLog,
    CompetitorCollectJob,
    CompetitorCollectRun,
    CompetitorSnapshot,
    CompetitorTarget,
)
from core.db.session import session_scope
from core.errors import collect_rate_limited
from core.ids import ulid

CONFIRMED_A = "B0JOBA0001"
CONFIRMED_B = "B0JOBB0002"
PENDING = "B0JOBP0003"
REJECTED = "B0JOBR0004"


class FakeCollector:
    """离线假适配器：规划式行为，用来把作业层逼到各条分支上。

    刻意做成类级 `plan`：`registry.build(name)` 不带参数构造，实例级注入传不进去
    （这也是真实适配器的形状——凭据从配置读，不从调用方传）。
    """

    name = "fake"
    requires_network = False
    plan: dict[str, Any] = {}
    calls: list[CollectRequest] = []

    def probe(self) -> CollectorHealth:
        return CollectorHealth(name=self.name, status=COLLECTOR_OK, detail="测试替身")

    def collect(self, request: CollectRequest) -> CollectResult:
        FakeCollector.calls.append(request)
        if request.target_code in set(self.plan.get("fail_codes") or ()):
            raise collect_rate_limited(self.name, retry_after_ms=60000)
        skip = int(self.plan.get("skip") or 0)
        day = request.window_start
        captures: list[RawCapture] = []
        while day <= request.window_end:
            captures.append(
                RawCapture(
                    capture_date=day,
                    captured_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC),
                    price=Decimal("19.99"),
                    currency="USD",
                    review_count=100,
                )
            )
            day += timedelta(days=1)
        if skip:
            # 丢掉最早的 N 天并自报不完整：真实数据源在历史不够时就是这个形状。
            captures = captures[skip:]
        if request.target_code in set(self.plan.get("duplicate_codes") or ()) and len(captures) >= 2:
            # 同一天返回两条：数据源真的会这么干（同日两次变价被拆成两行）。
            # 端口不去重（去重是落库层的职责），所以它会一路走到唯一索引上。
            captures[1] = replace(captures[1], capture_date=captures[0].capture_date)
        partial = bool(self.plan.get("partial")) or bool(skip)
        return CollectResult(
            source=self.name,
            captures=tuple(captures),
            # 契约要求 partial=True 必须带 warning（"缺了什么"不能靠调用方猜），
            # 假适配器也照这个规矩来，否则它会先被端口拦住、测不到作业层。
            warnings=("数据源历史不足，最早几天缺失",) if partial else (),
            partial=partial,
        )


@pytest.fixture(autouse=True)
def _test_db(client):
    """所有用例先让 session 级的 `client` 把测试库建出来。

    纯逻辑用例（到期判定、缺失计算）也要：`session_scope()` 只连库、**不建表**，
    单独跑这个文件时库恰好是上一个进程留下的，看不出问题；与其它文件一起跑时
    库刚被清掉，就会报 `no such table: mock_clock`——那是环境，不是逻辑。
    """
    return client


@pytest.fixture()
def fake(monkeypatch):
    """挂上假采集器并把它设为唯一启用的采集器。"""
    base = get_settings()
    monkeypatch.setitem(registry.COLLECTORS, "fake", FakeCollector)
    override_settings(replace(base, competitor_collectors=("fake",)))
    FakeCollector.plan = {}
    FakeCollector.calls = []
    try:
        yield FakeCollector
    finally:
        override_settings(base)


def _seed_targets(session, specs: list[tuple[str, str]]) -> None:
    now = DbClock(session).now()
    for code, status in specs:
        session.add(
            CompetitorTarget(
                id=ulid(),
                target_code=code,
                marketplace="US",
                store_name="",
                title="",
                # confirmed 才带 own_sku：这是 P0 的语义（确认绑定时必须指认自家 SKU），
                # 造数据时也照它来，免得造出一批库里不可能存在的行。
                own_sku="SKU-A" if status == "confirmed" else None,
                match_status=status,
                created_at=now,
                updated_at=now,
            )
        )
    session.flush()


def _job(
    session,
    *,
    codes: tuple[str, ...] = (),
    window_days: int = 3,
    interval_hours: int = 24,
    collector: str = "fake",
    active: bool = True,
    job_no: str | None = None,
    last_run_at: datetime | None = None,
    last_status: str = "",
) -> CompetitorCollectJob:
    now = DbClock(session).now()
    row = CompetitorCollectJob(
        id=ulid(),
        # 默认编号带随机后缀：`job_no` 有唯一约束，写死会让"库没清干净"表现为
        # 一条与业务无关的 IntegrityError，让人以为是逻辑错了。
        job_no=job_no or f"CJB-T-{ulid()[:12]}",
        name="测试作业",
        target_codes=list(codes),
        window_days=window_days,
        interval_hours=interval_hours,
        collector=collector,
        active=active,
        last_run_at=last_run_at,
        last_status=last_status,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _snapshots(session, code: str | None = None) -> list[CompetitorSnapshot]:
    stmt = select(CompetitorSnapshot)
    if code:
        target = session.scalars(
            select(CompetitorTarget).where(CompetitorTarget.target_code == code)
        ).one()
        stmt = stmt.where(CompetitorSnapshot.target_id == target.id)
    return list(session.scalars(stmt).all())


def _items(session, summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    run = session.scalars(
        select(CompetitorCollectRun).where(CompetitorCollectRun.run_no == summary["run_no"])
    ).one()
    return {item["target_code"]: item for item in jobs.list_items(session, run)}


# ---------------------------------------------------------------------------
# 纯逻辑：到期判定与缺失计算
# ---------------------------------------------------------------------------


def test_missing_dates_are_sorted_and_exclude_existing():
    start = datetime(2026, 12, 1).date()
    end = start + timedelta(days=4)
    existing = {start + timedelta(days=1), start + timedelta(days=3)}
    missing = jobs.missing_dates(existing, start, end)
    assert missing == [start, start + timedelta(days=2), start + timedelta(days=4)]
    # 升序不是美观问题：请求窗口的起点取 missing[0]，乱序会让窗口起点漂到中间去。
    assert missing == sorted(missing)


def test_interval_never_becomes_zero():
    """`interval_hours=0` 会让下次运行时间永远在过去，于是每个 tick 都跑一遍把配额打空。"""
    with session_scope() as session:
        job = _job(session, interval_hours=0)
        assert jobs.interval_of(job) == 1
        verdict = jobs.is_due(job, DbClock(session).now())
    assert verdict.due is False
    assert "未到期" in verdict.reason


def test_due_job_reports_reason_when_inactive_or_running():
    with session_scope() as session:
        now = DbClock(session).now()
        idle = _job(session, job_no="CJB-TEST-0002", active=False)
        busy = _job(session, job_no="CJB-TEST-0003")
        assert not jobs.is_due(idle, now).due
        assert "停用" in jobs.is_due(idle, now).reason
        assert "还没结束" in jobs.is_due(busy, now, running=True).reason


def test_due_jobs_orders_by_last_run():
    """最久没跑的排前面：按编号排会让后建的作业在"每轮只跑 5 个"下长期饿死。"""
    with session_scope() as session:
        now = DbClock(session).now()
        _job(session, job_no="CJB-TEST-0010", last_run_at=now - timedelta(hours=1))
        _job(session, job_no="CJB-TEST-0011", last_run_at=now - timedelta(days=3))
        _job(session, job_no="CJB-TEST-0012", last_run_at=now - timedelta(days=1))
        order = [item.job.job_no for item in jobs.due_jobs(session, now)]
    # 0010 一小时前刚跑过（间隔 24 小时），不到期；其余两个按"最久没跑"排序。
    assert order == ["CJB-TEST-0011", "CJB-TEST-0012"]


# ---------------------------------------------------------------------------
# 断点续采
# ---------------------------------------------------------------------------


def test_first_run_fills_the_window_and_signs_the_source(client, reset, fake):
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed"), (CONFIRMED_B, "confirmed")])
        job = _job(session)
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    assert summary["status"] == "ok"
    assert summary["targets_total"] == 2
    assert summary["targets_ok"] == 2
    assert summary["snapshots_new"] == 6  # 2 只 × 3 天

    with session_scope() as session:
        rows = _snapshots(session)
        # source 记的是适配器的 name —— 这是"这批数据是谁抓的"的唯一证据。
        assert {row.source for row in rows} == {"fake"}
        assert len(rows) == 6


def test_second_run_writes_nothing(client, reset, fake):
    """验收口径：重跑只补缺的天，快照行数不变。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session)
        jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    with session_scope() as session:
        job = session.scalars(select(CompetitorCollectJob)).one()
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")
        items = _items(session, summary)
        count = len(_snapshots(session))

    assert summary["status"] == "ok"
    assert summary["snapshots_new"] == 0
    assert summary["targets_up_to_date"] == 1
    assert items[CONFIRMED_A]["status"] == "up_to_date"
    assert count == 3
    # 一天不缺就不该发请求：探活/取数都在花配额，"确认没有新东西"不需要问上游。
    assert len(fake.calls) == 1


def test_only_the_missing_day_is_written(client, reset, fake):
    """作废一天 → 下一轮只补这一天，其余不动。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session)
        jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    with session_scope() as session:
        victim = sorted(_snapshots(session), key=lambda row: row.capture_date)[0]
        victim.superseded_at = DbClock(session).now()
        victim.superseded_reason = "测试：模拟缺一天"

    with session_scope() as session:
        job = session.scalars(select(CompetitorCollectJob)).one()
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")
        items = _items(session, summary)
        active = [row for row in _snapshots(session) if row.superseded_at is None]

    assert summary["status"] == "ok"
    assert summary["snapshots_new"] == 1
    assert items[CONFIRMED_A]["missing_days"] == 1
    assert items[CONFIRMED_A]["snapshots_existing"] == 2
    # 3 天里有 1 天作废、2 天有效 → 补完仍是 3 天有效，不重复也不缺。
    assert len(active) == 3


def test_budget_covers_the_whole_window_not_just_missing(client, reset, fake):
    """钉住"按缺失天数给预算"这个会咬人的写法。

    窗口 5 天，缺第 1/3/5 天（第 2/4 天已有）→ 请求窗口是 5 天，预算必须 ≥5。
    若按缺失天数（3）给预算，真实数据源会把最早那几天截掉，于是第 1 天永远补不上。
    """
    reset("sku_a_v1")
    with session_scope() as session:
        # 用业务时钟而不是墙钟：演示能时间旅行，混用会让窗口与库里已有数据错开。
        today = DbClock(session).now().date()
        start = today - timedelta(days=4)
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session, window_days=5)
        target = session.scalars(select(CompetitorTarget)).one()
        now = DbClock(session).now()
        for offset in (1, 3):  # 已有第 2、4 天
            session.add(
                CompetitorSnapshot(
                    id=ulid(),
                    target_id=target.id,
                    capture_date=start + timedelta(days=offset),
                    price=Decimal("19.99"),
                    currency="USD",
                    source="manual_csv",
                    imported_by="tester",
                    imported_at=now,
                )
            )
        session.flush()

    with session_scope() as session:
        job = session.scalars(select(CompetitorCollectJob)).one()
        jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    request = fake.calls[-1]
    span = (request.window_end - request.window_start).days + 1
    assert span == 5
    assert request.budget >= span


# ---------------------------------------------------------------------------
# 逐目标隔离
# ---------------------------------------------------------------------------


def test_one_target_failure_does_not_block_the_others(client, reset, fake):
    """验收口径：第 2 只被限速时，第 1 只抓到的 30 天必须留下。"""
    reset("sku_a_v1")
    fake.plan = {"fail_codes": {CONFIRMED_B}}
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed"), (CONFIRMED_B, "confirmed")])
        job = _job(session)
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")
        items = _items(session, summary)
        kept = len(_snapshots(session, CONFIRMED_A))

    assert summary["status"] == "partial"
    assert summary["targets_ok"] == 1
    assert summary["targets_failed"] == 1
    assert items[CONFIRMED_B]["status"] == "failed"
    # 429 要能被人看见"等一会儿再来"，而不是一句 500。
    assert "429" in items[CONFIRMED_B]["error"]
    assert kept == 3


def test_commit_conflict_rolls_back_only_that_target(client, reset, fake):
    """目标内部整批 + 目标之间隔离：一只撞键回滚，另一只的成果必须还在。

    `service.commit_snapshots` 是"撞键整批拒绝"，所以一次 savepoint 失败会把
    这只竞品当天所有行一起退掉——那正是要的（写一半会让覆盖率算出一个
    既不等于采集前也不等于采集后的数）。关键是不能连带另一只。
    """
    reset("sku_a_v1")
    fake.plan = {"duplicate_codes": {CONFIRMED_A}}
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed"), (CONFIRMED_B, "confirmed")])
        job = _job(session)
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")
        items = _items(session, summary)
        a_rows = len(_snapshots(session, CONFIRMED_A))
        b_rows = len(_snapshots(session, CONFIRMED_B))

    assert summary["status"] == "partial"
    assert items[CONFIRMED_A]["status"] == "failed"
    assert items[CONFIRMED_B]["status"] == "ok"
    # 撞键的这一只整批回滚（0 行），而不是写进去 2 行留 1 个洞。
    assert a_rows == 0
    assert b_rows == 3


def test_all_targets_failed_marks_the_run_failed(client, reset, fake):
    reset("sku_a_v1")
    fake.plan = {"fail_codes": {CONFIRMED_A, CONFIRMED_B}}
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed"), (CONFIRMED_B, "confirmed")])
        job = _job(session)
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    assert summary["status"] == "failed"
    assert summary["targets_failed"] == 2
    assert summary["error"]


def test_collector_reporting_incomplete_is_partial_not_ok(client, reset, fake):
    """采集器自报"历史不够"时必须传下去：否则报告会按"有数据"算覆盖率，得出假增长率。"""
    reset("sku_a_v1")
    fake.plan = {"skip": 1}
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session)
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")
        items = _items(session, summary)

    assert summary["status"] == "partial"
    assert items[CONFIRMED_A]["status"] == "partial"
    assert items[CONFIRMED_A]["missing_days"] == 3
    assert items[CONFIRMED_A]["snapshots_new"] == 2  # 缺 3 天只补到 2 天


# ---------------------------------------------------------------------------
# 名单筛选
# ---------------------------------------------------------------------------


def test_pending_and_rejected_targets_are_skipped_with_reasons(client, reset, fake):
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(
            session,
            [
                (CONFIRMED_A, "confirmed"),
                (PENDING, "pending"),
                (REJECTED, "rejected"),
            ],
        )
        job = _job(session, codes=(CONFIRMED_A, PENDING, REJECTED))
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")
        items = _items(session, summary)

    assert summary["targets_total"] == 3
    assert summary["targets_skipped"] == 2
    assert items[PENDING]["status"] == "skipped"
    assert "尚未确认" in items[PENDING]["detail"]
    assert items[REJECTED]["status"] == "skipped"
    assert "否决" in items[REJECTED]["detail"]


def test_job_pointing_only_at_unconfirmed_targets_is_not_green(client, reset, fake):
    """全跳过不能显示成成功：否则"作业指向了一批 pending 竞品"永远发现不了。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(PENDING, "pending")])
        job = _job(session, codes=(PENDING,))
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    assert summary["status"] == "partial"
    assert summary["targets_skipped"] == 1
    assert summary["error"]


def test_empty_job_fails_instead_of_succeeding_silently(client, reset, fake):
    """采集器合法、但作业范围内一只竞品都没有：这是配置没做完，必须红一次。"""
    reset("sku_a_v1")
    with session_scope() as session:
        job = _job(session, collector="")
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    assert summary["status"] == "failed"
    assert "没有可采集的竞品" in summary["error"]


# ---------------------------------------------------------------------------
# 采集器解析：不合法就在第一轮红掉
# ---------------------------------------------------------------------------


def test_manual_csv_cannot_be_scheduled(client, reset):
    """默认部署只开 manual_csv。它要上传文件，定时作业不可能喂给它——必须报清楚，
    而不是每天"成功 0 只"让人以为采集在正常工作。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session, collector="")
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    assert summary["status"] == "failed"
    assert "COMP-COLLECT-NOT-SCHEDULABLE" in summary["error"]
    assert "keepa_api" in summary["error"]


def test_named_but_disabled_collector_is_rejected(client, reset):
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session, collector="keepa_api")
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    assert summary["status"] == "failed"
    assert "COMP-COLLECT-DISABLED" in summary["error"]


def test_explicitly_named_manual_csv_is_rejected(client, reset):
    """点名写 `manual_csv` 与"留空回落到 manual_csv"是同一种错，报错文案也一样：
    区别只在配置写法，处置动作都是"换一个能自己取数的采集器"。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session, collector="manual_csv")
        summary = jobs.run_job(session, DbClock(session), get_settings(), job, actor="tester")

    assert summary["status"] == "failed"
    assert "COMP-COLLECT-NOT-SCHEDULABLE" in summary["error"]
    assert "需要外部输入" in summary["error"]


# ---------------------------------------------------------------------------
# 一轮调度：到期认领与逐作业隔离
# ---------------------------------------------------------------------------


def test_run_due_claims_only_the_due_job(client, reset, fake):
    """tick 的入口。未到期的不认领——否则"每 10 分钟检查一次"会变成"每 10 分钟抓一次"。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        now = DbClock(session).now()
        _job(session, job_no="CJB-DUE-0001", last_run_at=now - timedelta(days=2))
        _job(session, job_no="CJB-DUE-0002", last_run_at=now - timedelta(minutes=5))

    with session_scope() as session:
        result = jobs.run_due(session, DbClock(session), get_settings(), actor="tester")

    assert result["candidates"] == 1
    assert result["attempted"] == 1
    assert result["ok"] == 1
    assert result["snapshots_new"] == 3
    assert [item["job"] for item in result["items"]] == ["CJB-DUE-0001"]


def test_run_due_keeps_going_when_one_job_explodes(client, reset, fake, monkeypatch):
    """一个作业炸了不能打断整轮：调度线程上抛出去只会变成一行 warning，
    而后面那几个作业这一轮就白等了。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        now = DbClock(session).now()
        _job(session, job_no="CJB-BOOM-0001", last_run_at=now - timedelta(days=2))
        _job(session, job_no="CJB-BOOM-0002", last_run_at=now - timedelta(days=3))

    original = jobs.run_job

    def explode(session, clock, settings, job, **kwargs):
        if job.job_no == "CJB-BOOM-0001":
            raise RuntimeError("模拟一个把 session 弄脏的实现错误")
        return original(session, clock, settings, job, **kwargs)

    monkeypatch.setattr(jobs, "run_job", explode)
    with session_scope() as session:
        result = jobs.run_due(session, DbClock(session), get_settings(), actor="tester")

    assert result["attempted"] == 2
    assert result["failed"] == 1
    assert result["ok"] == 1
    boom = next(item for item in result["items"] if item["job"] == "CJB-BOOM-0001")
    assert "RuntimeError" in boom["reason"]


# ---------------------------------------------------------------------------
# 卡死回收
# ---------------------------------------------------------------------------


def test_reap_stuck_marks_orphan_runs_failed(client, reset):
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
        job = _job(session, last_status="running")
        clock = DbClock(session)
        now = clock.now()
        session.add_all(
            [
                CompetitorCollectRun(
                    id="01COLLECTSTUCK0000000001",
                    run_no="CCO-STUCK-0001",
                    job_id=job.id,
                    trigger="scheduled",
                    status="running",
                    started_at=now - timedelta(hours=2),
                ),
                CompetitorCollectRun(
                    id="01COLLECTFRESH0000000001",
                    run_no="CCO-FRESH-0001",
                    job_id=job.id,
                    trigger="scheduled",
                    status="running",
                    started_at=now,
                ),
            ]
        )
        session.flush()
        result = jobs.reap_stuck(session, clock)

    assert result["runs"] == 1
    with session_scope() as session:
        old = session.scalars(
            select(CompetitorCollectRun).where(CompetitorCollectRun.run_no == "CCO-STUCK-0001")
        ).one()
        fresh = session.scalars(
            select(CompetitorCollectRun).where(CompetitorCollectRun.run_no == "CCO-FRESH-0001")
        ).one()
        job = session.scalars(select(CompetitorCollectJob)).one()
    # 旧的判死并写明原因；新的还在跑（可能是另一个进程），不能动。
    assert old.status == "failed"
    assert "中断" in old.error
    assert fresh.status == "running"
    assert job.last_status == "failed"


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


def test_collect_job_endpoints_round_trip(client, reset, fake):
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])

    created = client.post(
        "/api/v1/competitors/collect-jobs",
        json={"name": "每日补数", "window_days": 3, "interval_hours": 6},
    )
    assert created.status_code == 200, created.text
    job = created.json()["data"]
    assert job["job_no"].startswith("CJB-")
    assert job["target_codes"] == []  # 空 = 全部已确认
    assert job["next_run_at"]  # 刚建完还没跑，到期时间按创建时间算

    listed = client.get("/api/v1/competitors/collect-jobs")
    assert listed.status_code == 200
    assert [row["job_no"] for row in listed.json()["data"]["items"]] == [job["job_no"]]

    patched = client.patch(
        f"/api/v1/competitors/collect-jobs/{job['id']}", json={"interval_hours": 12}
    )
    assert patched.status_code == 200, patched.text
    # 只传了 interval_hours：window_days 不能被重置成默认 30。
    assert patched.json()["data"]["interval_hours"] == 12
    assert patched.json()["data"]["window_days"] == 3

    ran = client.post(f"/api/v1/competitors/collect-jobs/{job['id']}/run")
    assert ran.status_code == 200, ran.text
    summary = ran.json()["data"]
    assert summary["status"] == "ok"
    assert summary["snapshots_new"] == 3

    runs = client.get(f"/api/v1/competitors/collect-jobs/{job['id']}/runs")
    assert runs.status_code == 200
    assert runs.json()["data"]["items"][0]["run_no"] == summary["run_no"]

    detail = client.get(f"/api/v1/competitors/collect-runs/{summary['run_no']}")
    assert detail.status_code == 200, detail.text
    items = detail.json()["data"]["items"]
    assert items[0]["target_code"] == CONFIRMED_A
    assert items[0]["snapshots_new"] == 3


def test_run_endpoint_refuses_while_another_run_is_in_flight(client, reset, fake):
    """两轮并行写同一批快照，唯一索引会让其中一轮整只竞品失败，
    而那个失败看起来像"数据源出问题"——所以入口就挡住。"""
    reset("sku_a_v1")
    with session_scope() as session:
        job = _job(session)
        session.add(
            CompetitorCollectRun(
                id=ulid(),
                run_no="CCO-LIVE-0001",
                job_id=job.id,
                trigger="manual",
                status="running",
                started_at=DbClock(session).now(),
            )
        )
        session.flush()
        job_id = job.id

    response = client.post(f"/api/v1/competitors/collect-jobs/{job_id}/run")
    assert response.status_code == 409
    assert "还没结束" in response.json()["error"]["message"]


def test_collectors_endpoint_lists_unconfigured_ones(client, reset):
    """未启用的也要列出来："有能力但没开"与"没这个能力"是两种结论。"""
    reset("sku_a_v1")
    response = client.get("/api/v1/competitors/collectors")
    assert response.status_code == 200, response.text
    items = {row["name"]: row for row in response.json()["data"]["items"]}
    assert items["manual_csv"]["usable"] is True
    assert items["keepa_api"]["status"] == "unconfigured"
    assert "COMPETITOR_COLLECTORS" in items["keepa_api"]["detail"]


def test_run_writes_an_audit_entry(client, reset, fake):
    """定时跑与人点的跑记同一个 decision，只靠 trigger 区分——否则审计页按作业
    筛选时两种触发各占一半，谁也看不全。"""
    reset("sku_a_v1")
    with session_scope() as session:
        _seed_targets(session, [(CONFIRMED_A, "confirmed")])
    created = client.post("/api/v1/competitors/collect-jobs", json={"window_days": 3})
    job_id = created.json()["data"]["id"]
    client.post(f"/api/v1/competitors/collect-jobs/{job_id}/run")

    with session_scope() as session:
        decisions = {row.decision for row in session.scalars(select(ActionLog)).all()}
    assert "competitor_collect_job_created" in decisions
    assert "competitor_collect_run" in decisions
