"""AI 中台 P1 验收：配额、降档、幂等、并发。

对应方案 §11：2（reject）、3（degrade）、5（对账）、6（并发 20/配额 10）、
11–16（幂等六条）。全部打真实 Redis——配额的正确性只在"原子判定"里，
把 Redis 换成假的，这些用例就只剩表演价值。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from apps.hub.config import Settings, Upstream
from apps.hub.db import Database
from apps.hub.gateway import estimate_tokens
from apps.hub.idempotency import request_hash
from apps.hub.main import create_app
from apps.hub.security import generate_key

REDIS_URL = "redis://:hub_local_dev@127.0.0.1:6379/0"
ADMIN = "test-admin-token"
PEPPER = "test-pepper"


def _redis_available() -> bool:
    try:
        sync_redis.Redis.from_url(REDIS_URL, socket_timeout=1).ping()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _redis_available(), reason="本机无 Redis（先跑 deploy/docker-compose.hub.yml）")

SYSTEM = "你是仓储分析助手"
USER = "库存还能撑几天？给出结论"


def _est() -> int:
    return estimate_tokens(len(SYSTEM) + 1 + len(USER))


def _body(text: str = USER, model: str = "deepseek-chat") -> dict:
    return {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}],
        "temperature": 0.2,
    }


def _ok(*, model: str = "deepseek-chat", tin: int = 120, tout: int = 30) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "约 6 天"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": tin, "completion_tokens": tout},
        },
    )


def _seed(
    tmp_path: Path,
    *,
    token_limit: int = 0,
    cost_limit: float = 0,
    policy: str = "degrade",
    downgrade: str | None = "cheap-model",
    rpm: int = 0,
    tpm: int = 0,
    lease_seconds: int = 120,
    months_limit: int = 0,
) -> tuple[Settings, str, str]:
    code = "t" + uuid.uuid4().hex[:10]
    settings = Settings(
        db_path=tmp_path / f"{code}.db",
        redis_url=REDIS_URL,
        require_redis=True,
        admin_token=ADMIN,
        key_pepper=PEPPER,
        upstreams={
            "mock": Upstream(
                name="mock",
                base_url="https://upstream.test/v1",
                api_key="sk-test",
                models=("deepseek-chat", "cheap-model"),
            )
        },
        default_upstream="mock",
        retries=1,
        retry_backoff_ms=0,
        batch_interval_ms=10,
        idem_lease_seconds=lease_seconds,
        bootstrap_enabled=False,
    )
    db = Database(settings.db_path)
    db.init_schema()
    db.create_app(code, code)
    db.upsert_quota(
        code, "day",
        token_limit=token_limit, cost_limit_usd=cost_limit, rpm_limit=rpm, tpm_limit=tpm,
        overage_policy=policy, downgrade_model=downgrade,
    )
    db.upsert_quota(
        code, "month",
        token_limit=months_limit, cost_limit_usd=0, rpm_limit=rpm, tpm_limit=tpm,
        overage_policy=policy, downgrade_model=downgrade,
    )
    raw, prefix, hashed = generate_key(settings.key_pepper)
    db.create_key(code, prefix, hashed)
    db.close()
    return settings, code, raw


def _wait_for(fn, timeout: float = 3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("等待流水落库超时")


def _call(client, key: str, body: dict | None = None, headers: dict | None = None):
    return client.post(
        "/v1/chat/completions",
        json=body or _body(),
        headers={"Authorization": f"Bearer {key}", **(headers or {})},
    )


def _counter(db: Database, code: str, period_key: str) -> dict:
    return db.fetchone(
        "SELECT * FROM hub_usage_counter WHERE app_code = ? AND period_key = ?", (code, period_key)
    ) or {"tokens_in": 0, "tokens_out": 0, "requests": 0, "cost_usd": 0}


# ---------------------------------------------------------------------------
# 验收 2 / 3：超额策略
# ---------------------------------------------------------------------------


def test_reject_policy_blocks_before_upstream(tmp_path: Path):
    settings, code, key = _seed(tmp_path, token_limit=1, policy="reject", downgrade=None)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _ok()

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        response = _call(client, key)
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "WH-429-QUOTA_EXCEEDED"
        assert calls == [], "reject 必须在发起任何上游请求之前生效"

        db = hub.state.db
        row = _wait_for(lambda: db.fetchone("SELECT * FROM hub_request WHERE app_code = ? AND status = 'rejected'", (code,)))
        assert row["tokens_in"] == 0 and row["tokens_out"] == 0


def test_degrade_policy_switches_model_and_marks_overage(tmp_path: Path):
    settings, code, key = _seed(tmp_path, token_limit=1, policy="degrade", downgrade="cheap-model")
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        calls.append(json.loads(request.content))
        assert json.loads(request.content)["model"] == "cheap-model"
        return _ok(model="cheap-model")

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        response = _call(client, key)
        assert response.status_code == 200, response.text
        assert len(calls) == 1
        assert response.headers["X-Hub-Overage"] == "degraded"
        assert response.json()["hub"]["model_used"] == "cheap-model"
        assert response.json()["hub"]["overage"] == "degraded"

        db = hub.state.db
        row = _wait_for(lambda: db.get_request(response.headers["X-Hub-Request-Id"]))
        assert row["overage"] == "degraded"
        assert row["model_requested"] == "deepseek-chat" and row["model_used"] == "cheap-model"


def test_rate_limit_rejects_with_retry_after(tmp_path: Path):
    settings, code, key = _seed(tmp_path, rpm=2)
    hub = create_app(settings, transport=httpx.MockTransport(lambda request: _ok()))
    with TestClient(hub) as client:
        assert _call(client, key).status_code == 200
        assert _call(client, key).status_code == 200
        third = _call(client, key)
        assert third.status_code == 429
        assert third.json()["error"]["code"] == "WH-429-RATE_LIMITED"
        assert third.headers["Retry-After"] == "2"


# ---------------------------------------------------------------------------
# 验收 5：计数与流水对账
# ---------------------------------------------------------------------------


def test_counter_matches_ledger(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    hub = create_app(settings, transport=httpx.MockTransport(lambda request: _ok(tin=100, tout=20)))
    with TestClient(hub) as client:
        for _ in range(3):
            assert _call(client, key).status_code == 200
        db = hub.state.db
        _wait_for(lambda: len(db.fetchall("SELECT * FROM hub_request WHERE app_code = ?", (code,))) == 3)
        time.sleep(0.2)
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        counter = _counter(db, code, day)
        ledger = db.fetchone(
            "SELECT COALESCE(SUM(tokens_in),0) AS tin, COALESCE(SUM(tokens_out),0) AS tout, "
            "COUNT(*) AS n FROM hub_request WHERE app_code = ? AND status = 'ok'",
            (code,),
        )
        assert counter["tokens_in"] == ledger["tin"] == 300
        assert counter["tokens_out"] == ledger["tout"] == 60
        assert counter["requests"] == ledger["n"] == 3


# ---------------------------------------------------------------------------
# 验收 6 / 12：并发
# ---------------------------------------------------------------------------


async def _concurrent(settings: Settings, key: str, n: int, body: dict, headers: dict, handler, *, same: bool = False):
    app = create_app(settings, transport=httpx.MockTransport(handler))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://hub.test", timeout=10) as client:
            common = {"Authorization": f"Bearer {key}", **headers}
            tasks = [
                client.post("/v1/chat/completions", json=body, headers={**common, **({"Idempotency-Key": "same"} if same else {})})
                for _ in range(n)
            ]
            responses = await asyncio.gather(*tasks)
        return responses, app


def test_twenty_concurrent_against_ten_quota(tmp_path: Path):
    est = _est()
    settings, code, key = _seed(tmp_path, token_limit=est * 10, policy="reject")
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        # 让所有请求都先完成"预扣"再结算，否则先完成的调用会把 used 抬高，
        # 后面的判定就不是"并发抢 10 个名额"了。
        calls.append(request)
        await asyncio.sleep(0.15)
        return _ok(tin=5, tout=2)

    responses, app = asyncio.run(_concurrent(settings, key, 20, _body(), {}, handler))
    codes = sorted(response.status_code for response in responses)
    assert codes.count(200) == 10, codes
    assert codes.count(429) == 10, codes
    assert len(calls) == 10, "被拒绝的请求不能触达上游"


def test_concurrent_same_idempotency_key_only_one_runs(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        await asyncio.sleep(0.2)
        return _ok()

    responses, app = asyncio.run(_concurrent(settings, key, 10, _body(), {}, handler, same=True))
    codes = sorted(response.status_code for response in responses)
    assert codes.count(200) == 1, codes
    assert codes.count(409) == 9, codes
    assert len(calls) == 1, "同 key 并发只能有一次上游调用"


# ---------------------------------------------------------------------------
# 验收 11 / 13 / 14 / 15 / 16：幂等
# ---------------------------------------------------------------------------


def test_idempotent_replay_costs_nothing(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _ok(tin=100, tout=20)

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        first = _call(client, key, headers={"Idempotency-Key": "k-1"})
        assert first.status_code == 200
        db = hub.state.db
        _wait_for(lambda: db.get_idempotency(code, "k-1"))

        second = _call(client, key, headers={"Idempotency-Key": "k-1"})
        assert second.status_code == 200
        assert second.headers.get("X-Hub-Idempotent-Replay") == "true"
        assert second.headers["X-Hub-Request-Id"] == first.headers["X-Hub-Request-Id"]
        assert len(calls) == 1, "回放不能再次调用上游"

        time.sleep(0.2)
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        assert _counter(db, code, day)["requests"] == 1, "回放不能重复计费"
        assert len(db.fetchall("SELECT * FROM hub_request WHERE app_code = ?", (code,))) == 1


def test_same_key_different_body_is_rejected(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    hub = create_app(settings, transport=httpx.MockTransport(lambda request: _ok()))
    with TestClient(hub) as client:
        assert _call(client, key, headers={"Idempotency-Key": "k-2"}).status_code == 200
        response = _call(client, key, body=_body("换一个问题"), headers={"Idempotency-Key": "k-2"})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "WH-409-IDEMPOTENCY_MISMATCH"


def test_expired_lease_can_be_taken_over(tmp_path: Path):
    settings, code, key = _seed(tmp_path, lease_seconds=120)
    db = Database(settings.db_path)
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(timespec="milliseconds")
    db.begin_idempotent(code, "k-lease", request_hash(_body()), "old-request", past, past)
    db.close()

    hub = create_app(settings, transport=httpx.MockTransport(lambda request: _ok()))
    with TestClient(hub) as client:
        response = _call(client, key, headers={"Idempotency-Key": "k-lease"})
        assert response.status_code == 200, "租约过期后必须允许重新发起，否则 key 永久占位"


def test_failure_is_not_cached(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    state = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            return httpx.Response(500, json={"error": "boom"})
        return _ok()

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        first = _call(client, key, headers={"Idempotency-Key": "k-fail"})
        assert first.status_code == 502
        state["fail"] = False
        second = _call(client, key, headers={"Idempotency-Key": "k-fail"})
        assert second.status_code == 200, "失败不能被缓存成永久失败"
        assert "X-Hub-Idempotent-Replay" not in second.headers

        db = hub.state.db
        _wait_for(lambda: db.get_request(second.headers["X-Hub-Request-Id"]))


def test_cache_reuse_is_opt_in_and_free(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _ok(tin=50, tout=10)

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        first = _call(client, key, headers={"X-Hub-Cache": "reuse"})
        assert first.status_code == 200
        second = _call(client, key, headers={"X-Hub-Cache": "reuse"})
        assert second.status_code == 200
        assert second.headers.get("X-Hub-Cache") == "hit"
        assert len(calls) == 1

        time.sleep(0.2)
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        assert _counter(hub.state.db, code, day)["tokens_in"] == 50, "缓存命中不能重复计费"

def test_overload_returns_503_instead_of_queueing(tmp_path: Path):
    """排队超时必须快速失败：无限排队的结局是全部一起超时，还占着连接。"""
    settings, code, key = _seed(tmp_path)
    settings.upstream_max_concurrency = 1
    settings.queue_timeout_ms = 80

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.4)
        return _ok()

    responses, app = asyncio.run(_concurrent(settings, key, 4, _body(), {}, handler))
    codes = [response.status_code for response in responses]
    assert 200 in codes and 503 in codes, codes
    overloaded = [r for r in responses if r.status_code == 503]
    assert any(r.json()["error"]["code"] == "WH-503-OVERLOADED" for r in overloaded)
