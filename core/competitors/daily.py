"""日聚合：把一天的观测折成一行 `comp_daily`，供看板画曲线、给竞品池排序。

与 `metrics.py` 的分工：指标回答"这段窗口里这只竞品怎样"，日聚合回答"每一天长什么样"。
两者的输入是同一张表，但**不能互相替代**——指标按周期算五个数，曲线需要的是逐日的点。
这里复用 `metrics.percentile` 与 `metrics.load_points`，同一个 P50 定义在两处出现
分歧是最难发现的一类错：报告说中位价 29.99、看板画出来 30.05，而两份输出都"对"。

三条口径，每条都对应一种会静默出错的情形：

1. **没观测的那天不写行。** 详见 `CompetitorDaily` 的 docstring。这比"写一行
   `sample_count=0`、价格填 NULL"更彻底：库里根本不存在价格可空的行，下游就无法
   把缺口当成 0 摊进平均值。看板的横轴由前端按日期补空点。
2. **`review_delta` 只在紧邻的前一天有观测时才给。** 中间断了三天时，"这三天涨了
   20 条"与"每天涨 20 条"是两件事，日表算不出前者，也就不该硬给一个除以三的数。
   跨缺口给 None，读的人自然会去看缺口。
3. **聚合输入是 `comp_snapshot`，不是方案里写的 `comp_sample`。** 目前唯一的观测
   来源就是日粒度快照；`comp_sample`（小时级采样）要等官方 API / RPA 接入才有写入
   路径，先建一张永远空着的表，等于对外宣称"我们支持多采样点"。所以聚合函数按
   "同一天任意多条观测"来写（`sample_count` 与 P50 都按条数算），现在输入恒为一条，
   接上 `comp_sample` 时只换输入源，这张表与聚合逻辑都不用动。

重算是**整只覆盖**（delete + insert），不做增量。理由：一只竞品一年的日表是几百行，
增量省不下什么，却要为"窗口边缘那天的 delta 依赖窗口外的前一天"这类边界写一堆特例。
派生数据每次都从头算，是这个项目里 `comp_metric` 已经验证过的做法。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.competitors import metrics
from core.competitors.metrics import SnapshotPoint
from core.db.models import CompetitorDaily, CompetitorTarget
from core.errors import ApiError, error_text, rule_violation
from core.ids import ulid

# 一次最多读多少天的曲线。看板按季度/半年看趋势，一年已经够；再长就是"导出全量"，
# 那该走报表而不是页面上的折线图。
MAX_SERIES_DAYS = 366


@dataclass(frozen=True)
class DailyPoint:
    """一天的聚合结果，不带 ORM。测试与调用方都不需要数据库就能构造它。"""

    day: date
    price_p50: Decimal
    price_min: Decimal
    price_max: Decimal
    currency: str
    sample_count: int
    snapshot_id: str
    review_count_eod: int | None = None
    review_delta: int | None = None
    rating_eod: Decimal | None = None
    promo_flag: bool = False

    @property
    def evidence(self) -> str:
        return f"snapshot:{self.snapshot_id}"


def _money(value: float) -> Decimal:
    """float → Decimal 只走字符串，不直接 `Decimal(float)`。

    `Decimal(29.99)` 会得到 29.990000000000000213…，落进 `Numeric(18,4)` 再读出来
    与原始值不等，用例里 `== Decimal("29.99")` 就会莫名其妙地红。保留 4 位小数与
    列精度一致，免得"库里存的"与"算出来的"看起来是两个数。
    """
    return Decimal(str(round(value, 4)))


def _group(points: Sequence[SnapshotPoint]) -> dict[date, list[SnapshotPoint]]:
    """按天分组，**保留传入顺序**：同日多条时，最后一条就是"日终"那一条。

    调用方必须按采集时间升序传（`metrics.load_points` 已经按 `capture_date, id`
    排好）。这里不再排序：快照只有日期没有时刻，二次排序只能按 id，而 id 是 ULID，
    按它排等于按写入顺序排——那与"当天最后一个报价"不是一回事。
    """
    groups: dict[date, list[SnapshotPoint]] = {}
    for point in points:
        groups.setdefault(point.capture_date, []).append(point)
    return groups


def _one_day(day: date, samples: Sequence[SnapshotPoint]) -> DailyPoint:
    """折一天。`samples` 至少一条，且已按时间升序。"""
    currencies = {sample.currency for sample in samples}
    if len(currencies) > 1:
        # 不换算、不取其一：同一天两种币种意味着这批数据本身有问题（导入时只放行
        # USD），此时算出的 P50 是把两个不同单位的价格混在一起的数。
        raise rule_violation(
            f"{day.isoformat()} 当天出现多种币种（{'/'.join(sorted(currencies))}），无法聚合",
            rule="COMP-DAILY-CURRENCY-MIXED",
            day=day.isoformat(),
            currencies=sorted(currencies),
        )

    prices = [sample.price for sample in samples]
    if any(price <= 0 for price in prices):
        # 0 与负数进不了聚合：P50 会被拉到 0，曲线看起来像"这天免费了"，
        # 而这通常是导入时漏填了一个 0。让它红在这只竞品上，人才能去作废那一条。
        raise rule_violation(
            f"{day.isoformat()} 存在非正价格，无法聚合",
            rule="COMP-DAILY-PRICE-NONPOSITIVE",
            day=day.isoformat(),
        )

    last = samples[-1]
    ordered = sorted(float(price) for price in prices)
    return DailyPoint(
        day=day,
        price_p50=_money(metrics.percentile(ordered, 0.50)),
        # min/max 直接用 Decimal，不走 float：这两个值是"当天真实出现过的价格"，
        # 任何精度的意外都会让看板上的区间比实际宽或窄。
        price_min=min(prices),
        price_max=max(prices),
        currency=last.currency,
        sample_count=len(samples),
        snapshot_id=last.id,
        # 日终值严格取最后一条观测的值。它若为 None（数据源缺这条序列），
        # 就不往前找——"当天结束时有几条评论"这个问题，前一天的答案不是答案。
        review_count_eod=last.review_count,
        rating_eod=last.rating,
    )


def aggregate_points(points: Sequence[SnapshotPoint]) -> list[DailyPoint]:
    """把快照点折成逐日聚合，按日期升序。纯函数，不碰数据库。"""
    rows: list[DailyPoint] = []
    # 只记"前一天"的日终评论数：delta 的定义是相邻两天之差，留一份全量的
    # 按日映射会让"跨缺口"与"紧邻"看起来一样，而那正是要区分的东西。
    review_eod: int | None = None
    previous_day: date | None = None
    for day, samples in sorted(_group(points).items()):
        point = _one_day(day, samples)
        adjacent = previous_day is not None and (day - previous_day).days == 1
        point = replace(
            point,
            # 负值是真实存在的：平台清理违规评论、变体合并都会让计数下降。
            # 指标层（`review_velocity`）把它归零并标原因，日表保留原值——
            # "这天掉了 7709 条"本身是要能查到的。
            review_delta=(
                point.review_count_eod - review_eod
                if adjacent and review_eod is not None and point.review_count_eod is not None
                else None
            ),
        )
        review_eod = point.review_count_eod
        previous_day = day
        rows.append(point)
    return rows


def load_points(
    session: Session, target_id: str, start: date | None = None, end: date | None = None
) -> list[SnapshotPoint]:
    """读这只竞品的观测点。默认不限窗口——重算要的是全部历史。"""
    return metrics.load_points(session, target_id, start, end)


def rebuild_target(session: Session, clock: DbClock, target: CompetitorTarget) -> dict[str, Any]:
    """全量重算一只竞品的日表：先删后插，同一事务。

    先删再插而不是按天 upsert：作废了一条快照之后，对应的那天必须**消失**，
    upsert 只会覆盖、不会删除，于是"作废了但看板还画着"这种没法解释的现象就出现了。

    异常（币种混杂、非正价格）在这里直接抛给调用方：日表算不出来时留着旧行比写一半
    更好——旧行至少与"上次成功重算"对应，而写一半的行会让曲线中间出现一段看起来
    正常的假数据。
    """
    points = load_points(session, target.id)
    rows = aggregate_points(points)
    deleted = session.execute(
        delete(CompetitorDaily).where(CompetitorDaily.target_id == target.id)
    ).rowcount
    now = clock.now()
    for row in rows:
        session.add(
            CompetitorDaily(
                id=ulid(),
                target_id=target.id,
                day=row.day,
                price_p50=row.price_p50,
                price_min=row.price_min,
                price_max=row.price_max,
                currency=row.currency,
                sample_count=row.sample_count,
                primary_snapshot_id=row.snapshot_id,
                review_count_eod=row.review_count_eod,
                review_delta=row.review_delta,
                rating_eod=row.rating_eod,
                promo_flag=row.promo_flag,
                computed_at=now,
            )
        )
    session.flush()
    return {
        "target_id": target.id,
        "target_code": target.target_code,
        "marketplace": target.marketplace,
        "days": len(rows),
        "deleted": int(deleted or 0),
        "first_day": rows[0].day.isoformat() if rows else None,
        "last_day": rows[-1].day.isoformat() if rows else None,
    }


def rebuild_targets(
    session: Session, clock: DbClock, targets: Sequence[CompetitorTarget]
) -> dict[str, Any]:
    """批量重算。**逐目标 savepoint**：一只的数据有问题，不能连累别只。

    与采集作业同一个道理：第 2 只的某天混了币种，第 1 只算好的日表不该跟着回滚。
    失败的保留旧行并在 `failed` 里点名，调用方（页面/调度）据此决定要不要人来看。
    """
    result: dict[str, Any] = {"targets": 0, "days": 0, "deleted": 0, "ok": 0, "failed": []}
    for target in targets:
        try:
            with session.begin_nested():
                one = rebuild_target(session, clock, target)
        except ApiError as exc:
            result["failed"].append(
                {"target_code": target.target_code, "error": error_text(exc)[:300]}
            )
            continue
        except Exception as exc:  # noqa: BLE001 - 单只竞品异常不能打断整批
            result["failed"].append(
                {"target_code": target.target_code, "error": f"{type(exc).__name__}: {exc}"[:300]}
            )
            continue
        result["targets"] += 1
        result["days"] += one["days"]
        result["deleted"] += one["deleted"]
        result["ok"] += 1
    return result


def rebuild_all(
    session: Session, clock: DbClock, *, target_ids: Sequence[str] | None = None
) -> dict[str, Any]:
    """重算全部竞品（或指定几只）。修复入口与种子/演示基线共用这一个函数。"""
    stmt = select(CompetitorTarget)
    if target_ids:
        stmt = stmt.where(CompetitorTarget.id.in_(list(target_ids)))
    targets = session.scalars(
        # 按编码排：批量重算的结果要可复现，出错时"第几个失败"才有意义。
        stmt.order_by(CompetitorTarget.target_code, CompetitorTarget.marketplace)
    ).all()
    return rebuild_targets(session, clock, list(targets))


def guard_series(start: date, end: date) -> int:
    """曲线窗口的合法性。与报告窗口的 90 天上限**故意不同**：曲线看的就是长期趋势。"""
    if end < start:
        raise rule_violation(
            "结束日期不能早于开始日期",
            rule="COMP-DAILY-PERIOD-INVALID",
            start=start.isoformat(),
            end=end.isoformat(),
        )
    days = (end - start).days + 1
    if days > MAX_SERIES_DAYS:
        raise rule_violation(
            f"曲线窗口不得超过 {MAX_SERIES_DAYS} 天，更长的区间请按月导出",
            rule="COMP-DAILY-PERIOD-TOO-LONG",
            days=days,
            max_days=MAX_SERIES_DAYS,
        )
    return days


def load_series(
    session: Session, target_id: str, start: date, end: date
) -> list[CompetitorDaily]:
    """读已算好的日表。**缺失的天这里不会补**——返回的行数少于天数就是缺口本身。"""
    guard_series(start, end)
    return list(
        session.scalars(
            select(CompetitorDaily)
            .where(
                CompetitorDaily.target_id == target_id,
                CompetitorDaily.day >= start,
                CompetitorDaily.day <= end,
            )
            # 主键兜底：唯一键保证一天一行，但 PG 与 SQLite 在只有一列排序时
            # 对相同值的返回顺序不作承诺，前端分页/抽样时会出现不一致。
            .order_by(CompetitorDaily.day, CompetitorDaily.id)
        ).all()
    )


def serialize(row: CompetitorDaily) -> dict[str, Any]:
    """日表行的对外形状。价格给字符串：JSON 里的 float 会丢精度，`29.99` 变成
    `29.990000000000002` 这种事在报价上不可接受（与 `/snapshots` 同一口径）。"""
    return {
        "day": row.day.isoformat(),
        "price_p50": str(row.price_p50),
        "price_min": str(row.price_min),
        "price_max": str(row.price_max),
        "currency": row.currency,
        "sample_count": row.sample_count,
        "review_count_eod": row.review_count_eod,
        "review_delta": row.review_delta,
        "rating_eod": float(row.rating_eod) if row.rating_eod is not None else None,
        "promo_flag": row.promo_flag,
        "evidence_id": f"snapshot:{row.primary_snapshot_id}",
    }


def coverage(rows: Sequence[CompetitorDaily], start: date, end: date) -> dict[str, Any]:
    """覆盖度：窗口内有多少天真的有数据。看板顶上那句"60 天里 58 天有报价"就靠它。

    单独算而不是让前端 `rows.length / days`：缺口可能集中在窗口两端，
    "共 58 行"与"从 11-03 到 12-01 连续"是两种不同的可信度。
    """
    days = (end - start).days + 1
    present = len(rows)
    return {
        "days": days,
        "present": present,
        "missing": max(days - present, 0),
        "ratio": round(present / days, 4) if days else 0.0,
    }
