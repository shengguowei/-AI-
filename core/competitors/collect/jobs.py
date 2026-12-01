"""采集作业：谁到期、跑一轮、断点续采、卡死回收。

与 `core/stores/schedule.py` 同构（那里已经被生产验证过一遍），但有三处**故意不同**，
每一处都是竞品采集特有的：

1. **断点续采靠唯一索引，不靠状态机。** 跑之前先查窗口内已有哪几天，只补缺的。
   `comp_snapshot` 的 `(target_id, capture_date) WHERE superseded_at IS NULL` 是天然
   的幂等锁：即使两次运行重叠，第二次写同一天也会被库拒绝。所以这里不需要
   "处理到第几步"的进度指针——那种指针一旦与实际写入不同步，就再也无法自愈。
   代价要说清：**配额不省**。数据源按"最近 N 天"取数，缺第 1 天也得请求 30 天，
   省下的只是写入与被污染的风险。
2. **逐目标提交，不整批。** `ingest.commit_rows` 是"一个文件一次提交"，因为一个文件
   表达一份意图；作业是每只竞品一次外部调用，天然独立。第 2 只被限速时把第 1 只
   已经抓到的 30 天一起回滚，等于一次限速毁掉一整轮。所以这里每只竞品一个
   savepoint——**目标之间隔离，目标内部仍然整批**（一只竞品的一天都不许写一半）。
3. **默认关闭。** `STORE_AUTO_SYNC` 默认开，因为同步的是自家数据；采集是打别人的接口、
   花配额、承担合规风险，默认值必须是"不跑"。

与调度线程的分工同店铺：这里只产出"跑完了、结论是这样"，审计由 apps 层的
`on_run` 回调写（core 不能 import apps）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.competitors import daily, service
from core.competitors.collect import registry
from core.competitors.collect.base import MAX_BUDGET, CollectRequest
from core.competitors.collect.ingest import capture_to_row
from core.config import Settings
from core.db.models import (
    CompetitorCollectJob,
    CompetitorCollectRun,
    CompetitorCollectRunItem,
    CompetitorSnapshot,
    CompetitorTarget,
)
from core.db.sequence import next_code
from core.errors import ApiError, error_text, rule_violation
from core.ids import ulid

log = logging.getLogger("wh.competitor_collect")

# 一轮最多跑几个作业。作业数量是人手工建的，正常只有一两个；给 5 是防"某人写了
# 二十个作业"把一次 tick 拖成十分钟，剩下的下一轮接着跑。
BATCH_LIMIT = 5

# 判定"卡住"的阈值。比店铺同步（15 分钟）宽一倍：一只竞品要发一次外部请求，
# 慢接口叠上几十只目标，十分钟是正常量级，误杀正在跑的作业比晚一点回收更糟。
STUCK_MINUTES = 30

# 窗口上限。端口的一次预算上限就是 2000 条，窗口再大必然被截断，而"截断"的表现是
# 最早那几天永远补不上——所以在这里就把它挡住，而不是让它每天静默少补几天。
MAX_WINDOW_DAYS = MAX_BUDGET


@dataclass(frozen=True)
class DueJob:
    """一个作业的到期判定。`reason` 为空才代表该跑了。"""

    job: CompetitorCollectJob
    due: bool
    reason: str
    next_at: datetime | None


def _aware(value: datetime | None, tz) -> datetime | None:
    """库里取出来的时间可能没有时区（SQLite 不存 tz），统一补上再比较。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=tz)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def interval_of(job: CompetitorCollectJob) -> int:
    """作业间隔（小时）。配 0 或负数按 1 小时算——"每 0 小时一次"会让
    `next_at` 永远在过去，于是每个 tick 都跑一遍，把配额打空。

    注意不能用 `job.interval_hours or 24`：0 是 falsy，会被悄悄改成 24 小时，
    而"我明明配了 0（想关掉）"这个意图就再也看不出来了。
    """
    hours = int(job.interval_hours) if job.interval_hours is not None else 24
    return max(hours, 1)


