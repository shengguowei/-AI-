"""部门工作台的逐条待办。

这一组用例防的是「页面看着空」：原来首页那块只有四个计数（断货 2 / 待审批 4 /
回仓 1 / 差异 0），财务账号登录后只剩「待审批 4」一项，剩下半屏空白。计数只说明
「有事」，不说明「什么事」——用户点进去之前不知道要处理哪一张单、值多少钱、压了多久。

四条断言各自守一件事：

1. 每条待办必须可执行：有单号/事由、有跳转页面、有动作名；
2. 计数不能与概览分叉：待审批条目数必须和 overview 的 pending_approvals 对得上，
   否则首页说 4 单、点进去只有 3 条；
3. 无权限的模块不出现，但必须写进 hidden_modules——显示 0 会让人以为那边没事；
4. 没有审批权的人看到的是「在途，不归你批」，而不是一个点了必然 403 的「去审批」。
"""

from __future__ import annotations

import pytest


@pytest.fixture(scope="module", autouse=True)
def _demo_baseline(client):
    """这组用例要的是**完整演示基线**（含 4 张待审批单）。

    之前它们不重置、靠"上一个测试文件留下的状态"跑，一旦前面有人用单数据集
    重置（/mock/reset 默认只装数据集、不补待审批等业务单），这里就变成空列表，
    失败信息还指向完全无关的断言。基线必须由用例自己声明，不能靠运气。
    """
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _todos(client) -> dict:
    response = client.get("/api/v1/workbench/todos")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _items(payload: dict) -> list[dict]:
    return [item for group in payload["groups"] for item in group["items"]]


# ---------------------------------------------------------------------------
# 条目本身要能办
# ---------------------------------------------------------------------------


def test_every_todo_is_actionable(client):
    payload = _todos(client)
    items = _items(payload)
    assert items, "演示数据里应当有待办，否则工作台又会回到半屏空白"
    for item in items:
        assert item["title"].strip(), "没有事由的待办等于一条通知"
        assert item["reason"].strip(), "没有原因的待办，用户没法判断要不要先做"
        assert item["page"].startswith("p"), f"待办没有落点：{item}"
        assert item["action"].strip()
        assert item["severity"] in {"danger", "warn", "info"}
        assert item["id"] == f"{item['kind']}:{item['title']}"


def test_todos_are_grouped_by_urgency_not_by_module(client):
    payload = _todos(client)
    keys = [group["key"] for group in payload["groups"]]
    assert keys == ["must_today", "this_week", "watch"]
    for group in payload["groups"]:
        assert group["title"] and group["hint"]
        assert group["count"] == len(group["items"])
    assert payload["total"] == sum(group["count"] for group in payload["groups"])


def test_approval_count_matches_overview(client):
    overview = client.get("/api/v1/workbench/overview").json()["data"]
    payload = _todos(client)
    approvals = [item for item in _items(payload) if item["kind"] == "approval"]
    # 接口最多列 8 条，演示数据 4 条。计数与列表必须同源，否则首页说 4、点进去 5。
    assert len(approvals) == min(overview["pending_approvals"], 8)


def test_business_time_is_reported(client):
    payload = _todos(client)
    # 演示时钟停在 2026-10-04，页面要能说清"数据是哪天的"，
    # 而不是让用户以为系统一个月没更新
    assert payload["business_time"].startswith("2026-10-04")


# ---------------------------------------------------------------------------
# 权限：看不到就不出现，但要写明为什么
# ---------------------------------------------------------------------------


def test_finance_analyst_does_not_see_other_modules(client, as_role):
    as_role("fin_analyst", "zhouqiang")
    payload = _todos(client)
    kinds = {item["kind"] for item in _items(payload)}

    # 财务分析只有 workbench/profile/inventory/aging/purchase/finance/approval
    assert "stockout" not in kinds
    assert "return" not in kinds
    assert "discrepancy" not in kinds
    assert "inbound_qc" not in kinds
    assert "ticket" not in kinds

    # 但必须说清"这些模块不在你范围"，否则用户会以为那边真的没事
    assert "补货与断货" in payload["hidden_modules"]
    assert "退货分级" in payload["hidden_modules"]
    assert "账实差异" in payload["hidden_modules"]


def test_finance_analyst_still_gets_amounts(client, as_role):
    as_role("fin_analyst", "zhouqiang")
    payload = _todos(client)
    approvals = [item for item in _items(payload) if item["kind"] == "approval"]
    assert approvals, "财务至少要能看到待审批，这是它 7 项权限之一"
    assert any(item["amount"] for item in approvals), "财务看审批必须带金额"


def test_approver_and_observer_get_different_actions(client, as_role):
    """同一张单，主管能批、分析员只能看。按钮文案要跟着人变。"""
    as_role("fin_analyst", "zhouqiang")
    observer = [item for item in _items(_todos(client)) if item["kind"] == "approval"]
    assert observer
    for item in observer:
        assert item["action"] == "看进度"
        assert "不归你批" in item["title"]

    as_role("wh_manager", "liuyang")
    approver = [item for item in _items(_todos(client)) if item["kind"] == "approval"]
    assert approver
    for item in approver:
        assert item["action"] == "去审批"
        assert "不归你批" not in item["title"]
        assert item["blocking"] is True


# ---------------------------------------------------------------------------
# 空闲时给下一步，而不是给一块空白
# ---------------------------------------------------------------------------


def test_suggestions_are_permission_filtered(client, as_role):
    """没有待办时的"可以主动做什么"也受权限约束：不能推荐点进去就 403 的页面。"""
    as_role("fin_analyst", "zhouqiang")
    payload = _todos(client)
    pages = {item["page"] for item in payload["suggestions"]}
    # 财务没有 workbench:cross，不该被建议去看跨部门对比
    assert "p0" not in pages
    for item in payload["suggestions"]:
        assert item["label"].strip() and item["page"].startswith("p")
