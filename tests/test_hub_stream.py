"""AI 中台 P2：流式计量与溯源查询（验收 7、8、9）。

流式的难点不在转发，而在"结束后还知道花了多少"：上游不回 usage 时只能用
估算，但必须标 `token_source=estimate`，不能让估算冒充账单。
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from apps.hub.config import Settings, Upstream
from apps.hub.db import Database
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


def _seed(tmp_path: Path, *, token_limit: int = 0) -> tuple[Settings, str, str]:
    code = "s" + uuid.uuid4().hex[:10]
    settings = Settings(
        db_path=tmp_path / f"{code}.db",
        redis_url=REDIS_URL,
        require_redis=True,
        admin_token=ADMIN,
        key_pepper=PEPPER,
        upstreams={
            "mock": Upstream(
                name="mock", base_url="https://upstream.test/v1", api_key="k",
                models=("deepseek-chat", "cheap-model"),
            )
        },
        default_upstream="mock",
        retry_backoff_ms=0,
        batch_interval_ms=10,
        bootstrap_enabled=False,
    )
    db = Database(settings.db_path)
    db.init_schema()
    db.create_app(code, code)
    for period in ("day", "month"):
        db.upsert_quota(
            code, period, token_limit=token_limit, cost_limit_usd=0, rpm_limit=0, tpm_limit=0,
            overage_policy="reject", downgrade_model=None,
        )
    raw, prefix, hashed = generate_key(settings.key_pepper)
    db.create_key(code, prefix, hashed)
    db.close()
    return settings, code, raw


def _body(stream: bool = True) -> dict:
    return {
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": "用一句话说明海外仓的作用"}],
        "stream": stream,
    }


def _sse(*, with_usage: bool = True) -> bytes:
    usage = ',"usage":{"prompt_tokens":10,"completion_tokens":5}' if with_usage else ""
    final = '{"choices":[]' + usage + "}"
    return (
        'data: {"choices":[{"delta":{"content":"海外仓"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"能缩短配送时间"},"finish_reason":"stop"}]}\n\n'
        f"data: {final}\n\n"
        "data: [DONE]\n\n"
    ).encode()


def _wait_for(fn, timeout: float = 3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("等待流水落库超时")


async def _sse_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())


# ---------------------------------------------------------------------------
# 验收 9：流式计量
# ---------------------------------------------------------------------------


def test_stream_forwards_and_meters(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    hub = create_app(settings, transport=httpx.MockTransport(_sse_handler))
    with TestClient(hub) as client:
        with client.stream(
            "POST", "/v1/chat/completions", json=_body(),
            headers={"Authorization": f"Bearer {key}"},
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["X-Hub-Stream"] == "1"
            payload = b"".join(response.iter_bytes())
        assert "海外仓".encode() in payload
        assert b"[DONE]" in payload

        db = hub.state.db
        row = _wait_for(lambda: db.fetchone("SELECT * FROM hub_request WHERE app_code = ?", (code,)))
        assert row["stream"] == 1
        assert row["status"] == "ok"
        assert (row["tokens_in"], row["tokens_out"]) == (10, 5)
        assert row["token_source"] == "usage"
        assert row["cost_usd"] > 0
        attempts = db.get_attempts(row["request_id"])
        assert len(attempts) == 1 and attempts[0]["status"] == "ok"


def test_stream_without_usage_marks_estimate(tmp_path: Path):
    settings, code, key = _seed(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(with_usage=False))

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        with client.stream(
            "POST", "/v1/chat/completions", json=_body(),
            headers={"Authorization": f"Bearer {key}"},
        ) as response:
            b"".join(response.iter_bytes())

        db = hub.state.db
        row = _wait_for(lambda: db.fetchone("SELECT * FROM hub_request WHERE app_code = ?", (code,)))
        assert row["token_source"] == "estimate"
        assert row["tokens_out"] > 0, "没有 usage 时也要按输出字符估算，不能记 0"


def test_stream_cannot_be_replayed(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    hub = create_app(settings, transport=httpx.MockTransport(_sse_handler))
    with TestClient(hub) as client:
        response = client.post(
            "/v1/chat/completions", json=_body(),
            headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "stream-1"},
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "WH-409-REPLAY_UNAVAILABLE"


def test_stream_quota_reject_before_connect(tmp_path: Path):
    settings, code, key = _seed(tmp_path, token_limit=1)
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        response = client.post(
            "/v1/chat/completions", json=_body(),
            headers={"Authorization": f"Bearer {key}"},
        )
        assert response.status_code == 429
        assert calls == []


# ---------------------------------------------------------------------------
# 验收 8：trace 串联
# ---------------------------------------------------------------------------


def _call(client, key: str, trace: str, text: str = "问题"):
    body = {
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": text}],
    }
    return client.post(
        "/v1/chat/completions", json=body,
        headers={"Authorization": f"Bearer {key}", "X-Trace-Id": trace},
    )


def _ok() -> httpx.Response:
    return httpx.Response(
        200,
        json={"model": "deepseek-chat", "choices": [{"message": {"content": "ok"}}],
              "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
    )


def test_trace_groups_three_calls_in_order(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    hub = create_app(settings, transport=httpx.MockTransport(lambda request: _ok()))
    with TestClient(hub) as client:
        ids = []
        for index in range(3):
            response = _call(client, key, "trace-abc", f"第 {index} 个问题")
            assert response.status_code == 200
            ids.append(response.headers["X-Hub-Request-Id"])
        db = hub.state.db
        _wait_for(lambda: len(db.fetchall("SELECT * FROM hub_request WHERE trace_id = ?", ("trace-abc",))) == 3)

        found = client.get(
            "/admin/requests", params={"trace_id": "trace-abc"},
            headers={"X-Hub-Admin-Token": ADMIN},
        )
        items = found.json()["data"]["items"]
        assert len(items) == 3
        assert {item["request_id"] for item in items} == set(ids)

        detail = client.get(f"/admin/requests/{ids[0]}", headers={"X-Hub-Admin-Token": ADMIN}).json()["data"]
        assert len(detail["attempts"]) == 1


# ---------------------------------------------------------------------------
# 溯源查询与导出
# ---------------------------------------------------------------------------


def test_admin_search_filters_and_export(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    hub = create_app(settings, transport=httpx.MockTransport(lambda request: _ok()))
    with TestClient(hub) as client:
        for index in range(4):
            _call(client, key, "trace-export", f"问题{index}")
        db = hub.state.db
        _wait_for(lambda: len(db.fetchall("SELECT * FROM hub_request WHERE app_code = ?", (code,))) == 4)

        listing = client.get(
            "/admin/requests", params={"app_code": code, "limit": 2},
            headers={"X-Hub-Admin-Token": ADMIN},
        ).json()["data"]
        assert listing["total"] == 4 and len(listing["items"]) == 2

        summary = client.get(
            "/admin/usage/summary", params={"group_by": "model", "date_from": datetime.now(UTC).strftime("%Y-%m-%d")},
            headers={"X-Hub-Admin-Token": ADMIN},
        ).json()["data"]
        assert summary["items"][0]["requests"] == 4

        trend = client.get("/admin/usage/timeseries", params={"hours": 24}, headers={"X-Hub-Admin-Token": ADMIN})
        assert trend.status_code == 200

        health = client.get("/admin/health/upstreams", headers={"X-Hub-Admin-Token": ADMIN}).json()["data"]
        assert health["items"][0]["success_rate"] == 1.0

        overview = client.get("/admin/overview", headers={"X-Hub-Admin-Token": ADMIN}).json()["data"]
        assert overview["totals"]["day"]["requests"] >= 4

        export = client.get(
            "/admin/requests/export", params={"app_code": code}, headers={"X-Hub-Admin-Token": ADMIN}
        )
        assert export.status_code == 200
        assert export.text.startswith("\ufeff")
        assert "request_id,created_at,trace_id" in export.text
        assert export.text.count("trace-export") == 4


def test_admin_endpoints_require_token(tmp_path: Path):
    settings, code, key = _seed(tmp_path)
    hub = create_app(settings, transport=httpx.MockTransport(lambda request: _ok()))
    with TestClient(hub) as client:
        assert client.get("/admin/requests").status_code == 401
        assert client.get("/admin/usage/summary").status_code == 401
        assert client.get("/admin/overview").status_code == 401
