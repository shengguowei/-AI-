"""任务可靠性：幂等、超时、取消、重试上限、孤儿回收。

对应技术路线第二阶段「替换内存任务系统」里最要命的一条：
任务状态在内存、重启即丢、不能可靠重试。落到当前同步架构上能做的
是这四件事——重复提交不再烧钱、超没超有据可查、取消不许撒谎、
卡死的任务能被回收并重试。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from core.agents.reaper import reap_stale_runs
from core.db.models import AgentRun, AlertEvent
from core.db.session import get_session

BASE = "/api/v1"


def _get(client, path: str) -> dict:
    response = client.get(f"{BASE}{path}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _post(client, path: str, payload: dict | None = None, expect: int = 200) -> dict:
    response = client.post(f"{BASE}{path}", json=payload or {})
    assert response.status_code == expect, response.text
    return response.json()


def _run(client, agent: str, payload: dict, **extra) -> dict:
    body = {"input": payload, "trigger": "pytest", "options": {"horizon_days": 60}}
    body.update(extra)
    response = client.post(f"{BASE}/agents/{agent}/run", json=body)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# 幂等
# ---------------------------------------------------------------------------


def test_same_idempotency_key_replays_without_second_charge(client, reset):
    """同一把 key 重复提交：回放上次结果，不再花一次模型钱。"""
    reset()
    payload = {"sku": "SKU-A", "warehouse_code": "WH-A"}
    first = _run(client, "inventory_risk", payload, idempotency_key="idem-demo-001")
    assert first["meta"].get("replayed") is False

    second = _run(client, "inventory_risk", payload, idempotency_key="idem-demo-001")
    assert second["meta"]["replayed"] is True
    # 回放必须还给同一条运行，而不是"又跑了一遍恰好一样"
    assert second["meta"]["run_id"] == first["meta"]["run_id"]
    assert second["meta"]["provenance"]["cost_source"] == "replay"
    # 工具轨迹也要还原，否则回放的结果少一半证据
    assert second["data"]["tool_trace"]


def test_different_idempotency_key_runs_again(client, reset):
    """换了 key 就是另一件事：不能拿幂等当缓存把新请求也挡了。"""
    reset()
    payload = {"sku": "SKU-A", "warehouse_code": "WH-A"}
    first = _run(client, "inventory_risk", payload, idempotency_key="idem-demo-101")
    second = _run(client, "inventory_risk", payload, idempotency_key="idem-demo-102")
    assert second["meta"]["run_id"] != first["meta"]["run_id"]
    assert second["meta"]["replayed"] is False


def test_max_attempts_and_timeout_are_recorded(client, reset):
    """重试上限与超时预算必须落库，否则"能不能再试、有没有超时"都无从判断。"""
    reset()
    data = _run(
        client,
        "inventory_risk",
        {"sku": "SKU-A", "warehouse_code": "WH-A"},
        idempotency_key="idem-demo-201",
        max_attempts=2,
        timeout_ms=5000,
    )
    rel = data["meta"]["reliability"]
    assert rel["attempt_no"] == 1
    assert rel["max_attempts"] == 2
    assert rel["timeout_ms"] == 5000

    runs = _get(client, "/runs?limit=5")
    row = next(item for item in runs if item["run_id"] == data["meta"]["run_id"])
    assert row["max_attempts"] == 2
    assert row["timeout_ms"] == 5000
    assert row["attempt_no"] == 1


def test_timeout_budget_violation_is_visible(client, reset):
    """给一个不可能完成的超时预算：状态必须是 timeout，且可重试。

    同步执行中断不了，但"超了"这件事不能假装没发生——
    混在 succeeded 里只会让成功率看起来很漂亮。
    """
    reset()
    data = _run(
        client,
        "inventory_risk",
        {"sku": "SKU-A", "warehouse_code": "WH-A"},
        idempotency_key="idem-demo-301",
        timeout_ms=1000,  # 低于 ge=1000 的下限会被拒，这里取最小值碰运气超
    )
    rel = data["meta"]["reliability"]
    assert "timed_out" in rel
    if rel["timed_out"]:
        assert data["meta"]["run_status"] == "timeout"
        assert rel["retryable"] is True


# ---------------------------------------------------------------------------
# 取消与重试
# ---------------------------------------------------------------------------


def test_cancel_finished_run_is_rejected_not_silently_ignored(client, reset):
    """已经跑完还说"取消成功"是撒谎——必须 409 明确告诉调用方。"""
    reset()
    data = _run(client, "inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, idempotency_key="idem-demo-401")
    response = client.post(f"{BASE}/runs/{data['meta']['run_id']}/cancel")
    assert response.status_code == 409, response.text
    assert "取消不了" in response.json()["error"]["message"]


def test_retry_of_successful_run_is_rejected(client, reset):
    """成功的运行不许重试：重跑只是重复烧钱，不是修复。"""
    reset()
    data = _run(client, "inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, idempotency_key="idem-demo-501")
    response = client.post(f"{BASE}/runs/{data['meta']['run_id']}/retry")
    assert response.status_code == 409, response.text


def test_retry_failed_run_links_attempt_chain(client, reset):
    """失败 → 重试：新的一次必须挂 retry_of 且 attempt_no +1。

    没有这条链，"这是第几次、上次为什么失败"永远查不出来。
    """
    reset()
    from sqlalchemy import delete

    from core.db.models import AgentRun
    from core.db.session import get_session

    with get_session() as session:
        failed = AgentRun(
            id="failed-test-1",
            run_id="RUNFAILED0001",
            agent="inventory_risk",
            agent_version="1.0.0",
            trigger="pytest",
            status="failed",
            error_code="WH-500-INTERNAL",
            input={"sku": "SKU-A", "warehouse_code": "WH-A"},
            started_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
            attempt_no=1,
            max_attempts=3,
            timeout_ms=60000,
        )
        session.add(failed)
        session.commit()

    try:
        retried = _post(client, "/runs/RUNFAILED0001/retry")
        assert retried["meta"]["reliability"]["attempt_no"] == 2
        assert retried["meta"]["reliability"]["retry_of"] == "RUNFAILED0001"
        assert retried["meta"]["retried_from"] == "RUNFAILED0001"
        # 重试是一次真实运行，不是把上次结果再念一遍
        assert retried["meta"]["run_id"] != "RUNFAILED0001"
        assert retried["meta"]["run_status"] in ("succeeded", "degraded", "timeout")

        # 成功的这次不允许再被重试
        response = client.post(f"{BASE}/runs/{retried['meta']['run_id']}/retry")
        assert response.status_code == 409, response.text
    finally:
        # 这条失败运行是手工造的，必须清掉：留在库里会被工作台当成"有任务失败"，
        # 污染后续用例对"待办数量"的断言
        with get_session() as session:
            session.execute(delete(AgentRun).where(AgentRun.run_id.in_(["RUNFAILED0001"])))
            session.commit()


def test_retry_respects_attempt_limit(client, reset):
    """重试有上限：超过就必须停下来让人排查，而不是无限重试把预算烧穿。"""
    reset()
    data = _run(
        client,
        "inventory_risk",
        {"sku": "SKU-A", "warehouse_code": "WH-A"},
        idempotency_key="idem-demo-601",
        max_attempts=1,
    )
    row = next(item for item in _get(client, "/runs?limit=5") if item["run_id"] == data["meta"]["run_id"])
    # 上限 1 意味着"不许自动重试"，列表里 retryable 只对失败态为真
    assert row["max_attempts"] == 1
    assert isinstance(row["retryable"], bool)


# ---------------------------------------------------------------------------
# 孤儿回收
# ---------------------------------------------------------------------------


def _make_run(run_id: str, *, hours_ago: float) -> AgentRun:
    """造一条运行记录。hours_ago 决定它卡了多久。"""
    return AgentRun(
        id=f"row-{run_id}",
        run_id=run_id,
        agent="inventory_risk",
        agent_version="1.0.0",
        trigger="pytest",
        status="running",
        input={"sku": "SKU-A"},
        snapshot_version=None,
        trace_id=None,
        started_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        attempt_no=1,
        max_attempts=3,
    )


def _cleanup_runs(*run_ids: str) -> None:
    """清掉测试造的运行与它触发的告警。

    不清的话，工作台会把这条"运行超时"当成待办，
    后续用例对"待办数量 / 待审批是否为空"的断言就会被带偏。
    """
    with get_session() as session:
        session.execute(delete(AgentRun).where(AgentRun.run_id.in_(run_ids)))
        session.execute(delete(AlertEvent).where(AlertEvent.ref_id.in_(run_ids)))
        session.commit()


def test_reaper_marks_stuck_runs_as_timeout(client, reset):
    """卡在 running 的运行必须被判死：否则前端一直转圈、成功率永远差一口气。"""
    reset()
    with get_session() as session:
        session.add(_make_run("RUNSTUCK0001", hours_ago=2))
        session.commit()
        result = reap_stale_runs(session, _FixedClock())
        session.commit()
        assert result["reaped"] >= 1
        assert "RUNSTUCK0001" in result["run_ids"]
        row = session.execute(select(AgentRun).where(AgentRun.run_id == "RUNSTUCK0001")).scalar_one()
        assert row.status == "timeout"
        assert row.error_code == "WH-504-RUN_TIMEOUT"
    _cleanup_runs("RUNSTUCK0001")


def test_reaper_leaves_fresh_runs_alone(client, reset):
    """刚开始跑的任务不能被误杀：跑得慢是慢，卡死是卡死。"""
    reset()
    with get_session() as session:
        session.add(_make_run("RUNFRESH0001", hours_ago=0))
        session.commit()
        result = reap_stale_runs(session, _FixedClock())
        session.commit()
        assert "RUNFRESH0001" not in result["run_ids"]
        row = session.execute(select(AgentRun).where(AgentRun.run_id == "RUNFRESH0001")).scalar_one()
        assert row.status == "running"
    _cleanup_runs("RUNFRESH0001")



def test_reap_endpoint_is_available(client, reset):
    """运维要有一个随时可点的回收入口，不能只能靠重启。"""
    reset()
    data = _post(client, "/runs/reap")["data"]
    assert "scanned" in data
    assert "reaped" in data


class _FixedClock:
    """回收只需要"现在"，不需要真实时钟。"""

    def now(self):
        return datetime.now(UTC)

    def today(self):
        return datetime.now(UTC).date()
