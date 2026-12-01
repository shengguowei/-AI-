"""竞品指标引擎：**纯函数 + 一次读库**，不调模型、不联网。

为什么要把"读库"和"算"分开：这五个数字会进报告、进调价讨论，一旦某一步经过
模型润色，数字就不再可复现。`compute_from_snapshots()` 只吃 dataclass，测试可以
在没有数据库、没有夹具的情况下逐个断言边界；`compute_for_target()` 只负责把表里的行
读成 dataclass，本身不做任何判断。

三条口径写在代码里而不是文档里，因为它们是"算错不会报错"的那类错误：

1. **时间轴不插值**。缺的那天就是缺，样本不足就返回 `insufficient`，不用均值或
   前值填。填出来的曲线看起来更完整，但它描述的是一个不存在的采样。
2. **`insufficient` 与 0 是两件事**。算不出来时 `value` 里带 `reason`
   与 `sample_days`，前端据此显示原因；返回 0 会被读成"真实值为零"。
3. **BSR 不参与计算**。`bsr` 只用于前端画趋势。BSR→销量的幂律模型误差
   ±30–50%，一旦进了指标，报告就变成不可辩护的数字游戏。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import CompetitorSnapshot, CompetitorTarget
from core.errors import rule_violation

# 少于 7 天不做统计：一周是"能覆盖一次完整促销周期"的最小样本，
# 再少的话 P25/P50/P75 只是在描述三两天的偶然。
MIN_SAMPLE_DAYS = 7
# 窗口上限 90 天：人工录入的 CSV 里，超过一个季度的对比通常跨了两次选品决策，
# 混成一个窗口没有业务含义，只是让 SQL 变慢。
MAX_PERIOD_DAYS = 90
# 变价阈值 1%：低于 1% 的抖动多来自平台划线价/优惠券展示差异，不是真实调价。
PRICE_CHANGE_THRESHOLD = Decimal("0.01")

PRICE_BAND = "price_band"
PRICE_CHANGE_RATE = "price_change_rate"
REVIEW_VELOCITY = "review_velocity"
PRICE_GAP = "price_gap"
LISTING_QUALITY = "listing_quality"

METRIC_KEYS: tuple[str, ...] = (
    PRICE_BAND,
    PRICE_CHANGE_RATE,
    REVIEW_VELOCITY,
    PRICE_GAP,
    LISTING_QUALITY,
)

STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient"


@dataclass(frozen=True)
class SnapshotPoint:
    """一条有效快照的只读视图。字段与 `comp_snapshot` 一一对应，但不带 ORM。"""

    id: str
    capture_date: date
    price: Decimal
    # 币种不参与任何指标计算（跨币种比价要先换算，那是另一件事），但日聚合要带着它
    # 落库，否则多站点的同一个看板会把 USD 与 EUR 的点画成一条可比的曲线。
    currency: str = "USD"
    review_count: int | None = None
    rating: Decimal | None = None
    image_count: int | None = None
    has_video: bool | None = None
    has_aplus: bool | None = None
    title_len: int | None = None

    @property
    def evidence(self) -> str:
        return f"snapshot:{self.id}"


@dataclass(frozen=True)
class MetricResult:
    key: str
    status: str
    value: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None
    evidence_ids: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK


def _insufficient(key: str, reason: str, sample_days: int, evidence: Sequence[str] = ()) -> MetricResult:
    """样本不足时的统一返回。`required_days` 一起带上，前端不必再硬编码阈值。"""
    return MetricResult(
        key=key,
        status=STATUS_INSUFFICIENT,
        value={"reason": reason, "sample_days": sample_days, "required_days": MIN_SAMPLE_DAYS},
        reason=reason,
        evidence_ids=tuple(evidence),
    )


def percentile(ordered: Sequence[float], q: float) -> float:
    """线性插值分位数。

    这里用插值是统计定义，不是"给缺失的日期补值"——后者会凭空造出一个采样日，
    前者只是在一组真实观测之间取一个估计位置。两者不能混为一谈。
    """
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return float(ordered[low])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (position - low))


def _sorted_unique(points: Sequence[SnapshotPoint]) -> list[SnapshotPoint]:
    """按日期升序；同一天出现多条时取最后一条（唯一键本该拦住，这里只做兜底）。"""
    by_day: dict[date, SnapshotPoint] = {}
    for point in points:
        by_day[point.capture_date] = point
    return [by_day[day] for day in sorted(by_day)]


def _price_band(points: Sequence[SnapshotPoint]) -> MetricResult:
    if len(points) < MIN_SAMPLE_DAYS:
        return _insufficient(PRICE_BAND, "有效样本不足", len(points), [p.evidence for p in points])
    prices = [float(p.price) for p in points]
    ordered = sorted(prices)
    return MetricResult(
        key=PRICE_BAND,
        status=STATUS_OK,
        value={
            "p25": round(percentile(ordered, 0.25), 4),
            "p50": round(percentile(ordered, 0.50), 4),
            "p75": round(percentile(ordered, 0.75), 4),
            "min": round(ordered[0], 4),
            "max": round(ordered[-1], 4),
            "sample_days": len(points),
        },
        evidence_ids=tuple(p.evidence for p in points),
    )


def _price_change_rate(points: Sequence[SnapshotPoint]) -> MetricResult:
    if len(points) < MIN_SAMPLE_DAYS:
        return _insufficient(PRICE_CHANGE_RATE, "有效样本不足", len(points), [p.evidence for p in points])
    changes = 0
    hit: list[str] = []
    for previous, current in zip(points, points[1:], strict=False):
        base = Decimal(previous.price)
        if base <= 0:
            continue
        if abs(Decimal(current.price) - base) / base >= PRICE_CHANGE_THRESHOLD:
            changes += 1
            hit.extend([previous.evidence, current.evidence])
    intervals = len(points) - 1
    if not hit:
        # 一次都没变时也要有证据：结论"整段没变"的依据就是首尾价格相同。
        # 留空会让下游门禁把它判成"无依据的结论"——一个 `ok` 的指标不该没有证据。
        hit = [points[0].evidence, points[-1].evidence]
    return MetricResult(
        key=PRICE_CHANGE_RATE,
        status=STATUS_OK,
        value={
            "changes": changes,
            "intervals": intervals,
            "rate": round(changes / intervals, 6) if intervals else 0.0,
            "sample_days": len(points),
        },
        # 只挂真正发生变价的相邻对：把所有快照都挂上，"是哪两天变的"就查不出来了。
        evidence_ids=tuple(dict.fromkeys(hit)),
    )


def _review_velocity(points: Sequence[SnapshotPoint]) -> MetricResult:
    if len(points) < 2:
        return _insufficient(REVIEW_VELOCITY, "端点缺失", len(points))
    first, last = points[0], points[-1]
    span = (last.capture_date - first.capture_date).days
    if first.review_count is None or last.review_count is None:
        return _insufficient(REVIEW_VELOCITY, "端点缺失", len(points), [first.evidence, last.evidence])
    if span < MIN_SAMPLE_DAYS:
        return _insufficient(REVIEW_VELOCITY, "端点间隔不足", span, [first.evidence, last.evidence])
    delta = last.review_count - first.review_count
    # 评论数下降通常是平台清理违规评论或变体合并，不是"需求下降"。
    # 置 0 并留下原因，比算出一个负数被读成"负增长"更不容易误导。
    reason = "review-count-decreased" if delta < 0 else None
    return MetricResult(
        key=REVIEW_VELOCITY,
        status=STATUS_OK,
        value={
            "delta": max(delta, 0),
            "days": span,
            "per_day": round(max(delta, 0) / span, 4),
            "sample_days": len(points),
        },
        reason=reason,
        evidence_ids=(first.evidence, last.evidence),
    )


def _price_gap(band: MetricResult, own_price: Decimal | None) -> MetricResult:
    if not band.ok:
        return _insufficient(PRICE_GAP, "依赖指标不可用", int(band.value.get("sample_days") or 0))
    if own_price is None:
        return _insufficient(PRICE_GAP, "自家无价格", int(band.value.get("sample_days") or 0))
    competitor_p50 = float(band.value["p50"])
    if competitor_p50 <= 0:
        return _insufficient(PRICE_GAP, "竞品中位价非正", int(band.value.get("sample_days") or 0))
    own = float(own_price)
    return MetricResult(
        key=PRICE_GAP,
        status=STATUS_OK,
        # 三个数都要返回：结论里同时提到"竞品中位价 / 自家价 / 差几个点"，
        # 只给 gap 这一个数，前两个数字会被下游门禁判成"编造"。
        value={
            "own_price": round(own, 4),
            "competitor_p50": round(competitor_p50, 4),
            "gap": round((own - competitor_p50) / competitor_p50, 6),
        },
        evidence_ids=band.evidence_ids,
    )


def _listing_quality(points: Sequence[SnapshotPoint]) -> MetricResult:
    """Listing 质量分：100 起扣，缺的字段当"未知"而不是"不合格"。

    取窗口内**最后一条**快照：Listing 质量描述的是"现在长什么样"，不是"这一个月
    平均长什么样"。用窗口平均会把上周补的主图摊薄成一个小数。
    """
    if not points:
        return _insufficient(LISTING_QUALITY, "无快照", 0)
    latest = points[-1]
    fields = (latest.image_count, latest.has_video, latest.has_aplus, latest.title_len, latest.rating)
    if all(value is None for value in fields):
        # 五项全缺时给满分是刻意的：0 分会被读成"这个 Listing 很差"，
        # 而事实是"这行 CSV 没填这些列"，两件事差得很远。
        return MetricResult(
            key=LISTING_QUALITY,
            status=STATUS_OK,
            value={"score": 100, "deductions": [], "sample_days": len(points)},
            reason="no-listing-fields",
            evidence_ids=(latest.evidence,),
        )
    deductions: list[dict[str, Any]] = []
    if latest.image_count is not None and latest.image_count < 7:
        deductions.append({"item": "images", "deduct": 20, "detail": f"{latest.image_count} 张主图"})
    if latest.has_video is False:
        deductions.append({"item": "video", "deduct": 15, "detail": "无视频"})
    if latest.has_aplus is False:
        deductions.append({"item": "aplus", "deduct": 15, "detail": "无 A+"})
    if latest.title_len is not None and latest.title_len < 80:
        deductions.append({"item": "title", "deduct": 10, "detail": f"标题 {latest.title_len} 字符"})
    if latest.rating is not None and latest.rating < Decimal("4.0"):
        deductions.append({"item": "rating", "deduct": 10, "detail": f"星级 {latest.rating}"})
    score = max(0, 100 - sum(item["deduct"] for item in deductions))
    return MetricResult(
        key=LISTING_QUALITY,
        status=STATUS_OK,
        value={"score": score, "deductions": deductions, "sample_days": len(points)},
        evidence_ids=(latest.evidence,),
    )


def compute_from_snapshots(
    points: Sequence[SnapshotPoint],
    own_price: Decimal | None = None,
) -> list[MetricResult]:
    """五个指标一次算完，顺序固定（报告与前端都按这个顺序渲染）。"""
    ordered = _sorted_unique([p for p in points if p.price is not None])
    band = _price_band(ordered)
    return [
        band,
        _price_change_rate(ordered),
        _review_velocity(ordered),
        _price_gap(band, own_price),
        _listing_quality(ordered),
    ]


# --------------------------------------------------------------- 输入质检
# P0 的快照靠人工抄录，"抄错"与"市场真变了"在数据上长得一样：都是某天价格突然翻倍。
# 引擎不替人判断哪个是哪个，但必须让人看见——一条抄错的 39.99 会把 price_band 的
# P50 整条带偏，而指标本身不会报错，报告照样生成得很漂亮。
PRICE_JUMP_THRESHOLD = Decimal("0.50")
FROZEN_STREAK_DAYS = 7

WARN_PRICE_JUMP = "price-jump"
WARN_FROZEN_COPY = "frozen-copy"
SEVERITY_SUSPECT = "suspect"


@dataclass(frozen=True)
class DataWarning:
    """输入可疑，不是算法输出。所以它不落 `comp_metric`，只随响应返回。"""

    code: str
    message: str
    snapshot_ids: tuple[str, ...]
    severity: str = SEVERITY_SUSPECT

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(f"snapshot:{sid}" for sid in self.snapshot_ids)


def _signature(point: SnapshotPoint) -> tuple[Any, ...]:
    """一天快照的完整指纹。价格不变但评论数在涨，说明数据是活的。"""
    return (
        point.price,
        point.review_count,
        point.rating,
        point.image_count,
        point.has_video,
        point.has_aplus,
        point.title_len,
    )


def _flush_frozen(run: list[SnapshotPoint], out: list[DataWarning]) -> None:
    if len(run) < FROZEN_STREAK_DAYS:
        return
    out.append(
        DataWarning(
            code=WARN_FROZEN_COPY,
            message=(
                f"{run[0].capture_date.isoformat()} 起连续 {len(run)} 天价格、评论数、评分等"
                "字段完全没有变化，疑似复制了前一天的数据"
            ),
            snapshot_ids=tuple(point.id for point in run),
        )
    )


def detect_warnings(points: Sequence[SnapshotPoint]) -> list[DataWarning]:
    """两类录入疑点。**只提示，不排除**：剔除会掩盖问题，人需要看到原始数据。"""
    ordered = _sorted_unique([p for p in points if p.price is not None])
    warnings: list[DataWarning] = []

    for prev, cur in zip(ordered, ordered[1:], strict=False):
        if prev.price <= 0:
            continue
        change = abs(cur.price - prev.price) / prev.price
        if change > PRICE_JUMP_THRESHOLD:
            warnings.append(
                DataWarning(
                    code=WARN_PRICE_JUMP,
                    message=(
                        f"{cur.capture_date.isoformat()} 价格从 {prev.price} 跳到 {cur.price}"
                        f"（{change:.0%}），超过 {PRICE_JUMP_THRESHOLD:.0%}，请核对原始页面"
                    ),
                    snapshot_ids=(prev.id, cur.id),
                )
            )

    # 人最容易犯的错不是抄错数，而是把昨天那行复制一遍。
    run: list[SnapshotPoint] = [ordered[0]] if ordered else []
    for point in ordered[1:]:
        if _signature(point) == _signature(run[-1]):
            run.append(point)
            continue
        _flush_frozen(run, warnings)
        run = [point]
    _flush_frozen(run, warnings)
    return warnings


def guard_period(period_start: date, period_end: date) -> int:
    """窗口合法性：先于开始、超上限都拒绝。返回天数，供调用方复用。"""
    if period_end < period_start:
        raise rule_violation(
            "结束日期不能早于开始日期",
            rule="COMP-PERIOD-INVALID",
            start=period_start.isoformat(),
            end=period_end.isoformat(),
        )
    days = (period_end - period_start).days + 1
    if days > MAX_PERIOD_DAYS:
        raise rule_violation(
            f"对比窗口不得超过 {MAX_PERIOD_DAYS} 天，跨季度的对比请拆成多期",
            rule="COMP-PERIOD-TOO-LONG",
            days=days,
            max_days=MAX_PERIOD_DAYS,
        )
    return days


def _point(row: CompetitorSnapshot) -> SnapshotPoint:
    return SnapshotPoint(
        id=row.id,
        capture_date=row.capture_date,
        price=row.price,
        currency=row.currency,
        review_count=row.review_count,
        rating=row.rating,
        image_count=row.image_count,
        has_video=row.has_video,
        has_aplus=row.has_aplus,
        title_len=row.title_len,
    )


def load_points(
    session: Session,
    target_id: str,
    period_start: date | None = None,
    period_end: date | None = None,
) -> list[SnapshotPoint]:
    """读窗口内**未被作废**的快照，按日期升序。作废的行不进指标，但仍留在库里。

    `period_start` / `period_end` 为 None 表示不限：日聚合要重算这只竞品的全部历史，
    而 90 天上限是**报告窗口**的规矩（`guard_period`），不是读数据的规矩。把两者
    混在一处会让"重算一年"必须绕开这个函数另写一份查询——同一套过滤条件写两遍，
    迟早有一遍忘了过滤 `superseded_at`。
    """
    stmt = select(CompetitorSnapshot).where(
        CompetitorSnapshot.target_id == target_id,
        CompetitorSnapshot.superseded_at.is_(None),
    )
    if period_start is not None:
        stmt = stmt.where(CompetitorSnapshot.capture_date >= period_start)
    if period_end is not None:
        stmt = stmt.where(CompetitorSnapshot.capture_date <= period_end)
    rows = session.scalars(
        # 同日只可能有一条未作废快照（部分唯一索引保证），但作废行仍在库里；
        # 时间列后面必须带主键兜底，否则"同一天两条"时 SQLite 与 PG 给的顺序
        # 可以不同，指标会跟着两份不同的序列算出两个结果。
        stmt.order_by(CompetitorSnapshot.capture_date, CompetitorSnapshot.id)
    ).all()
    return [_point(row) for row in rows]


def compute_for_target(
    session: Session,
    target: CompetitorTarget,
    period_start: date,
    period_end: date,
    own_price: Decimal | None,
) -> list[MetricResult]:
    """读库 → 算 → 返回结果（不落库）。落库在 `core.competitors.service`。"""
    guard_period(period_start, period_end)
    points = load_points(session, target.id, period_start, period_end)
    return compute_from_snapshots(points, own_price)
