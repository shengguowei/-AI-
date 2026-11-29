"""外部依赖熔断与工具超时预算。

PDF 第 10 章把"外部依赖隔离不足"列为缺口：适配器有边界，但一个数据源慢下来，
整条取数链路会跟着慢——同步调用里没有"算了，这个源今天先别问了"这一步。

熔断补的就是这一步，三件事：

1. **连续失败计数**：失败（含超时超预算）累计到阈值就跳闸；
2. **冷却后半开**：过了冷却期放行**一个**探测请求，成功即合闸，失败立刻回跳；
3. **快速失败**：跳闸期间不打后端，直接返回 `WH-503-CIRCUIT_OPEN`，
   让 Agent 走它本来就有的降级路径，而不是每次都等满超时。

状态落 `circuit_state` 表而不是内存：多进程各记一份会出现"这个实例已断供、
那个实例还在猛打"；进程重启还会把半开的探测计数清零，等于冷却期形同虚设。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from core.db.models import CircuitState
from core.ids import ulid

CIRCUIT_OPEN_CODE = "WH-503-CIRCUIT_OPEN"


def _now() -> datetime:
    """熔断一律用墙钟：业务时钟可以被拨到过去，冷却期会被拨成负数。"""
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite 读回来的 datetime 是 naive（不带时区），直接相减会抛 TypeError。

    这里统一补成 UTC：库里写进去的一律是 UTC，补回去不会错；
    反过来用 naive 去减 aware 会在跳闸判断里直接 500。
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _get(session, key: str) -> CircuitState | None:
    return session.execute(select(CircuitState).where(CircuitState.key == key)).scalar_one_or_none()


def _ensure(session, key: str, threshold: int, cooldown_seconds: int) -> CircuitState:
    row = _get(session, key)
    if row is None:
        row = CircuitState(
            id=ulid(),
            key=key,
            state="closed",
            consecutive_failures=0,
            threshold=threshold,
            cooldown_seconds=cooldown_seconds,
            probe_inflight=False,
            tripped_count=0,
            updated_at=_now(),
        )
        session.add(row)
        session.flush()
    return row


def before_call(session, key: str, settings: Any) -> dict[str, Any]:
    """调用前判断：放行 / 拒绝 / 放一个探测。

    返回 {"allowed": bool, "state": ..., "reason": ...}。
    """
    # 阈值只在 _ensure 建行时用：判断跳闸与否一律以行里的阈值为准，
    # 否则改小配置会让"已经跳了 3 次的行"因为阈值变成 5 而立刻复活。
    cooldown = int(getattr(settings, "breaker_cooldown_seconds", 60) or 60)
    row = _get(session, key)
    if row is None or row.state == "closed":
        return {"allowed": True, "state": "closed", "reason": None}
    now = _now()
    if row.state == "open":
        opened = _aware(row.opened_at) or now
        cooldown_left = (opened + timedelta(seconds=int(row.cooldown_seconds or cooldown))) - now
        if cooldown_left > timedelta(0):
            return {
                "allowed": False,
                "state": "open",
                "reason": f"熔断中（连续失败 {row.consecutive_failures} 次），冷却剩余 {int(cooldown_left.total_seconds())}s",
            }
        # 冷却结束：转半开，只放这一个请求进去探路
        row.state = "half_open"
        row.probe_inflight = True
        row.updated_at = now
        session.flush()
        return {"allowed": True, "state": "half_open", "reason": "冷却结束，放行一个探测请求"}
    # half_open：探测还在飞，其余请求一律挡住，否则"半开"等于全开
    return {"allowed": False, "state": "half_open", "reason": "探测请求进行中，其余调用先挡住"}


def after_call(session, key: str, ok: bool, settings: Any, error: str | None = None) -> None:
    """调用后记账：成功即清零，失败累计到阈值跳闸，探测失败立刻回跳。"""
    threshold = int(getattr(settings, "breaker_failure_threshold", 5) or 5)
    cooldown = int(getattr(settings, "breaker_cooldown_seconds", 60) or 60)
    row = _ensure(session, key, threshold, cooldown)
    row.threshold = threshold
    row.cooldown_seconds = cooldown
    row.updated_at = _now()
    now = _now()
    if ok:
        # 探测成功 → 合闸。清零而不是减一：一个刚刚恢复的依赖，
        # 残余的失败计数会让它下一次抖动就又跳闸。
        row.state = "closed"
        row.consecutive_failures = 0
        row.probe_inflight = False
        row.opened_at = None
        row.last_error = None
        session.flush()
        return

    row.consecutive_failures = int(row.consecutive_failures or 0) + 1
    row.last_error = (error or "")[:200] or None
    if row.state == "half_open":
        # 探测失败：不用再攒阈值，直接回跳并重新计时
        row.state = "open"
        row.opened_at = now
        row.probe_inflight = False
        row.tripped_count = int(row.tripped_count or 0) + 1
    elif row.consecutive_failures >= int(row.threshold or threshold):
        row.state = "open"
        row.opened_at = now
        row.probe_inflight = False
        row.tripped_count = int(row.tripped_count or 0) + 1
    session.flush()


def reset(session, key: str) -> dict[str, Any]:
    """手工合闸：确认依赖恢复后不等冷却期。

    这个动作要留痕——合闸意味着"有人确认它好了"，出了事得能找到人。
    """
    row = _get(session, key)
    if row is None:
        return {"key": key, "state": "closed", "reset": False}
    row.state = "closed"
    row.consecutive_failures = 0
    row.probe_inflight = False
    row.opened_at = None
    row.last_error = None
    row.updated_at = _now()
    session.flush()
    return {"key": key, "state": "closed", "reset": True}


def view(session) -> dict[str, Any]:
    rows = session.execute(select(CircuitState).order_by(CircuitState.updated_at.desc(), CircuitState.id.desc())).scalars().all()
    items = [
        {
            "key": row.key,
            "state": row.state,
            "consecutive_failures": row.consecutive_failures,
            "threshold": row.threshold,
            "cooldown_seconds": row.cooldown_seconds,
            "opened_at": row.opened_at.isoformat() if row.opened_at else None,
            "probe_inflight": bool(row.probe_inflight),
            "last_error": row.last_error,
            "tripped_count": row.tripped_count,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in rows
    ]
    return {
        "items": items,
        "summary": {
            "total": len(items),
            "open": sum(1 for item in items if item["state"] == "open"),
            "half_open": sum(1 for item in items if item["state"] == "half_open"),
            # 从未跳闸的工具不出现在表里：没有出现过失败的依赖不需要被治理
            "tripped_total": sum(int(item["tripped_count"] or 0) for item in items),
        },
    }
