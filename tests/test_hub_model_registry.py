"""动态模型注册：控制台加的模型必须能真实路由、真实计价、可删除。

这组用例锁的是"添加模型"这件事的**效果**，而不是接口形状。区别在于：
如果只把模型写进表、却没接进 `resolve_target`，接口照样返回 201，
只有真正发一次请求才会暴露问题。所以每条用例都打到上游为止。
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.hub.config import Settings, Upstream
from apps.hub.db import Database
from apps.hub.main import create_app
from apps.hub.security import generate_key

ADMIN = "test-admin-token"
PEPPER = "test-pepper"
ADMIN_HEADERS = {"X-Hub-Admin-Token": ADMIN}


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=tmp_path / "hub.db",
        redis_url="redis://:hub_local_dev@127.0.0.1:6399/0",
        require_redis=False,
        admin_token=ADMIN,
        key_pepper=PEPPER,
        upstreams={
            "mock": Upstream(
                name="mock",
                base_url="https://upstream.test/v1",
                api_key="sk-a",
                models=("deepseek-chat",),
            ),
            # 第二个上游的 models 故意留空：动态注册的模型就必须靠 provider 指过来，
            # 不能靠 models 声明匹配——否则测不出 provider 字段到底有没有被用上。
            "alt": Upstream(
                name="alt",
                base_url="https://alt.test/v1",
                api_key="sk-b",
                models=(),
            ),
        },
        default_upstream="mock",
        retries=0,
        retry_backoff_ms=0,
        bootstrap_enabled=False,
    )


def _seed(tmp_path: Path) -> tuple[Settings, str]:
    settings = _settings(tmp_path)
    db = Database(settings.db_path)
    db.init_schema()
    db.create_app("wh-agent", "wh-agent")
    raw, prefix, hashed = generate_key(settings.key_pepper)
    db.create_key("wh-agent", prefix, hashed)
    db.close()
    return settings, raw


def _ok_response(model: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "好"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 1000},
        },
    )


@pytest.fixture()
def client_factory(tmp_path: Path):
    clients: list[TestClient] = []

    def build(handler) -> TestClient:
        app = create_app(_settings(tmp_path), transport=httpx.MockTransport(handler))
        test_client = TestClient(app)
        test_client.__enter__()
        clients.append(test_client)
        return test_client

    yield build
    for item in clients:
        item.__exit__(None, None, None)


def _wait(fn, timeout: float = 5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("等待流水落库超时")


def test_added_model_appears_in_openai_catalog(client_factory, tmp_path: Path):
    """/v1/models 是主系统 SDK 读的目录，新增模型必须立刻出现在里面。"""
    settings, raw = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response("qwen-max"))

    resp = client.post(
        "/admin/models",
        headers=ADMIN_HEADERS,
        json={"model_id": "qwen-max", "provider": "alt", "upstream_model": "qwen-max-2025"},
    )
    assert resp.status_code == 201, resp.text

    catalog = client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"}).json()["data"]
    ids = [item["id"] for item in catalog]
    assert "qwen-max" in ids
    # 多上游时 env 模型的对外 id 带 provider 前缀，这是既有约定；
    # 这里断言它仍在，是为了防止动态表把部署声明的模型挤掉。
    assert "mock:deepseek-chat" in ids
    assert next(item for item in catalog if item["id"] == "qwen-max").get("dynamic") is True


def test_dynamic_model_routes_to_declared_provider(client_factory, tmp_path: Path):
    """核心用例：上游收到的必须是 `upstream_model`，且打的是 provider 指的那个地址。"""
    settings, raw = _seed(tmp_path)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok_response("qwen-max-2025")

    client = client_factory(handler)
    client.post(
        "/admin/models",
        headers=ADMIN_HEADERS,
        json={"model_id": "qwen-max", "provider": "alt", "upstream_model": "qwen-max-2025"},
    )

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw}"},
        json={"model": "qwen-max", "messages": [{"role": "user", "content": "库存"}], "temperature": 0.2},
    )
    assert resp.status_code == 200, resp.text
    assert len(seen) == 1
    assert str(seen[0].url.host) == "alt.test", "provider 字段必须决定走哪个上游"
    assert seen[0].read().decode().find("qwen-max-2025") > 0, "发给上游的应是 upstream_model 而不是调用名"


def test_price_written_with_model_is_used_immediately(client_factory, tmp_path: Path):
    """不重启就生效：改价后同一次请求的成本必须按新价算。"""
    settings, raw = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response("qwen-max-2025"))

    client.post(
        "/admin/models",
        headers=ADMIN_HEADERS,
        json={
            "model_id": "qwen-max",
            "provider": "alt",
            "upstream_model": "qwen-max-2025",
            "input_usd_per_m": 2.0,
            "output_usd_per_m": 4.0,
        },
    )
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw}"},
        json={"model": "qwen-max", "messages": [{"role": "user", "content": "x"}], "temperature": 0.2},
    )
    assert resp.status_code == 200, resp.text

    db = Database(settings.db_path)
    try:
        row = _wait(
            lambda: db.fetchone(
                "SELECT cost_usd, model_used FROM hub_request WHERE model_requested = ?", ("qwen-max",)
            )
        )
    finally:
        db.close()
    # 1000 in @2.0 + 1000 out @4.0 = 0.002 + 0.004
    assert row["model_used"] == "qwen-max-2025"
    assert abs(float(row["cost_usd"]) - 0.006) < 1e-9


def test_env_model_cannot_be_deleted(client_factory, tmp_path: Path):
    """env 是部署事实，运行期删掉会让下次重启"复活"，产生认知混乱。"""
    settings, raw = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response("deepseek-chat"))
    resp = client.delete("/admin/models/deepseek-chat", headers=ADMIN_HEADERS)
    assert resp.status_code == 400
    assert "env" in resp.json()["error"]["message"]


def test_delete_dynamic_model_takes_effect(client_factory, tmp_path: Path):
    settings, raw = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response("qwen-max-2025"))
    client.post(
        "/admin/models",
        headers=ADMIN_HEADERS,
        json={"model_id": "qwen-max", "provider": "alt", "upstream_model": "qwen-max-2025"},
    )
    assert client.delete("/admin/models/qwen-max", headers=ADMIN_HEADERS).status_code == 200

    catalog = client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"}).json()["data"]
    assert "qwen-max" not in [item["id"] for item in catalog]
    assert client.delete("/admin/models/qwen-max", headers=ADMIN_HEADERS).status_code == 400


def test_unknown_provider_is_rejected(client_factory, tmp_path: Path):
    """provider 写错要当场报错，而不是悄悄回落到默认上游——
    后者会让"这个模型的账单为什么挂在别的供应商上"变成一个查不出原因的问题。"""
    settings, raw = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response("x"))
    resp = client.post(
        "/admin/models",
        headers=ADMIN_HEADERS,
        json={"model_id": "ghost", "provider": "nope"},
    )
    assert resp.status_code == 400
    assert "未知上游" in resp.json()["error"]["message"]


def test_admin_endpoints_require_admin_token(client_factory, tmp_path: Path):
    settings, raw = _seed(tmp_path)
    client = client_factory(lambda request: _ok_response("x"))
    assert client.get("/admin/models").status_code == 401
    assert client.post("/admin/models", json={"model_id": "a", "provider": "mock"}).status_code == 401