def is_due(job: CompetitorCollectJob, now: datetime, *, running: bool = False) -> DueJob:
    """到期判定。**每一种"不跑"都要给出理由**，否则排障只能靠猜。"""
    if not job.active:
        return DueJob(job, False, "作业已停用", None)
    if running:
        return DueJob(job, False, "上一次运行还没结束", None)

    hours = interval_of(job)
    base = _aware(job.last_run_at, now.tzinfo) or _aware(job.created_at, now.tzinfo) or now
    next_at = base + timedelta(hours=hours)
    if now < next_at:
        return DueJob(job, False, f"未到期（{hours} 小时一次）", next_at)
    return DueJob(job, True, "", next_at)


def running_job_ids(session: Session, now: datetime) -> set[str]:
    """还在跑的作业。超过 `STUCK_MINUTES` 的 `running` 不算——那是进程被杀留下的
    尸体，交给 `reap_stuck` 处理，不能让它永久占位把作业卡死。"""
    cutoff = now - timedelta(minutes=STUCK_MINUTES)
    rows = session.execute(
        select(CompetitorCollectRun.job_id, CompetitorCollectRun.started_at).where(
            CompetitorCollectRun.status == "running"
        )
    ).all()
    alive: set[str] = set()
    for job_id, started in rows:
        began = _aware(started, now.tzinfo)
        if began is not None and began > cutoff:
            alive.add(job_id)
    return alive


def due_jobs(session: Session, now: datetime) -> list[DueJob]:
    """当前到期的作业，**最久没跑的排前面**。

    排序不按 `job_no`：编号顺序会让后建的作业永远排在最后，而"每轮只跑 5 个"
    意味着它会长期饿死。
    """
    running = running_job_ids(session, now)
    jobs = session.scalars(
        select(CompetitorCollectJob).where(CompetitorCollectJob.active.is_(True))
    ).all()
    items = [is_due(job, now, running=job.id in running) for job in jobs]
    due = [item for item in items if item.due]
    due.sort(
        key=lambda item: _aware(item.job.last_run_at, now.tzinfo)
        or datetime.min.replace(tzinfo=now.tzinfo)
    )
    return due


def targets_of(session: Session, job: CompetitorCollectJob) -> list[CompetitorTarget]:
    """这个作业要抓哪些竞品。

    空 `target_codes` = 全部已确认的竞品。这条默认规则的理由：`confirmed` 是
    "人看过、认定是对手"，只有它该花配额；`pending` 可能是一批误抄的编码，
    自动抓等于让错误编码进入报告分母（P0 立过的规矩，这里不破）。

    指定了编码的作业会把拒绝/待确认的目标也**取出来**，由调用方记一条"跳过"：
    静默略过会让人以为"作业配了但它不干活"，而页面上一只都看不见。
    """
    codes = [str(code).strip() for code in (job.target_codes or []) if str(code).strip()]
    stmt = select(CompetitorTarget)
    if codes:
        stmt = stmt.where(CompetitorTarget.target_code.in_(codes))
    else:
        stmt = stmt.where(CompetitorTarget.match_status == "confirmed")
    stmt = stmt.order_by(CompetitorTarget.target_code, CompetitorTarget.marketplace)
    return list(session.scalars(stmt).all())


def existing_dates(
    session: Session, target_ids: list[str], start: date, end: date
) -> dict[str, set[date]]:
    """窗口内每只竞品已经有哪些天。只算未作废的——作废的那天必须能重采。"""
    if not target_ids:
        return {}
    rows = session.execute(
        select(CompetitorSnapshot.target_id, CompetitorSnapshot.capture_date).where(
            CompetitorSnapshot.target_id.in_(target_ids),
            CompetitorSnapshot.capture_date >= start,
            CompetitorSnapshot.capture_date <= end,
            CompetitorSnapshot.superseded_at.is_(None),
        )
    ).all()
    out: dict[str, set[date]] = {}
    for target_id, day in rows:
        out.setdefault(target_id, set()).add(day)
    return out


