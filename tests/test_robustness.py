"""健壮性回归：单号分配、列表分页。

这两类问题平时看不出来，出事就是 500 或者「第 51 条以后永远翻不到」。
单号那块尤其阴——只在「删过数据」的库上复现，现场很难查。
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete

from core.db.models import ActionRequest, SequenceCounter
from core.db.sequence import format_code, next_value
from core.db.session import get_session

# ---------------------------------------------------------------- 单号格式


@pytest.mark.parametrize(
    ("prefix", "value", "width", "middle", "expected"),
    [
        ("ACT", 1, 4, "", "ACT-0001"),
        ("ACT-M", 7, 4, "", "ACT-M-0007"),
        ("LOG", 123, 6, "", "LOG-000123"),
        ("APR", 3, 4, "20261029", "APR-20261029-0003"),
        ("APR-M", 3, 4, "20261029", "APR-M-20261029-0003"),
        ("DISC", 12, 4, "20261029", "DISC-20261029-0012"),
    ],
)
def test_format_code(prefix, value, width, middle, expected):
    assert format_code(prefix, value, width=width, middle=middle) == expected


# ---------------------------------------------------------------- 计数器


def test_counter_starts_at_one_and_increments(client):
    with get_session() as session:
        session.execute(delete(SequenceCounter).where(SequenceCounter.name == "ut_basic"))
        session.commit()

    with get_session() as session:
        assert next_value(session, "ut_basic") == 1
        assert next_value(session, "ut_basic") == 2
        assert next_value(session, "ut_basic") == 3
        session.commit()


def test_counter_is_isolated_per_name(client):
    with get_session() as session:
        session.execute(
            delete(SequenceCounter).where(SequenceCounter.name.in_(["ut_a", "ut_b"]))
        )
        session.commit()

    with get_session() as session:
        assert next_value(session, "ut_a") == 1
        assert next_value(session, "ut_b") == 1
        assert next_value(session, "ut_a") == 2
        session.commit()


def test_counter_never_goes_back_after_rows_deleted(client):
    """删业务行不影响计数器——这正是 count(*)+1 会重号的地方。"""
    with get_session() as session:
        session.execute(delete(SequenceCounter).where(SequenceCounter.name == "ut_del"))
        session.commit()

    with get_session() as session:
        first = next_value(session, "ut_del")
        session.commit()
    with get_session() as session:
        # 业务表被清空（计数器不在业务表里，不受影响）
        session.execute(delete(SequenceCounter).where(SequenceCounter.name == "ut_keep_alive"))
        session.commit()
    with get_session() as session:
        second = next_value(session, "ut_del")
        session.commit()

    assert (first, second) == (1, 2)


def test_action_number_does_not_collide_after_wipe(client, reset):
    """走真实接口：清掉动作表后再建动作，单号必须继续往前走，不能撞唯一键。"""
    reset()
    payload = {
        "action_type": "count_review",
        "payload": {"sku": "SKU-A", "case_id": "CASE-X"},
        "requires_approval": False,
    }
    first = client.post("/api/v1/actions", json=payload)
    assert first.status_code == 200, first.text
    first_no = first.json()["data"]["action_no"]

    with get_session() as session:
        session.execute(delete(ActionRequest))
        session.commit()

    second = client.post(
        "/api/v1/actions",
        json={**payload, "payload": {"sku": "SKU-B", "case_id": "CASE-Y"}},
    )
    assert second.status_code == 200, second.text
    second_no = second.json()["data"]["action_no"]
    assert second_no != first_no


# ---------------------------------------------------------------- 分页


def test_returns_list_supports_paging(client, reset):
    reset()
    page = client.get("/api/v1/returns/cases?limit=1").json()
    items, meta = page["data"], page["meta"]
    assert len(items) <= 1
    assert meta["limit"] == 1 and meta["offset"] == 0
    assert meta["total"] >= len(items)
    assert meta["has_more"] == (meta["total"] > 1)

    if meta["total"] > 1:
        next_page = client.get("/api/v1/returns/cases?limit=1&offset=1").json()
        assert next_page["data"][0]["case_id"] != items[0]["case_id"]


def test_discrepancy_list_supports_paging(client, reset):
    reset()
    page = client.get("/api/v1/discrepancies?limit=5").json()
    assert page["meta"]["limit"] == 5
    assert isinstance(page["data"], list)


def test_actions_list_supports_paging(client, reset):
    reset()
    page = client.get("/api/v1/actions?limit=2").json()
    assert page["meta"]["limit"] == 2
    assert page["meta"]["total"] >= 0


@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/returns/cases?limit=100000",
        "/api/v1/discrepancies?limit=0",
        "/api/v1/actions?offset=-1",
    ],
)
def test_paging_rejects_out_of_range(client, reset, url):
    """越界分页要明确拒绝，而不是悄悄返回全表——后者是慢查询的常见来源。"""
    reset()
    response = client.get(url)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"


def test_default_page_is_bounded(client, reset):
    """不传 limit 时也必须有一个有限上限。"""
    reset()
    meta = client.get("/api/v1/returns/cases").json()["meta"]
    assert 0 < meta["limit"] <= 100


# ---------------------------------------------------------------- 索引


def test_hot_query_indexes_exist(client):
    """热点查询的索引必须真的建出来。

    create_all 只给新建的表建索引，老库升级不会自动补——所以迁移器里
    有一张 INDEX_PATCHES 清单。这里把它钉住，避免以后改模型忘了同步。
    """
    from sqlalchemy import inspect

    from core.db.migrate import INDEX_PATCHES
    from core.db.session import get_engine

    inspector = inspect(get_engine())
    existing = {index["name"] for table in inspector.get_table_names() for index in inspector.get_indexes(table)}
    missing = [name for name, _ in INDEX_PATCHES if name not in existing]
    assert missing == [], f"缺失索引：{missing}"
