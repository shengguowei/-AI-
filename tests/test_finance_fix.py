"""数据修正台：补录、修正、留痕，以及三条不许越过的线。

这一组用例的重心不是"接口能不能返回 200"，而是**该拒绝的是不是真的拒绝了**：

- 已关账的期间、已付款的金额，改了会让报表说不清是哪一版 → 必须 409；
- 请款改成超过采购承诺，等于"付的比买的多" → 必须 400 且给出两个金额；
- 没有 `finance:fix` 的财务分析，能录单但不能改单 → 必须 403。

留痕那一类还多验一步：改完去 `/finance/fix/history` 和审计页能不能查到**改前改后**。
只写"改过了"而没有对照物的日志，在真的被追问时回答不了任何问题。
"""

from __future__ import annotations

import pytest

FIN = "/api/v1/finance"


@pytest.fixture()
def fix(client):
    """全量重置：缺口巡检需要历史单据、已关账期间、结算差额这些真实状态。"""
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200, response.text
    return client


def _get(client, path: str) -> dict:
    response = client.get(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["error"] is None, body["error"]
    return body["data"]


def _requests(client, status: str | None = None) -> list[dict]:
    path = f"{FIN}/payment-requests" + (f"?status={status}" if status else "")
    return _get(client, path)["items"]


def _closed_periods(client) -> set[str]:
    return {row["period"] for row in _get(client, f"{FIN}/periods")["items"] if row["status"] == "closed"}


def _open_rows(client, status: str | None = None) -> list[dict]:
    """只取落在**开放期间**的单据。

    基线里 2026-08 / 2026-09 已关账，而那两个月的 draft / pending 单恰恰是
    缺口巡检要报的 `CLOSED_PERIOD_PENDING`。修正类用例必须绕开它们，
    否则测到的是关账锁而不是被测的那条规则——断言会"通过"，但通过的原因是错的。
    """
    closed = _closed_periods(client)
    rows = [row for row in _requests(client, status) if row["apply_date"][:7] not in closed]
    assert rows, f"开放期间没有 status={status} 的请款单"
    return rows


def _needs_invoice(client) -> dict:
    """开放期间、已付款、发票未到。

    这是"改一张真实存在的单"最典型的场景：钱付出去了，票后来才到。
    选它而不是随手拿第一条，是因为这条路径同时验证了「已付款金额锁定、
    但发票状态仍可改」这一对看似矛盾、实际必须分开的规则。
    """
    rows = [row for row in _open_rows(client, "paid") if row["invoice_status"] == "missing"]
    assert rows, "开放期间应当有已付未收票的请款单"
    return rows[0]


def _open_settlements(client) -> list[dict]:
    closed = _closed_periods(client)
    rows = [row for row in _get(client, f"{FIN}/settlements")["items"] if row["period_end"][:7] not in closed]
    assert rows
    return rows


# 修正一律先提交、再由管理层批。这三个小工具把"两步"写短，
# 让每个用例仍然只断言自己关心的那件事。
def _submit(client, entity: str, key: str, patch: dict, reason: str) -> dict:
    response = client.patch(f"{FIN}/fix/{entity}/{key}", json={"patch": patch, "reason": reason})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "pending_approval", data
    return data


def _decide(client, approval_id: str, decision: str = "approve", *, actor: str = "zhangwei", role: str = "exec", reason: str = "") -> dict:
    response = client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": decision, "reason": reason},
        headers={"X-Role": role, "X-Actor-Id": actor},
    )
    return response


def _row_values(client, entity: str, key: str) -> dict:
    return _get(client, f"{FIN}/fix/entity/{entity}/{key}")["values"]


# ---------------------------------------------------------------------------
# 白名单：前端与后端用的是同一份定义
# ---------------------------------------------------------------------------


