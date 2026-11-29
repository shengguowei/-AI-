"""模型路由与成本治理：按任务选模型、按健康度提前淘汰、按上限管住钱。

为什么不能"所有 Agent 都用同一个模型"：
四类任务的上下文长度、容错空间和对延迟的敏感度完全不同。退货定级是规则性很强的
判断，用贵模型只是多花钱；补货风险要同时处理方案对比与日期推演，用太弱的模型会让
解释与事实对不上，进而触发整段回落——省下的钱又花在重跑上了。

这里做的是三件事：
1. **任务画像**：每个 Agent 有自己的成本档、成本上限与延迟预期；
2. **提前淘汰**：某个模型近期连续失败、太慢或太贵，就在本次路由里跳过它，
   不等它再超时一次才知道它坏了；
3. **成本上限**：单次运行有硬上限，超了要告警，并且这个上限会反过来参与淘汰。

淘汰不是永久拉黑：它只看最近 `LLM_ROUTING_LOOKBACK_HOURS` 小时的样本，
时间窗一过就自动恢复。目的是挡住"正在发生的故障"，不是给模型判死刑。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from core.agents.pricing import price_of
from core.config import Settings
from core.db.models import AgentRun

# 淘汰阈值。定得松是刻意的：路由层误杀一个健康模型，代价是所有人今天都得用
# 更贵（或更弱）的模型；漏掉一个真坏的模型，代价只是多等一次超时。
EVICT_CONSECUTIVE_FAILURES = 3
EVICT_ERROR_RATE = 0.6
EVICT_MIN_SAMPLES = 3
EVICT_SLOW_FACTOR = 1.5
# 成本淘汰留了 1.5 倍余量：成本估算本身有误差（未登记模型走默认价），
# 贴着上限淘汰会把"估算偏高的模型"误判成"烧钱的模型"。
EVICT_COST_FACTOR = 1.5
# 每个模型只看最近这么多条：样本太老说明不了"它现在还好不好"
HEALTH_SAMPLE_SIZE = 10


@dataclass(frozen=True)
class TaskProfile:
    name: str
    tier: str = "balanced"  # cheap / balanced / quality
    cost_cap_usd: float = 0.0
    max_latency_ms: int = 5000
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "tier": self.tier,
            "cost_cap_usd": self.cost_cap_usd,
            "max_latency_ms": self.max_latency_ms,
            "description": self.description,
        }


# 任务画像。成本上限的量级按"单次运行"算：本系统的上下文在几千 token 量级，
# 一次调用通常是百分之一美分到几美分，超过这个数说明上下文异常膨胀，该看一眼。
PROFILES: dict[str, TaskProfile] = {
    "inventory_risk": TaskProfile(
        "inventory_risk",
        "quality",
        0.030,
        6000,
        "方案对比与日期推演，上下文最长，宁可贵一点也要一次说对",
    ),
    "discrepancy": TaskProfile(
        "discrepancy",
        "quality",
        0.025,
        6000,
        "账实差异归因，要同时处理多条证据与反证条件",
    ),
    "aging_disposition": TaskProfile(
        "aging_disposition",
        "balanced",
        0.015,
        4000,
        "库龄处置建议，结构化程度高",
    ),
    "returns_grading": TaskProfile(
        "returns_grading",
        "cheap",
        0.008,
        3000,
        "退货定级以规则为主，模型只写措辞，不必用贵模型",
    ),
    # 两个域外只读 Agent：结论会被财务/运营直接拿去决策，措辞质量不能省；
    # 但它们不改任何数据，错了的代价是"多看一眼"，不到 quality 的价格。
    "profit_attribution": TaskProfile(
        "profit_attribution",
        "balanced",
        0.020,
        5000,
        "利润归因：六因素拆解由工具算好，模型组织结论与核查建议",
    ),
    "sales_diagnosis": TaskProfile(
        "sales_diagnosis",
        "balanced",
        0.020,
        5000,
        "销量诊断：排除表由工具算好，模型负责把矛盾摆清楚",
    ),
    "default": TaskProfile("default", "balanced", 0.015, 5000, "未登记任务的兜底画像"),
}


def _override_profiles() -> dict[str, TaskProfile]:
    """环境变量覆盖：LLM_ROUTING_JSON = {"returns_grading": {"tier":"quality", "cost_cap_usd":0.05}}。

    覆盖的是画像而不是模型名。把模型名写进画像会让"换供应商"变成改代码，
    而换供应商是运营侧的事。
    """
    raw = os.getenv("LLM_ROUTING_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, TaskProfile] = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        base = PROFILES.get(str(key), PROFILES["default"])
        out[str(key)] = TaskProfile(
            name=str(key),
            tier=str(value.get("tier", base.tier)),
            cost_cap_usd=float(value.get("cost_cap_usd", base.cost_cap_usd)),
            max_latency_ms=int(value.get("max_latency_ms", base.max_latency_ms)),
            description=str(value.get("description", base.description)),
        )
    return out


def profile_of(agent: str) -> tuple[TaskProfile, str]:
    override = _override_profiles()
    if agent in override:
        return (override[agent], "override")
    if agent in PROFILES:
        return (PROFILES[agent], "profile")
    return (PROFILES["default"], "default")


def fallback_models(settings: Settings) -> list[str]:
    """备用模型链：`LLM_MODEL_FALLBACKS="qwen-plus,deepseek-chat"`。

    项可以是 `model`，也可以是 `model@https://base.url`（换供应商时用）。
    """
    raw = os.getenv("LLM_MODEL_FALLBACKS", "").strip()
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items


def _split_model(item: str) -> tuple[str, str | None]:
    if "@" in item:
        model, _, base = item.partition("@")
        return (model.strip(), base.strip() or None)
    return (item.strip(), None)


def _unit_price(model: str) -> float:
    (price_in, price_out), _ = price_of(model)
    return float(price_in) + float(price_out)


# ----------------------------------------------------------------------
# 健康度与提前淘汰
# ----------------------------------------------------------------------
@dataclass
class ModelHealth:
    model: str
    runs: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    avg_duration_ms: float = 0.0
    avg_cost_usd: float = 0.0

    @property
    def error_rate(self) -> float:
        return (self.failures / self.runs) if self.runs else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "runs": self.runs,
            "failures": self.failures,
            "consecutive_failures": self.consecutive_failures,
            "error_rate": round(self.error_rate, 3),
            "avg_duration_ms": round(self.avg_duration_ms, 1),
            "avg_cost_usd": round(self.avg_cost_usd, 6),
        }


def model_health(session, lookback_hours: int = 24) -> dict[str, ModelHealth]:
    """按模型聚合近期健康度。

    只看"终态"运行：还在跑的既不算成功也不算失败，统计进去等于用未完成的数据下判断。
    """
    terminal = ("succeeded", "degraded", "failed", "timeout", "cancelled")
    window_start = datetime.now(UTC) - timedelta(hours=max(int(lookback_hours), 1))
    rows = session.execute(
        select(AgentRun)
        .where(AgentRun.model.isnot(None), AgentRun.created_at >= window_start, AgentRun.status.in_(terminal))
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
        .limit(500)
    ).scalars().all()

    buckets: dict[str, list[AgentRun]] = {}
    for row in rows:
        buckets.setdefault(row.model or "null", []).append(row)

    out: dict[str, ModelHealth] = {}
    for model, items in buckets.items():
        # rows 已按时间倒序，取前 N 条就是"最近的样本"
        sample = items[:HEALTH_SAMPLE_SIZE]
        health = ModelHealth(model=model, runs=len(sample))
        durations = 0.0
        costs = 0.0
        for row in sample:
            failed = row.status in ("failed", "timeout")
            if failed:
                health.failures += 1
            durations += float(row.duration_ms or 0)
            costs += float(row.cost_usd or 0)
        health.avg_duration_ms = durations / len(sample)
        health.avg_cost_usd = costs / len(sample)
        for row in sample:
            if row.status in ("failed", "timeout"):
                health.consecutive_failures += 1
            else:
                break
        out[model] = health
    return out


@dataclass
class RoutingPlan:
    agent: str
    policy: str  # profile / override / default
    tier: str
    candidates: list[str] = field(default_factory=list)
    # 淘汰后真正会按序尝试的模型。与 candidates 分开存：治理页要能同时看到
    # "原本有哪些"和"这次实际能用哪些"，否则淘汰看起来像模型从来没配过。
    survivors: list[str] = field(default_factory=list)
    selected: str | None = None
    evicted: list[dict[str, str]] = field(default_factory=list)
    cost_cap_usd: float = 0.0
    max_latency_ms: int = 5000
    reason: str = ""
    degraded_by: str | None = None  # llm_disabled / token_budget / all_evicted

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "policy": self.policy,
            "tier": self.tier,
            "candidates": self.candidates,
            "survivors": self.survivors,
            "selected": self.selected,
            "evicted": self.evicted,
            "cost_cap_usd": self.cost_cap_usd,
            "max_latency_ms": self.max_latency_ms,
            "reason": self.reason,
            "degraded_by": self.degraded_by,
        }


def resolve_plan(
    session,
    settings: Settings,
    agent: str,
    options: dict[str, Any] | None = None,
    *,
    estimated_input_tokens: int = 0,
    lookback_hours: int | None = None,
) -> RoutingPlan:
    """算出本次运行该用哪个模型、上限多少、为什么。"""
    options = options or {}
    profile, policy = profile_of(agent)
    cap = float(options.get("cost_cap_usd") or 0) or float(profile.cost_cap_usd) or float(getattr(settings, "llm_cost_cap_usd", 0.0) or 0.0)
    latency_budget = int(profile.max_latency_ms)
    plan = RoutingPlan(agent=agent, policy=policy, tier=profile.tier, cost_cap_usd=cap, max_latency_ms=latency_budget)

    if not settings.llm_enabled:
        plan.degraded_by = "llm_disabled"
        plan.reason = "未配置 LLM（缺 base_url 或 model），本次由规则模板生成结论"
        return plan

    # token 预算是事前能算的唯一一道闸：输入都超了，跑下去必然超成本。
    # 这里直接不出钱，而不是跑完再说"超了"。
    token_budget = int(getattr(settings, "llm_token_budget", 0) or 0)
    if token_budget > 0 and estimated_input_tokens > token_budget:
        plan.degraded_by = "token_budget"
        plan.reason = f"预估输入 {estimated_input_tokens} tokens 超过预算 {token_budget}，本次不调用模型"
        return plan

    chain: list[str] = []
    primary = str(options.get("model") or "").strip() or (settings.llm_model or "")
    if primary:
        chain.append(primary)
    for item in fallback_models(settings):
        if item not in chain:
            chain.append(item)
    if not chain:
        plan.degraded_by = "llm_disabled"
        plan.reason = "没有可用模型"
        return plan

    # cheap 档按单价升序：退货定级这类任务，贵的模型不会让它更准，只会更贵
    if profile.tier == "cheap" and len(chain) > 1:
        chain.sort(key=_unit_price)

    health = model_health(session, int(lookback_hours or getattr(settings, "llm_routing_lookback_hours", 24) or 24))
    survivors: list[str] = []
    for model in chain:
        key = _split_model(model)[0]
        item = health.get(key)
        if item is None:
            survivors.append(model)
            continue
        if item.consecutive_failures >= EVICT_CONSECUTIVE_FAILURES:
            plan.evicted.append({"model": key, "rule": "consecutive_failures", "detail": f"最近连续失败 {item.consecutive_failures} 次"})
            continue
        if item.runs >= EVICT_MIN_SAMPLES and item.error_rate >= EVICT_ERROR_RATE:
            plan.evicted.append({"model": key, "rule": "error_rate", "detail": f"近期失败率 {item.error_rate:.0%}（{item.failures}/{item.runs}）"})
            continue
        if item.runs >= EVICT_MIN_SAMPLES and item.avg_duration_ms > latency_budget * EVICT_SLOW_FACTOR:
            plan.evicted.append({"model": key, "rule": "slow", "detail": f"平均耗时 {item.avg_duration_ms:.0f}ms 超过预算 {latency_budget}ms 的 {EVICT_SLOW_FACTOR} 倍"})
            continue
        if cap > 0 and item.runs >= EVICT_MIN_SAMPLES and item.avg_cost_usd > cap * EVICT_COST_FACTOR:
            plan.evicted.append({"model": key, "rule": "cost", "detail": f"平均成本 {item.avg_cost_usd:.6f} USD 超过上限 {cap:.6f} USD"})
            continue
        survivors.append(model)

    if not survivors:
        plan.candidates = chain
        plan.degraded_by = "all_evicted"
        plan.reason = "候选模型全部被淘汰（" + "；".join(f"{e['model']} {e['rule']}" for e in plan.evicted) + "），本次由规则模板生成结论"
        return plan

    plan.candidates = chain
    plan.selected = survivors[0]
    plan.survivors = survivors
    reason = f"策略来源 {policy}，任务档位 {profile.tier}，候选 {len(chain)} 个"
    if len(survivors) > 1:
        reason += f"，后备 {len(survivors) - 1} 个"
    if plan.evicted:
        reason += "；已淘汰 " + "、".join(f"{e['model']}（{e['rule']}）" for e in plan.evicted)
    if cap > 0:
        reason += f"；单次成本上限 {cap:.6f} USD"
    plan.reason = reason
    return plan


def build_client(
    settings: Settings,
    plan: RoutingPlan,
    mode: str = "auto",
    extra_headers: dict[str, str] | None = None,
) -> Any:
    """按路由计划组装 LLM 客户端。

    返回单模型 / 模型链 / NullLLM 三种之一。调用方不需要知道自己拿到的是哪种——
    这正是路由层的意义：换供应商与换模型不该改 Agent 代码。
    """
    from core.agents.llm import HttpLLM, ModelChainLLM, NullLLM
    from core.agents.route import get_route

    if mode == "off" or plan.degraded_by or not plan.selected:
        return NullLLM()
    ordered = list(plan.survivors) or ([plan.selected] if plan.selected else [])
    headers = dict(settings.llm_extra_headers)
    headers.update(extra_headers or {})
    # 出口地址在运行时决定（中台 / 直连），模型选择仍由上面的 plan 决定。
    # 两者分开：出口故障时不该顺带改掉"用哪个模型"。
    route = get_route(settings)
    route_base, route_key = route.resolve()
    on_direct = route.is_direct()
    if on_direct:
        # 直连供应商时不带 X-Hub-*：这些头是给中台认应用与 trace 的，
        # 发给供应商既无意义，也可能因为陌生头被网关拒掉。
        headers = {key: value for key, value in headers.items() if not key.lower().startswith("x-hub")}
    clients: list[Any] = []
    for item in ordered:
        model, base_url = _split_model(item)
        if not model:
            continue
        clients.append(
            HttpLLM(
                base_url or route_base,
                model,
                settings.llm_api_key if base_url else route_key,
                settings.llm_timeout_ms,
                extra_headers=headers,
                # 只有走统一入口（配置的出口地址）时提示才成立；
                # 模型自带 base_url 或已切到直连时，按域名识别更准。
                provider_hint=None if (base_url or on_direct) else settings.llm_provider_hint,
            )
        )
    if not clients:
        return NullLLM()
    if len(clients) == 1:
        return clients[0]
    return ModelChainLLM(clients)


def routing_view(session, settings: Settings, lookback_hours: int = 24) -> dict[str, Any]:
    """治理页用：当前生效的画像、覆盖项、健康度与淘汰规则。"""
    override = _override_profiles()
    profiles = []
    for name in sorted(set(list(PROFILES.keys()) + list(override.keys()))):
        profile, source = profile_of(name)
        row = profile.to_dict()
        row["source"] = source
        profiles.append(row)
    return {
        "profiles": profiles,
        "overrides": {key: value.to_dict() for key, value in override.items()},
        "candidates": [settings.llm_model] if settings.llm_model else [],
        "fallbacks": fallback_models(settings),
        "health": [item.to_dict() for item in sorted(model_health(session, lookback_hours).values(), key=lambda x: x.runs, reverse=True)],
        "caps": {
            "global_cost_cap_usd": float(getattr(settings, "llm_cost_cap_usd", 0.0) or 0.0),
            "token_budget": int(getattr(settings, "llm_token_budget", 0) or 0),
            "cost_budget_usd": float(getattr(settings, "llm_cost_budget_usd", 0.0) or 0.0),
        },
        "eviction_rules": {
            "consecutive_failures": EVICT_CONSECUTIVE_FAILURES,
            "error_rate": EVICT_ERROR_RATE,
            "min_samples": EVICT_MIN_SAMPLES,
            "slow_factor": EVICT_SLOW_FACTOR,
            "cost_factor": EVICT_COST_FACTOR,
            "sample_size": HEALTH_SAMPLE_SIZE,
            "lookback_hours": lookback_hours,
        },
    }