def missing_dates(existing: set[date], start: date, end: date) -> list[date]:
    """窗口内缺哪几天，**升序**。升序是为了让"最早缺的那天"就是请求的窗口起点。"""
    days: list[date] = []
    cursor = start
    while cursor <= end:
        if cursor not in existing:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _resolve_collector(job: CompetitorCollectJob, settings: Settings) -> str:
    """这个作业该用哪个采集器。**这里是"能不能定时跑"的唯一判定点。**

    没配 `job.collector` 时，从启用的适配器里挑第一个"不需要外部输入"的。
    默认部署只开了 `manual_csv`，于是这里会报错而不是空跑——这正是要的结论：
    没接第三方源时，定时采集本来就不成立，应该在第一次运行就红，而不是每天
    假装跑一遍、面板上一片"成功 0 只"。
    """
    if job.collector:
        name = job.collector
        cls = registry.COLLECTORS.get(name)
        if cls is None or not registry.enabled(name):
            raise rule_violation(
                f"作业指定的采集器 {name} 未注册或未启用",
                rule="COMP-COLLECT-DISABLED",
                collector=name,
                configured=list(settings.competitor_collectors),
            )
        if getattr(cls, "needs_input", False):
            raise rule_violation(
                f"采集器 {name} 需要外部输入（文件/表格），不能用于定时作业",
                rule="COMP-COLLECT-NOT-SCHEDULABLE",
                collector=name,
            )
        return name

    for name in settings.competitor_collectors:
        cls = registry.COLLECTORS.get(name)
        if cls is not None and not getattr(cls, "needs_input", False):
            return name
    raise rule_violation(
        "当前部署没有可用于定时作业的采集器：manual_csv 需要上传文件，无法自行取数。"
        "把 keepa_api 加进 COMPETITOR_COLLECTORS，或在作业里指定采集器。",
        rule="COMP-COLLECT-NOT-SCHEDULABLE",
        configured=list(settings.competitor_collectors),
    )


def _window(job: CompetitorCollectJob, today: date) -> tuple[date, date]:
    """本次要覆盖的窗口。`window_days=30` → 含今天在内的 30 天。"""
    days = min(max(int(job.window_days or 30), 1), MAX_WINDOW_DAYS)
    return today - timedelta(days=days - 1), today


def _item(
    run_id: str,
    target: CompetitorTarget,
    status: str,
    *,
    window: tuple[date, date] | None = None,
    missing: int = 0,
    detail: str | None = None,
    error: str | None = None,
) -> CompetitorCollectRunItem:
    return CompetitorCollectRunItem(
        id=ulid(),
        run_id=run_id,
        target_code=target.target_code,
        marketplace=target.marketplace,
        status=status,
        window_start=window[0] if window else None,
        window_end=window[1] if window else None,
        missing_days=missing,
        captures_in=0,
        snapshots_new=0,
        snapshots_existing=0,
        detail=detail[:300] if detail else None,
        error=error[:300] if error else None,
    )


