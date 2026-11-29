"""定时同步（二期）：到期判定、批量执行、卡死回收、单店设置。

四条容易做错的规矩，这组用例各守一条：

1. **未授权 / 已关闭 / 正在跑的店不进队列。** 排进去的代价不是多一次请求，
   而是每一轮都多一条 skipped，真正的失败被淹掉。
2. **一家失败不能挡住后面。** 平台限流、令牌过期都是单店事件；
   合成一个事务的结果是"第一家 429，后面九家这一轮全没跑"。
3. **卡在 running 的必须回收。** 不回收的话 `is_due` 永远返回"上一次还在进行"，
   这家店从此不再有任何新数据，而页面上只写着"同步中"。
4. **NULL 表示跟随全局。** 把全局值抄成具体数字之后，改配置只影响新店，
   老店悄悄留在旧节奏上，而且没人看得出来。

调度线程本身不参与用例（conftest 里 `STORE_AUTO_SYNC=0` 关掉了它）：
这里直接调 `tick()` / `sync_due()`，所以结果是确定的，不必等 300 秒。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from apps.api.scheduler import StoreScheduler
from core.clock import DbClock
from core.config import get_settings
from core.db.models import ActionLog, Store, StoreCredential, StoreSyncRun
from core.db.session import session_scope
from core.stores import schedule, service

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}
EXEC = {"X-Actor-Id": "pytest", "X-Role": "exec"}

PREFIX = "TEST-SCHED-"
TOKEN = "sbx_sched0001"


@pytest.fixture(scope="module", autouse=True)
def sched_ready(client: TestClient):
    _purge()
    response = client.put(
        "/api/v1/stores/credentials/amazon",
        json={"client_id": "amzn1.application-oa2-client.sched01", "secret": "sandbox-client-secret-sched"},
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    yield
    _purge()


def _purge() -> None:
    with session_scope() as session:
        ids = session.execute(select(Store.id).where(Store.name.like(f"{PREFIX}%"))).scalars().all()
        if ids:
            session.execute(delete(StoreCredential).where(StoreCredential.store_id.in_(ids)))
            session.execute(delete(StoreSyncRun).where(StoreSyncRun.store_id.in_(ids)))
            session.execute(delete(Store).where(Store.id.in_(ids)))
        session.commit()


def _create(client: TestClient, suffix: str) -> dict:
    response = client.post(
        "/api/v1/stores",
        json={"name": f"{PREFIX}{suffix}", "platform": "amazon", "access_token": TOKEN},
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["store"]


def _tune(code: str, **changes) -> None:
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.code == code)).scalar_one()
        for key, value in changes.items():
            setattr(row, key, value)
        session.commit()


def _row(code: str) -> Store:
    with session_scope() as session:
        return session.execute(select(Store).where(Store.code == code)).scalar_one()


def _runs(code: str) -> list[StoreSyncRun]:
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == code)).scalar_one()
        return list(
            session.execute(
                select(StoreSyncRun)
                .where(StoreSyncRun.store_id == store.id)
                # 时间戳会并列（业务时钟在测试里是冻结的），PG 对并列顺序不作保证，
                # 只按 started_at 排会取到随机的第一条。id 是 ULID＝写入顺序，用它兜底。
                .order_by(StoreSyncRun.started_at.desc(), StoreSyncRun.id.desc())
            ).scalars().all()
        )


# ---------------------------------------------------------------------------
# 到期判定
# ---------------------------------------------------------------------------


def test_authorized_store_becomes_due_after_interval(client: TestClient):
    store = _create(client, "到期店")
    settings = get_settings()
    minutes = service.sync_interval_of(_row(store["code"]), settings)
    assert minutes == settings.store_sync_interval_minutes

    with session_scope() as session:
        row = session.execute(select(Store).where(Store.code == store["code"])).scalar_one()
        now = DbClock(session).now()
        still_fresh = schedule.is_due(row, now, settings)
        assert still_fresh.due is False, "刚同步过的店不该立刻再跑"
        assert still_fresh.next_at is not None

        row.last_sync_at = now - timedelta(minutes=minutes + 1)
        stale = schedule.is_due(row, now, settings)
        assert stale.due is True
        session.rollback()


def test_not_authorized_or_disabled_store_is_skipped(client: TestClient):
    store = _create(client, "未授权店")
    _tune(store["code"], auth_status="pending")
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.code == store["code"])).scalar_one()
        item = schedule.is_due(row, DbClock(session).now(), get_settings())
    assert item.due is False
    assert "未授权" in item.reason


def test_auto_sync_off_is_reported_with_reason(client: TestClient):
    store = _create(client, "关闭店")
    _tune(store["code"], auto_sync=False)
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.code == store["code"])).scalar_one()
        item = schedule.is_due(row, DbClock(session).now(), get_settings())
    assert item.due is False
    assert "自动同步" in item.reason
    assert _row(store["code"]).auto_sync is False


def test_running_store_is_not_queued_again(client: TestClient):
    """上一次还在跑就不能再排一次：否则同一个店会被并发写两遍。"""
    store = _create(client, "进行中店")
    _tune(store["code"], sync_status="running", last_sync_at=datetime(2020, 1, 1, tzinfo=UTC))
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.code == store["code"])).scalar_one()
        item = schedule.is_due(row, DbClock(session).now(), get_settings())
    assert item.due is False
    assert "进行" in item.reason


# ---------------------------------------------------------------------------
# 批量执行
# ---------------------------------------------------------------------------


def test_sync_due_runs_only_due_stores_and_is_idempotent(client: TestClient):
    """跑一轮 → 到期的那家同步了，没到期的不动；紧接着再跑一轮什么都不做。

    第二轮的断言是关键：如果 `last_sync_at` 没有推进，定时同步会变成
    "每 5 分钟把同一家店同步一遍"，平台配额几天就烧完。
    """
    due = _create(client, "该跑店")
    fresh = _create(client, "不该跑店")
    _tune(due["code"], last_sync_at=datetime(2020, 1, 1, tzinfo=UTC))
    before_runs = len(_runs(fresh["code"]))

    response = client.post("/api/v1/stores/sync-due", headers=ADMIN)
    assert response.status_code == 200, response.text
    first = response.json()["data"]
    codes = [item["store"] for item in first["items"]]
    assert due["code"] in codes and fresh["code"] not in codes
    assert first["synced"] >= 1

    runs = _runs(due["code"])
    assert runs[0].trigger == "scheduled"
    assert runs[0].status in ("ok", "partial")

    again = client.post("/api/v1/stores/sync-due", headers=ADMIN).json()["data"]
    assert again["attempted"] == 0, "刚同步过的店不该在下一轮又被跑一次"
    assert len(_runs(fresh["code"])) == before_runs

    with session_scope() as session:
        logged = session.execute(
            select(ActionLog).where(
                ActionLog.decision == "store_sync_triggered",
                ActionLog.decision_by == "pytest",
            )
        ).scalars().all()
    assert any((entry.evidence or {}).get("trigger") == "scheduled" for entry in logged), (
        "定时同步也要留痕，且要能与人点的区分"
    )


def test_sync_due_reports_missing_credential_as_skipped(client: TestClient):
    """已授权但没有令牌 → 记为 skipped 并给原因，不是 failed。

    把它记成 failed 会让一条配置问题显示成"平台同步故障"，排查方向直接错。
    """
    store = _create(client, "缺令牌店")
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.code == store["code"])).scalar_one()
        session.execute(delete(StoreCredential).where(StoreCredential.store_id == row.id))
        row.last_sync_at = datetime(2020, 1, 1, tzinfo=UTC)
        session.commit()

    data = client.post("/api/v1/stores/sync-due", headers=ADMIN).json()["data"]
    item = next(entry for entry in data["items"] if entry["store"] == store["code"])
    assert item["status"] == "skipped"
    assert "令牌" in item["reason"] or "授权" in item["reason"]
    assert _row(store["code"]).sync_status != "failed", "配置问题不该写进同步状态"


def test_sync_due_requires_manage_permission(client: TestClient):
    assert client.post("/api/v1/stores/sync-due", headers=EXEC).status_code == 403


# ---------------------------------------------------------------------------
# 卡死回收
# ---------------------------------------------------------------------------


def test_reap_stuck_marks_orphan_runs_failed(client: TestClient):
    """超过阈值的 running 判死；阈值内的不动（可能是另一个进程真的在跑）。"""
    store = _create(client, "卡死店")
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.code == store["code"])).scalar_one()
        clock = DbClock(session)
        old = StoreSyncRun(
            id="01SCHEDSTUCK000000000001",
            run_no="SYN-STUCK-0001",
            store_id=row.id,
            kind="all",
            trigger="scheduled",
            status="running",
            started_at=clock.now() - timedelta(hours=2),
            rows_in=0,
            rows_updated=0,
        )
        fresh = StoreSyncRun(
            id="01SCHEDFRESH000000000001",
            run_no="SYN-FRESH-0001",
            store_id=row.id,
            kind="all",
            trigger="scheduled",
            status="running",
            started_at=clock.now(),
            rows_in=0,
            rows_updated=0,
        )
        session.add_all([old, fresh])
        row.sync_status = "running"
        session.commit()

        result = schedule.reap_stuck(session, clock)
        session.commit()

    assert result["runs"] >= 1
    with session_scope() as session:
        old_row = session.execute(
            select(StoreSyncRun).where(StoreSyncRun.run_no == "SYN-STUCK-0001")
        ).scalar_one()
        fresh_row = session.execute(
            select(StoreSyncRun).where(StoreSyncRun.run_no == "SYN-FRESH-0001")
        ).scalar_one()
        store_row = session.execute(select(Store).where(Store.code == store["code"])).scalar_one()
    assert old_row.status == "failed" and old_row.finished_at is not None
    assert "未完成" in (old_row.error or "")
    assert fresh_row.status == "running", "还在阈值内的一条不能动"
    assert store_row.sync_status == "failed"
    assert "下一轮" in (store_row.last_error or "")

    with session_scope() as session:
        session.execute(delete(StoreSyncRun).where(StoreSyncRun.run_no == "SYN-FRESH-0001"))
        session.commit()


# ---------------------------------------------------------------------------
# 单店设置
# ---------------------------------------------------------------------------


def test_schedule_patch_sets_interval_and_clears_back_to_default(client: TestClient):
    store = _create(client, "设置店")
    code = store["code"]

    patched = client.patch(f"/api/v1/stores/{code}/schedule", json={"sync_interval_minutes": 90})
    assert patched.status_code == 200, patched.text
    item = patched.json()["data"]["store"]
    assert item["sync_interval_minutes"] == 90
    assert item["auto_sync"] is True

    off = client.patch(f"/api/v1/stores/{code}/schedule", json={"auto_sync": False})
    assert off.status_code == 200, off.text
    item = off.json()["data"]["store"]
    assert item["auto_sync"] is False
    assert item["next_sync_at"] is None, "关掉自动同步就不该再显示下次时间"

    # 显式 null = 回到"跟随全局默认"，不是"保持不变"
    back = client.patch(f"/api/v1/stores/{code}/schedule", json={"auto_sync": None})
    assert back.status_code == 200, back.text
    item = back.json()["data"]["store"]
    assert item["auto_sync"] is True
    assert item["sync_interval_minutes"] == 90, "没给间隔就不该顺手重置"
    assert _row(code).auto_sync is None


def test_schedule_patch_rejects_out_of_range_and_empty_body(client: TestClient):
    store = _create(client, "范围店")
    code = store["code"]
    # 参数校验走统一的 400（本项目的 RequestValidationError 处理器把 422 归到 400），
    # 与其它接口保持一致，前端只需要处理一种"参数不对"。
    assert client.patch(f"/api/v1/stores/{code}/schedule", json={"sync_interval_minutes": 5}).status_code == 400
    assert client.patch(f"/api/v1/stores/{code}/schedule", json={}).status_code == 400
    assert client.patch(f"/api/v1/stores/{code}/schedule", json={"auto_sync": True}, headers=EXEC).status_code == 403


def test_detail_exposes_schedule_fields(client: TestClient):
    store = _create(client, "详情店")
    client.patch(f"/api/v1/stores/{store['code']}/schedule", json={"sync_interval_minutes": 120})
    data = client.get(f"/api/v1/stores/{store['code']}", headers=ADMIN).json()["data"]
    assert data["store"]["sync_interval_minutes"] == 120
    assert data["store"]["auto_sync"] is True
    assert data["store"]["next_sync_at"] is not None


# ---------------------------------------------------------------------------
# 调度线程
# ---------------------------------------------------------------------------


def test_scheduler_tick_runs_once_and_records_result(client: TestClient):
    """直接调 `tick()`：线程只是把它放进 while 循环，逻辑本身必须可单独验证。"""
    store = _create(client, "线程店")
    _tune(store["code"], last_sync_at=datetime(2020, 1, 1, tzinfo=UTC))

    settings = replace(get_settings(), store_auto_sync=True, store_sync_tick_seconds=300)
    scheduler = StoreScheduler(settings)
    result = scheduler.tick()
    scheduler.stop()

    assert result["attempted"] >= 1
    assert scheduler.last_result is not None
    assert any(item["store"] == store["code"] for item in result["items"])
    assert _runs(store["code"])[0].trigger == "scheduled"
