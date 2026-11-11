"""销量变化诊断：窗口对比、活动实测、排除表。

这个模块和 `core/calc/profit.py` 是一对反例，值得放在一起看：

- 利润能**精确**归因，因为净利是一条纯加性的恒等式，六项拆完残差恒为 0；
- 销量**不能**精确分解，因为各因素会重叠：缺货那几天同时也没做活动，
  活动结束后的回落又和自然趋势混在一起，强行加总必然重复计算。

所以这里只做三件事：把窗口变化算准、把每个候选解释能解释多少算成上界、
把剩下的部分明说是"无法解释"。宁可给出一个"至少有这么多说不清"的下界，
也不拼一个看起来很完整、其实每项都在重复计算的四则运算。

三件查了数据之后决定不做的事：

1. **不从库存流水反推「缺货天数」。** `inventory_ledger.qty_after` 是**批次级**快照，
   事件稀疏（没有变动的日子没有行），而且逐行的 `qty_delta` 与 `qty_after` 的变化
   对不上（-30 之后 qty_after=270，紧接着 -10 之后变成 290）。拿它加总出"某天可售为 0"，
   得到的是一串看着很专业、其实不成立的假数。快照表 `inventory_snapshot` 只有当前版本。
   所以"期内是否断货"在本系统里是**未知项**，只能给"期内有没有入库/报废/调拨"作旁证。
2. **不做销量的精确分解。** 理由同上：没有恒等式就没有精确分摊。
3. **不解释流量。** 全库没有曝光、点击、会话数据，`sales_daily` 只有 `qty`。
   "为什么没流量"在这里的正确答案是"判断不了"——不是编一个原因。

分母口径（写死，不提供选项）：

- 分母是**计入天数** = min(窗口自然天数, 从该 SKU 第一条销售记录到窗口末的天数)。
  上架之前的日子不计入：把它当"那天卖了 0 件"会凭空造出一个跌幅。
- 上架之后、没有销售记录的日子**计入且按 0 算**。那可能是真没卖，也可能断货，
  两种情况都不该从分母里剔除——剔掉会让"断货期间"看起来业绩更好。
- `covered_days`（真正有记录的天数）单独返回，只作数据缺口指标，不参与分母。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel

from core.calc.base import CalcResult, formula

# 判定阈值。集中在这里而不是散在判定函数里，因为排除表里每一句"能解释 / 不能解释"
# 都要引用同一个数，而这些阈值也会出现在假设的反证条件里——
# 阈值抄成两份，就会出现"假设说不足 5% 不成立、判定却按 3% 算"这种自相矛盾。
THRESHOLDS: dict[str, float] = {
    "min_change_pct": 5.0,  # 日均变化不足 5% 视为持平，不做诊断
    "min_sample_days": 4,  # 窗口内计入天数少于 4 天，变化率不可信
    "promo_met_ratio": 0.90,  # 实测 uplift ≥ 计划 × 0.9 算达标
    "promo_decay_ratio": 0.85,  # 末日/首日 uplift < 0.85 判为衰减
    "price_landed_tolerance": 0.01,  # 价差在 1 分钱以内算已落地
    "refund_pp": 1.0,  # 退款率变化超过 1pp 才值得提
    "material_daily": 0.5,  # 折算影响不足 0.5 件/天视为不显著
}


class WindowStat(BaseModel):
    """一个窗口内的销量与它可用的天数。"""

    label: str
    start: date
    end: date
    qty: int = 0
    # 计入天数（分母）。已剔除该 SKU 尚未开始记录的日期。
    days: int = 0
    # 其中有实际销售记录的天数。只作数据缺口指标，不进分母。
    covered_days: int = 0
    first_record: date | None = None

    def avg(self) -> float | None:
        return round(self.qty / self.days, 4) if self.days > 0 else None

    def brief(self) -> dict:
        return {
            "label": self.label,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "qty": self.qty,
            "days": self.days,
            "covered_days": self.covered_days,
            "avg_daily": self.avg(),
            "first_record": self.first_record.isoformat() if self.first_record else None,
        }


class WindowCompare(CalcResult):
    near: dict = {}
    far: dict = {}
    delta_daily: float | None = None
    change_rate: float | None = None
    direction: str = "flat"
    # 变化率是否可信：天数够不够、基期日均是不是小到算不出比例
    sufficient: bool = False
    notes: list[str] = []


@formula("sales_window_compare")
def window_compare(near: WindowStat, far: WindowStat) -> WindowCompare:
    """两个等长窗口的日均销量对比。

    用日均而不是总量，是因为两个窗口可能有不同的"计入天数"（SKU 中途上架）。
    但日均也**不消除**周末与月初月末的节奏差——两周窗口恰好同构时无妨，
    只覆盖一周时会带进星期效应，这一点写进 notes，不假装它不存在。
    """
    near_avg = near.avg()
    far_avg = far.avg()
    notes: list[str] = []

    delta = round(near_avg - far_avg, 4) if near_avg is not None and far_avg is not None else None
    # 基期日均太小（比如 0.2 件/天）时，比例会放大成 300% 这种吓人的数，
    # 而实际只差 0.6 件。这种情况只给差额，不给比例。
    rate = round(delta / far_avg, 4) if delta is not None and far_avg and far_avg >= 1.0 else None
    direction = "flat" if not delta else ("up" if delta > 0 else "down")

    if near.days < THRESHOLDS["min_sample_days"]:
        notes.append(f"近窗口只有 {near.days} 天可计入（少于 {int(THRESHOLDS['min_sample_days'])} 天），变化率不可信")
    if far.days < THRESHOLDS["min_sample_days"]:
        notes.append(f"基窗口只有 {far.days} 天可计入（少于 {int(THRESHOLDS['min_sample_days'])} 天），变化率不可信")
    if near.covered_days < near.days:
        notes.append(f"近窗口 {near.days} 天中有 {near.days - near.covered_days} 天没有销售记录（按 0 计入）")
    if far.covered_days < far.days:
        notes.append(f"基窗口 {far.days} 天中有 {far.days - far.covered_days} 天没有销售记录（按 0 计入）")
    if far.first_record and far.first_record > far.start:
        notes.append(f"该 SKU 首条销售记录为 {far.first_record.isoformat()}，此前的日期未计入分母")

    sufficient = (
        near.days >= THRESHOLDS["min_sample_days"]
        and far.days >= THRESHOLDS["min_sample_days"]
        and near_avg is not None
        and far_avg is not None
    )

    return WindowCompare(
        value=delta,
        unit="件/天",
        inputs={"near": near.brief(), "far": far.brief()},
        formula_id="sales_window_compare",
        near=near.brief(),
        far=far.brief(),
        delta_daily=delta,
        change_rate=rate,
        direction=direction,
        sufficient=sufficient,
        notes=notes,
        steps=[
            {"expr": f"{near.label}销量 ÷ {near.days} 天", "value": f"{near_avg}"},
            {"expr": f"{far.label}销量 ÷ {far.days} 天", "value": f"{far_avg}"},
            {"expr": "日均差额", "value": f"{delta}"},
        ],
        note=(
            "分母是计入天数（已剔除 SKU 上架前的日期），不是窗口自然天数，也不是有记录的天数。"
            "日均不消除周末与月初月末的节奏差。"
        ),
    )


class PromoObserved(CalcResult):
    sku: str = ""
    plan_start: date | None = None
    plan_end: date | None = None
    status: str = ""
    planned_uplift: float | None = None
    baseline_daily: float | None = None
    baseline_days: int = 0
    days_observed: int = 0
    qty_during: int = 0
    avg_during: float | None = None
    observed_uplift: float | None = None
    first_uplift: float | None = None
    last_uplift: float | None = None
    decay_ratio: float | None = None
    # 均值是否达标 / 是否在衰减，两个维度分开，不合成一个枚举——
    # "达标且在衰减"和"不达标但稳定"的下一步动作完全不同。
    met: bool | None = None
    decaying: bool = False
    verdict: str = "insufficient"
    daily: list[dict] = []


@formula("promotion_uplift")
def promotion_uplift(
    baseline_daily: float | None,
    baseline_days: int,
    daily_qty: list[tuple[date, int]],
    planned_uplift: float,
    sku: str = "",
    plan_start: date | None = None,
    plan_end: date | None = None,
    status: str = "",
) -> PromoObserved:
    """活动期的实测销量倍数。

    为什么必须给**逐日** uplift，而不只给一个均值：
    演示数据里 SKU-E 活动期均值是基期的 2.46 倍，正好压在计划值 2.4 之上，
    只报均值会得出"活动完全符合预期"。逐日看是 2.85 → 2.01：
    第一天的效果已经过去，剩下的是自然流量与惯性。
    均值在这里不是"概括"，是**掩盖**。衰减率比均值更能说明活动还剩多少力气。
    """
    if baseline_daily is None or baseline_days < 2 or not daily_qty:
        return PromoObserved(
            value=None,
            unit="倍",
            inputs={
                "baseline_daily": baseline_daily,
                "baseline_days": baseline_days,
                "days": len(daily_qty),
                "planned_uplift": planned_uplift,
            },
            formula_id="promotion_uplift",
            sku=sku,
            plan_start=plan_start,
            plan_end=plan_end,
            status=status,
            planned_uplift=planned_uplift,
            baseline_daily=baseline_daily,
            baseline_days=baseline_days,
            verdict="insufficient",
            note="活动前样本不足（少于 2 天）或活动期内没有销量记录，算不出实测倍数",
        )

    base = baseline_daily
    rows: list[dict] = []
    for day, qty in daily_qty:
        rows.append({"date": day.isoformat(), "qty": qty, "uplift": round(qty / base, 4)})

    qty_during = sum(qty for _, qty in daily_qty)
    avg_during = round(qty_during / len(daily_qty), 4)
    observed = round(avg_during / base, 4)
    first_uplift = rows[0]["uplift"]
    last_uplift = rows[-1]["uplift"]
    # 首位为 0 时比值没有意义（不是"衰减到 0 倍"，是当天没卖）。宁可给 None。
    decay = round(last_uplift / first_uplift, 4) if first_uplift else None
    met = observed >= planned_uplift * THRESHOLDS["promo_met_ratio"]
    decaying = decay is not None and decay < THRESHOLDS["promo_decay_ratio"]

    # 均值达标但在衰减要单独一档：报告里写"符合预期"会让读者以为活动还有力气，
    # 而末日倍数已经掉回去了。`met` / `decaying` 两个布尔仍然分开保留。
    if met and decaying:
        verdict = "met_but_decaying"
    elif met:
        verdict = "met"
    else:
        verdict = "below"

    return PromoObserved(
        value=observed,
        unit="倍",
        inputs={
            "baseline_daily": base,
            "baseline_days": baseline_days,
            "qty_during": qty_during,
            "days": len(daily_qty),
            "planned_uplift": planned_uplift,
        },
        formula_id="promotion_uplift",
        sku=sku,
        plan_start=plan_start,
        plan_end=plan_end,
        status=status,
        planned_uplift=planned_uplift,
        baseline_daily=base,
        baseline_days=baseline_days,
        days_observed=len(daily_qty),
        qty_during=qty_during,
        avg_during=avg_during,
        observed_uplift=observed,
        first_uplift=first_uplift,
        last_uplift=last_uplift,
        decay_ratio=decay,
        met=met,
        decaying=decaying,
        verdict=verdict,
        daily=rows,
        steps=[
            {"expr": "活动前日均", "value": f"{base}"},
            {"expr": f"活动期 {len(daily_qty)} 天总量 ÷ 天数", "value": f"{avg_during}"},
            {"expr": "实测倍数", "value": f"{observed}"},
            {"expr": "首日 / 末日倍数", "value": f"{first_uplift} / {last_uplift}"},
        ],
        note=(
            "实测倍数 = 活动期日均 ÷ 活动前日均。计划值 `uplift_ratio` 描述的是销量倍数，"
            "与折扣率不能互推。衰减率为末日倍数 ÷ 首日倍数，接近 1 才算活动余力未退。"
        ),
    )


def _pct(value: Any) -> str:
    """退款率的人类可读写法。

    None 不能落成 `None%` 或 `0.0%`：前者让人以为系统算出了一个叫 None 的值，
    后者把"没有订单"说成了"零退款"。这两种都是把缺失伪装成数据。
    """
    return "无订单" if value is None else f"{float(value) * 100:.2f}%"


class ExclusionItem(BaseModel):
    code: str
    label: str
    # explain：能解释销量变化；consistency：状态与事实对不上，要人看一眼；
    # boundary：数据边界，说明结论在哪儿不可信
    kind: str = "explain"
    # confirmed 确定成立 / partial 只解释一部分 / ruled_out 查过不是它 / unable 缺数据判不了
    verdict: str = "unable"
    detail: str = ""
    # 按基期日均折算，这一项最多能解释多少件/天。None = 无法量化（不是 0）
    explained_daily: float | None = None
    # upper_bound：因素之间重叠，真实值更小；indicative：只作方向参考
    bound: str = "none"


class ExclusionTable(CalcResult):
    items: list[ExclusionItem] = []
    delta_daily: float | None = None
    attributed_daily: float | None = None
    unexplained_daily: float | None = None
    # 已解释的量超过实际变化 → 因素重叠，说明这是上界
    overlap: bool = False
    summary: str = ""


@formula("sales_exclusion_table")
def exclusion_table(facts: dict[str, Any]) -> ExclusionTable:
    """逐项排除，最后留下说不清的部分。

    每一项都给四种判定之一，其中 `ruled_out` 和 `unable` 与 `confirmed` 一样重要：
    诊断的价值有一半在于"这几个都不是它"，而不只是"我猜是这个"。

    `explained_daily` 是**上界**：缺货那几天通常也没做活动，活动结束后回落又和
    自然趋势重叠，各自的折算相加会重复计算。所以总和超过实际变化时，
    这里不掩盖，而是把 `overlap` 标出来——读者看到"已解释 3.2 件/天 > 实际跌 2.1 件/天"
    就该知道真实归属只有一次，剩下的判断需要人来做。
    """
    near = facts.get("near") or {}
    far = facts.get("far") or {}
    delta = facts.get("delta_daily")
    far_avg = float(far.get("avg_daily") or 0.0)
    far_days = int(far.get("days") or 0)
    near_days = int(near.get("days") or 0)
    listing = facts.get("listing") or {}
    price = facts.get("price") or {}
    promo = facts.get("promotion") or {}
    stock = facts.get("stock") or {}
    refund = facts.get("refund") or {}
    data = facts.get("data") or {}

    items: list[ExclusionItem] = []

    # ---- 数据边界：先立边界，再谈结论 ------------------------------------
    first_record = data.get("first_record")
    change_rate = facts.get("change_rate")
    if change_rate is not None and abs(float(change_rate)) * 100 < THRESHOLDS["min_change_pct"]:
        # 3% 的波动在日销里天天都有。把它包装成"诊断发现"会训练出一种坏习惯：
        # 每打开一次页面都觉得有事情发生，于是真的有事时反而没人看。
        items.append(
            ExclusionItem(
                code="WITHIN_NOISE",
                label="变化幅度在正常波动范围内",
                kind="boundary",
                verdict="confirmed",
                detail=(
                    f"日均变化 {round(float(change_rate) * 100, 2)}%，未超过 "
                    f"{THRESHOLDS['min_change_pct']}% 的显著线；这个量级通常是单日大单或周末节奏造成的"
                ),
                bound="indicative",
            )
        )
    if near_days < THRESHOLDS["min_sample_days"] or far_days < THRESHOLDS["min_sample_days"]:
        items.append(
            ExclusionItem(
                code="SHORT_SAMPLE",
                label="样本天数不足",
                kind="boundary",
                verdict="confirmed",
                detail=(
                    f"近窗口可计入 {near_days} 天、基窗口 {far_days} 天；"
                    f"低于 {int(THRESHOLDS['min_sample_days'])} 天时变化率会被单日波动主导"
                ),
                bound="indicative",
            )
        )
    if first_record and far.get("start") and str(first_record) > str(far.get("start")):
        items.append(
            ExclusionItem(
                code="LATE_FIRST_RECORD",
                label="销售记录起始晚于窗口",
                kind="boundary",
                verdict="confirmed",
                detail=(
                    f"该 SKU 首条销售记录为 {first_record}，早于它的日期未计入分母；"
                    "这类 SKU 的基期日均只代表上架后的表现，不代表完整窗口"
                ),
                bound="indicative",
            )
        )

    # ---- 下架 / 暂停 ------------------------------------------------------
    status = str(listing.get("status") or "")
    near_avg = float(near.get("avg_daily") or 0.0)
    if status and status != "live":
        if delta is not None and delta < 0:
            # 状态变更时间不可知（表里只有当前状态，没有状态历史），
            # 只能按"整个近窗口都不在售"折算，这一定是高估，所以标 upper_bound。
            items.append(
                ExclusionItem(
                    code="LISTING_NOT_LIVE",
                    label=f"Listing 状态为 {status}（不在售）",
                    kind="explain",
                    verdict="confirmed",
                    detail=(
                        f"当前状态 {status}，这个状态下的曝光与加购都会中断；"
                        "系统没有状态变更历史，无法判定它从哪天开始，按整窗口折算"
                    ),
                    explained_daily=round(far_avg, 4) if far_avg else None,
                    bound="upper_bound",
                )
            )
        else:
            # 状态说不在售、销量却没掉甚至更高——这是状态与事实对不上，
            # 不是下跌的原因（本来就没跌），但它本身是个必须有人看一眼的矛盾。
            items.append(
                ExclusionItem(
                    code="LISTING_NOT_LIVE",
                    label=f"Listing 状态为 {status}，但仍有出货",
                    kind="consistency",
                    verdict="confirmed" if near_avg >= 1 else "unable",
                    detail=(
                        f"状态是 {status}，近窗口日均仍有 {near_avg} 件。"
                        "要么状态没同步到平台，要么停的只是某个店铺或市场；"
                        "这两种情况的下一步动作完全不同，不能靠猜"
                        if near_avg >= 1
                        else f"状态是 {status}，近窗口日均 {near_avg} 件，与下架状态一致"
                    ),
                    bound="indicative",
                )
            )
    elif status == "live":
        items.append(
            ExclusionItem(
                code="LISTING_NOT_LIVE",
                label="Listing 在售状态",
                kind="explain",
                verdict="ruled_out",
                detail=f"状态为 live（{listing.get('store') or '—'}），不是下架导致",
            )
        )

    # ---- 促销：结束后回落 / 进行中未达标 / 衰减 ---------------------------
    far_promo_days = int(promo.get("far_days_covered") or 0)
    near_promo_days = int(promo.get("near_days_covered") or 0)
    observed_uplift = promo.get("observed_uplift")
    planned = promo.get("planned_uplift")

    # 活动类因素的符号约定与 delta 一致：正数表示它推动了上涨，负数表示它拖出了下跌。
    # 把活动折算成"件/天"用的是反推自然水平：
    # 活动期日均 = 自然日均 × 实测倍数，所以 自然日均 ≈ 活动期日均 ÷ 实测倍数。
    # 这是估算，标 upper_bound。
    lift = float(observed_uplift) if observed_uplift else None

    if far_promo_days > 0 and near_promo_days == 0 and far_days > 0:
        natural = round(far_avg / lift, 4) if lift and lift > 0 else None
        share = far_promo_days / far_days
        explained = round((natural - far_avg) * share, 4) if natural is not None else None
        falling = bool(delta is not None and delta < 0)
        items.append(
            ExclusionItem(
                code="PROMO_ENDED",
                label="促销活动已结束，活动期抬高的基数回落",
                kind="explain",
                verdict=("confirmed" if falling and explained else "ruled_out") if explained is not None else "partial",
                detail=(
                    (
                        f"基窗口有 {far_promo_days} 天处于活动期（实测 {lift} 倍），近窗口没有活动覆盖；"
                        f"按倍数反推自然日均约 {natural} 件/天，活动结束后回落到这个水平是算术上的必然"
                    )
                    if explained is not None
                    else f"基窗口有 {far_promo_days} 天处于活动期，近窗口没有活动覆盖，但活动期实测倍数算不出来"
                ),
                explained_daily=explained,
                bound="upper_bound",
            )
        )
    elif near_promo_days > 0:
        met = promo.get("met")
        natural = far_avg
        share = near_promo_days / near_days if near_days else 0
        explained = round(natural * share * (lift - 1), 4) if lift and lift > 1 else None
        rising = bool(delta is not None and delta > 0)
        if rising:
            stance = "，变化方向与活动一致"
        elif delta is not None and delta < 0:
            stance = "，但销量仍在跌——活动没能托住"
        else:
            # 持平是最容易被忽略的一种：活动跑了几天，日均一件没多。
            # 这时候"活动有效"的假设已经被数据否掉了，只是没人去说。
            stance = "，但两窗口日均一件不差，活动没有带来任何增量"
        items.append(
            ExclusionItem(
                code="PROMO_LIVE",
                label="促销活动抬高了本期销量" if rising else "促销活动进行中",
                kind="explain",
                # 方向一致才算它解释；销量在跌或持平而活动在跑，说明活动没托住，
                # 这时它是"反方向的因素"，不能拿来解释下跌。
                verdict="confirmed" if rising and explained else ("ruled_out" if not rising else "partial"),
                detail=(
                    f"近窗口有 {near_promo_days} 天在活动期内（实测 {lift} 倍、计划 {planned} 倍），"
                    f"基窗口没有活动覆盖；活动覆盖了 {near_promo_days}/{near_days} 天" + stance
                ),
                explained_daily=explained if rising else None,
                bound="upper_bound",
            )
        )
        if met is False and observed_uplift is not None:
            items.append(
                ExclusionItem(
                    code="PROMO_UNDERPERFORM",
                    label="活动未达计划倍数",
                    kind="consistency",
                    verdict="confirmed",
                    detail=(
                        f"计划 {planned} 倍、实测 {observed_uplift} 倍，差 "
                        f"{round(float(planned or 0) - float(observed_uplift), 2)} 倍；"
                        "它只说明活动没有拉动销量，不解释销量本身为什么变"
                    ),
                    bound="indicative",
                )
            )
    else:
        items.append(
            ExclusionItem(
                code="PROMO_ENDED",
                label="促销活动结束回落",
                kind="explain",
                verdict="ruled_out",
                detail="两个窗口都没有活动覆盖，销量变化与促销节奏无关",
            )
        )

    if promo.get("decaying") and observed_uplift is not None:
        items.append(
            ExclusionItem(
                code="PROMO_DECAYING",
                label="活动期内效果逐日衰减",
                kind="consistency",
                verdict="confirmed",
                detail=(
                    f"首日 {promo.get('first_uplift')} 倍、末日 {promo.get('last_uplift')} 倍，"
                    f"衰减到 {promo.get('decay_ratio')}；均值仍可能达标，但活动余力已经退了"
                ),
                bound="indicative",
            )
        )

    # ---- 调价：落地与否 --------------------------------------------------
    price_status = str(price.get("status") or "")
    if price_status == "applied" and price.get("landed") is False:
        items.append(
            ExclusionItem(
                code="PRICE_NOT_LANDED",
                label="调价单已标记生效，但页面价没变",
                kind="consistency",
                verdict="confirmed",
                detail=(
                    f"调价单 {price.get('task_no')} 状态为 applied、已于 {price.get('applied_at')} 生效，"
                    f"目标价 {price.get('target_price')}，但 Listing 现价仍是 {price.get('listing_price')}；"
                    "要么改价没同步到平台，要么有人又把价格改回来了"
                ),
                bound="indicative",
            )
        )
    elif price_status == "applied" and price.get("landed") is True:
        if delta is not None and delta < 0 and far_avg:
            items.append(
                ExclusionItem(
                    code="PRICE_CUT_NO_EFFECT",
                    label="降价已落地，但销量仍在下滑",
                    kind="explain",
                    # 它不解释下跌，反而排除了"降价能救"这条路，所以给 ruled_out
                    verdict="ruled_out",
                    detail=(
                        f"价格已从 {price.get('from_price')} 落到 {price.get('target_price')}，"
                        "销量仍在跌——价格不是这一轮变化的原因，继续降价缺乏依据"
                    ),
                )
            )
    elif price_status in {"pending", "approved"}:
        items.append(
            ExclusionItem(
                code="PRICE_NOT_EXECUTED",
                label="调价申请尚未执行",
                kind="consistency",
                verdict="confirmed",
                detail=(
                    f"调价单 {price.get('task_no')} 处于 {price_status}，"
                    "近窗口的销量变化发生在改价之前，与这次调价无关"
                ),
                bound="indicative",
            )
        )

    # ---- 库存：只当旁证，不当解释 ----------------------------------------
    receipts = int(stock.get("receipts") or 0)
    scraps = int(stock.get("scraps") or 0)
    transfers = int(stock.get("transfers") or 0)
    items.append(
        ExclusionItem(
            code="STOCKOUT",
            label="缺货导致的少卖",
            kind="explain",
            verdict="unable",
            detail=(
                "库存流水的 qty_after 是批次级快照、事件稀疏，跨批次加总不等于可售总量，"
                "快照表又只有当前版本，所以「期内哪几天断货」在本系统里判不了。"
                f"期内旁证：入库 {receipts} 次、报废 {scraps} 次、调拨出 {transfers} 次，当前余额 {stock.get('current_qty')}"
            ),
            bound="none",
        )
    )

    # ---- 退款 -------------------------------------------------------------
    refund_delta = refund.get("delta_pp")
    near_orders = int(refund.get("near_orders") or 0)
    far_orders = int(refund.get("far_orders") or 0)
    if near_orders < 3 or far_orders < 3:
        # 两个窗口各不到 3 单时，一笔退款就能让退款率跳 30pp。
        # 这种数不是信号，是噪声——宁可判"不可比"，也不给人一个能拿去追责的比例。
        items.append(
            ExclusionItem(
                code="REFUND_UP",
                label="退款率",
                kind="consistency",
                verdict="unable",
                detail=(
                    f"近窗口 {near_orders} 单、基窗口 {far_orders} 单，样本太少："
                    f"退款率 {_pct(refund.get('far_rate'))} → {_pct(refund.get('near_rate'))} 里，"
                    "一笔退款就能造成几十个百分点的跳变，不构成可比较的口径"
                ),
                bound="indicative",
            )
        )
    elif refund_delta is not None and abs(float(refund_delta)) >= THRESHOLDS["refund_pp"]:
        rising = float(refund_delta) > 0
        items.append(
            ExclusionItem(
                code="REFUND_UP",
                label="退款率上升" if rising else "退款率下降",
                kind="consistency",
                verdict="confirmed",
                detail=(
                    f"退款率 {_pct(refund.get('far_rate'))} → {_pct(refund.get('near_rate'))}（{refund_delta}pp）；"
                    + (
                        "退款不直接扣当期销量，但会拖累链接权重与复购，值得单独看一眼"
                        if rising
                        else "退款率大幅下降通常是好事，但也要确认不是退款单据没录进来"
                    )
                ),
                bound="indicative",
            )
        )
    elif refund_delta is not None:
        items.append(
            ExclusionItem(
                code="REFUND_UP",
                label="退款率",
                kind="consistency",
                verdict="ruled_out",
                detail=f"退款率变化 {refund_delta}pp，未超过 {THRESHOLDS['refund_pp']}pp 的关注线",
            )
        )

    # ---- 汇总 -------------------------------------------------------------
    explain_items = [item for item in items if item.kind == "explain" and item.verdict in {"confirmed", "partial"}]
    quantified = [item.explained_daily for item in explain_items if item.explained_daily]
    attributed = round(sum(quantified), 4) if quantified else None
    unexplained = round(float(delta) - (attributed or 0.0), 4) if delta is not None else None
    overlap = bool(delta and attributed and abs(attributed) > abs(float(delta)) * 1.0001)

    summary = _summary(delta, change_rate, attributed, unexplained, overlap, explain_items)

    return ExclusionTable(
        value=unexplained,
        unit="件/天",
        inputs={
            "near": near,
            "far": far,
            "delta_daily": delta,
            "listing_status": status,
            "price_status": price_status,
            "promo": {
                "near_days_covered": near_promo_days,
                "far_days_covered": far_promo_days,
                "observed_uplift": observed_uplift,
                "planned_uplift": planned,
            },
        },
        formula_id="sales_exclusion_table",
        items=items,
        delta_daily=delta,
        attributed_daily=attributed,
        unexplained_daily=unexplained,
        overlap=overlap,
        summary=summary,
        note=(
            "explained_daily 是上界：各因素会重叠（缺货那几天通常也没做活动），"
            "相加会重复计算。因此 unexplained 是「至少还有这么多说不清」，不是精确残差。"
            "库存维度判不了断货，见 STOCKOUT 项说明。"
        ),
    )


def _summary(
    delta: float | None,
    change_rate: float | None,
    attributed: float | None,
    unexplained: float | None,
    overlap: bool,
    explain_items: list[ExclusionItem],
) -> str:
    if delta is None:
        return "两个窗口至少有一个没有可计入的天数，算不出日均变化。"
    if delta == 0:
        # "无法解释的部分就是这一整个变化"在变化为 0 时读起来像废话，
        # 而且会让读者以为系统什么都没查。持平本身就是结论。
        return "两窗口日均一件不差，没有需要解释的变化；下列维度已逐项核过，均未出现异动。"
    if change_rate is not None and abs(float(change_rate)) * 100 < THRESHOLDS["min_change_pct"]:
        return (
            f"日均变化 {round(float(change_rate) * 100, 2)}%，在正常波动范围内；"
            "下列维度逐项核过均无异动，不建议据此调整经营动作。"
        )
    if not explain_items:
        return f"日均变化 {delta} 件/天，列出的维度全部排除，无法解释的部分就是这一整个变化。"
    labels = "、".join(item.label for item in explain_items[:3])
    if overlap:
        return (
            f"日均变化 {delta} 件/天；能解释的因素加起来是 {attributed} 件/天，"
            f"已经超过实际变化——各项之间在重复计算，真实归属只有一次。涉及：{labels}。"
        )
    return (
        f"日均变化 {delta} 件/天，其中约 {attributed} 件/天能归到「{labels}」，"
        f"剩余 {unexplained} 件/天在这几个维度上都找不到解释。"
    )
