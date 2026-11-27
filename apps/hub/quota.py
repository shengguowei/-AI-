"""配额判定：预扣、结算、限流。

三层口径（方案 §5.1）：应用日配额、应用月配额、瞬时限流。
判定全部走 Redis 脚本，SQLite 的计数表只是结算后的副本，不参与每请求判定。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from apps.hub.config import DEFAULT_DOWNGRADE_MODEL, Settings
from apps.hub.db import Database
from apps.hub.redis_state import RedisState
from apps.hub.scripts import Scripts

DAY_TTL = 172_800  # 48h
MONTH_TTL = 5_356_800  # 62d


@dataclass
class Decision:
    allowed: bool
    model: str
    overage: str | None = None
    reason: str | None = None
    reserved: dict[str, int] = field(default_factory=dict)
    quotas: dict[str, dict] = field(default_factory=dict)
    intent: str | None = None
    # 占了意图日预算时非空：{"key": ..., "est": ...}。结算要连带回冲这个键，
    # 否则预算计数只增不减，第二天全被"预扣泄漏"吃满。
    intent_budget: dict | None = None


def day_key(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m-%d")


def month_key(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m")


class QuotaService:
    def __init__(
        self,
        redis_state: RedisState,
        db: Database,
        scripts: Scripts,
        settings: Settings,
    ) -> None:
        self.redis = redis_state
        self.db = db
        self.scripts = scripts
        self.settings = settings

    async def quotas(self, app_code: str) -> dict[str, dict]:
        return self.db.get_quotas(app_code)

    async def rate_limit(self, app_code: str, quotas: dict[str, dict], est_tokens: int) -> tuple[bool, str]:
        """固定窗口计数（方案 §10.4 已知限制：边界可能出现 2 倍突刺）。"""
        row = quotas.get("day") or {}
        window = int(time.time() // 60)
        rpm = int(row.get("rpm_limit") or 0)
        tpm = int(row.get("tpm_limit") or 0)
        if rpm > 0:
            allowed = await self.scripts.ratelimit(
                keys=[f"hub:rl:{app_code}:rpm:{window}"], args=[1, rpm, 90_000]
            )
            if not allowed:
                return False, f"超过 {rpm} RPM"
        if tpm > 0:
            allowed = await self.scripts.ratelimit(
                keys=[f"hub:rl:{app_code}:tpm:{window}"], args=[max(est_tokens, 1), tpm, 90_000]
            )
            if not allowed:
                return False, f"超过 {tpm} TPM"
        return True, ""

    async def reserve(
        self,
        app_code: str,
        model: str,
        est_tokens: int,
        *,
        intent: str | None = None,
        policy: dict | None = None,
    ) -> Decision:
        """两级预扣：应用总闸（日/月）→ 意图分灶（日）。

        先总闸后分灶：总闸关了就没有"分灶"的意义，先占分灶再回滚是多两次往返。
        任一级拒绝都要把已占的额度退干净，否则拒绝越多、泄漏越多。
        """
        quotas = await self.quotas(app_code)
        # 降档豁免由意图决定：分析类被降成小模型，产出的是"看起来对的废话"，
        # 比直接报错更浪费——错误至少能被发现。
        allow_downgrade = bool(int((policy or {}).get("allow_downgrade", 1)))
        periods = (("day", day_key(), DAY_TTL), ("month", month_key(), MONTH_TTL))
        reserved: dict[str, int] = {}

        for period, period_key, ttl in periods:
            row = quotas.get(period) or {}
            allowed = await self.scripts.reserve(
                keys=[f"hub:q:{app_code}:{period_key}"],
                args=[
                    est_tokens,
                    int(row.get("token_limit") or 0),
                    float(row.get("cost_limit_usd") or 0),
                    ttl,
                ],
            )
            if not allowed:
                await self._release(app_code, reserved)
                return self._overage_decision(
                    app_code, model, quotas, period, period_key, allow_downgrade, intent
                )

        for _, period_key, _ttl in periods:
            reserved[period_key] = est_tokens

        budget = await self._reserve_intent_budget(app_code, intent, policy, est_tokens)
        if isinstance(budget, Decision):
            # 分灶拒绝：总闸那边已占的要退回，否则这次请求一分钱没花却吃掉了日额度。
            await self._release(app_code, reserved)
            budget.quotas = quotas
            return budget

        decision = Decision(
            allowed=True, model=model, reserved=reserved, quotas=quotas, intent=intent, intent_budget=budget
        )
        if budget and budget.get("exceeded"):
            # warn 策略：额度照占（保证统计准确），但不拦请求，只把状态带上响应头。
            decision.overage = f"intent_budget_warned:{intent}"
            decision.reason = f"意图 {intent} 的日预算已用尽，按 warn 策略放行"
        return decision

    async def _reserve_intent_budget(
        self, app_code: str, intent: str | None, policy: dict | None, est_tokens: int
    ) -> dict | Decision | None:
        """意图日预算。返回 None（不限）、预算信息 dict、或拒绝 Decision。"""
        if not intent or not policy:
            return None
        limit = int(policy.get("daily_token_budget") or 0)
        if limit <= 0:
            return None
        key = f"hub:q:{app_code}:{day_key()}:ib:{intent}"
        ok = await self.scripts.reserve(keys=[key], args=[est_tokens, limit, 0, DAY_TTL])
        if ok:
            return {"key": key, "est": est_tokens}

        reason = f"意图 {intent} 的日预算 {limit} token 已用尽"
        if str(policy.get("budget_action") or "warn") == "reject":
            return Decision(
                allowed=False,
                model="",
                overage="intent_budget",
                reason=f"{reason}（budget_action=reject）",
                intent=intent,
            )
        # warn：不拦，但重新按"不限"占一次，让预扣/结算的账仍然对得上。
        # 只走这一条分支的请求才会多一次往返，正常路径零成本。
        await self.scripts.reserve(keys=[key], args=[est_tokens, 0, 0, DAY_TTL])
        return {"key": key, "est": est_tokens, "exceeded": True}

    def _overage_decision(
        self,
        app_code: str,
        model: str,
        quotas: dict[str, dict],
        period: str,
        period_key: str,
        allow_downgrade: bool = True,
        intent: str | None = None,
    ) -> Decision:
        row = quotas.get("day") or {}
        policy = str(row.get("overage_policy") or "degrade")
        limit_desc = "日配额" if period == "day" else "月配额"
        if policy == "warn":
            return Decision(
                allowed=True,
                model=model,
                overage="warned",
                reason=f"{limit_desc}已用尽，按 warn 策略放行（{period_key}）",
                quotas=quotas,
                intent=intent,
            )
        if policy == "degrade":
            if not allow_downgrade:
                # 该意图被标为质量敏感：降档产出的"像样废话"比错误更难被发现，
                # 所以宁可让调用方拿到明确的 429，也不要给一个不可信的结果。
                return Decision(
                    allowed=False,
                    model=model,
                    overage="rejected",
                    reason=f"{limit_desc}已用尽，但意图 {intent or '-'} 不允许降档（{period_key}）",
                    quotas=quotas,
                    intent=intent,
                )
            downgrade = str(row.get("downgrade_model") or DEFAULT_DOWNGRADE_MODEL)
            if not downgrade or downgrade == model:
                # 已经是最低档，再降没有意义：落到拒绝，而不是假装降档了
                return Decision(
                    allowed=False,
                    model=model,
                    overage="rejected",
                    reason=f"{limit_desc}已用尽，且无更低档可降（{period_key}）",
                    quotas=quotas,
                    intent=intent,
                )
            return Decision(
                allowed=True,
                model=downgrade,
                overage="degraded",
                reason=f"{limit_desc}已用尽，降档到 {downgrade}（{period_key}）",
                quotas=quotas,
                intent=intent,
            )
        return Decision(
            allowed=False,
            model=model,
            overage="rejected",
            reason=f"{limit_desc}已用尽（{period_key}）",
            quotas=quotas,
            intent=intent,
        )

    async def _release(self, app_code: str, reserved: dict[str, int]) -> None:
        for period_key, est in reserved.items():
            await self.scripts.release(keys=[f"hub:q:{app_code}:{period_key}"], args=[est])

    async def settle(
        self,
        app_code: str,
        request_id: str,
        reserved: dict[str, int],
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        *,
        intent_budget: dict | None = None,
    ) -> None:
        """结算全部预扣。无论成功失败都要调——否则 reserved 会永久泄漏。"""
        for period_key, ttl in ((day_key(), DAY_TTL), (month_key(), MONTH_TTL)):
            est = int(reserved.get(period_key, 0))
            await self.scripts.settle(
                keys=[f"hub:stl:{request_id}:{period_key}", f"hub:q:{app_code}:{period_key}"],
                args=[est, tokens_in, tokens_out, cost_usd, ttl, request_id],
            )
        if intent_budget:
            # 守卫用 `:ib` 后缀与两个周期区分开，否则同一个 request_id 的第二次
            # settle 会被当成重复累加直接跳过，预算只增不减。
            await self.scripts.settle(
                keys=[f"hub:stl:{request_id}:ib", str(intent_budget["key"])],
                args=[int(intent_budget["est"]), tokens_in, tokens_out, 0.0, DAY_TTL, request_id],
            )

    async def snapshot(self, app_code: str) -> dict[str, dict]:
        """给控制台看"Redis 里的实时计数"，与库里的副本对照。"""
        out: dict[str, dict] = {}
        client = self.redis.client
        for period_key in (day_key(), month_key()):
            data = await client.hgetall(f"hub:q:{app_code}:{period_key}")
            out[period_key] = {
                "in": int(data.get("in", 0)),
                "out": int(data.get("out", 0)),
                "reserved": int(data.get("reserved", 0)),
                "cost": float(data.get("cost", 0)),
            }
        return out

    async def intent_budget_snapshot(self, app_code: str, policies: dict[str, dict]) -> dict[str, dict]:
        """各意图今天的用量。没有预算的意图不返回——避免控制台出现一排 0/N 噪声。"""
        out: dict[str, dict] = {}
        client = self.redis.client
        for intent, policy in policies.items():
            limit = int(policy.get("daily_token_budget") or 0)
            if limit <= 0:
                continue
            data = await client.hgetall(f"hub:q:{app_code}:{day_key()}:ib:{intent}")
            used = int(data.get("in", 0)) + int(data.get("out", 0))
            out[intent] = {
                "limit": limit,
                "used": used,
                "reserved": int(data.get("reserved", 0)),
                "percent": round(used / limit * 100, 1) if limit else 0.0,
            }
        return out


class NullQuota:
    """无 Redis 的显式降级实现：不预扣、不限流、不计数。

    只允许在 `HUB_REQUIRE_REDIS=false` 时使用。选择它必须是有意识的：
    此时中台仍会转发与留痕，但"管住花费"这件事不再成立，控制台会常驻提示。
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.redis = None

    async def quotas(self, app_code: str) -> dict[str, dict]:
        return {}

    async def rate_limit(self, app_code: str, quotas: dict[str, dict], est_tokens: int) -> tuple[bool, str]:
        return True, ""

    async def reserve(
        self,
        app_code: str,
        model: str,
        est_tokens: int,
        *,
        intent: str | None = None,
        policy: dict | None = None,
    ) -> Decision:
        return Decision(allowed=True, model=model, reserved={}, intent=intent)

    async def settle(self, *args, **kwargs) -> None:
        return None

    async def snapshot(self, app_code: str) -> dict[str, dict]:
        return {}