def test_schema_lists_entities_and_hides_system_fields(fix):
    """五类单据都要能被修正；系统字段不能出现在可改清单里。"""
    data = _get(fix, f"{FIN}/fix/schema")
    entities = {item["entity"]: item for item in data["entities"]}
    assert {"payment_request", "receipt", "expense", "invoice", "settlement"} <= set(entities)

    for item in data["entities"]:
        names = {field["name"] for field in item["fields"]}
        assert "id" not in names
        assert "created_at" not in names
        # 状态不通过修正接口改：它有自己的状态机端点，绕过去等于跳过校验
        assert "status" not in names or item["entity"] == "invoice"

    payment = {field["name"]: field for field in entities["payment_request"]["fields"]}
    assert payment["amount"]["kind"] == "decimal"
    assert "paid" not in payment["amount"]["editable_in"], "已付款还允许改金额，等于允许改银行流水"
    assert "confirmed" not in payment["invoice_status"]["editable_in"], "发票状态在付款后必须还能改"


def test_schema_marks_settlement_not_creatable(fix):
    """结算单来自平台账单，不能人工新建。"""
    data = _get(fix, f"{FIN}/fix/schema")
    settlement = next(item for item in data["entities"] if item["entity"] == "settlement")
    assert settlement["creatable"] is False
    assert any("结算单" in note for note in data["locked_notes"])


def test_schema_gives_defaults_for_low_signal_fields(fix):
    """付款方式这类字段补录时不该逼人再填一遍——随手选一个反而降低数据质量。"""
    data = _get(fix, f"{FIN}/fix/schema")
    payment = next(item for item in data["entities"] if item["entity"] == "payment_request")
    fields = {field["name"]: field for field in payment["fields"]}
    for name in ("pay_method", "currency", "category"):
        assert fields[name]["default"], f"{name} 应当有默认值，否则补录必填项里会多一条噪声"


# ---------------------------------------------------------------------------
# 缺口巡检
# ---------------------------------------------------------------------------


def test_gaps_are_actionable(fix):
    """每一条缺口都要指向具体单号、有 severity、有处理方式，否则就只是告警噪声。"""
    data = _get(fix, f"{FIN}/fix/gaps")
    items = data["items"]
    assert items, "演示基线里应该存在缺口，全绿说明巡检没真的查"
    for item in items:
        assert item["target"], item
        assert item["severity"] in {"high", "medium", "low"}
        assert item["fix_hint"]
        assert item["action"] in {"create", "patch"}
        assert item["code"].isupper()


def test_gaps_are_sorted_high_first(fix):
    """高危排前面：先处理会让报表直接不可信的那几类。"""
    items = _get(fix, f"{FIN}/fix/gaps")["items"]
    rank = {"high": 0, "medium": 1, "low": 2}
    order = [rank[item["severity"]] for item in items]
    assert order == sorted(order)


def test_gap_filter_by_severity(fix):
    data = _get(fix, f"{FIN}/fix/gaps?severity=high")
    assert all(item["severity"] == "high" for item in data["items"])
    assert data["totals"]["count"] >= data["totals"]["shown"]


def test_gap_closes_after_marking_invoice_received(fix):
    """把票核销掉之后，同一类缺口要少一条 —— 这是"能做闭环"的最小证明。"""
    before = [item for item in _get(fix, f"{FIN}/fix/gaps")["items"] if item["code"] == "INVOICE_MISSING"]
    assert before, "基线里应当有已付款但发票未到的单"

    # 关账期间的改不动（那是另一条规则，用它自己的用例去测），要挑开放期间的那一张。
    target = next(
        (
            item["target"]
            for item in before
            if not _get(fix, f"{FIN}/fix/entity/payment_request/{item['target']}")["period_closed"]
        ),
        None,
    )
    assert target is not None, "发票缺口全都落在已关账期间，闭环没法验证"

    submitted = _submit(
        fix,
        "payment_request",
        target,
        {"invoice_status": "received"},
        "供应商补开发票已收到原件，按发票核销",
    )
    # 提交后、审批前，缺口【不应该】减少：数据还没变。这一条是审批制的核心——
    # 如果这里就少了，说明"先改后审"，审批只是形式。
    still = [item for item in _get(fix, f"{FIN}/fix/gaps")["items"] if item["code"] == "INVOICE_MISSING"]
    assert len(still) == len(before), "审批还没过，缺口不该变化"

    approved = _decide(fix, submitted["approval_id"])
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["finance_fix"]["status"] == "applied"

    after = [item for item in _get(fix, f"{FIN}/fix/gaps")["items"] if item["code"] == "INVOICE_MISSING"]
    assert len(after) == len(before) - 1, "核销了发票，缺口没有减少"


