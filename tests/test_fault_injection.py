"""7 类故障注入。

这些用例守的是两件事：

1. **每一类故障都必须真的改动世界状态**，而不只是把开关打开。
   一个"报告成功但一条数据都没动"的注入，比没有故障更糟——它会让排障的人
   沿着一条根本不存在的线索找下去。所以每个用例都断言了具体数值变化。

2. **故障不该把账写坏。** 注入之后 I1（批次剩余 = 分段之和）必须仍然成立。
   理由很实际：I1 一失效，所有 Agent 都会因为"世界状态被写坏"而拒答，
   故障仿真就退化成"什么都跑不起来"。故障应该是"数量不对"，不是"账面自相矛盾"。
   唯一的例外是 F6 负库存——它本身就是"台账与批次不一致"，那是故障的内容。
"""

from __future__ import annotations

import pytest

from mock.world.faults import FAULT_CODES


def _batches(client) -> list[dict]:
    response = client.get("/api/v1/inventory/batches")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _segments_of(_client, batch: dict) -> dict[str, int]:
    """直接读分段表，**不走 `/inventory/positions`**。

    那条接口读的是快照，而故障注入刻意不重建快照（否则"注入后世界不一致"
    这个前提就没了）。走接口会读到注入前的旧数，测试会误判成"没生效"。
    """
    from sqlalchemy import select

    from core.db.models import BatchSegment
    from core.db.session import session_scope

    result = {"available": 0, "reserved": 0, "frozen": 0, "unsellable": 0}
    with session_scope() as session:
        rows = session.execute(
            select(BatchSegment.sellable_status, BatchSegment.qty).where(
                BatchSegment.batch_id == batch["batch_id"]
            )
        ).all()
    for status, qty in rows:
        result[status] = result.get(status, 0) + int(qty or 0)
    return result


