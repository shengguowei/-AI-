"""数据范围：默认不限制是迁移前提，显式配置才收窄。

最容易做错的是反过来——默认收紧、白名单放行。那会让现存所有账号第二天
看不到数据，而且报错发生在页面加载时，没人会想到是刚加的隔离。
"""

from __future__ import annotations

import pytest

from core.auth.data_scope import ShopScope, filter_warehouses, require_warehouse, resolve_scope
from core.clock import DbClock
from core.db.models import DataScope
from core.db.session import session_scope
from core.errors import ApiError
from core.ids import ulid


def _grant(session, subject_type, subject_id, codes, actor="pytest"):
    now = DbClock(session).now()
    for code in codes:
        session.add(
            DataScope(
                id=ulid(), subject_type=subject_type, subject_id=subject_id,
                warehouse_code=code, created_by=actor, created_at=now,
            )
        )
    session.flush()


def test_no_config_means_unrestricted(client, reset):
    reset("all")
    with session_scope() as session:
        scope = resolve_scope(session, user_id="nobody", role="viewer")
        assert scope.warehouses is None
        assert scope.source == "unrestricted"
        assert scope.allows("WH-A") and scope.allows("WH-B") and scope.allows(None)


def test_admin_is_unrestricted_even_with_role_scope(client, reset):
    reset("all")
    with session_scope() as session:
        _grant(session, "role", "admin", ["WH-A"])
        scope = resolve_scope(session, user_id="u1", role="admin", is_admin=True)
        assert scope.warehouses is None, "管理员被角色范围挡住，故障处置时看不到全库"
        assert scope.source == "unrestricted"


def test_user_scope_overrides_role_scope(client, reset):
    reset("all")
    with session_scope() as session:
        _grant(session, "role", "operator", ["WH-A"])
        _grant(session, "user", "u-1", ["WH-B"])
        scope = resolve_scope(session, user_id="u-1", role="operator")
        assert scope.warehouses == frozenset({"WH-B"})
        assert scope.source == "user"


def test_empty_scope_allows_nothing(client, reset):
    reset("all")
    with session_scope() as session:
        _grant(session, "user", "u-empty", [])
        # 没有行 = 不限制；"明确空集"要能表达，所以单独构造
        scope = ShopScope(frozenset(), "user")
        assert not scope.allows("WH-A")
        with pytest.raises(ApiError) as exc:
            require_warehouse(scope, "WH-A", actor="u-empty")
        assert exc.value.code == "WH-403-FORBIDDEN"


def test_filter_and_require(client, reset):
    reset("all")
    scope = ShopScope(frozenset({"WH-B"}), "user")
    assert filter_warehouses(scope, ["WH-A", "WH-B", "WH-C"]) == ["WH-B"]
    require_warehouse(scope, "WH-B")  # 不抛
    with pytest.raises(ApiError):
        require_warehouse(scope, "WH-A")


def test_api_scope_roundtrip_and_unknown_warehouse(client, reset):
    reset("all")
    r = client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "operator", "warehouses": ["WH-B"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["warehouses"] == ["WH-B"]

    r = client.get("/api/v1/ai/scopes?subject_type=role")
    assert r.status_code == 200, r.text
    assert any(item["subject_id"] == "operator" for item in r.json()["data"]["items"])

    bad = client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "operator", "warehouses": ["WH-不存在的仓"]},
    )
    assert bad.status_code == 400, bad.text
    # 失败的写入不能把原配置清掉
    r = client.get("/api/v1/ai/scopes?subject_type=role")
    assert any(
        item["subject_id"] == "operator" and item["warehouses"] == ["WH-B"]
        for item in r.json()["data"]["items"]
    )


def test_api_empty_scope_is_explicit_deny_not_unrestricted(client, reset):
    """PUT 空数组是一次授权动作：必须落哨兵，不能读成"撤销配置"。"""
    reset("all")
    r = client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "deny_all", "warehouses": []},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["warehouses"] == []

    listed = client.get("/api/v1/ai/scopes?subject_type=role&subject_id=deny_all")
    assert listed.status_code == 200, listed.text
    # 两个维度（仓库 / 店铺）各自独立返回：这个主体只配了仓库维度，
    # 所以 stores 是空列表而不是缺失——缺失会让前端分不清"没配"和"全拒"。
    assert listed.json()["data"]["items"] == [
        {"subject_type": "role", "subject_id": "deny_all", "warehouses": [], "stores": []}
    ]

    with session_scope() as session:
        scope = resolve_scope(session, role="deny_all")
        assert scope.warehouses == frozenset()
        assert scope.source == "role"
        with pytest.raises(ApiError) as exc:
            require_warehouse(scope, "WH-A")
        assert exc.value.code == "WH-403-FORBIDDEN"


def test_agent_run_respects_scope(client, reset, as_role):
    """端到端：给 operator 配 WH-B 后，带 WH-A 的运行请求必须 403。"""
    reset("all")
    client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "wh_manager", "warehouses": ["WH-B"]},
    )
    as_role("wh_manager")
    r = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "options": {"horizon_days": 60}},
    )
    assert r.status_code == 403, r.text
    assert "WH-A" in r.json()["error"]["message"], r.text

    # 范围内的仓库不再被范围闸门挡住（可能因业务数据不足返回 400，但绝不是 403）
    as_role("wh_manager")
    r = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-B"}, "options": {"horizon_days": 60}},
    )
    assert r.status_code != 403, r.text