# ---------------------------------------------------------------------------
# 修正：该改的改得动，不该改的改不动
# ---------------------------------------------------------------------------


def test_patch_records_before_and_after(fix):
    """改前改后必须成对留下，且**批准之后**才写进库里。"""
    row = _needs_invoice(fix)
    data = _submit(
        fix, "payment_request", row["req_no"], {"invoice_status": "received"}, "供应商补开发票已收到原件，按发票核销"
    )
    assert data["key"] == row["req_no"]
    change = next(item for item in data["changes"] if item["field"] == "invoice_status")
    assert change["before"] == "missing"
    assert change["after"] == "received"
    assert data["request_no"].startswith("FX-")
    assert data["approval_no"].startswith("APR")

    # 提交完，单据本身还是原值
    assert _row_values(fix, "payment_request", row["req_no"])["invoice_status"] == "missing"

    approved = _decide(fix, data["approval_id"])
    assert approved.status_code == 200, approved.text
    body = approved.json()["data"]
    assert body["status"] == "approved"
    assert body["finance_fix"]["request_no"] == data["request_no"]

    # 批准后，数据真的变了，且留痕里能看到是谁批的
    assert _row_values(fix, "payment_request", row["req_no"])["invoice_status"] == "received"
    logs = _get(fix, "/api/v1/audit/action-logs?decision=finance_data_corrected")
    latest = logs[0]
    # 列表只带摘要，改前改后与审批单号在明细里——审计页点开就是为了看这个
    evidence = _get(fix, f"/api/v1/audit/action-logs/{latest['log_id']}")["evidence"]
    assert evidence["approval_no"] == data["approval_no"]
    assert evidence["requested_by"]
    assert latest["decision_by"] == "zhangwei", "留痕要记在真正批准的人头上，不是提交人"


def test_patch_cannot_be_approved_by_submitter(fix, as_role):
    """提交人不能批自己提交的修正。

    这是"财务主管 + 管理层"分两道的全部意义：如果陈静能自己点通过，
    审批就退化成一次点击，而她本来就有 `finance:fix`——多这一道等于没加。
    """
    row = _needs_invoice(fix)
    as_role("fin_controller", "chenjing")
    data = _submit(
        fix, "payment_request", row["req_no"], {"invoice_status": "received"}, "供应商补开发票已收到原件"
    )
    # 陈静没有 approval:decide，第一道就挡住
    denied = _decide(fix, data["approval_id"], actor="chenjing", role="fin_controller")
    assert denied.status_code == 403, denied.text
    assert _row_values(fix, "payment_request", row["req_no"])["invoice_status"] == "missing"


def test_patch_rejected_keeps_data_and_leaves_trace(fix):
    """驳回 = 什么都没发生，但审计里必须看得见"有人试过"。

    只记通过的修正，审计上就变成"凡有记录都已生效"，那些被压下去的改动反而查不到。
    """
    row = _needs_invoice(fix)
    data = _submit(
        fix, "payment_request", row["req_no"], {"invoice_status": "received"}, "供应商说发票已寄出待核对单号"
    )
    rejected = _decide(fix, data["approval_id"], "reject", reason="发票号与供应商提供的清单对不上，先核实")
    assert rejected.status_code == 200, rejected.text

    assert _row_values(fix, "payment_request", row["req_no"])["invoice_status"] == "missing"
    requests = _get(fix, f"{FIN}/fix/requests")["items"]
    item = next(entry for entry in requests if entry["request_no"] == data["request_no"])
    assert item["status"] == "rejected"
    assert "对不上" in (item["result_note"] or "")

    logs = _get(fix, "/api/v1/audit/action-logs?decision=finance_fix_rejected")
    assert any(
        _get(fix, f"/api/v1/audit/action-logs/{entry['log_id']}")["evidence"]["request_no"] == data["request_no"]
        for entry in logs
    )


