"""竞品池排序：把 N 只竞品按"值得跟进程度"排成一条**可解释**的队列。

为什么要有这个模块：`metrics.py` 回答"这只竞品这段窗口怎么样"，但它一次只看一只。
运营每天要问的恰恰是反过来的问题——"今天先看谁"。没有排序时，这个问题的答案取决于
列表的默认顺序（按编码或创建时间），结果是新加进来的那只被反复看，真正在动的老对手
没人翻到。

四条口径，每条都对应一种"排错了但不会报错"的情形：

1. **分数用绝对标尺，不用池内相对排名。** 归一到 0–100 的锚点是固定的物理量
   （30 天里价格动了 10% 即满分），不是"本池最高分"。池内排名的毛病是：新加一只
   竞品会让所有老竞品的分数一起变，"上周 82 分、这周 74 分"到底是对手变了还是池变了，
   查不出来；而分数一旦跨期不可比，审计、告警、趋势都无从谈起。
2. **算不出来的信号不计 0 分，而是把权重摘出去。** 缺评论序列的一只不该因为"没有这一项"
   被压到队尾，那等于把"没抓到"读成了"没威胁"（与日聚合"缺口不写行"同一条原则）。
   可用权重不足一半时整只进 `unranked` 并写明原因：能排的排，排不了的单独列，
   不伪造名次——`insufficient` 与 0 是两件事，这话在 metrics 里已经说过一次。
3. **价格看幅度、不看方向。** 对手降价是威胁，对手涨价是机会，两种都要人看一眼才
   决定跟不跟。所以 `price_move` 取绝对值，方向放在 `value.direction` 里由页面分色；
   做成有符号的，就等于替运营决定了"涨价不值得看"。
4. **`promo_flag` 不参与。** 它现在恒 `False`（P2 规则引擎的占位）。把一个恒 False 的
   布尔塞进加权和，等于给所有竞品加同一个 0，只让权重表看起来比实际复杂。

权重与锚点写在这里而不是 YAML：规则外置是 P2 的事（§7），而排序口径必须先跑一段
真实数据才知道该给多少。P2 迁移时这三张表按 `key` 平移即可，`parts` 的对外形状不变。
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.competitors import metrics
from core.db.models import CompetitorDaily, CompetitorTarget
from core.errors import rule_violation

# 默认窗口 30 天：与指标面板、日聚合曲线的默认窗口一致。三处口径不同的话，
# 页面上的"这只涨了 5%"会与它 78 分的排序解释对不上，而这种矛盾没人会去查代码。
POOL_WINDOW_DAYS = 30
# 最短窗口：四个信号里三个要求 7 天样本，窗口再短就注定整排 insufficient，
# 直接在参数校验里拒掉，比返回一屏"算不出来"更有用。
MIN_WINDOW_DAYS = metrics.MIN_SAMPLE_DAYS
MAX_WINDOW_DAYS = 366
# 可用权重门槛。低于一半意味着至少两项信号没算出来，此时的名次是"部分真相的排名"。
MIN_RANK_WEIGHT = 0.5
# 停更判定：最后一行距窗口终点超过 3 天就标 stale。**不扣分**——采集断了是运维问题，
# 把它算成"不值得我们看"正好反了；标出来让页面提示"这只的数据停在 X 号"。
STALE_DAYS = 3
DEFAULT_LIMIT = 20
MAX_LIMIT = 100

PRICE_MOVE = "price_move"
PRICE_VOLATILITY = "price_volatility"
REVIEW_MOMENTUM = "review_momentum"
RATING_SHIFT = "rating_shift"

STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient"


@dataclass(frozen=True)
class Signal:
    """一个打分项的口径。`anchor` 是拿满分的物理量，不是池内极值。"""

    key: str
    label: str
    weight: float
    anchor: float
    unit: str
    why: str


# 权重合计必须为 1：`score` 是加权和，权重和不为 1 时分数就不再是 0–100 的标尺，
# 而页面上那个数字会被当成百分制读。用例里有一条专门守这个。
SIGNALS: tuple[Signal, ...] = (
    Signal(
        key=PRICE_MOVE,
        label="价格动作",
        weight=0.35,
        anchor=0.10,
        unit="ratio",
        why="调价是对我们最直接的动作，30 天内前后半段中位价相差 10% 即满分",
    ),
    Signal(
        key=REVIEW_MOMENTUM,
        label="评论增速",
        weight=0.30,
        anchor=0.10,
        unit="ratio",
        why="评论是销量的滞后代理，30 天相对增长 10% 即满分；用相对量，避免大竞品恒居首",
    ),
    Signal(
        key=PRICE_VOLATILITY,
        label="价格波动",
        weight=0.25,
        anchor=0.15,
        unit="cv",
        why="持续波动通常意味着在试价或打价格战，中位价的变异系数到 15% 即满分",
    ),
    Signal(
        key=RATING_SHIFT,
        label="评分变化",
        weight=0.10,
        unit="stars",
        anchor=0.30,
        why="评分短期动 0.3 星通常来自差评集中或改版翻车，权重最低但值得一眼",
    ),
)
SIGNAL_BY_KEY = {signal.key: signal for signal in SIGNALS}
TOTAL_WEIGHT = sum(signal.weight for signal in SIGNALS)


@dataclass(frozen=True)
class DailyRow:
    """日表一行的只读视图。构造它不需要数据库，纯函数用例直接给日期与价格。"""

    day: date
    price_p50: Decimal
    snapshot_id: str
    currency: str = "USD"
    review_count_eod: int | None = None
    rating_eod: Decimal | None = None


@dataclass(frozen=True)
class Part:
    """一个信号的结果。"分数可点开"点开的就是它。"""

    key: str
    status: str
    # 0–100；`insufficient` 时为 None——不是 0，前端据此显示"未算出"而不是"零分"
    score: float | None
    weight: float
    contribution: float
    value: dict[str, Any]
    reason: str | None
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class TargetScore:
    score: float
    available_weight: float
    coverage: float
    days: int
    last_day: date | None
    currency: str | None
    parts: tuple[Part, ...]

    @property
    def rankable(self) -> bool:
        return self.available_weight >= MIN_RANK_WEIGHT

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(part.key for part in self.parts if part.status != STATUS_OK)


def _part(
    signal: Signal,
    ratio: float,
    value: dict[str, Any],
    evidence: Sequence[str],
    *,
    reason: str | None = None,
) -> Part:
    """把 0–1 的比例折成对外形状。比例先夹到 [0,1]：锚点算出来的比值理论上不会越界，
    但除零兜底、未来改锚点都可能让它越界，而一个 137 分的条目会把排序解释变成笑话。"""
    clamped = min(max(ratio, 0.0), 1.0)
    return Part(
        key=signal.key,
        status=STATUS_OK,
        score=round(clamped * 100, 2),
        weight=signal.weight,
        contribution=round(clamped * signal.weight * 100, 2),
        value=value,
        reason=reason,
        evidence_ids=tuple(evidence),
    )


def _missing(signal: Signal, reason: str, value: dict[str, Any] | None = None) -> Part:
    return Part(
        key=signal.key,
        status=STATUS_INSUFFICIENT,
        score=None,
        weight=signal.weight,
        contribution=0.0,
        value=dict(value or {}),
        reason=reason,
        evidence_ids=(),
    )


def _median(values: Sequence[float]) -> float:
    return metrics.percentile(sorted(values), 0.50)


def _split(points: Sequence[DailyRow]) -> tuple[list[DailyRow], list[DailyRow]]:
    """按**日期中点**切成前后两半。

    不按行数对半分：窗口里有缺口时，10 行可能横跨 30 天里的前 2 天与后 28 天，
    按行数切出来的"前半段"其实是"最前面两天"，中位价对比就变成两天的偶然对一天的偶然。
    按日期切，缺口只会让某半行数变少（由调用方判门槛），不会让两半的时间跨度失衡。
    """
    if len(points) < 2:
        return list(points), []
    first, last = points[0].day, points[-1].day
    if first == last:
        return list(points), []
    mid = first + timedelta(days=(last - first).days // 2)
    early = [point for point in points if point.day <= mid]
    late = [point for point in points if point.day > mid]
    return early, late


def _price_move(points: Sequence[DailyRow]) -> Part:
    signal = SIGNAL_BY_KEY[PRICE_MOVE]
    if len(points) < MIN_WINDOW_DAYS:
        return _missing(
            signal, "有效天数不足", {"days": len(points), "required_days": MIN_WINDOW_DAYS}
        )
    early, late = _split(points)
    # 每半至少 3 天：两天的中位价与单点无异，那不该叫"前后半段对比"。
    if len(early) < 3 or len(late) < 3:
        return _missing(
            signal, "前后半段天数不足", {"early_days": len(early), "late_days": len(late)}
        )
    early_p50 = _median([float(point.price_p50) for point in early])
    late_p50 = _median([float(point.price_p50) for point in late])
    if early_p50 <= 0:
        return _missing(signal, "前半段中位价非正", {"early_days": len(early)})
    change = (late_p50 - early_p50) / early_p50
    if abs(change) < float(metrics.PRICE_CHANGE_THRESHOLD):
        direction = "flat"
    else:
        direction = "down" if change < 0 else "up"
    return _part(
        signal,
        abs(change) / signal.anchor,
        {
            "early_p50": round(early_p50, 4),
            "late_p50": round(late_p50, 4),
            "change": round(change, 6),
            "magnitude": round(abs(change), 6),
            "direction": direction,
            "early_days": len(early),
            "late_days": len(late),
            "days": len(points),
        },
        (early[-1].snapshot_id, late[-1].snapshot_id),
        # 1% 以下算"没动"：那是划线价与优惠券展示差异，不是调价（与指标层同一阈值）。
        reason="price-flat" if direction == "flat" else None,
    )


def _price_volatility(points: Sequence[DailyRow]) -> Part:
    signal = SIGNAL_BY_KEY[PRICE_VOLATILITY]
    if len(points) < MIN_WINDOW_DAYS:
        return _missing(
            signal, "有效天数不足", {"days": len(points), "required_days": MIN_WINDOW_DAYS}
        )
    prices = [float(point.price_p50) for point in points]
    mean = sum(prices) / len(prices)
    if mean <= 0:
        return _missing(signal, "中位价均值为零", {"days": len(prices)})
    cv = statistics.pstdev(prices) / mean
    return _part(
        signal,
        cv / signal.anchor,
        {
            "cv": round(cv, 6),
            "mean": round(mean, 4),
            "stdev": round(statistics.pstdev(prices), 4),
            "days": len(prices),
        },
        (points[0].snapshot_id, points[-1].snapshot_id),
    )


def _review_momentum(points: Sequence[DailyRow]) -> Part:
    signal = SIGNAL_BY_KEY[REVIEW_MOMENTUM]
    series = [point for point in points if point.review_count_eod is not None]
    if len(series) < 2:
        return _missing(signal, "评论数缺失", {"days": len(points), "with_reviews": len(series)})
    first, last = series[0], series[-1]
    span = (last.day - first.day).days
    if span < MIN_WINDOW_DAYS:
        return _missing(signal, "评论数端点间隔不足", {"span_days": span, "days": len(series)})
    base = int(first.review_count_eod or 0)
    if base <= 0:
        # 评论为 0 的新品算不出相对增速，而不该拿"绝对增量"顶上去：一个 30 天涨 40 条
        # 的新品与一个从 5000 涨到 5040 的老品，在同一个锚点上不是一回事。
        return _missing(signal, "起点评论数非正", {"first_count": base, "span_days": span})
    delta = int(last.review_count_eod or 0) - base
    growth = delta / base
    # 负增长不参与打分但保留原值：平台清理违规评论、变体合并都会让计数下降，
    # 那不是"需求下降"（与 `metrics.review_velocity` 同一口径）。
    return _part(
        signal,
        max(growth, 0.0) / signal.anchor,
        {
            "first_count": base,
            "last_count": int(last.review_count_eod or 0),
            "delta": delta,
            "growth": round(growth, 6),
            "span_days": span,
            "days": len(series),
        },
        (first.snapshot_id, last.snapshot_id),
        reason="review-count-decreased" if delta < 0 else None,
    )


def _rating_shift(points: Sequence[DailyRow]) -> Part:
    signal = SIGNAL_BY_KEY[RATING_SHIFT]
    series = [point for point in points if point.rating_eod is not None]
    if len(series) < 2:
        return _missing(signal, "评分缺失", {"days": len(points), "with_rating": len(series)})
    first, last = series[0], series[-1]
    span = (last.day - first.day).days
    if span < MIN_WINDOW_DAYS:
        return _missing(signal, "评分端点间隔不足", {"span_days": span, "days": len(series)})
    shift = float(last.rating_eod) - float(first.rating_eod)
    if abs(shift) < 0.05:
        direction = "flat"
    else:
        direction = "down" if shift < 0 else "up"
    return _part(
        signal,
        abs(shift) / signal.anchor,
        {
            "first_rating": round(float(first.rating_eod), 2),
            "last_rating": round(float(last.rating_eod), 2),
            "shift": round(shift, 4),
            "direction": direction,
            "span_days": span,
            "days": len(series),
        },
        (first.snapshot_id, last.snapshot_id),
        reason="rating-flat" if direction == "flat" else None,
    )


def score_points(points: Sequence[DailyRow], window_days: int = POOL_WINDOW_DAYS) -> TargetScore:
    """一只竞品的分数。纯函数，不碰数据库——排序口径要能逐项单测。"""
    ordered = sorted(points, key=lambda point: (point.day, point.snapshot_id))
    parts = (
        _price_move(ordered),
        _price_volatility(ordered),
        _review_momentum(ordered),
        _rating_shift(ordered),
    )
    available = sum(part.weight for part in parts if part.status == STATUS_OK)
    return TargetScore(
        score=round(sum(part.contribution for part in parts), 2),
        available_weight=round(available, 4),
        coverage=round(len(ordered) / window_days, 4) if window_days else 0.0,
        days=len(ordered),
        last_day=ordered[-1].day if ordered else None,
        currency=ordered[-1].currency if ordered else None,
        parts=parts,
    )


def serialize_part(part: Part) -> dict[str, Any]:
    return {
        "key": part.key,
        "label": SIGNAL_BY_KEY[part.key].label,
        "status": part.status,
        # 分数给 0–100 却保留两位：页面要能显示"这一项贡献 12.34 分"，
        # 四舍五入到整数会让四项贡献加起来与总分差一两分，那种对不上最招人问。
        "score": part.score,
        "weight": part.weight,
        "contribution": part.contribution,
        "anchor": SIGNAL_BY_KEY[part.key].anchor,
        "value": part.value,
        "reason": part.reason,
        "evidence_ids": list(part.evidence_ids),
    }


def serialize_score(score: TargetScore, window_end: date) -> dict[str, Any]:
    """分数与它的来源。`evidence_ids` 指向 `comp_snapshot`，逐日值走 `/targets/{id}/daily`。"""
    stale_days = (window_end - score.last_day).days if score.last_day else None
    flags: list[str] = []
    if score.last_day is None:
        flags.append("no-daily")
    elif stale_days is not None and stale_days > STALE_DAYS:
        flags.append("stale")
    if score.available_weight < TOTAL_WEIGHT and score.rankable:
        flags.append("partial-signals")
    return {
        "score": score.score,
        # confidence 就是"这个分数有多少权重是真算出来的"。1.0 表示四项齐全，
        # 0.65 表示有一项缺数据——页面据此把分数显示成半透明或加注。
        "confidence": score.available_weight,
        "coverage": score.coverage,
        "days": score.days,
        "last_day": score.last_day.isoformat() if score.last_day else None,
        "stale_days": stale_days,
        "currency": score.currency,
        "flags": flags,
        "parts": [serialize_part(part) for part in score.parts],
        "missing_signals": list(score.missing),
    }


def guard_window(window_days: int) -> int:
    if window_days < MIN_WINDOW_DAYS:
        raise rule_violation(
            f"排序窗口不得少于 {MIN_WINDOW_DAYS} 天，更短的窗口算不出四项信号",
            rule="COMP-POOL-WINDOW-TOO-SHORT",
            days=window_days,
            min_days=MIN_WINDOW_DAYS,
        )
    if window_days > MAX_WINDOW_DAYS:
        raise rule_violation(
            f"排序窗口不得超过 {MAX_WINDOW_DAYS} 天",
            rule="COMP-POOL-WINDOW-TOO-LONG",
            days=window_days,
            max_days=MAX_WINDOW_DAYS,
        )
    return window_days


MATCH_STATUSES = ("confirmed", "pending", "all")


def guard_match_status(match_status: str) -> str:
    if match_status not in MATCH_STATUSES:
        raise rule_violation(
            f"match_status 只能是 {'/'.join(MATCH_STATUSES)}",
            rule="COMP-POOL-MATCH-INVALID",
            value=match_status,
        )
    return match_status


def _row(row: CompetitorDaily) -> DailyRow:
    return DailyRow(
        day=row.day,
        price_p50=row.price_p50,
        snapshot_id=row.primary_snapshot_id,
        currency=row.currency,
        review_count_eod=row.review_count_eod,
        rating_eod=row.rating_eod,
    )


def _unranked_reason(score: TargetScore, labels: dict[str, str]) -> str:
    if score.days == 0:
        return "窗口内没有日聚合数据：先跑采集或 POST /competitors/daily/rebuild"
    missing = "、".join(labels.get(key, key) for key in score.missing)
    return (
        f"可用权重 {score.available_weight:.2f} 低于门槛 {MIN_RANK_WEIGHT:.2f}"
        f"（缺：{missing}），名次会失真，不参与排序"
    )


def rank_pool(
    session: Session,
    *,
    window_days: int = POOL_WINDOW_DAYS,
    marketplace: str | None = None,
    match_status: str = "confirmed",
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """读出窗口内的日表并排序。**只读**：不重算、不落表、不写审计。

    窗口终点取**全库最新的那个 `day`**，不是浏览器当天：演示库与 staging 的数据常停在
    两周前，按今天算会让整个池子都是空的，看起来像排序坏了。这与 `/daily` 端点
    "默认按最新数据倒推"是同一个理由，两处不能各取一套。

    默认只排 `confirmed`：`rejected` 是人看过并判定"不是对手"的，让它出现在
    "值得跟进"里等于把已做的决定又翻出来；`pending` 的连是不是对手都还没确认，
    该去确认而不是排优先级。要看全部就显式传 `match_status=all`。
    """
    guard_window(window_days)
    guard_match_status(match_status)
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))

    window_end = session.scalar(select(func.max(CompetitorDaily.day)))
    labels = {signal.key: signal.label for signal in SIGNALS}
    payload: dict[str, Any] = {
        "window": {
            "start": None,
            "end": None,
            "days": window_days,
            "latest_day": window_end.isoformat() if window_end else None,
        },
        "weights": [
            {
                "key": signal.key,
                "label": signal.label,
                "weight": signal.weight,
                "anchor": signal.anchor,
                "unit": signal.unit,
                "why": signal.why,
            }
            for signal in SIGNALS
        ],
        "match_status": match_status,
        "marketplace": marketplace,
        "items": [],
        "unranked": [],
        "counts": {"targets": 0, "ranked": 0, "unranked": 0},
    }
    if window_end is None:
        payload["hint"] = "还没有任何日聚合数据：先采集，再 POST /competitors/daily/rebuild"
        return payload

    start = window_end - timedelta(days=window_days - 1)
    payload["window"]["start"] = start.isoformat()
    payload["window"]["end"] = window_end.isoformat()

    stmt = select(CompetitorTarget)
    if marketplace:
        stmt = stmt.where(CompetitorTarget.marketplace == marketplace)
    if match_status != "all":
        stmt = stmt.where(CompetitorTarget.match_status == match_status)
    targets = list(
        # 按编码 + 站点排：入参顺序决定同分时的名次，而 PG 与 SQLite 在不带 ORDER BY
        # 时给的顺序不同，同一次排序在两个库上会得到两份不同的榜单。
        session.scalars(stmt.order_by(CompetitorTarget.target_code, CompetitorTarget.marketplace)).all()
    )
    payload["counts"]["targets"] = len(targets)
    if not targets:
        payload["hint"] = (
            f"没有 match_status={match_status} 的竞品"
            + (f"（站点 {marketplace}）" if marketplace else "")
        )
        return payload

    rows = session.scalars(
        select(CompetitorDaily)
        .where(
            CompetitorDaily.target_id.in_([target.id for target in targets]),
            CompetitorDaily.day >= start,
            CompetitorDaily.day <= window_end,
        )
        .order_by(CompetitorDaily.target_id, CompetitorDaily.day, CompetitorDaily.id)
    ).all()
    grouped: dict[str, list[DailyRow]] = {}
    for row in rows:
        grouped.setdefault(row.target_id, []).append(_row(row))

    ranked: list[dict[str, Any]] = []
    unranked: list[dict[str, Any]] = []
    for target in targets:
        score = score_points(grouped.get(target.id, []), window_days)
        item = {
            "target_id": target.id,
            "target_code": target.target_code,
            "marketplace": target.marketplace,
            "store_name": target.store_name,
            "title": target.title,
            "own_sku": target.own_sku,
            "match_status": target.match_status,
            **serialize_score(score, window_end),
        }
        if score.rankable:
            ranked.append(item)
        else:
            unranked.append({**item, "unranked_reason": _unranked_reason(score, labels)})

    # 同分按编码 + 站点排：榜单要可复现，"两只都 61.5 分谁在前"不该看数据库脸色。
    ranked.sort(key=lambda item: (-item["score"], item["target_code"], item["marketplace"]))
    unranked.sort(key=lambda item: (item["target_code"], item["marketplace"]))

    for index, item in enumerate(ranked[:limit], start=1):
        item["rank"] = index
    payload["items"] = ranked[:limit]
    payload["unranked"] = unranked
    payload["counts"]["ranked"] = len(ranked)
    payload["counts"]["unranked"] = len(unranked)
    return payload
