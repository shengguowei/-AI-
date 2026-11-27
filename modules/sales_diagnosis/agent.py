"""A6 销量变化诊断。

回答的问题只有一个：**这个 SKU 为什么卖得和上期不一样**。

和 A5 利润归因放在一起看，两者是这个系统的两种说服力：

- A5 敢说"精确"，因为净利是纯加性恒等式，六项拆完残差恒为 0；
- A6 只能给"上界"和"判不了"，因为销量的各因素会重叠，而且需求端根本没有数据。

三条铁律：

1. **一条商品数据都不改。** 六个工具全是 query / calc，白名单里没有能改价、
   改状态、改库存的东西。运营 Agent 一旦能自己下架或调价，它判断错一次的代价
   是一条链接的流量与权重，而这两样恢复起来要几周。
2. **判不了就说判不了。** 库存流水反推不出每日可售，全库没有曝光与点击，
   这两件事在这里是结构性的空白，不是"暂时没接"。报告里必须出现"判断不了"
   这句话，并且指明缺的是什么数据——编一个"流量下滑"比不回答危险得多。
3. **排除项和命中项一样重要。** 一份只写"我猜是活动结束"的诊断，读者没法用；
   写上"Listing 在售、两期都无活动、降价已落地但无效"，读者才知道该往哪看。

为什么阈值要集中定义：`core.calc.sales.THRESHOLDS` 里的每个数都会出现在
假设的反证条件里。判定用 5%、反证写 3%，这份报告就没法被检验了。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.agents.base import AgentRequest, BaseAgent
from core.agents.output import ActionItem, AgentOutput, CollaborationItem, Evidence, Hypothesis, RiskGap
from core.calc.sales import THRESHOLDS
from core.errors import invalid_argument
from core.tools.spec import ToolContext, ToolExecutor

PROMPT_PATH = Path(__file__).parent / "prompts" / "v1.md"

# 候选解释。第一项是"接下来会怎样"，其余是"为什么变了"——
# 诊断的价值不只在解释过去，还在于活动快结束这件事明天就会发生。
CANDIDATES: tuple[tuple[str, str, float], ...] = (
    ("PROMO_FADE", "活动效果逐日衰减，结束后会回落到自然水平", 0.30),
    ("LISTING_OFF", "Listing 处于非在售状态，曝光与加购中断导致少卖", 0.45),
    ("PRICE_INEFFECTIVE", "降价已落地但没能拉动销量，价格不是这一轮的主因", 0.40),
    ("STOCKOUT_HIDDEN", "缺货掩盖了真实需求：有单没货，销量被库存截断", 0.30),
    ("DATA_GAP", "窗口样本不足，变化率本身不可信", 0.25),
    ("DEMAND_SHIFT", "需求端变化：季节、竞品、平台流量，系统内无数据可判", 0.40),
)


class SalesDiagnosisAgent(BaseAgent):
    name = "sales_diagnosis"
    version = "1.0.0"
    purpose = "销量变化诊断：窗口对比、逐项排除、剩余无法解释的部分（只读，不动商品与价格）"

    def __init__(self, llm) -> None:
        super().__init__(llm)
        self.usage = {"tokens_in": 0, "tokens_out": 0}

    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        payload = request.input or {}
        sku = (payload.get("sku") or "").strip() or None
        try:
            window_days = int(payload.get("window_days") or 7)
        except (TypeError, ValueError):
            raise invalid_argument("window_days 必须是整数", window_days=payload.get("window_days")) from None
        window_days = max(2, min(window_days, 30))

        overview = self._call(tools, "list_sku_sales", window_days=window_days) or {}
        diag = self._require(tools, "calc_sales_diagnosis", sku=sku, window_days=window_days)
        target = diag["sku"]

        if diag["near"]["avg_daily"] is None and diag["far"]["avg_daily"] is None:
            raise invalid_argument(
                f"{target} 在两个窗口内都没有可计入的销售记录，无法诊断",
                sku=target,
                windows=diag.get("windows"),
            )

        detail = self._call(tools, "get_sales_window", sku=target, window_days=window_days) or {}
        promo = self._call(tools, "get_promotion_state", sku=target, window_days=window_days) or {}
        listing = self._call(tools, "get_listing_price_state", sku=target) or {}
        stock = self._call(tools, "get_stock_movement", sku=target, days=window_days * 2) or {}
        refund = self._call(tools, "get_refund_window", sku=target, window_days=window_days) or {}

        items = diag["items"]
        explained = [item for item in items if item["kind"] == "explain" and item["verdict"] in {"confirmed", "partial"}]
        ruled_out = [item for item in items if item["verdict"] == "ruled_out"]
        unable = [item for item in items if item["verdict"] == "unable"]
        alerts = [item for item in items if item["kind"] == "consistency" and item["verdict"] == "confirmed"]
        boundaries = [item for item in items if item["kind"] == "boundary" and item["verdict"] == "confirmed"]

        hypotheses = self._hypotheses(diag, explained, unable, boundaries)
        conclusion = self._fallback(diag, explained, ruled_out, unable, alerts, boundaries, hypotheses)

        text, llm_result = self.explain(
            self.load_prompt(request, PROMPT_PATH),
            {
                "sku": target,
                "window_days": window_days,
                "windows": diag.get("windows"),
                "near": diag["near"],
                "far": diag["far"],
                "delta_daily": diag["delta_daily"],
                "change_rate": diag["change_rate"],
                "summary": diag["summary"],
                "attributed_daily": diag["attributed_daily"],
                "unexplained_daily": diag["unexplained_daily"],
                "overlap": diag["overlap"],
                "explained": [
                    {"label": item["label"], "detail": item["detail"], "explained_daily": item["explained_daily"]}
                    for item in explained
                ],
                "ruled_out": [{"label": item["label"], "detail": item["detail"]} for item in ruled_out],
                "unable": [{"label": item["label"], "detail": item["detail"]} for item in unable],
                "alerts": [{"label": item["label"], "detail": item["detail"]} for item in alerts],
                "boundaries": [{"label": item["label"], "detail": item["detail"]} for item in boundaries],
                "listing": listing.get("listing"),
                "price_task": listing.get("price_task"),
                "price_landed": listing.get("landed"),
                "promotion": {
                    "plans": promo.get("plans"),
                    "observed_uplift": promo.get("observed_uplift"),
                    "planned_uplift": promo.get("planned_uplift"),
                    "first_uplift": promo.get("first_uplift"),
                    "last_uplift": promo.get("last_uplift"),
                    "decay_ratio": promo.get("decay_ratio"),
                    "near_days_covered": promo.get("near_days_covered"),
                },
                "stock": {
                    "receipts": stock.get("receipts"),
                    "scraps": stock.get("scraps"),
                    "transfers": stock.get("transfers"),
                    "current_available_qty": stock.get("current_available_qty"),
                },
                "refund": {"near_rate": refund.get("near_rate"), "far_rate": refund.get("far_rate"), "delta_pp": refund.get("delta_pp")},
                "notes": diag.get("notes"),
                "hypotheses": [{"statement": item.statement, "confidence": item.confidence} for item in hypotheses],
                "draft_conclusion": conclusion,
            },
            conclusion,
        )
        self.usage = {"tokens_in": llm_result.tokens_in, "tokens_out": llm_result.tokens_out}

        return AgentOutput(
            run_id=request.run_id,
            agent=self.name,
            agent_version=self.version,
            status="degraded" if llm_result.degraded else "succeeded",
            degraded=llm_result.degraded,
            conclusion=text,
            evidence=self._evidence(ctx, diag, promo, listing, stock, target, window_days),
            hypotheses=hypotheses,
            collaboration=[
                CollaborationItem(
                    role="运营专员",
                    ask=(
                        f"确认 {target} 的 Listing 状态（当前 {listing.get('listing', {}).get('status')}）"
                        "与页面实际是否一致"
                    ),
                    due_hint="1 个工作日",
                ),
                CollaborationItem(
                    role="库存计划",
                    ask=f"核对 {target} 近 {window_days * 2} 天内是否出现过断货（系统无法从流水反推）",
                    due_hint="2 个工作日",
                ),
            ],
            actions=[
                ActionItem(
                    priority=1,
                    action=(
                        f"当面对账：调价单 {listing['price_task']['task_no']} 已标记生效，"
                        f"但 Listing 现价仍为 {listing['listing']['price']}，先确认平台侧是否真的改了价"
                        if listing.get("landed") is False
                        else f"调取 {target} 近两期订单与退货明细，确认变化是否集中在个别大单或个别市场"
                    ),
                    needs_approval=True,
                    status="draft",
                ),
                ActionItem(
                    priority=2,
                    action=(
                        "若确认活动在衰减，评估是否追加力度或提前结束；本系统不自动改价、不自动改活动"
                        if promo.get("decaying")
                        else "把本次排除结论附到运营日志，避免下一轮重复排查同样的维度"
                    ),
                    needs_approval=True,
                    status="blocked",
                ),
            ],
            human_confirm=[
                (
                    f"「{hypotheses[0].statement}」是否成立：{hypotheses[0].falsify_if}"
                    if hypotheses
                    else "是否需要换一个更长的观察窗口再看一次"
                ),
                f"{target} 在近窗口内是否出现过断货（系统判不了，需要人工确认）",
                "这次变化是否需要写进运营复盘（幅度是否值得占一行）",
            ],
            risks_and_gaps=self._risks(diag, stock, llm_result),
            review_plan={
                "after_days": 7,
                "metrics": ["日均销量", "活动期实测倍数", "Listing 状态一致性"],
                "owner": "运营专员",
            },
            extra={
                "sku": target,
                "window_days": window_days,
                "windows": diag.get("windows"),
                "near": diag["near"],
                "far": diag["far"],
                "delta_daily": diag["delta_daily"],
                "change_rate": diag["change_rate"],
                "sufficient": diag["sufficient"],
                "items": items,
                "attributed_daily": diag["attributed_daily"],
                "unexplained_daily": diag["unexplained_daily"],
                "overlap": diag["overlap"],
                "summary": diag["summary"],
                "listing": listing.get("listing"),
                "price_task": listing.get("price_task"),
                "price_landed": listing.get("landed"),
                "promotion": promo,
                "stock": stock,
                "refund": refund,
                "daily": detail.get("daily", []),
                "distractors": overview.get("decliners", []),
                "notes": diag.get("notes", []),
            },
        )

    # ------------------------------------------------------------------
    def _hypotheses(
        self,
        diag: dict,
        explained: list[dict],
        unable: list[dict],
        boundaries: list[dict],
    ) -> list[Hypothesis]:
        """按"这个方向有没有数据支持"出假设，而不是把所有可能性列一遍。

        被排除（ruled_out）的方向不进假设表：报告里列一条"下架导致少卖"再写
        "已排除"，等于让人读两遍才明白它不成立。排除结论放在 `ruled_out` 字段里。
        """
        codes = {item["code"] for item in explained} | {item["code"] for item in unable}
        codes |= {item["code"] for item in boundaries}
        listing = diag.get("listing") or {}
        promo = diag.get("promotion") or {}
        price_task = diag.get("price_task") or {}

        support: dict[str, list[str]] = {
            "PROMO_FADE": (
                [
                    f"首日 {promo.get('first_uplift')} 倍 → 末日 {promo.get('last_uplift')} 倍，"
                    f"衰减到 {promo.get('decay_ratio')}"
                ]
                if promo.get("decaying")
                else []
            ),
            "LISTING_OFF": (
                [f"Listing 状态 {listing.get('status')}"] if listing.get("status") in {"paused", "suppressed", "closed"} else []
            ),
            "PRICE_INEFFECTIVE": (
                [
                    f"调价单 {price_task.get('task_no')} 已生效（{price_task.get('from_price')} → "
                    f"{price_task.get('target_price')}），日均仍变化 {diag['delta_daily']} 件"
                ]
                if price_task.get("status") == "applied" and diag.get("price_landed")
                else []
            ),
            "STOCKOUT_HIDDEN": [
                f"期内入库 {diag['stock'].get('receipts')} 次、报废 {diag['stock'].get('scraps')} 次，"
                f"当前可售 {diag['stock'].get('current_available_qty')}"
            ]
            if diag.get("stock")
            else [],
            "DATA_GAP": [
                f"近窗口计入 {diag['near'].get('days')} 天、基窗口 {diag['far'].get('days')} 天"
            ]
            if not diag.get("sufficient")
            else [],
            "DEMAND_SHIFT": [
                f"'已排除' {len([i for i in diag['items'] if i['verdict'] == 'ruled_out'])} 个可控维度，"
                + (
                    f"剩余 {diag.get('unexplained_daily')} 件/天无解释"
                    if diag.get("unexplained_daily") is not None
                    else "但基期无可比数据，剩余量无法计算"
                )
            ],
        }

        falsify = {
            "PROMO_FADE": (
                f"若活动结束后日均仍维持在基期的 {THRESHOLDS['promo_decay_ratio']} 倍以上，说明不是衰减而是结构性提升"
            ),
            "LISTING_OFF": "若把 Listing 恢复为在售一天后销量没有任何回升，说明不是下架导致",
            "PRICE_INEFFECTIVE": "若在这轮降价后 7 天内日均回到基期水平，说明是滞后效应而非价格无效",
            "STOCKOUT_HIDDEN": "若人工核对期间从未出现可售为 0，则该假设不成立",
            "DATA_GAP": f"若换用不少于 {int(THRESHOLDS['min_sample_days'])} 天的窗口后变化依然显著，则样本不是问题",
            "DEMAND_SHIFT": "若能拿到平台曝光与点击数据并显示曝光未降，则该假设不成立",
        }

        scored: list[tuple[float, str, str, list[str], str, bool]] = []
        for code, statement, base in CANDIDATES:
            refs = support.get(code, [])
            score = base
            if code in codes:
                score += 0.15
            if code == "PROMO_FADE" and promo.get("decaying"):
                score += 0.2
            # 一条假设至少要有一个依据（命中、排除后剩下来的、或边界说明），
            # 否则它在报告里只是一句噪音，还会让人以为系统认真考虑过这个方向。
            scored.append((min(max(score, 0.05), 0.95), code, statement, refs, falsify[code], bool(refs) or code in codes))

        scored.sort(key=lambda item: (-item[0], item[1]))
        kept = [item for item in scored if item[5]][:4]
        if not kept:
            kept = scored[:1]
        return [
            Hypothesis(
                id=f"HY-{index:02d}",
                statement=statement,
                confidence=round(score, 2),
                support=refs,
                falsify_if=falsify_if,
            )
            for index, (score, _code, statement, refs, falsify_if, _has) in enumerate(kept, start=1)
        ]

    def _fallback(
        self,
        diag: dict,
        explained: list[dict],
        ruled_out: list[dict],
        unable: list[dict],
        alerts: list[dict],
        boundaries: list[dict],
        hypotheses: list[Hypothesis],
    ) -> str:
        """规则模板。数字全部来自工具，逐句可核对。

        这段话是 `audit_text` 的基准：模型改写只要引入一个这里没有的数，就整段回落。
        """
        sku = diag["sku"]
        near, far = diag["near"], diag["far"]
        windows = diag.get("windows") or {}
        near_window = "~".join(windows.get("near", []))
        far_window = "~".join(windows.get("far", []))
        rate = diag.get("change_rate")

        # 基期没有任何可比天数时（新上架 SKU、窗口拉得比上架时间还长），
        # avg_daily / delta_daily / change_rate 全是 None。写「None 件」比不写更糟：
        # 读者会以为系统算出了一个叫 None 的数。这时候该说的是「没有基期，算不出变化」。
        if diag.get("delta_daily") is None or far.get("avg_daily") is None:
            head = (
                f"{sku}：近 {diag['window_days']} 天（{near_window}）日均 {near.get('avg_daily')} 件，"
                f"前 {diag['window_days']} 天（{far_window}）无可比销售记录，日均变化无法计算。"
            )
        else:
            head = (
                f"{sku}：近 {diag['window_days']} 天（{near_window}）日均 {near.get('avg_daily')} 件，"
                f"前 {diag['window_days']} 天（{far_window}）{far.get('avg_daily')} 件，"
                f"日均变化 {diag.get('delta_daily')} 件"
                + (f"（{round(rate * 100, 2)}%）。" if rate is not None else "。")
            )

        # 持平或落在噪声区间时，不能套"解释 / 排除 / 无法解释"那一套话术：
        # 那会让一次 3% 的波动读起来像出了事。这时候"没有异动"就是结论本身。
        if diag.get("delta_daily") == 0 or (rate is not None and abs(rate) * 100 < THRESHOLDS["min_change_pct"]):
            short = head + "这个幅度在正常波动范围内，下列维度逐项核过："
            if ruled_out:
                short += "已排除：" + "、".join(item["label"] for item in ruled_out[:4]) + "。"
            if unable:
                short += "判不了的是：" + "、".join(item["label"] for item in unable) + "。"
            if alerts:
                short += "另有一处状态与事实对不上：" + alerts[0]["detail"] + "。"
            return short + "不建议据此调整经营动作。本报告只读，未改动任何商品、价格或库存。"

        if explained:
            parts = "、".join(
                f"「{item['label']}」约 {item['explained_daily']} 件/天"
                if item.get("explained_daily") is not None
                else f"「{item['label']}」"
                for item in explained
            )
            body = f"能对上的只有{parts}。"
        else:
            body = "列出的几个方向都对不上，找不到能解释这次变化的因素。"

        if ruled_out:
            body += "已排除：" + "、".join(item["label"] for item in ruled_out[:4]) + "。"
        if unable:
            body += "判不了的：" + "、".join(item["label"] for item in unable) + "——缺的是能支撑这个判断的数据，不是模型能力。"
        if boundaries:
            body += "另有边界说明：" + "；".join(item["detail"] for item in boundaries[:2]) + "。"

        unexplained = diag.get("unexplained_daily")
        if diag["overlap"]:
            tail = (
                "注意：各项能解释的量加起来已经超过实际变化，说明它们彼此重叠、真实归属只有一次；"
                "上面给的是上界，不是分摊。"
            )
        elif explained and unexplained is not None:
            tail = f"剩余 {unexplained} 件/天在这些维度上找不到解释，属于需求端。"
        elif unexplained is None:
            # 基期没有可比数据时，日均变化本身算不出来，"剩余多少没解释"也就不成立。
            tail = "基期无可比销售记录，变化量本身无法计算，因此没有可归因的剩余量。"
        else:
            tail = f"剩下的 {unexplained} 件/天没有解释，属于需求端。"

        tail += "本系统没有曝光、点击与会话数据，需求端的变化判断不了；这里不给猜测。"

        if alerts:
            tail += "另有一处状态与事实对不上：" + alerts[0]["detail"] + "。"

        hyp = (
            f"最值得先验证的一条假设是「{hypotheses[0].statement}」，反证条件：{hypotheses[0].falsify_if}"
            if hypotheses
            else ""
        )
        return head + body + tail + hyp + "。本报告只读，未改动任何商品、价格或库存。"

    def _risks(self, diag: dict, stock: dict, llm_result) -> list[RiskGap]:
        risks: list[RiskGap] = [
            RiskGap(
                type="data_gap",
                detail="库存流水的 qty_after 是批次级快照，快照表又只有当前版本",
                impact="「期内哪几天断货」在本系统里判不了；销量被库存截断这件事无法从数据证实或排除",
            ),
            RiskGap(
                type="data_gap",
                detail="全库没有曝光、点击、加购与会话数据，sales_daily 只有 qty",
                impact="需求端变化（季节、竞品、平台流量）无法判断，只能靠排除法收敛到「不可解释」",
            ),
        ]
        if not diag.get("sufficient"):
            risks.append(
                RiskGap(
                    type="caliber",
                    detail=(
                        f"近窗口可计入 {diag['near'].get('days')} 天、基窗口 {diag['far'].get('days')} 天，"
                        f"低于 {int(THRESHOLDS['min_sample_days'])} 天时变化率不可信"
                    ),
                    impact="天数不足时单日大单就能改变方向，结论只作方向参考，不能当作定论",
                )
            )
        if diag["overlap"]:
            risks.append(
                RiskGap(
                    type="caliber",
                    detail=f"各因素折算后合计 {diag.get('attributed_daily')} 件/天，超过实际变化 {diag.get('delta_daily')} 件/天",
                    impact="因素之间重叠，折算值是上界不是分摊；真实归属需要人工判断",
                )
            )
        if stock.get("current_available_qty") is not None and stock["current_available_qty"] <= 0:
            risks.append(
                RiskGap(
                    type="data_gap",
                    detail=f"当前可售为 {stock['current_available_qty']}，已无法继续出货",
                    impact="接下来几天的销量会继续被库存截断，与经营动作无关",
                )
            )
        if llm_result.degraded:
            risks.append(
                RiskGap(
                    type="llm_degraded",
                    detail="未配置 LLM 或输出未通过数字核对，解释由规则模板生成",
                    impact="措辞较机械，窗口数值与排除结论不受影响",
                )
            )
        return risks

    def _evidence(
        self,
        ctx: ToolContext,
        diag: dict,
        promo: dict,
        listing: dict,
        stock: dict,
        sku: str,
        window_days: int,
    ) -> list[Evidence]:
        """每条证据指向一张真实的表与一个能定位到行的键。

        汇总类证据（窗口日均）没有单行主键，pk 写成 `sku|窗口`，
        证据端点据此回查该 SKU 那一批日记录，而不是返回一句占位说明。
        """
        windows = diag.get("windows") or {}
        items = [
            Evidence(
                id="EV-0001",
                claim=(
                    (
                        f"{sku} 近 {window_days} 天日均 {diag['near'].get('avg_daily')} 件，"
                        f"前 {window_days} 天无可比销售记录，变化无法计算"
                    )
                    if diag.get("delta_daily") is None
                    else (
                        f"{sku} 近 {window_days} 天日均 {diag['near'].get('avg_daily')} 件，"
                        f"前 {window_days} 天 {diag['far'].get('avg_daily')} 件，"
                        f"变化 {diag.get('delta_daily')} 件"
                    )
                ),
                value=diag.get("delta_daily"),
                unit="件/天",
                source_table="sales_daily",
                source_pk=f"{sku}|{(windows.get('near') or ['', ''])[0]}",
                snapshot_version=ctx.snapshot_version,
                as_of=ctx.clock.now(),
            )
        ]
        observed = promo.get("observed")
        if observed:
            items.append(
                Evidence(
                    id="EV-0002",
                    claim=(
                        f"活动期实测 {observed.get('observed_uplift')} 倍（计划 {observed.get('planned_uplift')}），"
                        f"首日 {observed.get('first_uplift')} 倍、末日 {observed.get('last_uplift')} 倍"
                    ),
                    value=observed.get("observed_uplift"),
                    unit="倍",
                    source_table="promotion_plan",
                    source_pk=f"{sku}|{observed.get('plan_start')}",
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )
        price_task = listing.get("price_task")
        if price_task:
            items.append(
                Evidence(
                    id="EV-0003",
                    claim=(
                        f"调价单 {price_task.get('task_no')} 状态 {price_task.get('status')}，"
                        f"{price_task.get('from_price')} → {price_task.get('target_price')}，"
                        f"Listing 现价 {listing.get('listing', {}).get('price')}"
                    ),
                    value=price_task.get("target_price"),
                    unit="USD",
                    source_table="price_change_task",
                    source_pk=price_task.get("task_no") or sku,
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )
        if listing.get("listing"):
            items.append(
                Evidence(
                    id="EV-0004",
                    claim=f"Listing 状态 {listing['listing'].get('status')}，同步状态 {listing['listing'].get('sync_status')}",
                    value=listing["listing"].get("price"),
                    unit="USD",
                    source_table="listing",
                    source_pk=sku,
                    snapshot_version=ctx.snapshot_version,
                    as_of=ctx.clock.now(),
                )
            )
        if stock.get("events"):
            items.append(
                Evidence(
                    id="EV-0005",
                    claim=(
                        f"期内入库 {stock.get('receipts')} 次、报废 {stock.get('scraps')} 次、"
                        f"调拨出 {stock.get('transfers')} 次（不能据此判断断货）"
                    ),
                    value=stock.get("receipts"),
                    unit="次",
                    source_table="inventory_ledger",
                    source_pk=f"{sku}|{stock['window'][0]}",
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
