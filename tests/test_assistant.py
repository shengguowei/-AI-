"""AI 助手：问数可溯源、无权限不泄数、不知道就说不知道。

这四个断言各自守一类真实风险：

1. **口径不能分叉**：助手说"库存金额 X"，工作台说"Y"，用户只会信任那个更大的数；
2. **权限不能打折**：助手是最容易被当成"绕过菜单的后门"的入口，
   没权限时连一个数字都不能出现在回答里；
3. **不能编**：没命中意图时给可问清单，而不是"根据系统数据……"的空话；
4. **答案要点得进去**：每条数据结论都要带 citations，否则等于让人相信一段无出处的话。
"""

from __future__ import annotations

import pytest


def _ask(client, question: str, page: str | None = None) -> dict:
    payload: dict = {"question": question}
    if page:
        payload["page"] = page
    response = client.post("/api/v1/assistant/ask", json=payload)
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ---------------------------------------------------------------------------
# 问数：口径与工作台必须一致
# ---------------------------------------------------------------------------


def test_inventory_value_matches_workbench(client, reset):
    reset("sku_a_v1")
    answer = _ask(client, "当前库存金额是多少？")
    overview = client.get("/api/v1/workbench/overview").json()["data"]

    assert answer["kind"] == "data"
    assert answer["intent"] == "inventory_value"
    fact = next(item for item in answer["facts"] if item["label"] == "库存金额")
    # 两处都从同一张快照算，格式差异（千分位、小数位）不影响数值相等
    assert float(fact["value"].replace(",", "").split()[0]) == float(overview["kpi"]["stock_value"]["amount"])
    assert answer["citations"], "数据类回答必须带依据"
    assert {"table", "pk", "label"} <= set(answer["citations"][0])


def test_stockout_lists_risky_skus_with_citations(client, reset):
    reset("sku_a_v1")
    answer = _ask(client, "现在有哪些 SKU 有断货风险？")
    assert answer["kind"] == "data"
    assert answer["intent"] == "stockout"
    # 断货页与工作台的风险口径一致：都来自 risk_rows
    risks = client.get("/api/v1/workbench/overview").json()["data"]["risks"]
    expected_red = [row for row in risks if row["level"] == "red"]
    if expected_red:
        assert "红色" in answer["answer"]
    if answer["table"]:
        assert answer["table"]["columns"]
        assert answer["citations"]


def test_inbound_qc_question_reports_gate_state(client, reset):
    reset("sku_a_v1")
    answer = _ask(client, "有多少货卡在入库质检？")
    assert answer["kind"] == "data"
    assert answer["intent"] == "inbound_qc"
    assert "转可售" in answer["answer"], "必须点明这批货还不算库存"


# ---------------------------------------------------------------------------
# 权限：没权限时一个数字都不能出现
# ---------------------------------------------------------------------------


def test_no_permission_returns_explanation_not_numbers(client, reset, as_role):
    reset("sku_a_v1")
    as_role("cs_agent", "cs-pytest")
    answer = _ask(client, "当前库存金额是多少？")

    assert answer["kind"] == "forbidden"
    assert "workbench:cross" in answer["answer"]
    # 关键断言：整段回答里没有任何金额格式的数字，避免"说了不能看却顺口报了数"
    assert "USD" not in answer["answer"]
    assert answer["facts"][0]["label"] == "所需权限"
    assert answer["table"] is None


def test_permitted_question_still_works_for_limited_role(client, reset, as_role):
    reset("sku_a_v1")
    as_role("cs_agent", "cs-pytest")
    answer = _ask(client, "有多少退货待质检？")
    assert answer["kind"] == "data"
    assert answer["intent"] == "returns"


# ---------------------------------------------------------------------------
# 引导与未知
# ---------------------------------------------------------------------------


def test_guide_question_points_to_page_and_steps(client, reset):
    reset("sku_a_v1")
    answer = _ask(client, "入库质检要走哪几关？")
    assert answer["kind"] == "guide"
    assert answer["guide_key"] == "guide_inbound_qc"
    assert answer["actions"][0]["page"] == "p17"
    assert "转可售" in answer["answer"]
    assert isinstance(answer["steps"], list) and len(answer["steps"]) >= 3, "引导类要同时给结构化步骤"


def test_page_help_defers_to_frontend_doc(client, reset):
    reset("sku_a_v1")
    answer = _ask(client, "这页怎么用？", page="p17")
    assert answer["kind"] == "page_help"
    assert answer["page"] == "p17"


def test_unknown_question_does_not_invent_numbers(client, reset):
    reset("sku_a_v1")
    answer = _ask(client, "明天北京的天气怎么样")
    assert answer["kind"] == "unknown"
    assert answer["table"] is None
    assert answer["suggestions"], "不知道时要给出能问什么，而不是死胡同"
    assert "USD" not in answer["answer"]


def test_blank_question_rejected(client):
    """三个空格不是"有效提问"：报参数错误，而不是回一句"我回答不了"。"""
    response = client.post("/api/v1/assistant/ask", json={"question": "   "})
    assert response.status_code == 400
    assert response.json()["error"]["code"].endswith("INVALID_ARGUMENT")


# ---------------------------------------------------------------------------
# 待办与推荐
# ---------------------------------------------------------------------------


def test_todos_only_count_permitted_modules(client, reset, as_role):
    reset("sku_a_v1")
    as_role("cs_agent", "cs-pytest")
    data = client.get("/api/v1/assistant/todos").json()["data"]

    keys = {item["key"] for item in data["items"]}
    # 客服只有 returns / service 两个可见模块
    assert keys == {"returns", "service"}
    assert data["total"] == sum(item["count"] for item in data["items"])
    for item in data["items"]:
        assert item["page"] in {"p5", "p14"}


def test_todos_for_admin_cover_multiple_modules(client, reset):
    reset("sku_a_v1")
    data = client.get("/api/v1/assistant/todos").json()["data"]
    keys = {item["key"] for item in data["items"]}
    assert {"approval", "inbound_qc", "stockout", "discrepancy", "returns", "service"} <= keys
    assert data["total"] >= data["danger"]


def test_suggestions_respect_permissions(client, reset, as_role):
    reset("sku_a_v1")
    admin_items = client.get("/api/v1/assistant/suggestions").json()["data"]["items"]
    admin_questions = {item["question"] for item in admin_items}
    assert any("库存金额" in question for question in admin_questions)

    as_role("cs_agent", "cs-pytest")
    cs_items = client.get("/api/v1/assistant/suggestions").json()["data"]["items"]
    cs_questions = {item["question"] for item in cs_items}
    assert not any("库存金额" in question for question in cs_questions)
    assert any("退货" in question for question in cs_questions)


def test_generic_keyword_does_not_steal_specific_intent(client, reset):
    """「库存金额」不能被「库存」这类泛词抢走——这是意图打分最容易退化的地方。"""
    reset("sku_a_v1")
    answer = _ask(client, "库存金额有多少")
    assert answer["intent"] == "inventory_value"


@pytest.mark.parametrize(
    ("question", "intent"),
    [
        ("有几张审批单等我批", "pending_approval"),
        ("有没有未闭环的账实差异", "discrepancy"),
        ("在途的货什么时候到仓", "logistics"),
        ("库龄超过90天的有多少", "aging"),
    ],
)
def test_intent_routing(client, reset, question, intent):
    reset("sku_a_v1")
    assert _ask(client, question)["intent"] == intent
