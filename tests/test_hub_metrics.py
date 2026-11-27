"""中台 /metrics：管钱的那个组件，指标必须能被外部抓到。

否则"配额快烧完了"这件事只有刚好打开控制台的人知道——那不是可观测，是运气。
"""

from __future__ import annotations

import uuid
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


pytestmark = pytest.mark.skipif(not _redis_available(), reason="本机无 Redis")


def _seed(tmp_path: Path, *, metrics_token: str = "") -> tuple[Settings, str]:
    code = "m" + uuid.uuid4().hex[:10]
    settings = Settings(
        db_path=tmp_path / f"{code}.db",
        redis_url=REDIS_URL,
        require_redis=True,
        admin_token=ADMIN,
        key_pepper=PEPPER,
        metrics_token=metrics_token,
        upstreams={
            "mock": Upstream(name="mock", base_url="https://upstream.test/v1", api_key="k", models=("deepseek-chat",))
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
        db.upsert_quota(code, period, token_limit=0, cost_limit_usd=0, rpm_limit=0, tpm_limit=0, overage_policy="reject", downgrade_model=None)
    raw, prefix, hashed = generate_key(settings.key_pepper)
    db.create_key(code, prefix, hashed)
    db.close()
    return settings, code


def test_metrics_exposes_hub_counters_and_queue(tmp_path: Path):
    settings, _code = _seed(tmp_path)
    hub = create_app(settings)
    with TestClient(hub) as client:
        response = client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        body = response.text
        for name in ("hub_up", "hub_requests_window_total", "hub_tokens_window_total",
                     "hub_cost_usd_window_total", "hub_write_queue_depth", "hub_redis_up"):
            assert f"# TYPE {name} gauge" in body, name
        # Redis 在测试环境可用，这里必须是 1：为 0 表示中台处于 fail-closed
        assert "hub_redis_up 1" in body


def test_metrics_rejects_anonymous_when_token_configured(tmp_path: Path):
    settings, _code = _seed(tmp_path, metrics_token="scrape-secret")
    hub = create_app(settings)
    with TestClient(hub) as client:
        assert client.get("/metrics").status_code == 401
        ok = client.get("/metrics", headers={"Authorization": "Bearer scrape-secret"})
        assert ok.status_code == 200


def test_metrics_counts_a_real_call(tmp_path: Path):
    settings, code = _seed(tmp_path)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            },
        )

    hub = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(hub) as client:
        # 引导密钥写在 data/ 下；这里直接用管理接口签发一把，避免依赖文件布局
        created = client.post(
            f"/admin/apps/{code}/keys",
            headers={"X-Hub-Admin-Token": ADMIN},
            json={"note": "metrics-test"},
        )
        assert created.status_code in (200, 201), created.text
        raw = created.json()["data"]["key"]

        called = client.post(
            "/v1/chat/completions",
            json={"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {raw}"},
        )
        assert called.status_code == 200, called.text

        # 写队列是异步批量落库，给一点时间
        import time

        deadline = time.time() + 3
        body = ""
        while time.time() < deadline:
            body = client.get("/metrics").text
            if 'hub_requests_window_total{status="ok"} 1' in body:
                break
            time.sleep(0.05)
        assert 'hub_requests_window_total{status="ok"} 1' in body
        assert 'hub_tokens_window_total{direction="in"} 7' in body
        assert 'hub_tokens_window_total{direction="out"} 3' in body
