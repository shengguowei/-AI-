"""A5 利润归因。

这个 Agent 回答的问题只有一个：**这个月的净利为什么和上个月不一样**。
财务打开系统看到毛利率掉了 3 个点，需要判断是卖得少了、退得多了、
成本涨了、平台涨价了，还是这个月还没过完。

三条铁律：

1. **一条账都不改。** 六个工具全是 query / calc，没有 action 类。
   这不是"我保证不写"，是白名单里根本没有能写的东西——结构上不可能。
   财务 Agent 的价值在于解释，不在于操作；一旦它能付款、能调账，
   它的每一次幻觉都要用真金白银买单。
2. **口径不由模型选。** 退款率的分母是成交额还是收入、成本用加权还是批次，
   都在 `core/tools/finance.py` 与 `core/calc/profit.py` 里定死。
   模型可以把结论写得更顺，但不能换一个分母让数变好看。
3. **数字全部来自工具。** 本文件不做任何四则运算，只做比较与排序；
   比较的阈值写在 `THRESHOLDS` 里，不藏在函数中间。

为什么要专门处理"当期没过完"：
11 月 11 日打开页面，当月只过了 11 天。直接和 10 月比，净利"暴跌 60%"，
而真实原因是少了 20 天。这不是小概率情况，是**每个月有三分之二的时间
都处于这个状态**。所以默认跳过未完整月，被显式指定时则同时给出
日均口径与费率口径——后两者不受天数影响，往往能得出和金额相反的结论。
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from core.agents.base import AgentRequest, BaseAgent
from core.agents.output import ActionItem, AgentOutput, CollaborationItem, Evidence, Hypothesis, RiskGap
from core.errors import invalid_argument
from core.tools.spec import ToolContext, ToolExecutor

PROMPT_PATH = Path(__file__).parent / "prompts" / "v1.md"

# 归因候选与基础权重。
#
# 基础权重不是"先验概率"，只是排序起点——真正决定顺序的是下面那些信号。
# 之所以要一个有先验的开局，是因为信号全是布尔值，零信号的假设会并列同分，
# 而"成交规模下滑"比"平台费率变化"常见得多，同分时应该排在前面。
CANDIDATES: tuple[tuple[str, str, float, tuple[str, ...]], ...] = (
    ("VOLUME_DROP", "成交规模下滑：卖得比上期少", 0.22, ("revenue_down", "daily_net_down")),
    ("COST_RATE_UP", "商品成本率上升：采购成本或商品结构变化", 0.12, ("cost_rate_up",)),
    ("REFUND_RATE_UP", "退款率上升：卖出去的货又退回来", 0.12, ("refund_rate_up",)),
    ("BIG_EXPENSE", "费用科目异常：某个费用科目本期明显偏高", 0.14, ("expense_jump",)),
    ("CHANNEL_SHIFT", "渠道结构变化：某个渠道贡献大幅收缩或扩张", 0.12, ("channel_shift",)),
    ("AD_RATE_UP", "广告费率上升：投放效率下降或加投", 0.10, ("ad_rate_up",)),
    ("FEE_RATE_UP", "平台费率上升：佣金或结算规则变化", 0.08, ("fee_rate_up",)),
)

SIGNAL_WEIGHTS: dict[str, float] = {
    "revenue_down": 0.20,
    "daily_net_down": 0.15,
    "cost_rate_up": 0.28,
    "refund_rate_up": 0.26,
    "expense_jump": 0.24,
    "channel_shift": 0.18,
    "ad_rate_up": 0.20,
    "fee_rate_up": 0.18,
}

# 判定阈值。集中放在这里，是因为它们会被写进 falsify_if——
# 假设说"若变化不足 X 则该假设不成立"，就必须和判定时用的是同一个 X。
THRESHOLDS = {
    "refund_rate_pp": 0.20,  # 退款率变化 0.2 个百分点
    "cost_rate_pp": 0.20,
    "fee_rate_pp": 0.05,
    "ad_rate_pp": 0.05,
    "expense_jump_ratio": 0.30,  # 单科目占费用总变化 30% 以上
    "expense_jump_amount": 1000.0,
    "channel_share": 0.50,  # 单渠道占渠道净利变化的一半以上
}


class ProfitAttributionAgent(BaseAgent):
    name = "profit_attribution"
    version = "1.0.0"
    purpose = "利润异常归因：六因素精确拆解、渠道与费率对比、核查建议（只读，不改账）"

    def __init__(self, llm) -> None:
        super().__init__(llm)
        self.usage = {"tokens_in": 0, "tokens_out": 0}

    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        payload = request.input or {}
        current = (payload.get("current_period") or "").strip() or None
        baseline = (payload.get("baseline_period") or "").strip() or None

        books = self._call(tools, "get_profit_books", months=6) or {}
        attr = self._require(
            tools, "calc_profit_attribution", current_period=current, baseline_period=baseline
        )
        cur_period = attr["current_period"]
        base_period = attr["baseline_period"]

        # 两期都没有任何金额，说明这个库还没开始记账。此时"归因"没有对象，
        # 硬跑会得到一份全是 0 的报告，看起来像"本月利润持平"，那是误导。
        cur_empty = all(Decimal(attr["current"][f]) == 0 for f in ("gross", "cost", "expense"))
        base_empty = all(Decimal(attr["baseline"][f]) == 0 for f in ("gross", "cost", "expense"))
        if cur_empty and base_empty:
            raise invalid_argument(
                f"{base_period} 与 {cur_period} 均无销售与费用记录，无法归因",
                periods=[base_period, cur_period],
            )
        # 只有当期是空的：常见于选了尚未开始的月份（默认期间算错、或调用方传了未来月）。
        # 这时同样不能出报告——"净利从 3435 变为 0"会被读成经营崩塌，
        # 实际只是那段期间还没有任何单据。宁可报错让人改期间，也不给一份看起来像结论的 0。
        if cur_empty:
            raise invalid_argument(
                f"{cur_period} 没有任何销售与费用记录，无法归因",
                current_period=cur_period,
                baseline_period=base_period,
                hint="若该期尚未开始或期间选错，请改选已经产生流水的月份；本系统不会把空期间当成利润归零",
            )

        channels = self._call(tools, "get_channel_contribution", current_period=cur_period, baseline_period=base_period) or {}
        rates = self._call(tools, "get_rate_bridge", current_period=cur_period, baseline_period=base_period) or {}
        expenses = self._call(tools, "get_expense_composition", current_period=cur_period, baseline_period=base_period) or {}
        state = self._call(tools, "get_period_state", periods=[cur_period, base_period]) or {}

        daily = attr.get("daily_view") or {}
        signals = self._signals(attr, rates, channels, expenses, daily)
        hypotheses = self._hypotheses(attr, rates, channels, expenses, signals, daily)

        top_channel = channels.get("channels", [{}])[0] if channels.get("channels") else {}
        top_expense = next(
            (row for row in expenses.get("categories", []) if row["direction"] == "up"), {}
        )
        cost_rate = next((row for row in rates.get("rows", []) if row["code"] == "cost"), {})

        partial = bool(daily) and not (daily.get("complete", {}).get("current", True))
        net_change = Decimal(attr["net_change"])
        daily_net = daily.get("net_change_daily")
        # 金额在跌、日均在涨，是"当期没过完"最典型的样子。这一句必须在结论里，
        # 否则读者只会看到那个负数然后开始追责。
        direction_conflict = bool(daily_net) and (net_change < 0) != (Decimal(daily_net) < 0)

        hypotheses_text = "、".join(f"「{item.statement}」" for item in hypotheses[:2]) or "（无）"
        # 费率那句话有三种情形，混在一个三元表达式里会写错优先级，单独算一遍。
        # 「0.5772 对 0.5772」这种同值对照看着像系统没算，其实是不变——要说出来。
        # 当期无收入时 rate_current 是 None（不是 0）：写成「None 对 0.577」比不写更糟，
        # 读者会以为系统算出了一个叫 None 的费率。这一分支与 _hypotheses.rate_pair 保持一致。
        if cost_rate.get("rate_current") is None:
            cost_rate_text = "当期无收入，商品成本率无法计算。"
        elif cost_rate.get("rate_baseline") is None:
            cost_rate_text = "基期无费用记录，费率对比不成立。"
        elif str(cost_rate["rate_current"]) == str(cost_rate["rate_baseline"]):
            cost_rate_text = f"商品成本率 {cost_rate['rate_current']}，两期一致。"
        else:
            cost_rate_text = f"商品成本率 {cost_rate['rate_current']} 对 {cost_rate['rate_baseline']}。"
        fallback = (
            f"{base_period} 至 {cur_period}，净利由 {attr['baseline']['net_profit']} 变为 "
            f"{attr['current']['net_profit']}，变化 {attr['net_change']} USD。"
            + (
                f"注意：{cur_period} 只过了 {daily['elapsed_days']['current']} 天，"
                f"与 {base_period} 的 {daily['elapsed_days']['baseline']} 天不可直接比；"
                f"按日均看净利变化为 {daily_net} USD，方向与总额相反。"
                if direction_conflict
                else (
                    f"按日均口径净利变化 {daily_net} USD，与总额方向一致。"
                    if daily_net
                    else ""
                )
            )
            + "六因素中影响最大的是"
            + (
                f"「{attr['primary_driver']['label']}」，影响 {attr['primary_driver']['impact']} USD"
                if attr.get("primary_driver")
                else "（无明显主因）"
            )
            + (
                f"；各项影响绝对值合计 {attr['gross_movement']} USD，其中 {attr['offset_amount']} USD 被反向项抵消，"
                "所以净变化本身远小于单项动静"
                if Decimal(attr["offset_amount"]) > 0
                else ""
            )
            + f"。渠道侧变化最大的是 {top_channel.get('channel', '（无）')}"
            f"（{top_channel.get('net_change', '0')} USD），"
            # 基期没有数据时费率对比无从谈起，写「None」比不写更糟：
            # 读者会以为系统算出了一个叫 None 的值。
            + cost_rate_text
            + f"归因假设：{hypotheses_text}。本报告只读，未改动任何账。"
        )

        text, llm_result = self.explain(
            self.load_prompt(request, PROMPT_PATH),
            {
                "current_period": cur_period,
                "baseline_period": base_period,
                "net_change": attr["net_change"],
                "gross_movement": attr["gross_movement"],
                "offset_amount": attr["offset_amount"],
                "current": attr["current"],
                "baseline": attr["baseline"],
                "primary_driver": attr.get("primary_driver"),
                "factors": [
                    {
                        "label": item["label"],
                        "impact": item["impact"],
                        "share_of_movement": item["share_of_movement"],
                        "delta": item["delta"],
                    }
                    for item in attr["factors"]
                ],
                "daily_view": daily,
                "complete": (daily.get("complete") if daily else None),
                "elapsed_days": (daily.get("elapsed_days") if daily else None),
                "top_channel": top_channel,
                "channels": [
                    {
                        "channel": row["channel"],
                        "net_change": row["net_change"],
                        "current_net": row["current_net"],
                        "baseline_net": row["baseline_net"],
                    }
                    for row in channels.get("channels", [])[:4]
                ],
                "rates": [
                    {
                        "label": row["label"],
                        "rate_current": row["rate_current"] if row["rate_current"] is not None else "当期无收入，无法计算",
                        "rate_baseline": row["rate_baseline"] if row["rate_baseline"] is not None else "基期无数据",
                        "delta_pp": row["delta_pp"] if row["delta_pp"] is not None else "无法计算",
                    }
                    for row in rates.get("rows", [])
                ],
                "expense_top": {
                    "label": top_expense.get("label"),
                    "delta": top_expense.get("delta"),
                    "current": top_expense.get("current"),
                    "baseline": top_expense.get("baseline"),
                },
                "notes": attr.get("notes", []),
                "hypotheses": [
                    {"statement": item.statement, "confidence": item.confidence}
                    for item in hypotheses
                ],
                "draft_conclusion": fallback,
            },
            fallback,
        )
        self.usage = {"tokens_in": llm_result.tokens_in, "tokens_out": llm_result.tokens_out}

        evidence = self._evidence(ctx, attr, rates, channels, expenses, top_channel, top_expense)

        risks: list[RiskGap] = []
        if partial:
            risks.append(
                RiskGap(
                    type="caliber",
                    detail=(
                        f"{cur_period} 只过了 {daily['elapsed_days']['current']} 天，"
                        f"{base_period} 是 {daily['elapsed_days']['baseline']} 天的完整月"
                    ),
                    impact="两期金额不可直接比，金额差额里有一部分只是天数差；日均与费率口径不受此影响",
                )
            )
        closed = set(state.get("closed", []))
        if closed & {cur_period, base_period}:
            risks.append(
                RiskGap(
                    type="data_gap",
                    detail=f"期间 {', '.join(sorted(closed & {cur_period, base_period}))} 已关账，报表读的是关账快照，本次归因是现算",
                    impact="若关账后补录过单据，归因结论与已定版的报表会不一致，以关账快照为准",
                )
            )
        risks.append(
            RiskGap(
                type="data_gap",
                detail="渠道日汇总的维度是 渠道×店铺×日，没有 SKU 列",
                impact="归因只能下钻到渠道与费用科目；要定位到具体 SKU 需回运营域的销售明细，那是另一套成本口径",
            )
        )
        missing_factors = [item["label"] for item in attr["factors"] if Decimal(item["delta"]) == 0]
        if missing_factors:
            risks.append(
                RiskGap(
                    type="data_gap",
                    detail=f"以下因素两期完全相同，可能是真的没变，也可能是没录：{'、'.join(missing_factors)}",
                    impact="这些项在归因里的贡献为 0，若实际有发生额未录入，结论会偏向其它因素",
                )
            )
        if llm_result.degraded:
            risks.append(
                RiskGap(
                    type="llm_degraded",
                    detail="未配置 LLM 或输出未通过数字核对，解释由规则模板生成",
                    impact="措辞较机械，拆解数值与排序不受影响",
                )
            )

        return AgentOutput(
            run_id=request.run_id,
            agent=self.name,
            agent_version=self.version,
            status="degraded" if llm_result.degraded else "succeeded",
            degraded=llm_result.degraded,
            conclusion=text,
            evidence=evidence,
            hypotheses=hypotheses,
            collaboration=[
                CollaborationItem(
                    role="财务主管",
                    ask=f"确认 {cur_period} 与 {base_period} 的对比口径（是否按日均比较）",
                    due_hint="1 个工作日",
                ),
                CollaborationItem(
                    role="运营",
                    ask=f"核对 {top_channel.get('channel', '主要渠道')} 的销量与投放变化是否与费率一致",
                    due_hint="2 个工作日",
                ),
            ],
            actions=[
                ActionItem(
                    priority=1,
                    action=(
                        f"核查{attr['primary_driver']['label']}（影响 {attr['primary_driver']['impact']} USD）的明细单据"
                        if attr.get("primary_driver")
                        else "核查本期主要费用科目与渠道明细"
                    ),
                    needs_approval=True,
                    status="draft",
                ),
                ActionItem(
                    priority=2,
                    action="如确认属录入口径问题，走财务数据修正流程（finance_fix），不直接改报表数",
                    needs_approval=True,
                    status="blocked",
                ),
            ],
            human_confirm=[
                f"是否按日均口径比较 {cur_period} 与 {base_period}（两期天数不同）" if partial else "两期是否都已完成关账前复核",
                f"「{hypotheses[0].statement}」是否成立：{hypotheses[0].falsify_if}" if hypotheses else "是否需要进一步下钻",
                "是否需要把本次归因结论附到月度经营复盘里",
            ],
            risks_and_gaps=risks,
            review_plan={
                "after_days": 7,
                "metrics": ["净利日均变化", "费率偏离度", "核查完成率"],
                "owner": "财务主管",
            },
            extra={
                "current_period": cur_period,
                "baseline_period": base_period,
                "net_change": attr["net_change"],
                "gross_movement": attr["gross_movement"],
                "offset_amount": attr["offset_amount"],
                "residual": attr["residual"],
                "primary_driver": attr.get("primary_driver"),
                "factors": attr["factors"],
                "daily_view": daily,
                "current": attr["current"],
                "baseline": attr["baseline"],
                "channels": channels.get("channels", []),
                "new_channels": channels.get("new_channels", []),
                "dropped_channels": channels.get("dropped_channels", []),
                "rates": rates.get("rows", []),
                "expenses": expenses.get("categories", []),
                "period_state": state.get("periods", []),
                "signals": signals,
                "notes": attr.get("notes", []),
                "data_quality": books.get("complete_periods", []),
            },
        )

    # ------------------------------------------------------------------
    def _signals(
        self,
        attr: dict,
        rates: dict,
        channels: dict,
        expenses: dict,
        daily: dict,
    ) -> dict[str, bool]:
        """把"有没有发生"判成布尔。阈值全部来自 THRESHOLDS，不在这里写魔法数字。"""
        rate_map = {row["code"]: row for row in rates.get("rows", [])}

        def pp(code: str) -> float:
            row = rate_map.get(code) or {}
            return float(row.get("delta_pp") or 0)

        delta = {item["code"]: Decimal(item["delta"]) for item in attr["factors"]}
        daily_net = daily.get("net_change_daily")
        top_expense = expenses.get("categories", [{}])[0] if expenses.get("categories") else {}
        top_channel = channels.get("channels", [{}])[0] if channels.get("channels") else {}

        return {
            # 成交额在跌。用金额判断，因为这是"规模"而不是"效率"
            "revenue_down": delta.get("gross_sales", Decimal(0)) < 0,
            # 日均净利在跌。与上一条分开，是因为当期未过完时两者可能相反
            "daily_net_down": bool(daily_net) and Decimal(daily_net) < 0,
            "cost_rate_up": pp("cost") > THRESHOLDS["cost_rate_pp"],
            "refund_rate_up": pp("refund") > THRESHOLDS["refund_rate_pp"],
            "fee_rate_up": pp("platform_fee") > THRESHOLDS["fee_rate_pp"],
            "ad_rate_up": pp("ad_fee") > THRESHOLDS["ad_rate_pp"],
            "expense_jump": (
                Decimal(str(top_expense.get("delta") or 0)) > Decimal(str(THRESHOLDS["expense_jump_amount"]))
                and abs(float(top_expense.get("share") or 0)) > THRESHOLDS["expense_jump_ratio"]
            )
            if top_expense
            else False,
            "channel_shift": abs(float(top_channel.get("share") or 0)) > THRESHOLDS["channel_share"]
            if top_channel
            else False,
        }

    def _hypotheses(
        self,
        attr: dict,
        rates: dict,
        channels: dict,
        expenses: dict,
        signals: dict[str, bool],
        daily: dict,
    ) -> list[Hypothesis]:
        """打分与排序。确定性函数：同样的输入必然得到同样的顺序。"""
        rate_map = {row["code"]: row for row in rates.get("rows", [])}
        top_channel = channels.get("channels", [{}])[0] if channels.get("channels") else {}
        top_expense = next((row for row in expenses.get("categories", []) if row["direction"] == "up"), {})

        def rate_pair(code: str) -> str:
            """费率的自然语言对照。基期无数据时不能写成「0.57 对 None」。"""
            row = rate_map.get(code) or {}
            label = row.get("label", code)
            cur, base = row.get("rate_current"), row.get("rate_baseline")
            if cur is None:
                return f"{label} 当期无收入，无法计算"
            if base is None:
                return f"{label} 当期 {cur}，基期无数据"
            return f"{label} {cur} 对 {base}"

        def rate_move(code: str) -> list[str]:
            """费率类假设的支撑：只有费率真的往上走了才给。

            原来这里无条件返回 `[rate_pair(code)]`，等于把"费率没变"也写成了证据：
            四个费率假设全部通过下面的「有命中或有证据」过滤，报告里同时列出
            "商品成本率上升""退款率上升"，而同一份费率表写着两期完全一致。
            返回空列表让它们被过滤掉——没动就不该成为一个假设。
            """
            row = rate_map.get(code) or {}
            delta = row.get("delta_pp")
            if delta is None or Decimal(str(delta)) <= 0:
                return []
            return [rate_pair(code)]

        support = {
            "VOLUME_DROP": [
                f"成交额 当期 {attr['current']['gross']} / 基期 {attr['baseline']['gross']}",
                *(
                    [f"日均净利变化 {daily['net_change_daily']}（已排除天数差）"]
                    if daily.get("net_change_daily")
                    else []
                ),
            ],
            "COST_RATE_UP": rate_move("cost"),
            "REFUND_RATE_UP": rate_move("refund"),
            "BIG_EXPENSE": (
                [
                    f"{top_expense.get('label')} 当期 {top_expense.get('current')} / 基期 {top_expense.get('baseline')}"
                ]
                if top_expense
                else []
            ),
            "CHANNEL_SHIFT": (
                [f"{top_channel.get('channel')} 净利变化 {top_channel.get('net_change')}"]
                # 与 channel_shift 信号用同一把尺子：占比不到一半就不算"结构变化"，
                # 否则任何一个渠道的金额波动都会被写成结构性假设。
                if top_channel and abs(float(top_channel.get("share") or 0)) > THRESHOLDS["channel_share"]
                else []
            ),
            "AD_RATE_UP": rate_move("ad_fee"),
            "FEE_RATE_UP": rate_move("platform_fee"),
        }

        falsify = {
            "VOLUME_DROP": "若两期日均成交额之差不足 5%，说明只是天数差，不是规模下滑",
            "COST_RATE_UP": f"若商品成本率变化不足 {THRESHOLDS['cost_rate_pp']}pp，则该假设不成立",
            "REFUND_RATE_UP": f"若退款率变化不足 {THRESHOLDS['refund_rate_pp']}pp，则该假设不成立",
            "BIG_EXPENSE": f"若该科目当期没有新增费用单，或金额变化不足 {THRESHOLDS['expense_jump_amount']} USD，则该假设不成立",
            "CHANNEL_SHIFT": f"若最大渠道占渠道净利变化不足 {int(THRESHOLDS['channel_share'] * 100)}%，则该假设不成立",
            "AD_RATE_UP": f"若广告费率变化不足 {THRESHOLDS['ad_rate_pp']}pp，则该假设不成立",
            "FEE_RATE_UP": f"若平台费率变化不足 {THRESHOLDS['fee_rate_pp']}pp，则该假设不成立",
        }

        scored: list[tuple[float, str, str, list[str], str, bool]] = []
        for code, statement, base, signal_names in CANDIDATES:
            hits = [name for name in signal_names if signals.get(name)]
            score = base + sum(SIGNAL_WEIGHTS.get(name, 0.0) for name in hits)
            refs = support.get(code, [])
            # 假设的分数不因"主因"而抬高：主因是金额排序，假设是可验证路径，两者不是一回事。
            # 但"一个信号都没命中、也拿不出证据"的假设要剔掉——它在报告里只是一句噪音，
            # 而且会让人以为系统认真考虑过"费用异常"，其实费用是降的。
            scored.append((min(max(score, 0.05), 0.95), code, statement, refs, falsify[code], bool(hits) or bool(refs)))

        scored.sort(key=lambda item: (-item[0], item[1]))
        kept = [item for item in scored if item[5]]
        if not kept:
            # 全平的一个月：没有任何异动信号。留最基础的一条，说明"没有明显变化"，
            # 而不是返回一个空列表让人以为归因失败了。
            kept = scored[:1]

        out: list[Hypothesis] = []
        for index, (score, _code, statement, refs, falsify_if, _has) in enumerate(kept[:4], start=1):
            out.append(
                Hypothesis(
                    id=f"HY-{index:02d}",
                    statement=statement,
                    confidence=round(score, 2),
                    support=refs,
                    falsify_if=falsify_if,
                )
            )
        return out

    def _evidence(
        self,
        ctx: ToolContext,
        attr: dict,
        rates: dict,
        channels: dict,
        expenses: dict,
        top_channel: dict,
        top_expense: dict,
    ) -> list[Evidence]:
        """每条证据都指向一张真实的表 + 一个能定位到行的键。

        汇总类证据的 pk 用 `期间|维度` 的形式，证据端点据此回查原始汇总，
        而不是返回一个查不到的假主键。
        """
        cur = attr["current_period"]
        base = attr["baseline_period"]
        items = [
            Evidence(
                id="EV-0001",
                claim=f"{base} 至 {cur} 净利变化 {attr['net_change']} USD（{attr['baseline']['net_profit']} → {attr['current']['net_profit']}）",
                value=float(attr["net_change"]),
                unit="USD",
                source_table="fin_channel_order",
                source_pk=cur,
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
            Evidence(
                id="EV-0002",
                claim=f"六项因素影响绝对值合计 {attr['gross_movement']} USD，反向抵消 {attr['offset_amount']} USD",
                value=float(attr["gross_movement"]),
                unit="USD",
                source_table="fin_channel_order",
                source_pk=cur,
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            ),
        ]
        if top_channel:
            items.append(
                Evidence(
                    id="EV-0003",
                    claim=f"{top_channel['channel']} 渠道净利变化 {top_channel['net_change']} USD（{top_channel['baseline_net']} → {top_channel['current_net']}）",
                    value=float(top_channel["net_change"]),
                    unit="USD",
                    source_table="fin_channel_order",
                    source_pk=f"{cur}|{top_channel['channel']}",
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )
        if top_expense:
            items.append(
                Evidence(
                    id="EV-0004",
                    claim=f"{top_expense['label']} 变化 {top_expense['delta']} USD（{top_expense['baseline']} → {top_expense['current']}）",
                    value=float(top_expense["delta"]),
                    unit="USD",
                    source_table="fin_expense",
                    source_pk=f"{cur}|{top_expense['category']}",
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )
        cost_row = next((row for row in rates.get("rows", []) if row["code"] == "cost"), {})
        if cost_row.get("delta_pp") is not None:
            items.append(
                Evidence(
                    id="EV-0005",
                    claim=f"商品成本率 {cost_row['rate_current']} 对 {cost_row['rate_baseline']}（{cost_row['delta_pp']}pp）",
                    value=cost_row["delta_pp"],
                    unit="pp",
                    source_table="fin_channel_order",
                    source_pk=cur,
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )
        if expenses.get("categories"):
            items.append(
                Evidence(
                    id="EV-0006",
                    claim=f"费用合计 {attr['baseline']['expense']} → {attr['current']['expense']} USD",
                    value=float(attr["current"]["expense"]),
                    unit="USD",
                    source_table="fin_expense",
                    source_pk=f"{cur}|all",
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )
        return items

    # ------------------------------------------------------------------
    def _call(self, tools: ToolExecutor, name: str, **kwargs: Any) -> Any:
        result = tools.call(name, **kwargs)
        return result.data if result.ok else None

    def _require(self, tools: ToolExecutor, name: str, **kwargs: Any) -> Any:
        result = tools.call(name, **kwargs)
        if not result.ok:
            error = result.error or {}
            raise invalid_argument(
                f"工具 {name} 执行失败：{error.get('message', '未知错误')}",
                tool=name,
                error_code=error.get("code"),
            )
        return result.data
