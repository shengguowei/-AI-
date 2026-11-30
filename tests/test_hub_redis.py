"""AI 中台 P0：Redis 配置自检（验收 20）与启动 fail-closed。

这些用例需要真实的 Redis（compose 里那个）。没有就跳过，而不是把断言改成
"应该是这样"——配置自检的价值全在"真的能挡住"，mock 掉就没意义了。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from apps.hub.config import Settings, Upstream
from apps.hub.main import create_app
from apps.hub.redis_state import RedisConfigError, RedisState

REDIS_URL = "redis://:hub_local_dev@127.0.0.1:6379/0"


@pytest.fixture()
def redis_client():
    client = sync_redis.Redis.from_url(REDIS_URL, socket_timeout=1, decode_responses=True)
    try:
        client.ping()
    except Exception:  # noqa: BLE001
        pytest.skip("本机无 Redis（先跑 deploy/docker-compose.hub.yml）")
    original = client.config_get("maxmemory-policy").get("maxmemory-policy", "noeviction")
    try:
        yield client
    finally:
        # 用例会故意把配置改坏，必须还原，否则后面的用例与手工验证都会被牵连。
        client.config_set("maxmemory-policy", original)


def _selfcheck(url: str) -> dict:
    async def run() -> dict:
        state = RedisState(url, require=True)
        await state.connect()
        try:
            return await state.selfcheck()
        finally:
            await state.close()

    return asyncio.run(run())


def test_selfcheck_passes_on_compose_config(redis_client):
    """依赖真实 Redis，走 redis_client fixture：没有 Redis 时跳过而不是连不上就报错。

    这条以前直接调 _selfcheck(REDIS_URL)，绕开了 fixture 的 skip 保护，
    结果在没装 Redis 的 CI runner 上变成连接失败——后端和 PG 两个作业一起红。
    """
    checks = _selfcheck(REDIS_URL)
    assert checks["ok"] is True
    assert checks["maxmemory_policy"] == "noeviction"
    assert checks["evicted_keys"] == 0
    assert checks["aof_enabled"] == 1


def test_selfcheck_rejects_lru_policy(redis_client):
    """淘汰策略是红线：键被淘汰等于配额静默重置，页面还看不出来。"""
    redis_client.config_set("maxmemory-policy", "allkeys-lru")
    with pytest.raises(RedisConfigError) as exc:
        _selfcheck(REDIS_URL)
    assert "noeviction" in str(exc.value)


def test_startup_refuses_when_redis_unreachable(tmp_path: Path):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        redis_url="redis://:x@127.0.0.1:1/0",
        require_redis=True,
        admin_token="t",
        key_pepper="p",
        upstreams={"mock": Upstream(name="mock", base_url="https://up.test/v1", models=("m",))},
        default_upstream="mock",
        bootstrap_enabled=False,
    )
    app = create_app(settings, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    with pytest.raises(RuntimeError, match="Redis"):
        with TestClient(app):
            pass


def test_startup_can_run_without_redis_when_explicitly_allowed(tmp_path: Path):
    """只有显式 HUB_REQUIRE_REDIS=false 才允许无 Redis 启动（本地无 Docker 场景）。"""
    settings = Settings(
        db_path=tmp_path / "hub.db",
        redis_url="redis://:x@127.0.0.1:1/0",
        require_redis=False,
        admin_token="t",
        key_pepper="p",
        upstreams={"mock": Upstream(name="mock", base_url="https://up.test/v1", models=("m",))},
        default_upstream="mock",
        bootstrap_enabled=False,
    )
    app = create_app(settings, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    with TestClient(app) as client:
        # 明确降级：健康检查如实报告 Redis 不可用，而不是假装一切正常
        health = client.get("/healthz")
        assert health.status_code == 503
        assert health.json()["redis"]["ok"] is False