def _collect_target(
    session: Session,
    clock: DbClock,
    collector_name: str,
    target: CompetitorTarget,
    missing: list[date],
    window: tuple[date, date],
    *,
    run_id: str,
    actor: str,
    job_no: str,
) -> CompetitorCollectRunItem:
    """抓一只竞品并落库，返回结论行。

    **预算按窗口天数给，不按缺失天数给**——这是个会咬人的细节：数据源只支持
    "最近 N 天"，请求的是 `最早缺失日→今天` 整整一段，其中已经有的天会被过滤掉。
    若按缺失天数给预算，采集器会把最早那几天截掉，于是"缺的永远是那几天"，
    每次运行都报"已是最新"，而那几天一条也补不上。
    """
    span = (window[1] - missing[0]).days + 1
    request = CollectRequest(
        target_code=target.target_code,
        marketplace=target.marketplace,
        window_start=missing[0],
        window_end=window[1],
        # 幂等键跨运行稳定：同一只竞品、同一个窗口重跑必须得到同样的请求，
        # 这样上游的缓存/去重才有意义。**不要掺 run_no**——掺了每次都不同。
        idempotency_key=(
            f"job:{job_no}:{target.target_code}:{target.marketplace}:{missing[0]}:{window[1]}"
        ),
        budget=min(max(span, len(missing)), MAX_BUDGET),
    )
    result = registry.collect(registry.build(collector_name), request)

    # 采集器可能返回窗口外的天，也可能返回窗口内但已经有的天。两种都过滤：
    # 作业声明的窗口就是它的契约，多写会让"这一轮到底补了哪些天"不可复算。
    wanted = set(missing)
    fresh = [
        capture
        for capture in result.captures
        if capture.capture_date in wanted
    ]
    rows = [capture_to_row(capture, target.target_code, target.marketplace) for capture in fresh]

    created = 0
    if rows:
        # 目标内部整批：一只竞品缺的 30 天要么全写、要么全不写。
        # 写一半会让报告的覆盖率算出一个既不等于"采集前"也不等于"采集后"的数。
        with session.begin_nested():
            counts = service.commit_snapshots(
                session, clock, rows, actor=actor, source=result.source
            )
        created = int(counts.get("created", 0))

    if created >= len(missing) and not result.partial:
        status = "ok"
    else:
        # 缺了 N 天、一条也没写进去：这不是"已是最新"，是"采集器没给这几天"。
        # 混进 up_to_date 会让面板显示一片正常，而数据其实一直缺着。
        status = "partial"

    item = _item(
        run_id,
        target,
        status,
        window=(missing[0], window[1]),
        missing=len(missing),
        detail=(
            f"缺 {len(missing)} 天，补上 {created} 天"
            + (
                f"；采集器自报不完整：{'；'.join(result.warnings)[:120]}"
                if result.partial
                else ""
            )
        ),
    )
    item.captures_in = len(result.captures)
    item.snapshots_new = created
    item.snapshots_existing = max(len(result.captures) - created, 0)
    return item