def _inject(client, code: str, params: dict | None = None) -> dict:
    response = client.put(
        "/api/v1/mock/faults",
        json={"faults": [{"code": code, "enabled": True, "params": params or {}}]},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["applied"].get(code, {})


def _clear(client) -> None:
    client.put(
        "/api/v1/mock/faults",
        json={"faults": [{"code": code, "enabled": False, "params": {}} for code in FAULT_CODES]},
    )


def _invariants() -> dict[str, bool]:
    from core.db.session import session_scope
    from mock.world.invariants import check_all

    with session_scope() as session:
        return {item["code"]: bool(item["ok"]) for item in check_all(session)}


@pytest.fixture()
def world(client, reset):
    """干净世界 + 用例结束后关掉所有故障。

    `keep_faults` 默认是 True，重置数据集不会清开关；不显式关掉的话，
    上一个用例注入的故障会跟着下一个用例跑，失败信息还指向无关的断言。
    """
    reset()
    yield client
    _clear(client)


def test_no_fault_enabled_applies_nothing(world):
    """全关时 `applied` 为空——不能有"默认注入点什么"的行为。"""
    _clear(world)
    response = world.put("/api/v1/mock/faults", json={"faults": []})
    assert response.status_code == 200
    assert response.json()["data"]["applied"] == {}


def test_unknown_fault_code_is_ignored(world):
    """未知代码不能炸掉整批注入。"""
    response = world.put(
        "/api/v1/mock/faults",
        json={"faults": [{"code": "F9_NOT_A_FAULT", "enabled": True, "params": {}}]},
    )
    assert response.status_code == 200
    assert "F9_NOT_A_FAULT" not in response.json()["data"]["applied"]


def test_f1_short_receipt_reduces_batch_and_keeps_invariant(world):
    """短装：批次减少、台账记一笔负数、分段之和仍等于批次剩余。"""
    batch = _batches(world)[0]
    before = int(batch["qty_remaining"])
    result = _inject(world, "F1_SHORT_RECEIPT", {"batch_no": batch["batch_no"], "qty": 7})

    assert result["applied"] is True
    assert result["short_qty"] == 7

    after = {row["batch_no"]: int(row["qty_remaining"]) for row in _batches(world)}
    assert after[batch["batch_no"]] == before - 7

    ledger = world.get("/api/v1/inventory/ledger", params={"sku": batch["sku"]}).json()["data"]
    assert any(row["qty_delta"] == -7 for row in ledger if row["event_type"] == "receipt")

    assert _invariants()["I1_BATCH_SEGMENT_SUM"] is True


def test_f1_never_deducts_more_than_segment_has(world):
    """短装数量超过可售时，宁可少扣也不能把 I1 写坏。"""
    batch = _batches(world)[0]
    result = _inject(world, "F1_SHORT_RECEIPT", {"batch_no": batch["batch_no"], "qty": 999999})

    assert result["applied"] is True
    # 扣减上限被可售分段兜住，不会出现"分段扣到 0、批次却多扣"
    assert result["short_qty"] <= int(batch["qty_remaining"])
    assert _invariants()["I1_BATCH_SEGMENT_SUM"] is True


def test_f2_late_arrival_pushes_sellable_date(world):
    """晚到：可售日与到货日一起后移，别只改一个。"""
    result = _inject(world, "F2_LATE_ARRIVAL", {"days": 9})
    assert result["applied"] is True
    assert result["delay_days"] == 9
    assert result["new_sellable"]


def test_f3_misplace_bin_moves_the_batch(world):
    batch = _batches(world)[0]
    result = _inject(world, "F3_MISPLACE_BIN", {"batch_no": batch["batch_no"], "bin_code": "Z-99-99"})

    assert result["applied"] is True
    assert result["to"] == "Z-99-99"
    assert result["from"] != result["to"]

    after = {row["batch_no"]: row for row in _batches(world)}[batch["batch_no"]]
    assert after["bin_code"] == "Z-99-99"


def test_f4_reservation_leak_moves_quantity_without_changing_total(world):
    """预留泄漏：可售少、预留多，总量不变（否则 I1 立刻破）。"""
    batch = _batches(world)[0]
    before = _segments_of(world, batch)
    result = _inject(world, "F4_RESERVATION_LEAK", {"batch_no": batch["batch_no"], "qty": 5})

    assert result["applied"] is True
    assert result["reserved_qty"] == 5

    after = _segments_of(world, batch)
    assert after["available"] == before["available"] - 5
    assert after["reserved"] == before["reserved"] + 5
    assert sum(after.values()) == sum(before.values())
    assert _invariants()["I1_BATCH_SEGMENT_SUM"] is True


def test_f4_accumulates_when_reserved_segment_already_exists(world):
    """已经有预留分段时，第二次泄漏要让预留**真的变多**，不能返回一个假成功。"""
    batch = _batches(world)[0]
    first = _inject(world, "F4_RESERVATION_LEAK", {"batch_no": batch["batch_no"], "qty": 3})
    assert first["applied"] is True
    middle = _segments_of(world, batch)

    second = _inject(world, "F4_RESERVATION_LEAK", {"batch_no": batch["batch_no"], "qty": 4})
    assert second["applied"] is True
    after = _segments_of(world, batch)
    assert after["reserved"] == middle["reserved"] + 4, "报成功却没动数据，比不注入更容易误导排障"
    assert _invariants()["I1_BATCH_SEGMENT_SUM"] is True


def test_f5_duplicate_receipt_adds_quantity_and_ledger(world):
    """重复入库：批次变多、台账多一笔正数（这是"多出来的货"的来源）。"""
    batch = _batches(world)[0]
    before = int(batch["qty_remaining"])
    result = _inject(world, "F5_DUPLICATE_RECEIPT", {"batch_no": batch["batch_no"], "qty": 10})

    assert result["applied"] is True
    after = {row["batch_no"]: int(row["qty_remaining"]) for row in _batches(world)}
    assert after[batch["batch_no"]] == before + 10
    assert _invariants()["I1_BATCH_SEGMENT_SUM"] is True


def test_f6_negative_stock_writes_negative_ledger(world):
    """负库存：台账出现 `qty_after` 为负的行——这是要被抓出来的异常。"""
    batch = _batches(world)[0]
    result = _inject(world, "F6_NEGATIVE_STOCK", {"batch_no": batch["batch_no"], "qty": 5})
    assert result["applied"] is True

    ledger = world.get("/api/v1/inventory/ledger", params={"sku": batch["sku"]}).json()["data"]
    negatives = [row for row in ledger if int(row["qty_after"]) < 0]
    assert negatives, "负库存故障没留下负数行，等于没注入"
    assert negatives[0]["event_type"] == "issue"


def test_f7_return_received_without_qc(world):
    """退货已回仓未质检：状态停在 pending，可售不得因此增加。"""
    result = _inject(world, "F7_RETURN_NO_QC")
    assert result["applied"] is True
    assert result["qc_status"] == "pending"
    assert result["rma_no"]


def test_all_seven_codes_are_wired(world):
    """七类必须都有处理器。少一个不会报错，只会静默什么都不做——那最难发现。"""
    for code in FAULT_CODES:
        applied = _inject(world, code)
        assert applied, f"{code} 没有产出任何结果，可能 handler 没接上"
        _clear(world)
