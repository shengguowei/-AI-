"""模型路由与依赖治理：按任务选模型、按健康度提前淘汰、外部依赖熔断。

对应技术路线第六阶段「模型路由与成本治理」与第 10 章缺口「外部依赖隔离不足」。

这里验的不是"能不能调通模型"，而是三件更难验的事：
1. 不同任务是不是真的用不同档位（贵的任务别抢便宜模型，便宜的任务别烧贵模型）；
2. 一个模型正在坏的时候，系统会不会在它再超时一次之前就绕开它；
3. 依赖连续失败时，会不会停止猛打，而不是每次都陪它等满超时。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from core.agents import routing
from core.config import Settings
from core.db.models import AgentRun, CircuitState
from core.db.session import get_session
from core.tools import breaker
from core.tools.spec import ToolContext, ToolExecutor, ToolSpec

BASE = "/api/v1"


def _get(client, path: str) -> dict:
    response = client.get(f"{BASE}{path}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _post(client, path: str, payload: dict | None = None, expect: int = 200) -> dict:
    response = client.post(f"{BASE}{path}", json=payload or {})
    assert response.status_code == expect, response.text
    return response.json()


def _live_settings(model: str = "deepseek-chat", **kwargs) -> Settings:
    return Settings(llm_base_url="https://api.example.com/v1", llm_model=model, llm_api_key="test-key", **kwargs)


def _seed_runs(session, model: str, count: int, *, status: str = "failed", cost: float = 0.0, duration_ms: int = 100, age_hours: float = 0.0) -> list[str]:
    """造一批运行记录，用来模拟"这个模型最近表现如何"。"""
    run_ids = []
    for index in range(count):
        run_id = f"ROUTESEED{index:04d}"
        run_ids.append(run_id)
        session.add(
            AgentRun(
                id=f"route-seed-{index}",
                run_id=run_id,
                agent="inventory_risk",
                agent_version="1.0.0",
                trigger="pytest",
                status=status,
                input={"sku": "SKU-A"},
                started_at=datetime.now(UTC),
                created_at=datetime.now(UTC) - timedelta(hours=age_hours),
                duration_ms=duration_ms,
                cost_usd=cost,
                model=model,
                model_provider="example",
                tokens_in=100,
                tokens_out=100,
            )
        )
    session.commit()
    return run_ids


def _cleanup(run_ids: list[str], circuit_keys: list[str]) -> None:
    with get_session() as session:
        if run_ids:
            session.execute(delete(AgentRun).where(AgentRun.run_id.in_(run_ids)))
        if circuit_keys:
            session.execute(delete(CircuitState).where(CircuitState.key.in_(circuit_keys)))
        session.commit()


class _Clock:
    def now(self):
        return datetime.now(UTC)


# ---------------------------------------------------------------------------
# 任务画像与策略
# ---------------------------------------------------------------------------


def test_profiles_differ_by_task(client, reset):
    """不同任务必须有不同档位：退货定级用便宜模型，补货风险用更强的模型。

    全都用同一个画像的话，"路由"就只是把同一个模型再选一遍。
    """
    reset()
    view = _get(client, "/ai/routing")
    rows = {item["name"]: item for item in view["profiles"]}
    assert rows["returns_grading"]["tier"] == "cheap"
    assert rows["inventory_risk"]["tier"] == "quality"
    # 档位差异必须体现在钱上，否则只是标签不同
    assert rows["returns_grading"]["cost_cap_usd"] < rows["inventory_risk"]["cost_cap_usd"]
    assert view["eviction_rules"]["consecutive_failures"] >= 2


def test_plan_preview_without_llm_is_honest(client, reset):
    """没配模型时，预演必须说清楚"不会调模型"，而不是返回一个看似正常的计划。"""
    reset()
    plan = _get(client, "/ai/routing/plan?agent=inventory_risk")
    assert plan["degraded_by"] == "llm_disabled"
    assert plan["selected"] is None
    assert "未配置 LLM" in plan["reason"]


def test_run_records_routing_decision(client, reset):
    """每次运行都要留下"为什么是这个模型"，否则事后查不出是谁写的、按什么标准卡的。"""
    reset()
    response = client.post(
        f"{BASE}/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest"},
    )
    assert response.status_code == 200, response.text
    meta = response.json()["meta"]
    assert meta["provenance"]["routing"]["policy"] == "profile"
    run_id = meta["run_id"]

    with get_session() as session:
        row = session.execute(select(AgentRun).where(AgentRun.run_id == run_id)).scalar_one()
        assert row.routing_policy == "profile"
        # 没配模型时理由也必须写清楚："为什么没调模型"和"为什么调了它"同样要能查
        assert row.routing_reason
        # 上限随画像变化，不落库就无法复盘"当时按什么标准卡的"
        assert float(row.cost_cap_usd or 0) > 0


def test_cheap_tier_prefers_cheaper_candidate(client, reset, monkeypatch):
    """便宜档按单价排序候选：同样的两个模型，便宜任务要挑便宜的那个。"""
    reset()
    monkeypatch.setenv("LLM_MODEL_FALLBACKS", "deepseek-chat")
    settings = _live_settings("gpt-4o")
    with get_session() as session:
        cheap = routing.resolve_plan(session, settings, "returns_grading", {})
        # gpt-4o 单价远高于 deepseek-chat，便宜档应该翻过来选后者
        assert cheap.selected == "deepseek-chat"
        assert cheap.tier == "cheap"
        # 质量档保持配置顺序：主模型优先，不能因为贵就被换掉
        quality = routing.resolve_plan(session, settings, "inventory_risk", {})
        assert quality.selected == "gpt-4o"
        assert quality.tier == "quality"


def test_override_profile_via_env(client, reset, monkeypatch):
    """画像要能不改代码就调：换供应商、临时提额都是运营侧的事。"""
    reset()
    monkeypatch.setenv("LLM_ROUTING_JSON", '{"returns_grading": {"tier": "quality", "cost_cap_usd": 0.09}}')
    view = _get(client, "/ai/routing")
    rows = {item["name"]: item for item in view["profiles"]}
    assert rows["returns_grading"]["tier"] == "quality"
    assert rows["returns_grading"]["cost_cap_usd"] == 0.09
    assert rows["returns_grading"]["source"] == "override"
    # 没被覆盖的任务必须保持原样
    assert rows["inventory_risk"]["source"] == "profile"


# ---------------------------------------------------------------------------
# 提前淘汰
# ---------------------------------------------------------------------------


def test_consecutive_failures_evict_model(client, reset):
    """连续失败的模型必须被跳过：不等它再超时一次才知道它坏了。"""
    reset()
    seeded: list[str] = []
    try:
        with get_session() as session:
            seeded = _seed_runs(session, "sick-model", 3, status="failed")
            plan = routing.resolve_plan(session, _live_settings("sick-model"), "inventory_risk", {})
        assert plan.selected is None
        assert plan.degraded_by == "all_evicted"
        assert plan.evicted and plan.evicted[0]["rule"] == "consecutive_failures"
        assert "sick-model" in plan.reason
    finally:
        _cleanup(seeded, [])


def test_healthy_model_is_not_evicted(client, reset):
    """淘汰不能误伤：近期成功的模型照常被选中。"""
    reset()
    seeded: list[str] = []
    try:
        with get_session() as session:
            seeded = _seed_runs(session, "healthy-model", 5, status="succeeded", cost=0.001)
            plan = routing.resolve_plan(session, _live_settings("healthy-model"), "inventory_risk", {})
        assert plan.selected == "healthy-model"
        assert plan.evicted == []
    finally:
        _cleanup(seeded, [])


def test_old_failures_do_not_evict_forever(client, reset):
    """淘汰有有效期：窗口之外的失败不该让模型永久背锅。"""
    reset()
    seeded: list[str] = []
    try:
        with get_session() as session:
            seeded = _seed_runs(session, "recovered-model", 4, status="failed", age_hours=48)
            plan = routing.resolve_plan(session, _live_settings("recovered-model"), "inventory_risk", {}, lookback_hours=24)
        assert plan.selected == "recovered-model"
        assert plan.evicted == []
    finally:
        _cleanup(seeded, [])


def test_cost_cap_evicts_expensive_model(client, reset):
    """成本上限要参与淘汰：一个模型长期超上限，下次就不该再选它。"""
    reset()
    seeded: list[str] = []
    try:
        with get_session() as session:
            # returns_grading 上限 0.008，这里造 0.05 的平均成本，远超 1.5 倍余量
            seeded = _seed_runs(session, "pricey-model", 3, status="succeeded", cost=0.05, duration_ms=100)
            plan = routing.resolve_plan(session, _live_settings("pricey-model"), "returns_grading", {})
        assert plan.selected is None
        assert any(item["rule"] == "cost" for item in plan.evicted)
    finally:
        _cleanup(seeded, [])


def test_token_budget_blocks_before_spending(client, reset):
    """输入都超预算了就别出钱：事前拦一次，比事后说"超了"有用。"""
    reset()
    settings = _live_settings(llm_token_budget=10)
    with get_session() as session:
        plan = routing.resolve_plan(session, settings, "inventory_risk", {}, estimated_input_tokens=9999)
    assert plan.degraded_by == "token_budget"
    assert plan.selected is None
    llm = routing.build_client(settings, plan, "auto")
    assert type(llm).__name__ == "NullLLM"


def test_chain_client_falls_back_to_next_model():
    """模型链：前一个整体不可用时换下一个，换过这件事必须留在尝试链里。"""
    from core.agents.llm import LLMResult, ModelChainLLM

    class _Stub:
        def __init__(self, name: str, ok: bool) -> None:
            self.model = name
            self.provider = "stub"
            self.ok = ok

        def complete(self, system: str, user: str, fallback: str) -> LLMResult:
            return LLMResult(
                text="好的" if self.ok else fallback,
                model=self.model,
                provider="stub",
                degraded=not self.ok,
                error=None if self.ok else "stub_down",
                attempts=[{"attempt": 1, "model": self.model, "status": "ok" if self.ok else "error"}],
                duration_ms=10,
            )

    chain = ModelChainLLM([_Stub("primary", False), _Stub("backup", True)])
    result = chain.complete("s", "u", "模板结论")
    assert result.degraded is False
    assert result.model == "backup"
    # 换模型等于换了输出风格，尝试链里必须能看出"这是第二个模型写的"
    assert len(result.attempts) == 2
    assert result.attempts[1]["chain_index"] == 2
    assert result.duration_ms == 20


def test_chain_all_failed_degrades_to_template():
    from core.agents.llm import LLMResult, ModelChainLLM

    class _Dead:
        model = "dead"
        provider = "stub"

        def complete(self, system: str, user: str, fallback: str) -> LLMResult:
            return LLMResult(text=fallback, model="dead", degraded=True, error="down", attempts=[{"attempt": 1, "model": "dead", "status": "error"}], duration_ms=5)

    result = ModelChainLLM([_Dead(), _Dead()]).complete("s", "u", "模板结论")
    assert result.degraded is True
    assert result.text == "模板结论"
    assert result.error == "down"


# ---------------------------------------------------------------------------
# 外部依赖熔断
# ---------------------------------------------------------------------------


def test_breaker_trips_and_blocks_calls(client, reset):
    """连续失败到阈值就跳闸，跳闸期间直接快速失败，不再陪它等满超时。"""
    reset()
    key = "tool:breaker-demo"
    try:
        with get_session() as session:
            settings = Settings()
            for index in range(settings.breaker_failure_threshold):
                breaker.after_call(session, key, False, settings, error=f"boom-{index}")
            # 熔断状态是系统级事实：不提交的话别的连接（这里是 API 那个会话）根本看不到它
            session.commit()
            gate = breaker.before_call(session, key, settings)
        assert gate["allowed"] is False
        assert gate["state"] == "open"
        assert "熔断中" in (gate["reason"] or "")

        view = _get(client, "/observability/circuits")
        item = next(row for row in view["items"] if row["key"] == key)
        assert item["tripped_count"] == 1
        assert view["summary"]["open"] >= 1
    finally:
        _cleanup([], [key])


def test_breaker_half_open_probe_and_recovery(client, reset):
    """冷却结束只放一个探测请求，探测成功即合闸。"""
    reset()
    key = "tool:breaker-probe"
    try:
        with get_session() as session:
            settings = Settings()
            breaker.after_call(session, key, False, settings, error="boom")
            row = session.execute(select(CircuitState).where(CircuitState.key == key)).scalar_one()
            row.consecutive_failures = settings.breaker_failure_threshold
            row.state = "open"
            row.opened_at = datetime.now(UTC) - timedelta(seconds=settings.breaker_cooldown_seconds + 5)
            session.commit()

            first = breaker.before_call(session, key, settings)
            assert first["allowed"] is True and first["state"] == "half_open"
            # 探测在飞的时候其余请求必须挡住，否则"半开"等于全开
            second = breaker.before_call(session, key, settings)
            assert second["allowed"] is False

            breaker.after_call(session, key, True, settings)
            row = session.execute(select(CircuitState).where(CircuitState.key == key)).scalar_one()
        assert row.state == "closed"
        assert row.consecutive_failures == 0
    finally:
        _cleanup([], [key])


def test_breaker_probe_failure_reopens(client, reset):
    """探测失败不用重新攒阈值：立刻回跳，避免坏依赖被反复试探。"""
    reset()
    key = "tool:breaker-reopen"
    try:
        with get_session() as session:
            settings = Settings()
            breaker.after_call(session, key, False, settings, error="boom")
            row = session.execute(select(CircuitState).where(CircuitState.key == key)).scalar_one()
            row.state = "open"
            row.consecutive_failures = settings.breaker_failure_threshold
            row.opened_at = datetime.now(UTC) - timedelta(seconds=settings.breaker_cooldown_seconds + 5)
            session.commit()

            breaker.before_call(session, key, settings)
            breaker.after_call(session, key, False, settings, error="still-down")
            row = session.execute(select(CircuitState).where(CircuitState.key == key)).scalar_one()
        assert row.state == "open"
        # 探测失败单独记一次跳闸：它证明"冷却结束也没恢复"，值得单独统计
        assert row.tripped_count >= 1
    finally:
        _cleanup([], [key])


def test_circuit_open_shortcuts_tool_handler(client, reset):
    """跳闸期间工具 handler 根本不会被调用——这才是"快速失败"的意义。"""
    reset()
    key = "tool:flaky-tool"
    calls = {"n": 0}

    def handler(ctx, **kwargs):
        calls["n"] += 1
        raise RuntimeError("依赖挂了")

    spec = ToolSpec(name="flaky-tool", type="query", domain="test", handler=handler, timeout_ms=1000)
    try:
        with get_session() as session:
            settings = Settings()
            ctx = ToolContext(session=session, clock=_Clock(), settings=settings, agent="inventory_risk", run_id="", snapshot_version="")
            executor = ToolExecutor(ctx, ["flaky-tool"], {"flaky-tool": spec})
            for _ in range(settings.breaker_failure_threshold):
                executor.call("flaky-tool")
            before = calls["n"]
            blocked = executor.call("flaky-tool")
        assert blocked.ok is False
        assert blocked.error["code"] == breaker.CIRCUIT_OPEN_CODE
        # 跳闸后 handler 一次都没多跑
        assert calls["n"] == before
    finally:
        _cleanup([], [key])


def test_tool_over_budget_is_recorded_and_feeds_breaker(client, reset):
    """超时预算：同步执行中断不了，但超了要记账，并且喂给熔断器。"""
    reset()
    key = "tool:slow-tool"
    import time

    def handler(ctx, **kwargs):
        time.sleep(0.02)
        return {"ok": True}, None

    spec = ToolSpec(name="slow-tool", type="query", domain="test", handler=handler, timeout_ms=1)
    try:
        with get_session() as session:
            settings = Settings()
            ctx = ToolContext(session=session, clock=_Clock(), settings=settings, agent="inventory_risk", run_id="", snapshot_version="")
            executor = ToolExecutor(ctx, ["slow-tool"], {"slow-tool": spec})
            result = executor.call("slow-tool")
            assert result.ok is True  # 结果算出来了，不能因为慢就丢掉
            assert result.error and result.error["code"] == "WH-504-TOOL_BUDGET"
            entry = executor.trace()[-1]
            assert entry["budget_exceeded"] is True
            # 慢到超预算按失败记账：对调用方来说它和失败一样不可用
            breaker.before_call(session, key, settings)
            row = session.execute(select(CircuitState).where(CircuitState.key == key)).scalar_one_or_none()
        assert row is not None and row.consecutive_failures == 1
    finally:
        _cleanup([], [key])


def test_circuit_reset_endpoint(client, reset):
    """手工合闸：确认依赖恢复后不必等冷却期。"""
    reset()
    key = "tool:breaker-reset"
    try:
        with get_session() as session:
            settings = Settings()
            for index in range(settings.breaker_failure_threshold):
                breaker.after_call(session, key, False, settings, error=f"boom-{index}")
            session.commit()
        assert _get(client, "/observability/circuits")["summary"]["open"] >= 1
        _post(client, f"/observability/circuits/{key}/reset")
        with get_session() as session:
            row = session.execute(select(CircuitState).where(CircuitState.key == key)).scalar_one()
        assert row.state == "closed"
    finally:
        _cleanup([], [key])