def test_patch_conflict_when_row_changed_during_approval(fix):
    """审批期间单据被别人改过，这笔修正必须整笔作废。

    不做这个检查，执行时会把别人刚改对的数直接覆盖掉——而且看起来完全合法：
    审批过了、原因也写了。这类"合法覆盖"是最难在事后发现的错。
    """
    row = _needs_invoice(fix)
    data = _submit(
        fix, "payment_request", row["req_no"], {"invoice_status": "received"}, "供应商补开发票已收到原件"
    )
    # 模拟"审批期间另一个人动了这张单"
    from sqlalchemy import select as sa_select

    from core.db.models import FinPaymentRequest
    from core.db.session import session_scope

    with session_scope() as session:
        target = session.execute(
            sa_select(FinPaymentRequest).where(FinPaymentRequest.req_no == row["req_no"])
        ).scalar_one()
        target.invoice_status = "pending"

    stale = _decide(fix, data["approval_id"])
    assert stale.status_code == 409, stale.text
    assert "过期" in stale.text
    # 整笔回滚：审批单仍是待批，没人能说"批过了"
    approvals = _get(fix, "/api/v1/approvals?status=pending")
    assert any(item["approval_no"] == data["approval_no"] for item in approvals["items"])


def test_only_one_pending_request_per_document(fix):
    """同一张单同时只允许一笔在审的修正，否则第二笔注定在执行时失败。"""
    row = _needs_invoice(fix)
    _submit(fix, "payment_request", row["req_no"], {"invoice_status": "received"}, "供应商补开发票已收到原件")
    again = fix.patch(
        f"{FIN}/fix/payment_request/{row['req_no']}",
        json={"patch": {"title": "第二次提交"}, "reason": "验证同一张单不允许两笔待审批的修正"},
    )
    assert again.status_code == 409, again.text
    assert "待审批" in again.text


def test_patch_rejects_short_reason(fix):
    """原因是留给三个月后的答案，两个字的"修改"回答不了任何问题。"""
    row = _needs_invoice(fix)
    response = fix.patch(
        f"{FIN}/fix/payment_request/{row['req_no']}",
        json={"patch": {"invoice_status": "received"}, "reason": "改一下"},
    )
    assert response.status_code == 400, response.text
    assert str(response.json()["error"]["details"]["min_reason"]) == "8"


def test_patch_rejects_unknown_field(fix):
    """白名单之外的字段必须拒绝，而不是静默忽略 —— 静默忽略会变成"为什么没生效"。"""
    row = _needs_invoice(fix)
    response = fix.patch(
        f"{FIN}/fix/payment_request/{row['req_no']}",
        json={"patch": {"created_at": "2020-01-01"}, "reason": "试图伪造单据创建时间做验证"},
    )
    assert response.status_code == 400, response.text
    assert "created_at" in response.text


def test_patch_rejects_same_value(fix):
    """值没变就不该产生一条审计日志：否则日志里会塞满"改过但等于没改"。"""
    row = _needs_invoice(fix)
    response = fix.patch(
        f"{FIN}/fix/payment_request/{row['req_no']}",
        json={"patch": {"invoice_status": row["invoice_status"]}, "reason": "值与原值完全一致，应当被判为空修改"},
    )
    assert response.status_code == 400, response.text
    assert "没有需要修改" in response.text


