"""利润归因：把净利变化精确拆到六个因素上。

为什么这里敢说"归因是精确的"：
净利 = 成交额 − 退款 − 商品成本 − 平台费 − 广告费 − 其他费用，六项全是加减，
没有一个乘法项。加性恒等式的差可以**完全**分配给各项，残差恒为 0——
不需要 Shapley 值，也不需要把说不清的部分塞进「其他」。
`attribute()` 里有一条断言守着这件事：公式哪天被改成含乘除的版本，这里当场报错，
而不是悄悄给出一个看起来正常、其实带着未分配残差的数。

两件刻意不做的事：

1. **不做净利率的分解。** 比率有分母效应，各项比率变化之和 ≠ 净利率变化。
   硬凑一个「其他」等于用一个假数掩盖另一个假数，所以只给比率数值，不给分解。
2. **不做 SKU 级归因。** 财务日汇总的维度是 渠道 × 店铺 × 日，没有 SKU 列。
   下钻到 SKU 要回运营域的销售明细，那是另一个口径、另一套成本算法，
   硬拼在一起会得到一条"看起来更细、其实对不上"的链路。
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel

from core.calc.base import CalcResult, formula
from core.money import dec, q4

Z = Decimal("0")

# 因素表：代码、中文名、对净利的符号。
#
# 退款放独立一项而不是并进成交额，是因为这两件事的处置完全不同：
# 成交额掉了是"卖不动"，退款涨了是"卖出去又要回来"。合并成"净收入下降"，
# 财务拿到的信息就只剩一个数，还得自己去拆。
FACTOR_SPECS: tuple[tuple[str, str, int], ...] = (
    ("gross_sales", "成交额", 1),
    ("refund", "退款", -1),
    ("cost", "商品成本", -1),
    ("platform_fee", "平台费", -1),
    ("ad_fee", "广告费", -1),
    ("expense", "其他费用", -1),
)

# 因素代码 → ProfitBook 字段名。不直接写 getattr(code) 是因为
# `gross_sales` / `platform_fee` / `ad_fee` 三个账页名和因素名不一样，
# 靠命名约定对上会在改名时静默错位。
_FIELD = {
    "gross_sales": "gross",
    "refund": "refund",
    "cost": "cost",
    "platform_fee": "fee",
    "ad_fee": "ad",
    "expense": "expense",
}


class ProfitBook(BaseModel):
    """一个期间的损益六项。字段与渠道日汇总一一对应，不做任何二次加工。"""

    period: str
    gross: Decimal = Z
    refund: Decimal = Z
    cost: Decimal = Z
    fee: Decimal = Z
    ad: Decimal = Z
    expense: Decimal = Z

    @property
    def revenue(self) -> Decimal:
        return self.gross - self.refund

    @property
    def gross_profit(self) -> Decimal:
        return self.revenue - self.cost

    @property
    def net_profit(self) -> Decimal:
        return self.gross_profit - self.fee - self.ad - self.expense

    @property
    def gross_margin(self) -> float:
        return float(self.gross_profit / self.revenue) if self.revenue else 0.0

    @property
    def net_margin(self) -> float:
        return float(self.net_profit / self.revenue) if self.revenue else 0.0

    def brief(self) -> dict:
        return {
            "period": self.period,
            "gross": f"{q4(self.gross):.4f}",
            "refund": f"{q4(self.refund):.4f}",
            "revenue": f"{q4(self.revenue):.4f}",
            "cost": f"{q4(self.cost):.4f}",
            "gross_profit": f"{q4(self.gross_profit):.4f}",
            "gross_margin": round(self.gross_margin, 4),
            "platform_fee": f"{q4(self.fee):.4f}",
            "ad_fee": f"{q4(self.ad):.4f}",
            "expense": f"{q4(self.expense):.4f}",
            "net_profit": f"{q4(self.net_profit):.4f}",
            "net_margin": round(self.net_margin, 4),
        }


class FactorDelta(BaseModel):
    code: str
    label: str
    current: Decimal
    baseline: Decimal
    # 该项自身的变化（正 = 增加），与它对净利的方向无关
    delta: Decimal
    # 对净利的影响，已经带上符号：退款增加时这一项是负数
    impact: Decimal
    # 占净利变化的比重。数学上是精确的（六项之和 = 净利变化），但**抵消时会超过 100%**：
    # 成交额掉 16.5 万、成本和费用又省回 15 万，净利只掉 1.4 万，成交额这一项就是 -1182%。
    # 数字没错，直接念出来却像错，所以另给一个 `share_of_movement`。
    share: float | None = None
    # 占总变动幅度的比重 = |该项影响| / Σ|各项影响|。恒在 0–100%，
    # 回答的是"这一项占了全部动静的多大一块"，比"解释了净利的百分之几"稳得多。
    share_of_movement: float | None = None
    # 占当期收入的比例，用来回答"收入没变、费率涨了"这类问题
    rate_current: float | None = None
    rate_baseline: float | None = None
    direction: str = "flat"


class ProfitAttribution(CalcResult):
    current_period: str = ""
    baseline_period: str = ""
    current: dict = {}
    baseline: dict = {}
    net_change: Decimal = Z
    net_change_rate: float | None = None
    factors: list[FactorDelta] = []
    # Σ|各项影响|：净利变化是"有正有负相抵"之后的结果，这个数才是全部动静有多大
    gross_movement: Decimal = Z
    # 被抵消掉的部分：gross_movement - |net_change|。抵消越大，越不能只看净变化
    offset_amount: Decimal = Z
    residual: Decimal = Z
    primary_driver: dict | None = None


@formula("profit_attribution")
def attribute(current: ProfitBook, baseline: ProfitBook) -> ProfitAttribution:
    """两期净利差异的六因素精确拆解。

    返回值里的 `residual` 必须为 0。它不是"误差"，是公式自检：
    如果有人把某一项改成乘除（比如把成本改成"收入 × 成本率"），
    六项影响之和就不再等于净利变化，残差会立刻非 0，这里直接抛错。
    """
    net_change = current.net_profit - baseline.net_profit
    current_revenue = current.revenue
    baseline_revenue = baseline.revenue

    factors: list[FactorDelta] = []
    for code, label, sign in FACTOR_SPECS:
        field = _FIELD[code]
        cur = dec(getattr(current, field))
        base = dec(getattr(baseline, field))
        delta = cur - base
        impact = delta * sign
        factors.append(
            FactorDelta(
                code=code,
                label=label,
                current=cur,
                baseline=base,
                delta=delta,
                impact=impact,
                share=(float(impact / net_change) if net_change else None),
                rate_current=(float(cur / current_revenue) if current_revenue else None),
                rate_baseline=(float(base / baseline_revenue) if baseline_revenue else None),
                direction="flat" if delta == 0 else ("up" if delta > 0 else "down"),
            )
        )

    # 自检放在排序之前：残差非 0 说明公式被改坏了，这时候排出来的"主因"也不可信
    total_impact = sum((item.impact for item in factors), Z)
    residual = q4(net_change - total_impact)
    if residual != Z:
        raise ValueError(
            f"利润归因残差不为 0（{residual}）：六因素拆解要求损益公式是纯加性的，"
            "出现残差说明公式被改成了含乘除的版本"
        )

    # 总变动幅度：六项影响的绝对值之和。净利只变 1.4 万、但这六项之间互相抵消了
    # 30 万，是财务最需要看见的情形——只看净变化会得出"这个月还算稳"的错觉。
    gross_movement = sum((abs(item.impact) for item in factors), Z)
    for item in factors:
        item.share_of_movement = float(abs(item.impact) / gross_movement) if gross_movement else None

    # 按影响绝对值降序：财务先看"哪一项动得最狠"，而不是按科目表顺序读一遍
    ordered = sorted(factors, key=lambda item: (-abs(item.impact), item.code))
    primary = None
    if net_change != Z and ordered and ordered[0].impact != Z:
        top = ordered[0]
        primary = {
            "code": top.code,
            "label": top.label,
            "impact": f"{q4(top.impact):.4f}",
            "share": round(top.share, 4) if top.share is not None else None,
            "share_of_movement": round(top.share_of_movement, 4) if top.share_of_movement is not None else None,
            # 单项影响已经超过净变化本身 → 说明有反向项在抵消，
            # 这时候"某因素解释了净变化"的说法不成立，只能按绝对影响讲
            "explains_net_change": abs(top.impact) >= abs(net_change),
        }

    return ProfitAttribution(
        value=float(q4(net_change)),
        unit="USD",
        inputs={
            "current": current.brief(),
            "baseline": baseline.brief(),
        },
        formula_id="profit_attribution",
        current_period=current.period,
        baseline_period=baseline.period,
        current=current.brief(),
        baseline=baseline.brief(),
        net_change=q4(net_change),
        net_change_rate=(
            float(net_change / baseline.net_profit) if baseline.net_profit else None
        ),
        factors=ordered,
        gross_movement=q4(gross_movement),
        offset_amount=q4(gross_movement - abs(net_change)),
        residual=residual,
        primary_driver=primary,
        steps=[
            {
                "expr": "净利 = 成交额 − 退款 − 商品成本 − 平台费 − 广告费 − 其他费用",
                "value": f"{q4(current.net_profit):.4f} ← {q4(baseline.net_profit):.4f}",
            },
            {"expr": "净利变化", "value": f"{q4(net_change):.4f}"},
            *[
                {"expr": f"{item.label} 变化 × 符号", "value": f"{q4(item.impact):.4f}"}
                for item in ordered
            ],
            {"expr": "Σ|各项影响|（总变动幅度）", "value": f"{q4(gross_movement):.4f}"},
            {"expr": "残差（必须为 0）", "value": f"{residual:.4f}"},
        ],
        parts={
            "net_change": float(q4(net_change)),
            "gross_movement": float(q4(gross_movement)),
            "residual": float(residual),
            **{f"impact_{item.code}": float(q4(item.impact)) for item in ordered},
        },
        note=(
            "纯加性拆解，六项影响之和等于净利变化（残差为 0）。"
            "`share` 是占净利变化的比重，多项反向抵消时会超过 100%；"
            "`share_of_movement` 是占总变动幅度的比重，恒在 0–100%。"
            "净利率的变化不做分解，只给数值。"
        ),
    )


class ChannelDelta(BaseModel):
    channel: str
    current_net: Decimal = Z
    baseline_net: Decimal = Z
    net_change: Decimal = Z
    share: float | None = None
    revenue_change: Decimal = Z


class ChannelContribution(CalcResult):
    current_period: str = ""
    baseline_period: str = ""
    channels: list[ChannelDelta] = []
    net_change: Decimal = Z
    # 只出现在一侧的渠道（这个月新开的店 / 上个月停了的老店）
    new_channels: list[str] = []
    dropped_channels: list[str] = []


@formula("profit_channel_contribution")
def channel_contribution(
    current: dict[str, ProfitBook],
    baseline: dict[str, ProfitBook],
) -> ChannelContribution:
    """按渠道拆净利变化。

    把"新开的店"和"停掉的店"单列出来，而不是让它们混在净变化里：
    一家店从 0 到 5 万利润，和一家店从 5 万到 10 万，对经营的含义完全不同，
    但在同一个"贡献 +5 万"里长得一模一样。
    """
    names = sorted(set(current) | set(baseline))
    total_current = sum((book.net_profit for book in current.values()), Z)
    total_baseline = sum((book.net_profit for book in baseline.values()), Z)
    net_change = total_current - total_baseline

    rows: list[ChannelDelta] = []
    for name in names:
        cur = current.get(name)
        base = baseline.get(name)
        cur_net = cur.net_profit if cur else Z
        base_net = base.net_profit if base else Z
        cur_rev = cur.revenue if cur else Z
        base_rev = base.revenue if base else Z
        change = cur_net - base_net
        rows.append(
            ChannelDelta(
                channel=name,
                current_net=q4(cur_net),
                baseline_net=q4(base_net),
                net_change=q4(change),
                share=float(change / net_change) if net_change else None,
                revenue_change=q4(cur_rev - base_rev),
            )
        )
    rows.sort(key=lambda item: (-abs(item.net_change), item.channel))

    current_period = (next(iter(current.values())).period if current else "")
    baseline_period = (next(iter(baseline.values())).period if baseline else "")
    return ChannelContribution(
        value=float(q4(net_change)),
        unit="USD",
        inputs={
            "current_channels": sorted(current),
            "baseline_channels": sorted(baseline),
        },
        formula_id="profit_channel_contribution",
        current_period=current_period,
        baseline_period=baseline_period,
        channels=rows,
        net_change=q4(net_change),
        new_channels=[name for name in names if name not in baseline],
        dropped_channels=[name for name in names if name not in current],
        steps=[
            {"expr": "Σ 各渠道净利（当期）", "value": f"{q4(total_current):.4f}"},
            {"expr": "Σ 各渠道净利（基期）", "value": f"{q4(total_baseline):.4f}"},
            {"expr": "差额", "value": f"{q4(net_change):.4f}"},
        ],
        parts={"net_change": float(q4(net_change))},
    )


class RateRow(BaseModel):
    code: str
    label: str
    # 分母各不相同，所以每一项都带自己的口径说明，避免"退款率"被当成"退款/收入"
    denominator: str
    rate_current: float | None = None
    rate_baseline: float | None = None
    # 百分点差（不是百分比差）：从 4.2% 到 4.7% 是 +0.5pp，不是 +12%
    delta_pp: float | None = None
    direction: str = "flat"


class RateBridge(CalcResult):
    current_period: str = ""
    baseline_period: str = ""
    rows: list[RateRow] = []


@formula("profit_rate_bridge")
def rate_bridge(current: ProfitBook, baseline: ProfitBook) -> RateBridge:
    """费率对比。**金额不可比时，比率往往还可比。**

    这一条是给"当期没过完"准备的路：两个月天数不同，成交额没法直接比，
    但"退款占成交额的比例"跟天数无关。月中做归因，先看比率有没有动，
    再看金额差多少，才不会被天数带偏。

    每项的分母都不同，必须写清楚：
    - 退款率 = 退款 / 成交额（不是 / 收入。用收入当分母会得到一个"越高越糟"的怪数）
    - 其余各项率 = 该项 / 收入
    """
    specs = (
        ("refund", "退款率", "成交额", current.refund, baseline.refund, current.gross, baseline.gross),
        ("cost", "商品成本率", "收入", current.cost, baseline.cost, current.revenue, baseline.revenue),
        ("platform_fee", "平台费率", "收入", current.fee, baseline.fee, current.revenue, baseline.revenue),
        ("ad_fee", "广告费率", "收入", current.ad, baseline.ad, current.revenue, baseline.revenue),
        ("expense", "其他费用率", "收入", current.expense, baseline.expense, current.revenue, baseline.revenue),
    )
    rows: list[RateRow] = []
    for code, label, denominator, cur, base, cur_den, base_den in specs:
        cur_rate = float(dec(cur) / dec(cur_den)) if cur_den else None
        base_rate = float(dec(base) / dec(base_den)) if base_den else None
        # 用 round 消掉浮点尾差：0.0420 与 0.042000000000000004 不该判成两个方向
        delta_pp = (
            round((cur_rate - base_rate) * 100, 4) if cur_rate is not None and base_rate is not None else None
        )
        rows.append(
            RateRow(
                code=code,
                label=label,
                denominator=denominator,
                rate_current=round(cur_rate, 6) if cur_rate is not None else None,
                rate_baseline=round(base_rate, 6) if base_rate is not None else None,
                delta_pp=delta_pp,
                direction="flat" if not delta_pp else ("up" if delta_pp > 0 else "down"),
            )
        )
    return RateBridge(
        value=next((row.delta_pp for row in rows if row.code == "cost"), None),
        unit="pp",
        inputs={"current": current.brief(), "baseline": baseline.brief()},
        formula_id="profit_rate_bridge",
        current_period=current.period,
        baseline_period=baseline.period,
        rows=rows,
        note=(
            "各费率分母不同：退款率以成交额为分母，其余以收入为分母。"
            "delta_pp 是百分点差（pp），不是相对变化百分比。"
            "天数不同的两期金额不可比，但费率可比。"
        ),
    )


class ExpenseDelta(BaseModel):
    category: str
    label: str
    current: Decimal = Z
    baseline: Decimal = Z
    delta: Decimal = Z
    share: float | None = None
    direction: str = "flat"


class ExpenseComposition(CalcResult):
    current_period: str = ""
    baseline_period: str = ""
    current_total: Decimal = Z
    baseline_total: Decimal = Z
    categories: list[ExpenseDelta] = []
    delta: Decimal = Z


@formula("expense_composition")
def expense_composition(
    current: dict[str, Decimal],
    baseline: dict[str, Decimal],
    current_period: str = "",
    baseline_period: str = "",
) -> ExpenseComposition:
    """费用按科目对比。科目缺失时按 0 参与比较，不跳过——

    跳过会让"新增了一个科目"这件事完全消失，而那恰恰是最需要被看见的。
    """
    labels = {
        "advertising": "广告费",
        "logistics": "物流费",
        "storage": "仓储费",
        "salary": "人力费",
        "tool": "软件与工具",
        "tax": "税费",
        "other": "其他",
    }
    names = sorted(set(current) | set(baseline))
    current_total = sum((dec(value) for value in current.values()), Z)
    baseline_total = sum((dec(value) for value in baseline.values()), Z)
    delta_total = current_total - baseline_total

    rows: list[ExpenseDelta] = []
    for name in names:
        cur = dec(current.get(name))
        base = dec(baseline.get(name))
        delta = cur - base
        rows.append(
            ExpenseDelta(
                category=name,
                label=labels.get(name, name),
                current=cur,
                baseline=base,
                delta=delta,
                share=(float(delta / delta_total) if delta_total else None),
                direction="flat" if delta == 0 else ("up" if delta > 0 else "down"),
            )
        )
    rows.sort(key=lambda item: (-abs(item.delta), item.category))

    return ExpenseComposition(
        value=float(q4(delta_total)),
        unit="USD",
        inputs={"current": {k: f"{q4(v):.4f}" for k, v in current.items()}, "baseline": {k: f"{q4(v):.4f}" for k, v in baseline.items()}},
        formula_id="expense_composition",
        current_period=current_period,
        baseline_period=baseline_period,
        current_total=q4(current_total),
        baseline_total=q4(baseline_total),
        categories=rows,
        delta=q4(delta_total),
    )
