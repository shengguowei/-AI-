"""审计日志防篡改链。

这些用例守的是一句话：**能被静默改掉的审计日志不算审计日志**。

四个场景对应四种真实的篡改手法：
- 改内容（把 `rejected` 改成 `approved`）；
- 删一行（把"某人批过"这条记录抹掉）；
- 插入一行（伪造一条从来没发生过的动作）；
- 整批历史数据（加链之前写的，必须如实报"未封存"而不是假装校验通过）。
"""

from __future__ import annotations

from sqlalchemy import text

from core.obs import audit_chain


def _open_two_counts(client) -> list[str]:
    """建两张盘点单，产生两条审计日志。"""
    numbers = []
    for note in ("第一轮抽盘", "第二轮抽盘"):
        response = client.post(
            "/api/v1/inventory/counts", json={"warehouse_code": "WH-A", "note": note}
        )
        assert response.status_code == 200, response.text
        numbers.append(response.json()["data"]["count_no"])
    return numbers


def _integrity(client) -> dict:
    response = client.get("/api/v1/audit/integrity")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_new_entries_are_sealed_and_chain_verifies(client, reset):
    """正常写入的日志必须封存且链完整。"""
    reset()
    _open_two_counts(client)
    report = _integrity(client)

    assert report["ok"] is True
    assert report["sealed"] >= 2
    assert report["unsealed"] == 0
    assert report["tampered"] == []
    assert report["broken"] == []
    assert len(report["head"]) == 64


def test_tampering_with_content_is_detected(client, reset):
    """把 evidence 改掉——必须报 tampered，而不是"校验通过"。"""
    from core.db.session import session_scope

    reset()
    numbers = _open_two_counts(client)
    with session_scope() as session:
        session.execute(
            text("UPDATE action_log SET evidence = :fake WHERE log_no = ("
                 "  SELECT log_no FROM action_log ORDER BY created_at, log_no LIMIT 1)"),
            {"fake": '{"count_no":"' + numbers[0] + '","note":"被改过的证据"}'},
        )

    report = _integrity(client)
    assert report["ok"] is False
    assert report["tampered"], "改了内容却校验通过，等于没做链"
    assert report["tampered"][0]["stored"] != report["tampered"][0]["recomputed"]


def test_deleting_a_row_breaks_the_chain(client, reset):
    """删掉中间一行——下一行的 prev_hash 接不上，报 broken。"""
    from core.db.session import session_scope

    reset()
    _open_two_counts(client)
    with session_scope() as session:
        session.execute(
            text("DELETE FROM action_log WHERE log_no = ("
                 "  SELECT log_no FROM action_log ORDER BY created_at, log_no LIMIT 1)")
        )

    report = _integrity(client)
    assert report["ok"] is False
    assert report["broken"], "删了一行却没人发现，链就没起作用"
    assert report["broken"][0]["actual_prev"] != report["broken"][0]["expect_prev"]


def _raw_insert(session, *, log_no: str, prev_hash: str | None = None, row_id: str | None = None) -> None:
    """用原生 SQL 插一行，**绕过 ORM 的 flush 钩子**。

    这是模拟"历史数据"的唯一办法：走 ORM 的话 `before_flush` 会立刻给它盖章，
    于是永远造不出"未封存"的行，那条校验路径也就测不到。真实的历史行正是这么来的——
    加链之前写进去的，没有任何 hash。

    `id` 默认取 `ulid()` 而不是 `f"raw-{log_no}"`：链序用的是主键（见 `chain_order()`），
    造出来的行如果 id 不是 ULID，就会排到真实行后面，测出来的顺序和线上不一致。
    """
    from core.ids import ulid

    session.execute(
        text(
            "INSERT INTO action_log (id, log_no, decision, decision_by, evidence, "
            "suggestion, tokens_in, tokens_out, cost_usd, created_at, prev_hash, entry_hash) "
            "VALUES (:id, :log_no, 'stock_scrap_created', 'ghost', :evidence, "
            ":suggestion, 0, 0, 0, :created_at, :prev_hash, NULL)"
        ),
        {
            "id": row_id or ulid(),
            "log_no": log_no,
            "evidence": '{"note": "这条动作从来没发生过"}',
            "suggestion": '{"scrap_no": "SC-9999"}',
            "created_at": "2026-11-11 06:30:00.000000",
            "prev_hash": prev_hash,
        },
    )


def test_inserted_row_is_detected_as_broken_or_fork(client, reset):
    """插入一行伪造记录——必须被报出来，不能混进"校验通过"。"""
    from core.db.session import session_scope

    reset()
    _open_two_counts(client)
    with session_scope() as session:
        first = session.execute(
            text("SELECT prev_hash FROM action_log ORDER BY created_at, log_no LIMIT 1")
        ).scalar()
        # 复制第一行的 prev_hash：这会让它看起来"接在前面"，但内容是自己编的
        _raw_insert(session, log_no="ALOG-FAKE-0001", prev_hash=first)

    report = _integrity(client)
    # 未封存的行会被计入 unsealed，而不是被当成"链正常"
    assert report["unsealed"] >= 1
    assert "ALOG-FAKE-0001" in report["unsealed_samples"]