def test_patch_rejects_paid_amount(fix):
    """已付款的单据金额锁定：钱已经出去了，改单据只会让单据与流水对不上。"""
    row = _needs_invoice(fix)
    response = fix.patch(
        f"{FIN}/fix/payment_request/{row['req_no']}",
        json={"patch": {"amount": "1.00"}, "reason": "试图修改已付款单据金额做越权验证"},
    )
    assert response.status_code == 409, response.text
    assert "金额" in response.text


def test_patch_rejects_closed_period(fix):
    """关账期间不许动。"""
    closed = _closed_periods(fix)
    assert closed, "基线里应当有关账期间"
    target = next((row for row in _requests(fix) if row["apply_date"][:7] in closed), None)
    assert target is not None, "基线里应当有关账期间的请款单"
    response = fix.patch(
        f"{FIN}/fix/payment_request/{target['req_no']}",
        json={"patch": {"title": "试图修改已关账期间的单据"}, "reason": "验证关账锁会不会拦住历史期间的修改"},
    )
    assert response.status_code == 409, response.text
    assert "关账" in response.text


def test_patch_rejects_request_over_purchase(fix):
    """把请款改成超过采购承诺，必须在写库前就拒绝。

    基线里没有"开放期间 + 挂采购单 + 未付款"的单（8/9 月都关了账），
    所以先补一张 1.00 的草稿单挂到一张真实采购单上，再把它改成天文数字。
    这也顺带验证了「补录不做预检、修正才做预检」这个刻意的分工——
    补一张 1.00 的单是允许的，把已有的单改成 999 万不是。
    """
    po_no = next(
        row["linked_no"] for row in _requests(fix) if (row.get("linked_no") or "").startswith("PO-")
    )
    partner = _get(fix, f"{FIN}/fix/schema")["partners"][0]
    created = fix.post(
        f"{FIN}/fix/payment_request",
        json={
            "values": {
                "title": "验证预检用的草稿单",
                "category": "purchase",
                "partner_id": partner["value"],
                "amount": "1.00",
                "currency": "USD",
                "apply_date": "2026-10-20",
                "linked_no": po_no,
            },
            "reason": "为验证「请款不得超过采购承诺」而补录的草稿单",
        },
    )
    assert created.status_code == 200, created.text
    req_no = created.json()["data"]["key"]
    assert req_no not in {row["req_no"] for row in _requests(fix) if row["req_no"] != req_no}, "单号撞了已有单据"

    response = fix.patch(
        f"{FIN}/fix/payment_request/{req_no}",
        json={"patch": {"amount": "9999999.00"}, "reason": "把请款金额改成远超采购额以验证预检拦截"},
    )
    assert response.status_code == 400, response.text
    assert "超过采购金额" in response.text


def test_patch_settlement_recalculates_net(fix):
    """改毛销售额，净额必须跟着重算，且差额原因要有交代。"""
    row = next(item for item in _open_settlements(fix) if item["status"] == "pending")
    values = _get(fix, f"{FIN}/fix/entity/settlement/{row['settle_no']}")["values"]
    new_gross = f"{float(values['gross_sales']) + 100:.2f}"

    submitted = _submit(
        fix,
        "settlement",
        row["settle_no"],
        {"gross_sales": new_gross, "diff_reason": "平台账单补录一条销售，已核对"},
        "平台账单新增一笔未入账销售额，按对方对账单补录",
    )

    approved = _decide(fix, submitted["approval_id"])
    assert approved.status_code == 200, approved.text
    data = approved.json()["data"]["finance_fix"]
    derived = {item["field"]: item for item in data["derived"]}
    assert "net_amount" in derived, data["derived"]
    assert float(derived["net_amount"]["after"]) == pytest.approx(float(derived["net_amount"]["before"]) + 100, abs=0.01)
    assert all(item["ok"] for item in data["verify"]), data["verify"]


