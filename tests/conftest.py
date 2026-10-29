"""测试夹具：独立数据库 + admin 客户端 + 数据集重置。

注意 DATABASE_URL 必须在 import core.config 之前设置，所以放在模块顶部。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_DB = ROOT / "data" / "test.db"
os.environ["DATABASE_URL"] = "sqlite:///" + TEST_DB.as_posix()
os.environ.setdefault("MOCK_LATENCY_MS", "0")
# 功能测试不该被限流干扰；限流本身在 test_observability.py 里用独立 app 单独验证
os.environ["RATE_LIMIT_PER_MINUTE"] = "1000000"
os.environ["WRITE_RATE_LIMIT_PER_MINUTE"] = "1000000"
os.environ["LOG_LEVEL"] = "WARNING"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}


def _clean() -> None:
    TEST_DB.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(TEST_DB) + suffix)
        if path.exists():
            path.unlink()


@pytest.fixture(scope="session")
def client():
    _clean()
    from apps.api.main import app

    with TestClient(app) as test_client:
        test_client.headers.update(ADMIN)
        yield test_client


@pytest.fixture()
def reset(client):
    """每个用例从干净的演示基线开始，避免用例之间互相污染。"""

    def _reset(dataset: str = "sku_a_v1"):
        response = client.post("/api/v1/mock/reset", json={"dataset": dataset})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    return _reset


@pytest.fixture()
def run_agent(client):
    def _run(agent: str, payload: dict, **options) -> dict:
        response = client.post(
            f"/api/v1/agents/{agent}/run",
            json={"input": payload, "trigger": "pytest", "options": options},
        )
        assert response.status_code == 200, response.text
        return response.json()

    return _run
