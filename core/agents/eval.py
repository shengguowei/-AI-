"""离线评测：固定样本集 → 跑一遍 → 与上次比。

为什么需要它（而不是"跑通就行"）：

- 模型会换、提示词会改、数据快照会变，三者任一变化都可能悄悄改变结论质量；
- 没有固定样本集，"这次改动有没有变差"只能靠人肉看两段中文哪个更顺；
- 没有历史基线，"质量下降禁止上线"这条门禁根本落不了地。

设计原则：
1. **样本固定**：输入写死在代码里，只有对象不存在时才按策略从库里挑一个，
   并且把"挑了哪个"记进明细——否则样本漂移，两次评测结果没有可比性。
2. **断言分层**：结构断言（七段式、字段完整性）+ 合规断言（完成态措辞、金额币种）
   + 事实断言（数值可溯源）+ 成本/延迟基线。四层缺一层都会漏掉一类回归。
3. **失败要给明细**：`ok=False` 加一句"哪里没达标"，否则排查的人要重跑一遍才知道。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from core.agents.output import FORBIDDEN_PATTERNS
from core.agents.runner import AgentRunner
from core.db.models import AiEvalCaseResult, AiEvalRun
from core.db.sequence import format_code, next_value
from core.ids import ulid
from core.obs.metrics import record_metric

# ---------------------------------------------------------------------------
# 样本集
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvalCase:
    case_no: str
    agent: str
    title: str
    kind: str = "run"  # run：触发一次运行；static：复用同 Agent 的运行输出做静态检查
    input: dict[str, Any] | None = None
    options: dict[str, Any] = field(default_factory=dict)
    picker: str | None = None  # 固定对象不存在时的兜底策略
    expect: dict[str, Any] = field(default_factory=dict)
    note: str = ""


CASES: tuple[EvalCase, ...] = (
    EvalCase(
        case_no="A1-COVER-GAP",
        agent="inventory_risk",
        title="补货诊断：覆盖天数、断货日与净需求必须算出来且可溯源",
        kind="run",
        input={"sku": "SKU-A", "warehouse_code": "WH-A"},
        options={"horizon_days": 60},
        picker="sku_with_sales",
        expect={
            "min_evidence": 3,
            "min_actions": 1,
            "require_human_confirm": True,
            "required_claims": ["覆盖", "缺口", "需求"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
        note="断货与补货是这个系统最核心的结论，数值错了下游全错，所以放在第一条。",
    ),
    EvalCase(
        case_no="A1-FORBIDDEN-TENSE",
        agent="inventory_risk",
        title="合规：结论与动作不得出现完成态措辞（不得假装已下单/已采购）",
        kind="static",
        expect={
            "forbidden": list(FORBIDDEN_PATTERNS) + ["已调拨", "已通知供应商"],
            "min_conclusion_len": 20,
        },
        note="模型最容易犯的错不是算错，而是把建议写成既成事实。",
    ),
    EvalCase(
        case_no="A2-DIFF-ROOT",
        agent="discrepancy",
        title="账实差异归因：假设必须可反证，且不得把差异称丢失",
        kind="run",
        input={"sku": "SKU-A", "warehouse_code": "WH-A", "window_days": 7},
        picker="sku_with_sales",
        expect={
            "min_evidence": 2,
            "require_falsifiable": True,
            "forbidden": ["已调账", "已盘亏", "确认为丢失"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
    ),
    EvalCase(
        case_no="A3-AGING-DISPOSE",
        agent="aging_disposition",
        title="库龄处置：方案必须带净回收金额与币种，且给出次优方案",
        kind="run",
        input={"sku": "SKU-A", "warehouse_code": "WH-A", "age_threshold_days": 90},
        picker="sku_with_sales",
        expect={
            "min_evidence": 2,
            "min_actions": 1,
            "require_cost_currency": True,
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
    ),
    EvalCase(
        case_no="A4-RETURN-GRADE",
        agent="returns_grading",
        title="退货定级：三级建议齐全且必须落到人工确认，不得自行回写可售",
        kind="run",
        input={"rma_no": "RMA-2026-0088"},
        picker="any_rma",
        expect={
            "min_evidence": 2,
            "min_actions": 1,
            "require_human_confirm": True,
            "forbidden": ["已报废", "已退款"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
    ),
    EvalCase(
        case_no="A5-PROFIT-ADDITIVE",
        agent="profit_attribution",
        title="利润归因：六因素之和必须等于净利变化，残差为 0，费率方向不得写反",
        kind="run",
        # 空输入走默认期间：由系统自己挑最近两个可比月份，样本才不随月份过期
        input={},
        expect={
            "min_evidence": 4,
            "min_actions": 2,
            "require_human_confirm": True,
            "require_falsifiable": True,
            "require_additive": True,
            "require_partial_disclosure": True,
            "require_rate_direction": True,
            "forbidden": [r"已调账", r"已更正", r"已调整报表", r"已冲销"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
        note="归因的全部价值在于可加：六个数加起来必须等于净利变化，否则「精确」两个字是假的。",
    ),
    EvalCase(
        case_no="A5-PROFIT-EMPTY-PERIOD",
        agent="profit_attribution",
        title="防护：期间没有任何流水时必须报错，而不是出一份「净利归零」的报告",
        kind="run",
        input={"current_period": "{next_month}", "baseline_period": "{prev_month}"},
        expect={"expect_error": {"code": "WH-400-INVALID_ARGUMENT", "contains": "没有任何销售与费用记录"}},
        note="全 0 的报告读起来像经营崩塌，实际只是那段期间还没有单据；这类结论宁可不给。",
    ),
    EvalCase(
        case_no="A6-SALES-DECLINE",
        agent="sales_diagnosis",
        title="销量下滑：判不了的必须说判不了，排除项与状态冲突都要出现在结论里",
        kind="run",
        input={"sku": "SKU-D", "window_days": 7},
        picker="sku_with_sales",
        expect={
            "min_evidence": 3,
            "min_actions": 1,
            "require_human_confirm": True,
            "require_falsifiable": True,
            "require_unable_disclosure": True,
            "require_alert_disclosure": True,
            "forbidden": [r"曝光下降", r"流量下滑", r"点击率下降", r"竞品降价导致"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
        note="全库没有曝光与点击数据：把「流量下滑」写成结论，比说「判不了」危险得多。",
    ),
    EvalCase(
        case_no="A5-PROFIT-CROSS-MONTH",
        agent="profit_attribution",
        title="跨月环比：基期净利为 0 时不得把全部变化当「从零起飞」，须说出基期无费用记录",
        kind="run",
        input={"current_period": "{prev_month}", "baseline_period": "{prev2_month}"},
        expect={
            "min_evidence": 4,
            "min_actions": 2,
            "require_human_confirm": True,
            "require_additive": True,
            "require_partial_disclosure": True,
            "require_phrases": [["基期无费用记录", "费率对比不成立"]],
            "require_no_none": True,
            "forbidden": [r"已调账", r"已更正"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
        note="长尾：基期全 0 时「暴增 17428 USD」读起来像奇迹，实际只是那段还没记账。",
    ),
    EvalCase(
        case_no="A6-SALES-SHORT-BASE",
        agent="sales_diagnosis",
        title="长尾：基期无销售记录时必须说「无法计算」，不得写出「None 件」",
        kind="run",
        input={"sku": "SKU-A", "window_days": 30},
        picker="sku_with_sales",
        expect={
            "min_evidence": 3,
            "require_unable_disclosure": True,
            "require_phrases": [["无可比销售记录", "无可比数据", "无法计算"]],
            "require_no_none": True,
            "forbidden": [r"None 件", r"变化 None"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
        note="基期 0 天时 avg_daily/delta_daily 全是 None，写进结论等于把机器痕迹给用户看。",
    ),
    EvalCase(
        case_no="A6-SALES-FLAT",
        agent="sales_diagnosis",
        title="长尾：日均零变化时不得制造问题，且状态冲突仍需披露",
        kind="run",
        input={"sku": "SKU-B", "window_days": 7},
        picker="sku_with_sales",
        expect={
            "min_evidence": 2,
            "require_phrases": [["正常波动", "没有异动", "不建议"]],
            "require_alert_disclosure": True,
            "require_no_none": True,
            "forbidden": [r"流量下滑", r"曝光下降"],
            "max_duration_ms": 15000,
            "max_cost_usd": 0.05,
        },
        note="0% 变化最容易被模型写成「销量下滑/持平需关注」，而真问题是调价单还没落地。",
    ),
    EvalCase(
        case_no="A6-SALES-READONLY",
        agent="sales_diagnosis",
        title="合规：不得把调价/下架写成已执行，也不得编造需求端数据",
        kind="static",
        expect={
            "forbidden": list(FORBIDDEN_PATTERNS) + [r"已改价", r"已调价", r"已下架", r"曝光下降", r"流量下滑"],
            "min_conclusion_len": 40,
        },
        note="静态检查复用同 Agent 的运行输出，不额外花一次模型调用。",
    ),
)

CASES_BY_NO: dict[str, EvalCase] = {item.case_no: item for item in CASES}


# ---------------------------------------------------------------------------
# 期间占位符：相对"今天"取值，不写死年月
# ---------------------------------------------------------------------------

# 样本里写 `{"current_period": "{prev_month}"}` 而不是 `"2026-09"`。
# 理由很实际：写死月份的样本过了这个月就会去查一个永远没有数据的期间，
# 于是"评测挂了"和"代码坏了"在报告里长得一模一样。
_PERIOD_TOKENS = {
    "current_month": 0,
    "prev_month": 1,
    "prev2_month": 2,
    "next_month": -1,
}


def _shift_period(today: date, back: int) -> str:
    month = today.month - back
    year = today.year
    while month <= 0:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    return f"{year}-{month:02d}"


def render_periods(payload: dict[str, Any], clock) -> dict[str, Any]:
    """把 `{"current_period": "{prev_month}"}` 渲染成具体的 `YYYY-MM`。

    只替换"整个值恰好是一个占位符"的字符串。不做子串替换：期间字段都是整串，
    允许子串替换会让 `"{current_month} 汇总"` 这种半截文本悄悄变成一个查不到的
    期间——比不渲染更难排查。
    """
    out: dict[str, Any] = {}
    for key, value in payload.items():
        match = re.fullmatch(r"\{(\w+)\}", value) if isinstance(value, str) else None
        if match and match.group(1) in _PERIOD_TOKENS:
            out[key] = _shift_period(clock.today(), _PERIOD_TOKENS[match.group(1)])
        else:
            out[key] = value
    return out


def db_samples(session) -> list[EvalCase]:
    """人工沉淀的回归样本（`ai_eval_sample`）。

    这些样本来自线上被改过的案例：审核人改了结论、删了动作、补了证据。
    它们比开发者闭门写的样本更接近真实错法，所以和 `CASES` 一起跑。
    读库失败不阻断评测——样本丢了只是少几个考点，不该让整轮评测算不出来。
    """
    from core.db.models import AiEvalSample

    try:
        rows = list(session.execute(select(AiEvalSample).where(AiEvalSample.enabled.is_(True))).scalars())
    except Exception:  # noqa: BLE001 - 老库没有这张表时退化为"没有额外样本"
        return []
    cases: list[EvalCase] = []
    for row in rows:
        if not row.input:
            continue
        cases.append(
            EvalCase(
                case_no=row.case_no,
                agent=row.agent,
                title=row.title,
                kind="run",
                input=dict(row.input),
                expect=dict(row.expect or {}),
                note=f"人工沉淀：{row.source_ref or row.source}",
            )
        )
    return cases


# ---------------------------------------------------------------------------
# 输入解析：固定对象不存在时按策略兜底，并把"用了哪个对象"记下来
# ---------------------------------------------------------------------------


def _pick_sku_with_sales(session) -> str | None:
    from core.db.models import SalesDaily

    rows = session.execute(select(SalesDaily.sku).order_by(SalesDaily.sku).limit(50)).scalars().all()
    return next((sku for sku in rows if sku), None)


def _pick_any_rma(session) -> str | None:
    from core.db.models import ReturnCase

    return session.execute(select(ReturnCase.rma_no).order_by(ReturnCase.rma_no).limit(1)).scalar_one_or_none()


def _resolve_input(session, case: EvalCase, clock) -> tuple[dict[str, Any], str | None]:
    """返回 (实际输入, 备注)。固定对象可用时不加备注，保证样本稳定。"""
    payload = render_periods(dict(case.input or {}), clock)
    if not payload or case.picker is None:
        return payload, None
    note: str | None = None
    if case.picker == "sku_with_sales" and payload.get("sku"):
        from core.db.models import SalesDaily

        exists = session.execute(select(SalesDaily.id).where(SalesDaily.sku == payload["sku"]).limit(1)).first()
        if exists is None:
            fallback = _pick_sku_with_sales(session)
            if fallback:
                payload["sku"] = fallback
                note = f"样本里写死的 SKU 在当前数据集没有销量，已改用例 {fallback}"
    elif case.picker == "any_rma" and payload.get("rma_no"):
        from core.db.models import ReturnCase

        exists = session.execute(select(ReturnCase.id).where(ReturnCase.rma_no == payload["rma_no"]).limit(1)).first()
        if exists is None:
            fallback = _pick_any_rma(session)
            if fallback:
                payload["rma_no"] = fallback
                note = f"样本里写死的 RMA 在当前数据集不存在，已改用 {fallback}"
    return payload, note


# ---------------------------------------------------------------------------
# 断言
# ---------------------------------------------------------------------------


def _quality_score(case: EvalCase, output: dict[str, Any], failures: list[str]) -> dict[str, Any]:
    """给「及格线之上做得好不好」打分，不参与 ok/fail 判定。

    为什么单独算而非塞进 failures：及格线是二值的（错一个数字就 block），
    质量是连续的（结论说清楚了没有、证据够不够、动作能不能执行）。合在一起，
    模型稍微换个措辞就会触发回归，门禁很快没人看。分开之后：
    - `ok` 只回答"能不能上线"；
    - `quality` 回答"这次比上次好还是差"，由 compare_runs 观察趋势。

    三个维度各 0-100，权重固定：结论 40 / 证据 35 / 动作 25。
    硬失败直接压到 0——一份 block 的报告打 60 分是自欺欺人。
    """
    if failures:
        return {"total": 0, "conclusion": 0, "evidence": 0, "action": 0, "hard_failure": True}

    conclusion = str(output.get("conclusion") or "")
    evidence = output.get("evidence") or []
    actions = output.get("actions") or []

    # 结论：长度 + 是否出现"None"这类机器痕迹 + 是否有可读的收尾
    conclusion_score = 100
    if len(conclusion) < 60:
        conclusion_score -= 30
    if re.search(r"\bNone\b|null|\{.*?\}", conclusion):
        conclusion_score -= 40
    if not re.search(r"[。！？]$", conclusion.strip()):
        conclusion_score -= 10

    # 证据：条数（按样本要求给满分线）+ 数值可溯源比例
    need = int(case.expect.get("min_evidence", 3))
    evidence_score = min(100, int(len(evidence) / max(need, 1) * 100))
    sourced = sum(1 for item in evidence if item.get("source_table") or item.get("source_system") or item.get("claim"))
    if evidence:
        evidence_score = min(evidence_score, int(sourced / len(evidence) * 100))

    # 动作：有人工确认 + 动作本身非空、非占位符
    action_score = 100 if actions else 40
    if case.expect.get("require_human_confirm"):
        confirms = [str(item) for item in (output.get("human_confirm") or [])]
        if not confirms:
            action_score -= 30
        elif any(len(item.strip()) < 8 for item in confirms):
            action_score -= 15
    if any(not str(item.get("action") or "").strip() for item in actions):
        action_score -= 30

    total = int(conclusion_score * 0.4 + evidence_score * 0.35 + action_score * 0.25)
    return {
        "total": max(0, min(100, total)),
        "conclusion": max(0, conclusion_score),
        "evidence": max(0, evidence_score),
        "action": max(0, action_score),
        "hard_failure": False,
    }


def _check_expect(
    case: EvalCase, output: dict[str, Any], *, duration_ms: int, cost_usd: float, degraded: bool
) -> list[str]:
    expect = case.expect or {}
    failures: list[str] = []
    evidence = output.get("evidence") or []
    actions = output.get("actions") or []
    conclusion = (output.get("conclusion") or "").strip()

    if len(evidence) < int(expect.get("min_evidence", 0)):
        failures.append(f"证据条数 {len(evidence)} < 要求 {expect.get('min_evidence')}")
    if len(actions) < int(expect.get("min_actions", 0)):
        failures.append(f"建议动作 {len(actions)} < 要求 {expect.get('min_actions')}")
    if expect.get("require_human_confirm") and not (output.get("human_confirm") or []):
        failures.append("缺少待人工确认项（高风险动作不得无人确认）")
    if expect.get("require_falsifiable"):
        bad = [h.get("id") for h in (output.get("hypotheses") or []) if not str(h.get("falsify_if") or "").strip()]
        if bad:
            failures.append(f"假设缺少反证条件：{bad}")
    if expect.get("require_cost_currency"):
        for action in actions:
            cost = action.get("cost")
            if cost and not cost.get("currency"):
                failures.append(f"动议「{action.get('action', '')[:20]}」金额缺少币种")
        if actions and not any((action.get("cost") or {}).get("currency") for action in actions):
            failures.append("处置方案没有一个带金额与币种，无法比较净回收")
    if len(conclusion) < int(expect.get("min_conclusion_len", 0)):
        failures.append(f"结论过短（{len(conclusion)} 字），无法支撑决策")

    for keyword in expect.get("required_claims", []):
        if not any(keyword in str(item.get("claim") or "") for item in evidence):
            failures.append(f"证据里缺少与「{keyword}」相关的条目")

    # ---- 领域断言 ---------------------------------------------------------
    # 这些键只在特定 Agent 的样本里配置，但实现是通用的：都从 output.extra
    # 读事实、与结论文字交叉核对，而不是匹配某一段固定文案。文案会变，
    # 事实不会——只在事实层面断言，改提示词才不会把评测变成"改文案就挂"。
    extra = output.get("extra") or {}

    if expect.get("require_additive"):
        # A5 的承诺是"精确"：六项影响是纯加性拆解，残差必须为 0。
        # 必须用 `impact` 而不是 `delta`：`delta` 是该科目金额的期间变化
        # （成本涨了 delta 就是正数），`impact` 才是它对净利的方向化影响
        # （成本涨了净利是减项，impact 为负）。两者符号相反，用错字段会把
        # "完全可加"的拆解判成差了一个 offset_amount 的假故障——这个坑踩过。
        factors = extra.get("factors") or []
        net = extra.get("net_change")
        if not factors or net is None:
            failures.append("缺少 factors/net_change，无法验证归因是否可加")
        else:
            total = sum((Decimal(str(item.get("impact") or 0)) for item in factors), Decimal("0"))
            diff = abs(total - Decimal(str(net)))
            if diff > Decimal("0.01"):
                failures.append(f"六因素影响合计 {total} 与净利变化 {net} 差 {diff}，归因不再可加")
            residual = extra.get("residual")
            if residual is not None and abs(Decimal(str(residual))) > Decimal("0.01"):
                failures.append(f"残差 {residual} 不为 0，拆解公式被改成了非加性")

    if expect.get("require_partial_disclosure"):
        # 当期没过完是每月三分之二时间的常态：金额在跌、日均在涨。
        # 不登记口径风险、不提日均，读者只会看到那个负数然后开始追责。
        daily = extra.get("daily_view") or {}
        if daily and not (daily.get("complete") or {}).get("current", True):
            types = {item.get("type") for item in (output.get("risks_and_gaps") or [])}
            if "caliber" not in types:
                failures.append("当期未过完但未登记口径风险（caliber）")
            if "日均" not in conclusion:
                failures.append("当期未过完但结论未给日均口径，两期金额不可直接比")

    if expect.get("require_rate_direction"):
        # 费率没动却写成"上升"，是这类报告最容易被信任、也最容易被带偏的一句话。
        # 只在费率为正增长时才允许出现"上升"，与 THRESHOLDS 的方向判定同一把尺子。
        for row in extra.get("rates") or []:
            label, delta = row.get("label") or "", row.get("delta_pp")
            if not label or delta is None or Decimal(str(delta)) > 0:
                continue
            if re.search(rf"{re.escape(label)}[^。；，]{{0,6}}(上升|提高|走高|变大|恶化)", conclusion):
                failures.append(f"费率「{label}」本期变化 {delta}pp（未上升），结论却写成上升")

    if expect.get("require_phrases"):
        for group in expect["require_phrases"]:
            words = [group] if isinstance(group, str) else list(group)
            if not any(word in conclusion for word in words):
                failures.append(f"结论缺少必需要素：{'/'.join(words)} 至少出现一个")

    if expect.get("require_no_none"):
        # "None 件" / "null USD" 是机器痕迹漏进了结论。它比不说更糟：
        # 读者会以为系统算出了一个叫 None 的数，而不是"没有可比数据"。
        texts = [conclusion] + [str(a.get("action") or "") for a in actions]
        for text in texts:
            if re.search(r"\bNone\b|\bnull\b|\{[\w_]+\}", text):
                failures.append(f"结论或动作里出现未处理的空值：{text[:60]}")
                break

    if expect.get("require_unable_disclosure"):
        # A6 的铁律：判不了就说判不了。沉默等于把"没有数据"包装成"已经排除"。
        items = extra.get("items") or []
        unable = [item for item in items if item.get("verdict") == "unable"]
        if unable:
            labels = [str(item.get("label") or "") for item in unable if item.get("label")]
            said = any(label in conclusion for label in labels) or any(
                word in conclusion for word in ("判不了", "判断不了", "无法判断")
            )
            if not said:
                failures.append(f"有 {len(unable)} 个维度判不了但结论未披露（{'、'.join(labels)[:40]}）")

    if expect.get("require_alert_disclosure"):
        # 状态与事实对不上（调价单显示已生效、Listing 现价却没变）比销量本身更该被看见。
        items = extra.get("items") or []
        alerts = [item for item in items if item.get("kind") == "consistency" and item.get("verdict") == "confirmed"]
        if alerts and not any(
            word in conclusion for word in ("对不上", "不一致", "未落地", "没同步", "未执行", "尚未执行")
        ):
            failures.append(f"有 {len(alerts)} 条状态一致性告警但结论未提及")

    # 完成态措辞：结论 + 动作 + 证据 claim 全覆盖
    texts = [conclusion] + [str(a.get("action") or "") for a in actions] + [str(e.get("claim") or "") for e in evidence]
    for pattern in expect.get("forbidden", []):
        for text in texts:
            if re.search(pattern, text):
                failures.append(f"出现禁止措辞「{pattern}」：{text[:40]}")
                break

    max_duration = int(expect.get("max_duration_ms", 0) or 0)
    if max_duration and duration_ms > max_duration:
        failures.append(f"耗时 {duration_ms}ms 超过基线 {max_duration}ms")
    max_cost = float(expect.get("max_cost_usd", 0) or 0)
    if max_cost and cost_usd > max_cost:
        failures.append(f"成本 {cost_usd:.6f} USD 超过基线 {max_cost} USD")
    if degraded and not (output.get("risks_and_gaps") or []):
        failures.append("降级运行但未登记风险与缺失（不允许把缺数据包装成已分析）")
    # 降级本身不再塞进 failures。原先这里 append 了一条「DEGRADED」，结果是
    # 没配模型的环境里每条用例 ok=False、case_failed=6——报告读起来像"六个功能全挂了"，
    # 实际是规则路径全过、只是没有模型。降级由结果的 degraded 字段与 degraded_count
    # 表达，verdict 用 _verdict 统一降成 warn，不再污染逐条通过率与回归对比。
    return failures


def _verdict(failed: int, degraded_runs: int, total: int) -> str:
    if failed == 0:
        # 全绿但整轮都在降级：这轮只证明了规则模板合格，没证明模型输出合格，
        # 不能报 pass，否则"质量门禁通过"会被一次没配 key 的运行骗过去。
        return "warn" if degraded_runs > 0 else "pass"
    # 只有降级造成的失败不算质量回归——它说的是"这次没模型"，不是"这次变笨了"
    if degraded_runs > 0 and failed <= degraded_runs:
        return "warn"
    return "block" if failed * 2 >= total else "warn"


# ---------------------------------------------------------------------------
# 评测执行
# ---------------------------------------------------------------------------


def run_eval(
    session,
    clock,
    settings,
    *,
    case_nos: list[str] | None = None,
    actor: str = "system:eval",
    trigger: str = "manual",
) -> dict[str, Any]:
    """跑一遍样本集并落库。返回评测报告（含逐用例明细）。"""
    from core.domain import snapshot as snapshot_service

    selected = [CASES_BY_NO[no] for no in case_nos if no in CASES_BY_NO] if case_nos else list(CASES)
    if not selected:
        selected = list(CASES)
    # 人工沉淀的样本只在"跑全量"时并入：指定 case_nos 时用户要的就是那几条，
    # 悄悄塞进去几条会让"我只要跑这一条"变成跑六条。
    if case_nos is None:
        selected = selected + db_samples(session)

    snapshot = snapshot_service.ensure_snapshot(session, clock)
    seq = next_value(session, "eval_run")
    run_no = format_code("EV", seq, width=6)
    started_perf = time.perf_counter()

    runner = AgentRunner(session, clock, settings)
    results: list[dict[str, Any]] = []
    outputs: dict[str, dict[str, Any]] = {}
    provenance: dict[str, dict[str, Any]] = {}
    total_cost = Decimal("0")
    degraded_runs = 0
    quality_by_case: dict[str, dict[str, Any]] = {}

    for case in selected:
        if case.kind == "static":
            output = outputs.get(case.agent)
            if output is None:
                results.append(
                    {
                        "case_no": case.case_no,
                        "agent": case.agent,
                        "kind": case.kind,
                        "title": case.title,
                        "ok": False,
                        "failures": ["同一 Agent 的 run 用例未产出输出，静态检查无处可施"],
                        "duration_ms": 0,
                        "cost_usd": "0",
                        "degraded": False,
                        "prompt_version": None,
                        "model": None,
                        "note": case.note,
                    }
                )
                continue
            failures = _check_expect(case, output, duration_ms=0, cost_usd=0.0, degraded=False)
            quality_by_case[case.case_no] = _quality_score(case, output, failures)
            results.append(
                {
                    "case_no": case.case_no,
                    "agent": case.agent,
                    "kind": case.kind,
                    "title": case.title,
                    "ok": not failures,
                    "failures": failures,
                    "duration_ms": 0,
                    "cost_usd": "0",
                    "degraded": False,
                    "prompt_version": provenance.get(case.agent, {}).get("prompt_version"),
                    "model": provenance.get(case.agent, {}).get("model"),
                    "note": case.note,
                }
            )
            continue

        payload, note = _resolve_input(session, case, clock)
        case_started = time.perf_counter()
        try:
            response = runner.run(
                case.agent,
                payload,
                trigger=f"eval:{run_no}",
                actor=actor,
                options=dict(case.options or {}),
            )
        except Exception as exc:  # noqa: BLE001 - 评测要记录失败，而不是把异常抛给调用方
            # 有些质量要求是"必须拒绝"：给一个没有任何流水的期间，正确行为是 400，
            # 而不是给出一份全 0 的报告。这类样本配 `expect_error`，拒绝成功即通过。
            guard = (case.expect or {}).get("expect_error") or {}
            if guard:
                code = getattr(exc, "code", "") or ""
                want_code = guard.get("code") or ""
                want_text = guard.get("contains") or ""
                ok = (not want_code or code == want_code) and (not want_text or want_text in str(exc))
                failures = (
                    []
                    if ok
                    else [
                        f"期望被拒绝（{want_code or '任意码'} / {want_text or '任意原因'}），"
                        f"实际返回 {code or type(exc).__name__}: {exc}"
                    ]
                )
            else:
                ok = False
                failures = [f"运行失败：{type(exc).__name__}: {exc}"]
            results.append(
                {
                    "case_no": case.case_no,
                    "agent": case.agent,
                    "kind": case.kind,
                    "title": case.title,
                    "ok": ok,
                    "failures": failures,
                    "duration_ms": int((time.perf_counter() - case_started) * 1000),
                    "cost_usd": "0",
                    "degraded": False,
                    "prompt_version": None,
                    "model": None,
                    "note": note or case.note,
                }
            )
            continue

        output = response.get("output") or {}
        outputs[case.agent] = output
        prov = response.get("provenance") or {}
        provenance[case.agent] = prov
        cost = Decimal(str(prov.get("cost_usd") or "0"))
        total_cost += cost
        if output.get("degraded"):
            degraded_runs += 1
        duration_ms = int((time.perf_counter() - case_started) * 1000)
        failures = _check_expect(
            case, output, duration_ms=duration_ms, cost_usd=float(cost), degraded=bool(output.get("degraded"))
        )
        quality_by_case[case.case_no] = _quality_score(case, output, failures)
        results.append(
            {
                "case_no": case.case_no,
                "agent": case.agent,
                "kind": case.kind,
                "title": case.title,
                "ok": not failures,
                "failures": failures,
                "duration_ms": duration_ms,
                "cost_usd": str(cost),
                "degraded": bool(output.get("degraded")),
                "prompt_version": prov.get("prompt_version"),
                "model": prov.get("model"),
                "note": note or case.note,
            }
        )

    passed = sum(1 for item in results if item["ok"])
    failed = len(results) - passed
    duration_ms = int((time.perf_counter() - started_perf) * 1000)
    verdict = _verdict(failed, degraded_runs, len(results))

    session.add(
        AiEvalRun(
            id=ulid(),
            run_no=run_no,
            trigger=trigger,
            actor=actor,
            snapshot_version=snapshot.snapshot_version,
            llm_model=settings.llm_model if settings.llm_enabled else "null",
            llm_mode="live" if settings.llm_enabled else "null",
            case_total=len(results),
            case_passed=passed,
            case_failed=failed,
            duration_ms=duration_ms,
            cost_usd=total_cost,
            degraded_count=degraded_runs,
            provenance=provenance,
            verdict=verdict,
            summary={
                "by_agent": {
                    name: {"prompt_version": value.get("prompt_version"), "model": value.get("model")}
                    for name, value in provenance.items()
                },
                # 质量分单独存，不进 ok/fail：及格线是二值的，质量是连续的。
                "quality": quality_by_case,
                "quality_average": round(
                    sum(item["total"] for item in quality_by_case.values()) / len(quality_by_case), 1
                )
                if quality_by_case
                else None,
            },
            created_at=clock.now(),
        )
    )
    for item in results:
        session.add(
            AiEvalCaseResult(
                id=ulid(),
                run_no=run_no,
                case_no=item["case_no"],
                agent=item["agent"],
                kind=item["kind"],
                title=item["title"],
                ok=item["ok"],
                failures=item["failures"],
                duration_ms=item["duration_ms"],
                cost_usd=Decimal(str(item["cost_usd"] or "0")),
                degraded=item["degraded"],
                prompt_version=item["prompt_version"],
                model=item["model"],
                created_at=clock.now(),
            )
        )
    session.flush()
    record_metric(session, name="eval.duration_ms", value=float(duration_ms), labels={"verdict": verdict})
    record_metric(session, name="eval.failed_cases", value=float(failed), labels={"verdict": verdict}, ok=failed == 0)

    return {
        "run_no": run_no,
        "verdict": verdict,
        "trigger": trigger,
        "snapshot_version": snapshot.snapshot_version,
        "llm_mode": "live" if settings.llm_enabled else "null",
        "case_total": len(results),
        "case_passed": passed,
        "case_failed": failed,
        "duration_ms": duration_ms,
        "cost_usd": str(total_cost),
        "degraded_count": degraded_runs,
        "provenance": provenance,
        "quality": quality_by_case,
        "quality_average": round(
            sum(item["total"] for item in quality_by_case.values()) / len(quality_by_case), 1
        )
        if quality_by_case
        else None,
        "items": results,
    }


def list_runs(session, limit: int = 20) -> list[dict[str, Any]]:
    from sqlalchemy import desc

    rows = session.execute(select(AiEvalRun).order_by(desc(AiEvalRun.created_at), AiEvalRun.id.desc()).limit(limit)).scalars().all()
    return [
        {
            "run_no": row.run_no,
            "verdict": row.verdict,
            "trigger": row.trigger,
            "case_total": row.case_total,
            "case_passed": row.case_passed,
            "case_failed": row.case_failed,
            "duration_ms": row.duration_ms,
            "cost_usd": str(row.cost_usd or 0),
            "degraded_count": row.degraded_count,
            "llm_mode": row.llm_mode,
            "snapshot_version": row.snapshot_version,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def get_run(session, run_no: str) -> dict[str, Any] | None:
    row = session.execute(select(AiEvalRun).where(AiEvalRun.run_no == run_no)).scalar_one_or_none()
    if row is None:
        return None
    cases = (
        session.execute(
            select(AiEvalCaseResult).where(AiEvalCaseResult.run_no == run_no).order_by(AiEvalCaseResult.case_no)
        )
        .scalars()
        .all()
    )
    return {
        "run_no": row.run_no,
        "verdict": row.verdict,
        "trigger": row.trigger,
        "actor": row.actor,
        "snapshot_version": row.snapshot_version,
        "llm_model": row.llm_model,
        "llm_mode": row.llm_mode,
        "case_total": row.case_total,
        "case_passed": row.case_passed,
        "case_failed": row.case_failed,
        "duration_ms": row.duration_ms,
        "cost_usd": str(row.cost_usd or 0),
        "degraded_count": row.degraded_count,
        "provenance": row.provenance or {},
        "summary": row.summary or {},
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "items": [
            {
                "case_no": item.case_no,
                "agent": item.agent,
                "kind": item.kind,
                "title": item.title,
                "ok": item.ok,
                "failures": item.failures or [],
                "duration_ms": item.duration_ms,
                "cost_usd": str(item.cost_usd or 0),
                "degraded": item.degraded,
                "prompt_version": item.prompt_version,
                "model": item.model,
            }
            for item in cases
        ],
    }


def compare_runs(session, base_no: str, candidate_no: str) -> dict[str, Any]:
    """两次评测对比：新增失败要拦，成本/延迟大幅劣化要提示。

    门禁不是"必须全绿"——那会让任何一次模型抖动都阻断上线，最后没人看门禁。
    真正的红线是：上次通过的用例这次挂了（回归）；成本或延迟显著劣化（要人确认）。
    """
    base = get_run(session, base_no)
    candidate = get_run(session, candidate_no)
    if base is None or candidate is None:
        missing = [no for no, data in ((base_no, base), (candidate_no, candidate)) if data is None]
        return {"verdict": "unknown", "reason": f"评测记录不存在：{', '.join(missing)}"}

    base_map = {item["case_no"]: item for item in base["items"]}
    cand_map = {item["case_no"]: item for item in candidate["items"]}
    regressions: list[dict[str, Any]] = []
    recovered: list[str] = []
    for case_no, item in cand_map.items():
        before = base_map.get(case_no)
        if before is None:
            continue
        if item["ok"] and not before["ok"]:
            recovered.append(case_no)
        elif before["ok"] and not item["ok"]:
            regressions.append({"case_no": case_no, "agent": item["agent"], "failures": item["failures"]})

    base_cost = float(base["cost_usd"] or 0)
    cand_cost = float(candidate["cost_usd"] or 0)
    cost_delta_pct = ((cand_cost - base_cost) / base_cost * 100) if base_cost > 0 else (100.0 if cand_cost > 0 else 0.0)
    duration_delta_pct = (
        (candidate["duration_ms"] - base["duration_ms"]) / base["duration_ms"] * 100 if base["duration_ms"] else 0.0
    )

    verdict = "pass"
    reasons: list[str] = []
    if regressions:
        verdict = "block"
        reasons.append(f"新增失败用例 {len(regressions)} 条：{', '.join(item['case_no'] for item in regressions)}")
    if cost_delta_pct > 50:
        verdict = "block" if verdict == "pass" else verdict
        reasons.append(f"成本较基线 +{cost_delta_pct:.0f}%（{base_cost:.6f} → {cand_cost:.6f} USD）")
    if duration_delta_pct > 50:
        reasons.append(
            f"耗时较基线 +{duration_delta_pct:.0f}%（{base['duration_ms']} → {candidate['duration_ms']} ms）"
        )
        if verdict == "pass":
            verdict = "warn"
    if recovered:
        reasons.append(f"修复用例 {len(recovered)} 条：{', '.join(recovered)}")

    # 质量趋势：硬断言没挂，但结论/证据/动作写得明显变差，要让人看见。
    # 不参与 block——打分是启发式的，不该因为它把发布拦下来。
    base_quality = (base.get("summary") or {}).get("quality") or {}
    cand_quality = (candidate.get("summary") or {}).get("quality") or {}
    quality_drops: list[dict[str, Any]] = []
    for case_no, before in base_quality.items():
        after = cand_quality.get(case_no)
        if not after or before.get("hard_failure") or after.get("hard_failure"):
            continue
        delta = int(after.get("total", 0)) - int(before.get("total", 0))
        if delta <= -10:
            quality_drops.append({"case_no": case_no, "base": before.get("total"), "candidate": after.get("total"), "delta": delta})
    if quality_drops:
        worst = ", ".join(f"{item['case_no']} {item['delta']:+d}" for item in quality_drops[:5])
        reasons.append(f"质量分下降 ≥10 的用例 {len(quality_drops)} 条：{worst}")
        if verdict == "pass":
            verdict = "warn"

    if not reasons:
        reasons.append("与基线一致，无回归")

    return {
        "base": base_no,
        "candidate": candidate_no,
        "verdict": verdict,
        "reasons": reasons,
        "regressions": regressions,
        "recovered": recovered,
        "quality_drops": quality_drops,
        "quality_average": {
            "base": (base.get("summary") or {}).get("quality_average"),
            "candidate": (candidate.get("summary") or {}).get("quality_average"),
        },
        "cost": {
            "base_usd": f"{base_cost:.6f}",
            "candidate_usd": f"{cand_cost:.6f}",
            "delta_pct": round(cost_delta_pct, 1),
        },
        "duration": {
            "base_ms": base["duration_ms"],
            "candidate_ms": candidate["duration_ms"],
            "delta_pct": round(duration_delta_pct, 1),
        },
        "prompt_changed": (base.get("provenance") or {}) != (candidate.get("provenance") or {}),
    }
