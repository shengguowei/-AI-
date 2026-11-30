"""单 SKU 对标报告：把五个指标写成结论，并让每条结论都挂得住证据。

这个模块做三件事，顺序不能换：

1. **算**（`service.recompute_metrics`）——指标是唯一的事实来源，报告不复算也不改数；
2. **写**（`build_claims` / `build_actions`）——P0 用确定性模板，措辞里出现的每个数字
   都直接取自指标 `value`，不经过任何自由生成；
3. **审**（`guard.guard_claims`）——数字、证据、指标依赖、措辞四条规则全过一遍，
   G3 不过直接 422，整份报告不落库。

所以 P0 的报告措辞是"模板"，不是"AI 写的"。这一点在 payload 里用 `wording="template"`
明写，免得有人把模板句当模型能力。CA-07 接 LLM 后只替换 `build_claims` 的措辞层，
门禁与数字来源不变。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.competitors import metrics, service
from core.competitors.guard import guard_claims
from core.competitors.metrics import (
    LISTING_QUALITY,
    METRIC_KEYS,
    PRICE_BAND,
    PRICE_CHANGE_RATE,
    PRICE_GAP,
    REVIEW_VELOCITY,
    MetricResult,
)
from core.db.models import CompetitorReport, CompetitorTarget
from core.ids import ulid

# 质量分低于这条线，"降价"就不是首要动作——页面本身还有可捡的转化
QUALITY_SHORTFALL = 85
# 调价频率高于这个值，逐次跟价会被拖死，应该改成阈值监控
FREQUENT_CHANGE_RATE = 0.3


def _money(value: Any) -> str:
    """金额统一两位小数。

    用 Decimal 而不是 f-string 格式化 float：`19.995` 经 float 会拿到
    `19.994999...`，格式化成 `19.99`，而门禁按 `ROUND_HALF_UP` 量化成 `20.00`，
    两者对不上就会把自己的合法句子判成编造。
    """
    return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _pct(value: Any) -> str:
    """比率转百分数，保留一位小数。一位小数是"读得懂"与"别假装精确"的折中。"""
    return str((Decimal(str(value)) * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _evidence(result: MetricResult, limit: int = 3) -> list[str]:
    """claim 只挂代表点，完整证据留在 `metrics[]` 里。

    `price_band` 的证据是窗口内每一天，60 天报告若逐条挂进 claim，
    payload 会膨胀十倍，而人只会点开前几条。
    """
    return list(result.evidence_ids[:limit])


def build_claims(results: Sequence[MetricResult]) -> list[dict[str, Any]]:
    """只给 `status=="ok"` 的指标写结论。

    `insufficient` 的指标不出结论——但也不隐藏，它照常出现在 `metrics[]` 里，
    前端据此显示"这一项没算出来"。少一张卡和"算不出来"看起来一样，所以不合并。
    """
    by_key = {item.key: item for item in results}
    claims: list[dict[str, Any]] = []

    band = by_key[PRICE_BAND]
    if band.ok:
        claims.append(
            {
                "text": (
                    f"竞品中位价 {_money(band.value['p50'])}，"
                    f"价格区间 {_money(band.value['p25'])}–{_money(band.value['p75'])}"
                ),
                "metric_keys": [PRICE_BAND],
                "evidence_ids": _evidence(band),
            }
        )

    gap = by_key[PRICE_GAP]
    if gap.ok:
        own = _money(gap.value["own_price"])
        p50 = _money(gap.value["competitor_p50"])
        ratio = gap.value["gap"]
        # 负数必须原样写出（"价差 -10.0%"），不能写成"低于 10.0%"：
        # 门禁按符号比对，把 -0.1 写成正的 10% 会被判成编造数字。这不是门禁的毛病——
        # 符号写错本来就该拦，只是模板得按数值的真实符号说话。
        shown = _pct(ratio)
        if Decimal(shown) == 0:
            # 差到显示成 0.0% 时，"高出 0.0%"是句废话，不如直接说持平
            text = f"竞品中位价 {p50}，自家 {own}，与竞品中位持平"
        elif float(ratio) > 0:
            text = f"竞品中位价 {p50}，自家 {own}，高出 {shown}%"
        else:
            text = f"竞品中位价 {p50}，自家 {own}，价差 {shown}%（自家更低）"
        claims.append({"text": text, "metric_keys": [PRICE_BAND, PRICE_GAP], "evidence_ids": _evidence(gap)})

    change = by_key[PRICE_CHANGE_RATE]
    if change.ok:
        claims.append(
            {
                "text": (
                    f"窗口内变价 {change.value['changes']} 次，"
                    f"占可观测间隔的 {_pct(change.value['rate'])}%"
                ),
                "metric_keys": [PRICE_CHANGE_RATE],
                "evidence_ids": _evidence(change),
            }
        )

    velocity = by_key[REVIEW_VELOCITY]
    if velocity.ok:
        if velocity.reason == "review-count-decreased":
            # 平台清理评论和需求下滑在数据上同形，措辞必须保留这个歧义
            text = "评论数在窗口内下降，日均增量按 0 计（清理评论与需求下滑不可区分）"
        else:
            text = (
                f"评论数日均增加 {velocity.value['per_day']} 条，"
                f"{velocity.value['days']} 天累计 {velocity.value['delta']} 条"
            )
        claims.append(
            {
                "text": text,
                "metric_keys": [REVIEW_VELOCITY],
                "evidence_ids": _evidence(velocity),
            }
        )

    quality = by_key[LISTING_QUALITY]
    if quality.ok:
        claims.append(
            {
                "text": f"Listing 质量分 {quality.value['score']}，扣分项见明细",
                "metric_keys": [LISTING_QUALITY],
                "evidence_ids": _evidence(quality),
            }
        )

    return claims


def build_actions(results: Sequence[MetricResult]) -> list[dict[str, Any]]:
    """建议只有文案，没有写操作。

    改价在本项目必须走 `price_change_task` 申请单，竞品模块不开旁路——
    一个"分析"模块如果能直接改价，它就不再是分析模块了。
    """
    by_key = {item.key: item for item in results}
    gap = by_key[PRICE_GAP]
    quality = by_key[LISTING_QUALITY]
    change = by_key[PRICE_CHANGE_RATE]

    actions: list[dict[str, Any]] = []
    if gap.ok:
        ratio = float(gap.value["gap"])
        score = float(quality.value["score"]) if quality.ok else None
        if ratio > 0 and score is not None and score < QUALITY_SHORTFALL:
            actions.append(
                {
                    "text": "先补齐主图与 A+ 再谈降价：页面短板没修，降价只是把价差换成亏损",
                    "basis": [PRICE_GAP, LISTING_QUALITY],
                }
            )
        elif ratio > 0:
            actions.append(
                {
                    "text": "价格无优势、页面也无明显短板，优先用组合装或赠品制造差异，避免直接跟价",
                    "basis": [PRICE_GAP],
                }
            )
        elif ratio < 0:
            actions.append(
                {
                    "text": "价格已有优势，优先把这个优势写进主图与标题，而不是继续让价",
                    "basis": [PRICE_GAP],
                }
            )

    if change.ok and float(change.value["rate"]) >= FREQUENT_CHANGE_RATE:
        actions.append(
            {
                "text": "竞品调价频繁，建议设价格监控阈值，不要逐次跟价",
                "basis": [PRICE_CHANGE_RATE],
            }
        )

    if not actions:
        actions.append(
            {"text": "样本不足或指标缺失，暂不给动作建议：先补足快照再生成", "basis": []}
        )
    return actions


def _serialize_metric(result: MetricResult) -> dict[str, Any]:
    return {
        "key": result.key,
        "status": result.status,
        "value": dict(result.value),
        "reason": result.reason,
        "evidence_ids": list(result.evidence_ids),
    }


def _serialize_warning(item: metrics.DataWarning) -> dict[str, Any]:
    return {
        "code": item.code,
        "severity": item.severity,
        "message": item.message,
        "evidence_ids": list(item.evidence_ids),
    }


def generate(
    session: Session,
    clock,
    target: CompetitorTarget,
    period_start: date,
    period_end: date,
) -> CompetitorReport:
    """算指标 → 写结论 → 过门禁 → 落库。任一环节失败，这次报告整体不落。"""
    results, own = service.recompute_metrics(session, clock, target, period_start, period_end)
    points = metrics.load_points(session, target.id, period_start, period_end)
    warnings = metrics.detect_warnings(points)
    known_evidence = {point.evidence for point in points}

    # 门禁在构造 payload 之前跑：它可能抛 422，那样连报告对象都不该存在
    guarded, stats = guard_claims(build_claims(results), results, known_evidence)
    actions = build_actions(results)

    report_id = ulid()
    payload: dict[str, Any] = {
        "report_id": report_id,
        "target": {
            "id": target.id,
            "code": target.target_code,
            "marketplace": target.marketplace,
            "own_sku": target.own_sku,
            "match_status": target.match_status,
            "own_price": str(own.price) if own else None,
        },
        "period": {
            "start": period_start.isoformat(),
            "end": period_end.isoformat(),
            # 样本量放顶层：它是这份报告最大的局限，藏在明细里就不会有人看
            "sample_days": len(points),
        },
        "coverage": {
            "ok": len([item for item in results if item.ok]),
            "insufficient": len([item for item in results if not item.ok]),
            "total": len(METRIC_KEYS),
        },
        "data_quality": "suspect" if warnings else "clean",
        "data_warnings": [_serialize_warning(item) for item in warnings],
        "wording": "template",
        # P0 的措辞本来就用模板，不叫降级。CA-07 之后这里表示"该调模型但没调成"。
        "degraded": False,
        "metrics": [_serialize_metric(item) for item in results],
        "claims": guarded,
        "actions": actions,
        "stats": stats.as_dict(),
        "generated_at": clock.now().isoformat(),
    }

    row = CompetitorReport(
        id=report_id,
        target_id=target.id,
        period_start=period_start,
        period_end=period_end,
        payload_json=payload,
        # P0 的措辞本来就用模板，不算"降级"。degraded 留给 CA-07：
        # 那时它表示"本该调模型但没调成"，而不是"这一版就是这么做的"。
        degraded=False,
        generated_at=clock.now(),
    )
    session.add(row)
    session.flush()
    return row


def history(
    session: Session,
    target_id: str,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[CompetitorReport], int]:
    """某个竞品目标的全部报告版本，按生成时间倒序。

    这里不做"只取最新一版"的便利封装：同一周期反复生成是刻意的行为（换了一版
    数据、改了算法），页面要能把这些版本并排列出来，而不是让旧版悄悄消失。

    排序带 `id` 兜底：`generated_at` 在同一次请求里可能撞同一毫秒，只按时间排
    会让分页在两页之间重复或漏掉一条。
    """
    total = session.scalar(
        select(func.count()).select_from(CompetitorReport).where(CompetitorReport.target_id == target_id)
    )
    rows = session.scalars(
        select(CompetitorReport)
        .where(CompetitorReport.target_id == target_id)
        .order_by(CompetitorReport.generated_at.desc(), CompetitorReport.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows), int(total or 0)


def load(session: Session, report_id: str) -> CompetitorReport | None:
    """按 id 取回某一版报告。`payload_json` 是当时算出来的原文，不做二次加工。"""
    return session.get(CompetitorReport, report_id)
