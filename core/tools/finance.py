"""财务域取数：利润口径的唯一实现。

这个文件存在的原因，和 `core/tools/query.py` 一样——**业务模块不许 import core.db**。
但多一层理由：利润报表与利润归因必须用同一个口径算，否则页面上写"本月净利 12.3 万"、
Agent 说"净利下滑 2.1 万"，两个数都对、却互相对不上，这种问题排查起来最费时间。

所以 `raw_books()` 是全系统唯一的月度损益聚合，`finance_ops.py` 的利润表也调它。
以前那份聚合写在路由文件里，只有报表一个调用方；现在多了归因，就必须下沉——
复制一份到工具层是"两周后两个数不一样"的标准起点。

口径（与利润表一致，三处注释都写死了同一句话）：

- 收入 = 成交额 − 退款；
- 商品成本 = 渠道日汇总里的成本额（发货件数 × 当时批次均价，报表不重算）；
- 平台费、广告费来自渠道日汇总（与结算单同源）；
- 其他费用 = 费用单里**除广告外**的科目。

广告费只有一个来源。费用单里也有广告账单，但那是"账单形态"，不是"投放发生额"；
两边都算会让利润表的广告费比渠道广告合计多出一截。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from core.calc.profit import (
    ProfitBook,
    attribute,
    channel_contribution,
    expense_composition,
    rate_bridge,
)
from core.db.models import FinChannelOrder, FinExpense, FinPeriod
from core.money import dec, q4
from core.tools.spec import SourceMeta, ToolContext

Z = Decimal("0")

# 费用科目中文名。与 `finance_ops.EXPENSE_LABEL` 保持同一套词——
# 两处名字不一致时，页面上叫"软件与工具"、归因里叫"tool"，
# 读的人会以为是两个科目。
EXPENSE_LABELS = {
    "advertising": "广告费",
    "logistics": "物流费",
    "storage": "仓储费",
    "salary": "人力费",
    "tool": "软件与工具",
    "tax": "税费",
    "other": "其他",
}


def _src(ctx: ToolContext, quality: str = "ok") -> SourceMeta:
    return SourceMeta(
        source_system="core:finance",
        snapshot_version=ctx.snapshot_version,
        as_of=ctx.clock.now(),
        quality_flag=quality,
    )


def months_back(today: date, count: int) -> list[str]:
    """最近 N 个自然月，升序。含当月。"""
    out: list[str] = []
    year, month = today.year, today.month
    for _ in range(count):
        out.append(f"{year}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(out))


def previous_period(period: str) -> str:
    """上一个自然月。跨年时不能靠 `month - 1` 硬算，`2026-01` 会得到 `2026-00`。"""
    year, month = (int(part) for part in period.split("-"))
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def month_end(period: str) -> date:
    year, month = (int(part) for part in period.split("-"))
    return date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)


def is_complete(period: str, today: date) -> bool:
    return today > month_end(period)


def raw_books(session, periods: Sequence[str]) -> dict[str, dict]:
    """按期间聚合损益六项。**全系统唯一的月度损益聚合**。

    传入的期间即使一条单据都没有，也返回一行零值——调用方按 key 取值时
    不必到处写 `.get(key, zero)`，那正是漏算一类费用的起点。
    """
    wanted = set(periods)
    books: dict[str, dict] = {
        key: {"gross": Z, "refund": Z, "cost": Z, "fee": Z, "ad": Z, "expense": Z} for key in periods
    }
    if not wanted:
        return books
    for row in session.execute(select(FinChannelOrder)).scalars():
        key = row.stat_date.strftime("%Y-%m")
        if key not in wanted:
            continue
        bucket = books[key]
        bucket["gross"] += dec(row.gross_amount)
        bucket["refund"] += dec(row.refund_amount)
        bucket["cost"] += dec(row.cost_amount)
        bucket["fee"] += dec(row.fee_amount)
        bucket["ad"] += dec(row.ad_amount)
    for row in session.execute(select(FinExpense)).scalars():
        # 广告费不从这里进：渠道日汇总里的广告额才是投放发生额
        if row.period in wanted and row.category != "advertising":
            books[row.period]["expense"] += dec(row.amount)
    return books


def raw_books_by_channel(session, periods: Sequence[str]) -> dict[str, dict[str, dict]]:
    """按渠道再切一层。渠道的"其他费用"无法归属到渠道（费用单没有渠道列），
    所以渠道净利只到 收入 − 成本 − 平台费 − 广告费，与利润表 by_channel 一致。"""
    wanted = set(periods)
    out: dict[str, dict[str, dict]] = defaultdict(dict)
    for row in session.execute(select(FinChannelOrder)).scalars():
        key = row.stat_date.strftime("%Y-%m")
        if key not in wanted:
            continue
        bucket = out[row.channel].setdefault(
            key, {"gross": Z, "refund": Z, "cost": Z, "fee": Z, "ad": Z, "expense": Z}
        )
        bucket["gross"] += dec(row.gross_amount)
        bucket["refund"] += dec(row.refund_amount)
        bucket["cost"] += dec(row.cost_amount)
        bucket["fee"] += dec(row.fee_amount)
        bucket["ad"] += dec(row.ad_amount)
    return {channel: dict(by_period) for channel, by_period in out.items()}


def raw_expenses_by_category(session, period: str) -> dict[str, Decimal]:
    """一个期间的费用构成（不含广告）。"""
    out: dict[str, Decimal] = defaultdict(lambda: Z)
    for row in session.execute(select(FinExpense).where(FinExpense.period == period)).scalars():
        if row.category == "advertising":
            continue
        out[row.category] += dec(row.amount)
    return dict(out)


def book_of(period: str, raw: dict) -> ProfitBook:
    return ProfitBook(
        period=period,
        gross=dec(raw.get("gross")),
        refund=dec(raw.get("refund")),
        cost=dec(raw.get("cost")),
        fee=dec(raw.get("fee")),
        ad=dec(raw.get("ad")),
        expense=dec(raw.get("expense")),
    )


# ---------------------------------------------------------------------------
# 工具：Agent 唯一取数入口
# ---------------------------------------------------------------------------


def get_profit_books(ctx: ToolContext, months: int = 4) -> tuple[dict, SourceMeta]:
    """最近 N 个月的损益账簿，含每个期间的完整性与关账状态。"""
    months = max(2, min(int(months), 12))
    today = ctx.clock.today()
    keys = months_back(today, months)
    books = raw_books(ctx.session, keys)
    statuses = {
        row.period: row.status for row in ctx.session.execute(select(FinPeriod)).scalars() if row.period in set(keys)
    }
    items = []
    for key in keys:
        book = book_of(key, books[key])
        items.append(
            {
                **book.brief(),
                "complete": is_complete(key, today),
                "days_elapsed": (
                    (today - date.fromisoformat(f"{key}-01")).days + 1 if not is_complete(key, today) else None
                ),
                "period_status": statuses.get(key, "missing"),
                "has_data": any(
                    books[key][field] != Z for field in ("gross", "refund", "cost", "fee", "ad", "expense")
                ),
            }
        )
    complete = [item["period"] for item in items if item["complete"] and item["has_data"]]
    return (
        {
            "months": months,
            "today": today.isoformat(),
            "items": items,
            "complete_periods": complete,
            "latest_complete_period": complete[-1] if complete else None,
            "partial_periods": [item["period"] for item in items if not item["complete"]],
        },
        _src(ctx),
    )


def _is_blank(book: dict) -> bool:
    """一期完全没有销售与费用记录（六项全零）。"""
    return all(dec(book.get(field)) == Z for field in ("gross", "refund", "cost", "fee", "ad", "expense"))


def _pick_periods(
    ctx: ToolContext, current_period: str | None, baseline_period: str | None
) -> tuple[str, str, list[str]]:
    """选对比期间。默认取**最近两个完整的、有数据的月份**，不取当月。

    这是这个功能最容易踩的坑：11 月 11 日打开页面，当月只过了 11 天。
    拿 11 月比 10 月，会得出"净利暴跌 60%"的结论，而真实原因只是月份没过完。
    所以默认跳过未过完的月份，并把"为什么跳过"记进 notes 里让人看得见。

    只有在库内找不到两个完整月时，才会退化到含未完整月的对比——
    退化必须被说出来，因为那时结论的可信度确实低了一档。
    """
    today = ctx.clock.today()
    notes: list[str] = []
    current = (current_period or "").strip()
    baseline = (baseline_period or "").strip()

    if not current:
        keys = months_back(today, 6)
        books = raw_books(ctx.session, keys)
        filled = [key for key in keys if any(books[key][f] != Z for f in ("gross", "expense", "cost"))]
        complete_filled = [key for key in filled if is_complete(key, today)]

        if len(complete_filled) >= 2:
            current, baseline = complete_filled[-1], complete_filled[-2]
            # 「完整月对完整月」的好处是可比，但如果基期一个月都没开张，
            # 这个好处就不存在了：比出来是"从 0 到 17 万"，回答了也没用。
            # 这时候宁可退一步用「完整月 vs 未过完的当月」，并靠日均口径把天数拉平——
            # 有信息的近似对比，比没有信息的精确对比有用。
            if _is_blank(books[baseline]) and filled and filled[-1] not in complete_filled:
                notes.append(
                    f"{baseline} 没有任何销售与费用记录，完整月对完整月的比较没有信息量，"
                    f"改用 {filled[-1]} 与 {current} 对比（前者未过完，请看日均口径）"
                )
                baseline, current = current, filled[-1]
            elif filled and filled[-1] not in complete_filled:
                notes.append(
                    f"{filled[-1]} 尚未过完（截至 {today.isoformat()}），已跳过；"
                    "要按未完整月比较，请显式指定期间，并注意两期天数不同"
                )
        elif len(complete_filled) == 1:
            current = complete_filled[0]
            baseline = previous_period(current)
            if _is_blank(books[baseline]) and filled and filled[-1] not in complete_filled:
                # 上一个完整月一条记录都没有，拿它当基期只会得出"从 0 到 N"。
                # 库里有未过完但当月有数时，宁可做一次带天数提示的近似对比。
                notes.append(
                    f"{baseline} 无任何销售与费用记录，不能作为基期；"
                    f"改用 {filled[-1]} 与 {current} 对比（前者未过完，以日均口径为准）"
                )
                baseline, current = current, filled[-1]
            else:
                notes.append(
                    f"库内只有一个完整月（{current}）有数据，基期取它的上一个自然月（{baseline}）；"
                    f"若 {baseline} 无记录是因为系统当时尚未上线，这个对比不成立"
                )
        elif filled:
            current, baseline = filled[-1], previous_period(filled[-1])
            notes.append("库内没有完整月数据，退化为最近一个有数据的月份与其上一月比较（含未完整月）")
        else:
            current, baseline = previous_period(today.strftime("%Y-%m")), months_back(today, 3)[0]
            notes.append("库内没有任何销售与费用记录，归因结果不可用")
    elif not baseline:
        baseline = previous_period(current)

    if not is_complete(current, today):
        notes.append(
            f"{current} 未过完（截至 {today.isoformat()}），与完整月相比少若干天，"
            "差额里有一部分只是天数差"
        )
    return current, baseline, notes


def _elapsed_days(period: str, today: date) -> tuple[int, bool]:
    """(该期间实际经过的天数, 是否完整)。未完整期间按 today 截断。"""
    start = date.fromisoformat(f"{period}-01")
    end = month_end(period)
    if today >= end:
        return (end - start).days + 1, True
    return (today - start).days + 1, False


def _daily_view(attr: dict, current: str, baseline: str, today: date) -> dict:
    """把两期折算成"日均"再比一次。

    为什么需要这个：月中打开页面时，当期只过了几天，和完整月直接比，
    差额里有很大一块只是"天数少"。折成日均能把天数拉平，
    但它**不消除季节性**（周末单量、月末冲量都还在），所以只作参考口径，
    正式报表的数不因此改变。这段话要跟着数字一起返回，否则会被人当成新口径。
    """
    cur_days, cur_full = _elapsed_days(current, today)
    base_days, base_full = _elapsed_days(baseline, today)
    if cur_days <= 0 or base_days <= 0:
        return {}

    # 用 brief() 里的键，不做二次命名映射——多一层映射就多一处能写错的地方
    fields = ("gross", "refund", "cost", "platform_fee", "ad_fee", "expense", "net_profit")
    cur = attr["current"]
    base = attr["baseline"]
    current_daily = {key: f"{dec(cur[key]) / cur_days:.4f}" for key in fields}
    baseline_daily = {key: f"{dec(base[key]) / base_days:.4f}" for key in fields}
    return {
        "elapsed_days": {"current": cur_days, "baseline": base_days},
        "complete": {"current": cur_full, "baseline": base_full},
        "current_daily": current_daily,
        "baseline_daily": baseline_daily,
        "net_change_daily": f"{dec(current_daily['net_profit']) - dec(baseline_daily['net_profit']):.4f}",
        "note": (
            "日均口径：把两期金额除以各自天数后相减，用于排除天数差。"
            "它不消除周末与月末的节奏差，只作参考，不改正式报表数。"
        ),
    }


def calc_profit_attribution(
    ctx: ToolContext,
    current_period: str | None = None,
    baseline_period: str | None = None,
) -> tuple[dict, SourceMeta]:
    """两期净利差异的六因素拆解。归因结论的唯一数字来源。"""
    current, baseline, notes = _pick_periods(ctx, current_period, baseline_period)
    keys = [baseline, current]
    books = raw_books(ctx.session, keys)
    result = attribute(book_of(current, books[current]), book_of(baseline, books[baseline]))
    payload = result.model_dump(mode="json", exclude={"computed_at"})
    today = ctx.clock.today()
    payload["notes"] = notes
    payload["today"] = today.isoformat()
    payload["daily_view"] = _daily_view(payload, current, baseline, today)
    return payload, _src(ctx)


def get_channel_contribution(
    ctx: ToolContext,
    current_period: str | None = None,
    baseline_period: str | None = None,
) -> tuple[dict, SourceMeta]:
    """按渠道拆净利变化，并标出新开/停掉的店。"""
    current, baseline, notes = _pick_periods(ctx, current_period, baseline_period)
    keys = [baseline, current]
    by_channel = raw_books_by_channel(ctx.session, keys)

    current_books: dict[str, ProfitBook] = {}
    baseline_books: dict[str, ProfitBook] = {}
    for channel, by_period in by_channel.items():
        if current in by_period:
            current_books[channel] = book_of(current, by_period[current])
        if baseline in by_period:
            baseline_books[channel] = book_of(baseline, by_period[baseline])

    result = channel_contribution(current_books, baseline_books)
    payload = result.model_dump(mode="json", exclude={"computed_at"})
    payload["notes"] = notes
    return payload, _src(ctx)


def get_rate_bridge(
    ctx: ToolContext,
    current_period: str | None = None,
    baseline_period: str | None = None,
) -> tuple[dict, SourceMeta]:
    """费率对比。金额因天数不同而不可比时，比率通常仍然可比。"""
    current, baseline, notes = _pick_periods(ctx, current_period, baseline_period)
    keys = [baseline, current]
    books = raw_books(ctx.session, keys)
    result = rate_bridge(book_of(current, books[current]), book_of(baseline, books[baseline]))
    payload = result.model_dump(mode="json", exclude={"computed_at"})
    payload["notes"] = notes
    return payload, _src(ctx)


def get_expense_composition(
    ctx: ToolContext,
    current_period: str | None = None,
    baseline_period: str | None = None,
) -> tuple[dict, SourceMeta]:
    """费用按科目对比。新增科目不会因为基期不存在而消失。"""
    current, baseline, notes = _pick_periods(ctx, current_period, baseline_period)
    result = expense_composition(
        raw_expenses_by_category(ctx.session, current),
        raw_expenses_by_category(ctx.session, baseline),
        current_period=current,
        baseline_period=baseline,
    )
    payload = result.model_dump(mode="json", exclude={"computed_at"})
    payload["notes"] = notes
    return payload, _src(ctx)


def get_period_state(ctx: ToolContext, periods: list[str] | None = None) -> tuple[dict, SourceMeta]:
    """期间是否已关账。

    关账后的期间，报表读的是关账时的 checkpoint；而归因是现算的。
    两者不一致时，结论必须让位于「这段数已经定版」这件事——
    所以归因要能看见期间状态，而不是假装没这回事。
    """
    wanted = set(periods or [])
    rows = [
        {
            "period": row.period,
            "status": row.status,
            "closed_at": row.closed_at.isoformat() if row.closed_at else None,
            "has_checkpoint": bool(row.checkpoint),
        }
        for row in ctx.session.execute(select(FinPeriod).order_by(FinPeriod.period.desc())).scalars()
        if not wanted or row.period in wanted
    ]
    return {"periods": rows, "closed": [row["period"] for row in rows if row["status"] == "closed"]}, _src(ctx)


def finance_summary(ctx: ToolContext) -> dict:
    """页面上「本月净利 / 归因入口」用的一句话摘要。不属于 Agent 工具，是给人看的。"""
    today = ctx.clock.today()
    current = today.strftime("%Y-%m")
    prior = previous_period(current)
    keys = [prior, current]
    books = raw_books(ctx.session, keys)
    cur_book = book_of(current, books[current])
    prior_book = book_of(prior, books[prior])
    return {
        "current_period": current,
        "baseline_period": prior,
        "current_net_profit": f"{q4(cur_book.net_profit):.4f}",
        "baseline_net_profit": f"{q4(prior_book.net_profit):.4f}",
        "net_change": f"{q4(cur_book.net_profit - prior_book.net_profit):.4f}",
        "current_complete": is_complete(current, today),
        "days_elapsed": (today - date.fromisoformat(f"{current}-01")).days + 1,
    }