def test_patch_settlement_requires_diff_reason(fix):
    """净额与实收不一致而原因为空，必须拒绝 —— 这正是「差额必须有人说明」那条规则。"""
    # 挑一张差额原因为空的：基线里 ST-0008 的差额是"跨月到账"，已经写过原因了，
    # 拿它测不出拦截，只会测出"有原因就放行"——那是另一条规则。
    row = next(
        item
        for item in _open_settlements(fix)
        if item["status"] == "pending" and not item.get("diff_reason")
    )
    response = fix.patch(
        f"{FIN}/fix/settlement/{row['settle_no']}",
        json={"patch": {"gross_sales": "1.00"}, "reason": "把毛销售改成 1 元以验证差额原因必填"},
    )
    assert response.status_code == 400, response.text
    assert "差额" in response.text


def test_patch_settlement_net_never_hand_typed(fix):
    """净额不在可改字段里：它是五项费用推出来的，手填就会与明细自相矛盾。"""
    data = _get(fix, f"{FIN}/fix/schema")
    settlement = next(item for item in data["entities"] if item["entity"] == "settlement")
    assert "net_amount" not in {field["name"] for field in settlement["fields"]}


# ---------------------------------------------------------------------------
# 补录
# ---------------------------------------------------------------------------


def test_backfill_generates_code_and_shows_up(fix):
    before = len(_get(fix, f"{FIN}/receipts")["items"])
    response = fix.post(
        f"{FIN}/fix/receipt",
        json={
            "values": {
                "title": "补录：Amazon 十月平台打款",
                "partner_id": _get(fix, f"{FIN}/fix/schema")["partners"][0]["value"],
                "amount": "1234.56",
                "currency": "USD",
                "received_date": "2026-10-20",
            },
            "reason": "银行流水已到账但收款单漏录，按银行回单补录",
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["key"].startswith("RC-")
    assert data["status"] == "pending"
    assert len(_get(fix, f"{FIN}/receipts")["items"]) == before + 1


def test_backfill_payment_request_computes_due_date(fix):
    """到期日按供应商账期推，不要求人工填 —— 手填的到期日永远会是"今天"。"""
    partner = _get(fix, f"{FIN}/fix/schema")["partners"][0]
    response = fix.post(
        f"{FIN}/fix/payment_request",
        json={
            "values": {
                "title": "补录：供应商对账单尾款",
                "category": "purchase",
                "partner_id": partner["value"],
                "amount": "500.00",
                "currency": "USD",
                "apply_date": "2026-11-02",
            },
            "reason": "上月供应商对账单漏录一笔尾款，按对账单补录",
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["key"].startswith("PR-")
    assert data["status"] == "draft", "补录进来的单据应当是草稿，不能直接是已付款"
    detail = _get(fix, f"{FIN}/fix/entity/payment_request/{data['key']}")
    assert detail["values"]["due_date"] >= "2026-11-02"
    assert detail["values"]["pay_method"] == "bank", "付款方式应当走默认值，不该逼人填"


def test_backfill_rejects_system_field(fix):
    """不能把补录当成"造一张任意状态的单"。"""
    partner = _get(fix, f"{FIN}/fix/schema")["partners"][0]
    response = fix.post(
        f"{FIN}/fix/payment_request",
        json={
            "values": {
                "title": "伪造已付款单据",
                "category": "purchase",
                "partner_id": partner["value"],
                "amount": "1.00",
                "currency": "USD",
                "apply_date": "2026-11-02",
                "status": "paid",
            },
            "reason": "验证补录接口是否会接受外部传入的状态字段",
        },
    )
    assert response.status_code == 400, response.text


def test_backfill_rejects_closed_period(fix):
    closed = sorted(_closed_periods(fix))[0]
    partner = _get(fix, f"{FIN}/fix/schema")["partners"][0]
    response = fix.post(
        f"{FIN}/fix/expense",
        json={
            "values": {
                "category": "logistics",
                "dept_code": "FIN",
                "partner_id": partner["value"],
                "title": "试图补录进已关账期间",
                "amount": "10.00",
                "currency": "USD",
                "period": closed,
            },
            "reason": "验证补录是否会写入已关账期间的数据",
        },
    )
    assert response.status_code == 409, response.text
    assert "关账" in response.text


def test_backfill_settlement_is_refused(fix):
    response = fix.post(
        f"{FIN}/fix/settlement",
        json={"values": {"gross_sales": "1000.00"}, "reason": "试图凭空新建一张结算单作为验证"},
    )
    assert response.status_code == 400, response.text
    assert "不支持补录" in response.text


# ---------------------------------------------------------------------------
# 留痕与权限
# ---------------------------------------------------------------------------


def test_history_records_patch_and_backfill(fix):
    row = _needs_invoice(fix)
    submitted = _submit(
        fix, "payment_request", row["req_no"], {"invoice_status": "received"}, "供应商补开发票已收到原件，按发票核销"
    )
    assert _decide(fix, submitted["approval_id"]).status_code == 200

    partner = _get(fix, f"{FIN}/fix/schema")["partners"][0]
    assert (
        fix.post(
            f"{FIN}/fix/invoice",
            json={
                "values": {
                    "kind": "expense",
                    "partner_id": partner["value"],
                    "title": "补录广告费发票",
                    "amount": "88.00",
                    "tax_rate": "0.06",
                    "invoice_date": "2026-10-15",
                },
                "reason": "广告代理寄来的发票未录入，按发票原件补录",
            },
        ).status_code
        == 200
    )

    history = _get(fix, f"{FIN}/fix/history")
    kinds = {item["decision"] for item in history["items"]}
    assert "finance_data_corrected" in kinds
    assert "finance_data_backfilled" in kinds
    assert history["totals"]["patch"] >= 1
    assert history["totals"]["create"] >= 1
    corrected = next(item for item in history["items"] if item["decision"] == "finance_data_corrected")
    assert corrected["changes"], "修正记录必须带改前改后"
    assert corrected["reason"]


def test_history_visible_in_audit_page(fix):
    """修正记录同时要能在审计页（P6）被筛到 —— 两处读的是同一份 action_log。"""
    row = _needs_invoice(fix)
    submitted = _submit(
        fix, "payment_request", row["req_no"], {"invoice_status": "received"}, "验证修正动作会同时进入审计动作日志"
    )
    assert _decide(fix, submitted["approval_id"]).status_code == 200
    logs = _get(fix, "/api/v1/audit/action-logs?decision=finance_data_corrected")
    assert logs, "审计页筛不到修正记录"
    assert logs[0]["decision_by"]


def test_analyst_cannot_fix(fix, as_role):
    """录单的人不能改单。这条是分成两个角色的全部意义。"""
    row = _needs_invoice(fix)
    as_role("fin_analyst", "zhouqiang")
    response = fix.patch(
        f"{FIN}/fix/payment_request/{row['req_no']}",
        json={"patch": {"invoice_status": "received"}, "reason": "验证无修正权限的角色会被拒绝"},
    )
    assert response.status_code == 403, response.text
    assert "finance:fix" in response.text


def test_controller_can_fix(fix, as_role):
    row = _needs_invoice(fix)
    as_role("fin_controller", "chenjing")
    response = fix.patch(
        f"{FIN}/fix/payment_request/{row['req_no']}",
        json={"patch": {"invoice_status": "received"}, "reason": "财务主管按发票原件核销该笔请款"},
    )
    assert response.status_code == 200, response.text


def test_gaps_visible_to_reader_but_actions_gated(fix, as_role):
    """能看见缺口 ≠ 能改：读权限的人看得到清单，但 can_fix 应为 false。"""
    as_role("fin_analyst", "zhouqiang")
    assert _get(fix, f"{FIN}/fix/gaps")["can_fix"] is False
    assert _get(fix, f"{FIN}/fix/schema")["can_fix"] is False