def test_backfill_seals_legacy_rows_without_pretending_they_were_protected(client, reset):
    """历史行补链后 unsealed 归零，链重新完整。

    场景按真实的来：加链之前写的那些行都排在**前面**（单号从 000001 起），
    加链之后写的排在后面。所以这里先把日志清空再插两条"历史行"，
    模拟的就是"部署前已经有一批日志"。
    """
    from core.db.session import session_scope

    reset()
    with session_scope() as session:
        # 原生 DELETE：ORM 的 before_delete 会拦，而我们要造的是一个"加链之前的库"
        session.execute(text("DELETE FROM action_log"))
        _raw_insert(session, log_no="ALOG-000001")
        _raw_insert(session, log_no="ALOG-000002")
        # 计数器也要推到 2：真实场景里"日志已经有 2 条"必然意味着序列已经用掉 2 个号，
        # 否则补链后写的那条留痕日志会重新领到 ALOG-000001，撞唯一键直接 500。
        session.execute(text("DELETE FROM sequence_counter WHERE name = 'action_log'"))
        session.execute(
            text("INSERT INTO sequence_counter (name, value) VALUES ('action_log', 2)")
        )

    before = _integrity(client)
    assert before["unsealed"] == 2, "历史行没被封存时必须如实报出来"
    assert before["sealed"] == 0

    backfilled = client.post("/api/v1/audit/integrity/backfill")
    assert backfilled.status_code == 200, backfilled.text
    assert backfilled.json()["data"]["backfilled"] == 2

    after = _integrity(client)
    # 补链本身会写一条留痕日志（ALOG-000003），它也会被封存
    assert after["unsealed"] == 0
    assert after["ok"] is True


def test_log_no_prefix_change_does_not_break_the_chain(client, reset):
    """单号前缀换过一次（LOG- → ALOG-），链不能因此报断链。

    真实现场：加链之前的历史行是 `LOG-000001`…`LOG-000006`，加链之后新写的一行是
    `ALOG-000007`。按 `log_no` 字典序 `ALOG-` 排在 `LOG-` 前面，于是校验把它当成链头
    （期望 prev=GENESIS），而它真实的 prev 是最后一条 LOG 行——数据一条没错，却报两处断链。

    根因是拿"给人看的单号"当物理写入顺序。单号是业务标识，改个前缀、换个宽度、
    甚至换张单据类型都会变；链序必须锚在**插入顺序**上，也就是主键 ULID。
    """
    from core.db.session import session_scope

    reset()
    with session_scope() as session:
        session.execute(text("DELETE FROM action_log"))
        _raw_insert(session, log_no="LOG-000001")
        session.execute(text("DELETE FROM sequence_counter WHERE name = 'action_log'"))
        session.execute(text("INSERT INTO sequence_counter (name, value) VALUES ('action_log', 1)"))

    assert client.post("/api/v1/audit/integrity/backfill").status_code == 200

    # 补链之后再走正常写入，新行的单号是 ALOG- 前缀，字典序排在 LOG- 之前
    _open_two_counts(client)

    report = _integrity(client)
    assert report["unsealed"] == 0
    assert report["broken"] == [], f"单号前缀变化不该被当成断链：{report['broken']}"
    assert report["ok"] is True


def test_backfill_refuses_rows_sandwiched_between_sealed_ones(client, reset):
    """未封存行夹在已封存行中间时拒绝补链。

    那不是历史数据，是有人绕过应用插了行。补链会把伪造行当成历史一起盖章，
    等于帮篡改者洗白——所以宁可报错让人来查。
    """
    from core.db.session import session_scope

    reset()
    _open_two_counts(client)
    with session_scope() as session:
        # 插一个排序在已封存行**之后**的未封存行，它前面已有 sealed 行
        _raw_insert(session, log_no="ALOG-000009")

    response = client.post("/api/v1/audit/integrity/backfill")
    assert response.status_code == 400
    assert "夹在" in response.json()["error"]["message"]


def test_backfill_requires_admin(client, reset, as_role):
    """补链会改写历史行，只允许管理员。"""
    reset()
    as_role("wh_operator", "op-1")
    response = client.post("/api/v1/audit/integrity/backfill")
    assert response.status_code == 403


def test_payload_hash_is_stable_across_timezone_roundtrip():
    """同一行在"写库前（aware）"与"读回来（naive）"必须算出同一个哈希。

    这是哈希链最经典的坑：SQLite 存 naive，对象上是 aware，直接 isoformat
    拼进哈希会得到两个字符串，于是每次校验都报"全表被篡改"。
    """
    from datetime import UTC, datetime, timedelta, timezone

    from core.db.models import ActionLog

    aware = datetime(2026, 11, 11, 6, 30, tzinfo=UTC)
    naive = aware.replace(tzinfo=None)
    row_aware = ActionLog(
        log_no="ALOG-0001",
        decision="stock_count_opened",
        decision_by="tester",
        evidence={"a": 1, "b": "中文"},
        tokens_in=0,
        tokens_out=0,
        cost_usd=0,
        created_at=aware,
    )
    row_naive = ActionLog(
        log_no="ALOG-0001",
        decision="stock_count_opened",
        decision_by="tester",
        evidence={"b": "中文", "a": 1},  # 即使字典顺序不同，规范化后也要一致
        tokens_in=0,
        tokens_out=0,
        cost_usd=0,
        created_at=naive,
    )
    assert audit_chain.compute(audit_chain.GENESIS, row_aware) == audit_chain.compute(
        audit_chain.GENESIS, row_naive
    )

    # 换个时区表示同一时刻，仍要一致（必须真的换算成 UTC，而不是只看小时数）
    other_zone = aware.astimezone(timezone(timedelta(hours=8)))
    row_other = ActionLog(
        log_no="ALOG-0001",
        decision="stock_count_opened",
        decision_by="tester",
        evidence={"a": 1, "b": "中文"},
        tokens_in=0,
        tokens_out=0,
        cost_usd=0,
        created_at=other_zone,
    )
    assert audit_chain.compute(audit_chain.GENESIS, row_other) == audit_chain.compute(
        audit_chain.GENESIS, row_aware
    )