def run_job(
    session: Session,
    clock: DbClock,
    settings: Settings,
    job: CompetitorCollectJob,
    *,
    trigger: str = "manual",
    actor: str = "",
    request_id: str | None = None,
    on_run: Callable[[CompetitorCollectJob, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """跑一次作业。**不抛业务异常**：失败也要留下一条运行记录。

    调度线程上没有"请求上下文"，异常冒到线程里只会被记成一行 warning，
    而真正需要看到它的是页面上的"上次运行失败"。
    """
    now = clock.now()
    window = _window(job, now.date())
    run = CompetitorCollectRun(
        id=ulid(),
        run_no=next_code(
            session, "comp.collect", prefix="CCO", middle=now.strftime("%Y%m%d"), width=4
        ),
        job_id=job.id,
        trigger=trigger,
        status="running",
        started_at=now,
        captures_in=0,
        snapshots_new=0,
        snapshots_existing=0,
        request_id=request_id,
    )
    session.add(run)
    job.last_status = "running"
    session.flush()

    items: list[CompetitorCollectRunItem] = []
    # 这一轮真正写进了新快照的目标。只有它们需要重算日表：日表是快照的纯函数，
    # 没写新行的那几只重算一遍得到的还是同一批行，白花一次全表重写。
    collected: list[CompetitorTarget] = []
    fatal: str | None = None
    try:
        collector_name = _resolve_collector(job, settings)
    except ApiError as exc:
        # 没接可定时的采集器是部署问题，不是某一轮的外部故障：整轮直接判死，
        # 且 error 里必须写清"要改哪个环境变量"，否则运维只能看到一句 501。
        fatal = error_text(exc)[:500]
        collector_name = ""

    if not fatal:
        targets = targets_of(session, job)
        existing = existing_dates(
            session, [target.id for target in targets], window[0], window[1]
        )
        for target in targets:
            if target.match_status != "confirmed":
                reason = (
                    "竞品已被否决，未采集"
                    if target.match_status == "rejected"
                    else "竞品尚未确认绑定，确认后才会采集（避免误录编码花配额）"
                )
                items.append(_item(run.id, target, "skipped", window=window, detail=reason))
                continue

            missing = missing_dates(existing.get(target.id, set()), window[0], window[1])
            if not missing:
                items.append(
                    _item(
                        run.id,
                        target,
                        "up_to_date",
                        window=window,
                        detail="窗口内一天不缺，未发请求",
                    )
                )
                continue

            try:
                item = _collect_target(
                    session,
                    clock,
                    collector_name,
                    target,
                    missing,
                    window,
                    run_id=run.id,
                    actor=actor,
                    job_no=job.job_no,
                )
            except ApiError as exc:
                # 采集器按"调用方该做什么"分类过错误，这里压成一句话：
                # 401 要补凭据、429 要等、502 要查上游，三种下一步动作全在 message 里。
                items.append(
                    _item(
                        run.id,
                        target,
                        "failed",
                        window=window,
                        missing=len(missing),
                        error=error_text(exc),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 单只竞品异常不能打断整轮
                items.append(
                    _item(
                        run.id,
                        target,
                        "failed",
                        window=window,
                        missing=len(missing),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
            else:
                items.append(item)
                if item.snapshots_new:
                    collected.append(target)

    for item in items:
        session.add(item)
    session.flush()

    _finish(session, clock, job, run, items, fatal=fatal)
    if collected:
        # 写完快照顺手重算这几只的日表：日表是派生的，谁来算都一样，
        # 但如果等下一个 tick，页面上会出现"快照有了、曲线没动"的十分钟。
        _refresh_daily(session, clock, collected)
    if run.snapshots_new:
        log.info(
            "采集作业 %s：%s 只目标，新增 %s 天快照，已有 %s 天被跳过",
            job.job_no,
            run.targets_total,
            run.snapshots_new,
            run.snapshots_existing,
        )

    payload = serialize_run(run)
    if on_run is not None:
        on_run(job, payload)
    return payload


def _refresh_daily(
    session: Session, clock: DbClock, targets: list[CompetitorTarget]
) -> None:
    """重算这几只竞品的日表。**失败只记日志，不抛。**

    此刻快照已经落库，采集本身是成功的；日表是派生数据，随时能靠
    `POST /competitors/daily/rebuild` 重算。把重算失败算进"采集失败"，
    会让人以为数据没抓到，然后去重跑一次采集——那才是真的浪费配额。
    """
    try:
        result = daily.rebuild_targets(session, clock, targets)
    except Exception as exc:  # noqa: BLE001 - 派生数据失败不能回滚已落库的快照
        log.warning("日聚合失败（快照已落库，可用 /competitors/daily/rebuild 重算）：%s", exc)
        return
    for failure in result["failed"]:
        log.warning(
            "日聚合失败（%s）：%s", failure["target_code"], failure["error"]
        )


def _finish(
    session: Session,
    clock: DbClock,
    job: CompetitorCollectJob,
    run: CompetitorCollectRun,
    items: list[CompetitorCollectRunItem],
    *,
    fatal: str | None,
) -> None:
    run.targets_total = len(items)
    run.targets_ok = sum(1 for item in items if item.status == "ok")
    run.targets_partial = sum(1 for item in items if item.status == "partial")
    run.targets_up_to_date = sum(1 for item in items if item.status == "up_to_date")
    run.targets_skipped = sum(1 for item in items if item.status == "skipped")
    run.targets_failed = sum(1 for item in items if item.status == "failed")
    run.captures_in = sum(item.captures_in for item in items)
    run.snapshots_new = sum(item.snapshots_new for item in items)
    run.snapshots_existing = sum(item.snapshots_existing for item in items)
    run.finished_at = clock.now()

    first_error = next((item.error for item in items if item.error), None)
    if fatal:
        run.status = "failed"
        run.error = fatal[:500]
    elif run.targets_total == 0:
        # 空作业不算成功：定时任务每天跑一次、每天什么都不抓，是配置没做完，
        # 页面上必须红一次，而不是一片绿色让人以为采集在正常工作。
        run.status = "failed"
        run.error = "作业范围内没有可采集的竞品（未指定 target_codes 时只看已确认的竞品）"
    elif run.targets_failed == run.targets_total:
        run.status = "failed"
        run.error = (first_error or "全部目标采集失败")[:500]
    elif run.targets_failed or run.targets_partial:
        run.status = "partial"
        run.error = (first_error or "")[:500] or None
    elif run.targets_skipped == run.targets_total:
        # 一只都没抓，但每只都有明确原因（未确认/已否决）。这不是故障，
        # 但也不该显示成"成功"——否则"作业指向了一批 pending 竞品"永远发现不了。
        run.status = "partial"
        run.error = "本轮没有采集任何竞品，原因见每条明细"
    else:
        run.status = "ok"

    job.last_run_at = run.finished_at
    job.last_status = run.status
    job.last_error = run.error[:300] if run.error else None
    job.updated_at = run.finished_at
    session.flush()


def run_due(
    session: Session,
    clock: DbClock,
    settings: Settings,
    *,
    actor: str = "scheduler",
    limit: int = BATCH_LIMIT,
    trigger: str = "scheduled",
    on_run: Callable[[CompetitorCollectJob, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """跑一轮到期作业。返回本轮摘要，不抛业务异常（与 `sync_due` 同一口径）。"""
    now = clock.now()
    due = due_jobs(session, now)
    result: dict[str, Any] = {
        "checked_at": _iso(now),
        "candidates": len(due),
        "attempted": 0,
        "ok": 0,
        "partial": 0,
        "failed": 0,
        "snapshots_new": 0,
        "items": [],
    }
    for item in due[: max(limit, 0)]:
        job = item.job
        result["attempted"] += 1
        try:
            summary = run_job(
                session, clock, settings, job, trigger=trigger, actor=actor, on_run=on_run
            )
        except Exception as exc:  # noqa: BLE001 - 一个作业异常不能打断整轮
            result["failed"] += 1
            result["items"].append(
                {
                    "job": job.job_no,
                    "name": job.name,
                    "status": "failed",
                    "reason": f"{type(exc).__name__}: {exc}"[:300],
                    "run_no": None,
                }
            )
            continue
        status = summary["status"]
        result[status if status in ("ok", "partial", "failed") else "failed"] += 1
        result["snapshots_new"] += summary["snapshots_new"]
        result["items"].append(
            {
                "job": job.job_no,
                "name": job.name,
                "status": status,
                "reason": summary["error"] or "",
                "run_no": summary["run_no"],
                "targets_total": summary["targets_total"],
                "snapshots_new": summary["snapshots_new"],
            }
        )
    session.flush()
    return result


def reap_stuck(
    session: Session, clock: DbClock, *, minutes: int = STUCK_MINUTES
) -> dict[str, Any]:
    """启动时把上次进程遗留的 `running` 判死。

    判成 `failed` 而不是悄悄改成 ok：这一轮确实没跑完，可能只写了一半目标，
    页面上必须留一句"上次没跑完"，否则下一次运行看起来像没发生过。
    """
    now = clock.now()
    cutoff = now - timedelta(minutes=minutes)
    runs = session.execute(
        select(CompetitorCollectRun).where(CompetitorCollectRun.status == "running")
    ).scalars().all()
    reaped: list[str] = []
    stuck_jobs: set[str] = set()
    for run in runs:
        started = _aware(run.started_at, now.tzinfo)
        if started is not None and started > cutoff:
            # 还在阈值内：可能是另一个进程真的在跑（多 worker），不能动它。
            continue
        run.status = "failed"
        run.error = "采集进程被中断（服务重启或超时），本次未完成"
        run.finished_at = now
        reaped.append(run.run_no)
        stuck_jobs.add(run.job_id)

    reaped_jobs: list[str] = []
    for job in session.scalars(
        select(CompetitorCollectJob).where(CompetitorCollectJob.last_status == "running")
    ).all():
        job.last_status = "failed"
        job.last_error = "上次运行没有跑完（服务重启或超时），下一轮会自动重试"[:300]
        reaped_jobs.append(job.job_no)

    session.flush()
    return {
        "runs": len(reaped),
        "jobs": len(reaped_jobs),
        "run_nos": reaped[:10],
        "job_nos": reaped_jobs[:10],
        "run_job_ids": sorted(stuck_jobs)[:10],
    }


# ---- 序列化 ----------------------------------------------------------------


def serialize_item(item: CompetitorCollectRunItem) -> dict[str, Any]:
    return {
        "target_code": item.target_code,
        "marketplace": item.marketplace,
        "status": item.status,
        "window_start": item.window_start.isoformat() if item.window_start else None,
        "window_end": item.window_end.isoformat() if item.window_end else None,
        "missing_days": item.missing_days,
        "captures_in": item.captures_in,
        "snapshots_new": item.snapshots_new,
        "snapshots_existing": item.snapshots_existing,
        "detail": item.detail,
        "error": item.error,
    }


def serialize_run(run: CompetitorCollectRun) -> dict[str, Any]:
    return {
        "run_no": run.run_no,
        "job_id": run.job_id,
        "trigger": run.trigger,
        "status": run.status,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "targets_total": run.targets_total,
        "targets_ok": run.targets_ok,
        "targets_partial": run.targets_partial,
        "targets_up_to_date": run.targets_up_to_date,
        "targets_skipped": run.targets_skipped,
        "targets_failed": run.targets_failed,
        "captures_in": run.captures_in,
        "snapshots_new": run.snapshots_new,
        "snapshots_existing": run.snapshots_existing,
        "error": run.error,
    }


def serialize_job(
    job: CompetitorCollectJob, now: datetime, *, running: bool = False
) -> dict[str, Any]:
    verdict = is_due(job, now, running=running)
    return {
        "id": job.id,
        "job_no": job.job_no,
        "name": job.name,
        "target_codes": list(job.target_codes or []),
        "window_days": job.window_days,
        "interval_hours": interval_of(job),
        "collector": job.collector or "",
        "active": job.active,
        "last_run_at": _iso(job.last_run_at),
        "last_status": job.last_status,
        "last_error": job.last_error,
        "next_run_at": _iso(verdict.next_at) if job.active else None,
        # 同一个判定函数同时喂调度与页面：两边算出的"下次何时"永远一致，
        # 不会出现"面板说还有三小时、调度却刚跑过"这种没法解释的分歧。
        "due": verdict.due,
        "not_due_reason": verdict.reason,
    }


def list_jobs(session: Session, now: datetime) -> list[dict[str, Any]]:
    running = running_job_ids(session, now)
    rows = session.scalars(
        select(CompetitorCollectJob).order_by(
            CompetitorCollectJob.created_at, CompetitorCollectJob.id
        )
    ).all()
    return [serialize_job(row, now, running=row.id in running) for row in rows]


def list_runs(
    session: Session, job: CompetitorCollectJob, *, limit: int = 20
) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(CompetitorCollectRun)
        .where(CompetitorCollectRun.job_id == job.id)
        # 时间列 + id 兜底：同一毫秒落两行时，只按时间排，PG 返回顺序不定。
        .order_by(CompetitorCollectRun.started_at.desc(), CompetitorCollectRun.id.desc())
        .limit(limit)
    ).all()
    return [serialize_run(row) for row in rows]


def list_items(session: Session, run: CompetitorCollectRun) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(CompetitorCollectRunItem)
        .where(CompetitorCollectRunItem.run_id == run.id)
        .order_by(CompetitorCollectRunItem.target_code, CompetitorCollectRunItem.id)
    ).all()
    return [serialize_item(row) for row in rows]


def job_next_code(session: Session, now: datetime) -> str:
    """作业编号。按天分段，与 `SYN-` / `CCO-` 同一套格式。"""
    return next_code(session, "comp.job", prefix="CJB", middle=now.strftime("%Y%m%d"), width=4)
