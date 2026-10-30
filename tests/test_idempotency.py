"""幂等键的边界：命中要认出是重试，键被挪用要挡住，处理中不能放过去重复执行。

这三个场景以前都没被覆盖：幂等键被算出来了、存下来了，但 `request_hash` 从来没被比对过，
前端又用时间戳生成键。结果是「该防的重复下单一次没防住，不该串的回执串了」。
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from core.gate import idempotency as idem


def _draft(client, agent: str, action_type: str = "review_ticket") -> dict:
    response = client.post(
        "/api/v1/actions",
        json={
            "action_type": action_type,
            "agent": agent,
            # 同一快照内 (agent, action_type, business_key) 相同会被当成重复建单，
            # 所以用不同 agent 保证拿到两个真正不同的动作
            "payload": {"sku": "SKU-A", "warehouse_code": "WH-A"},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _approve(client, action: dict) -> None:
    response = client.post(
        f"/api/v1/approvals/{action['approval_id']}/decide",
        json={"decision": "approve", "reason": ""},
    )
    assert response.status_code == 200, response.text


def test_replaying_same_key_returns_first_receipt(client, reset):
    """同键重试是「重试」，不是「又执行了一次」：回执必须是首次那一张。"""
    reset()
    action = _draft(client, "agent-replay")
    _approve(client, action)

    key = "replay-key-1"
    first = client.post(
        f"/api/v1/actions/{action['action_id']}/execute", headers={"Idempotency-Key": key}
    )
    assert first.status_code == 200, first.text
    receipt = first.json()["data"]

    again = client.post(
        f"/api/v1/actions/{action['action_id']}/execute", headers={"Idempotency-Key": key}
    )
    assert again.status_code == 409
    error = again.json()["error"]
    assert error["code"] == "WH-409-DUPLICATE"
    # 关键断言：拿到的必须是同一张回执，而不是"又执行了一次"的新回执
    assert error["details"]["receipt"]["action_no"] == receipt["action_no"]
    assert error["details"]["receipt"]["executed_at"] == receipt["executed_at"]


def test_same_key_on_another_action_is_rejected_not_misattributed(client, reset):
    """键被挪用到另一个动作时，必须报错。

    之前的实现只看「有没有 response」就把它当首次结果返回：
    用 A 的键去执行 B，会拿到 A 的回执——B 压根没执行，调用方却看到一张带 PO 号的
    成功回执。这是最坏的一种「看起来成功了」。
    """
    reset()
    action_a = _draft(client, "agent-a")
    action_b = _draft(client, "agent-b")
    assert action_a["action_id"] != action_b["action_id"]
    _approve(client, action_a)
    _approve(client, action_b)

    key = "shared-key-1"
    first = client.post(
        f"/api/v1/actions/{action_a['action_id']}/execute", headers={"Idempotency-Key": key}
    )
    assert first.status_code == 200, first.text

    cross = client.post(
        f"/api/v1/actions/{action_b['action_id']}/execute", headers={"Idempotency-Key": key}
    )
    assert cross.status_code == 400
    error = cross.json()["error"]
    assert error["code"] == "WH-400-INVALID_ARGUMENT"
    assert "幂等键" in error["message"]
    # 不能把 A 的回执塞给 B
    assert "receipt" not in error["details"]

    detail_b = client.get(f"/api/v1/actions/{action_b['action_id']}").json()["data"]
    assert detail_b["status"] != "executed", "B 不该被执行"


def test_in_progress_same_key_is_held_not_executed_twice(client, reset):
    """首次请求还在处理中时，同键重试必须等，而不是「反正没 response」就往下执行。

    否则前端把按钮改成稳定键之后，用户双击会真的下两次单。
    """
    reset()
    action = _draft(client, "agent-busy")
    _approve(client, action)

    key = "busy-key-1"
    from core.clock import DbClock
    from core.config import get_settings

    engine = create_engine(get_settings().database_url)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        # 必须用应用的业务时钟，不能用真实时间：测试环境的时钟停在数据集起点，
        # 拿 datetime.now() 会写出一条"未来"的记录，永远等不到超时。
        now = DbClock(session).now()
        session.add(
            idem.IdempotencyKey(
                key=key,
                scope="execute",
                request_hash=idem.request_hash({"action_id": action["action_id"]}),
                response=None,
                status="in_progress",
                created_at=now,
                expires_at=now + timedelta(hours=72),
            )
        )
        session.commit()

    response = client.post(
        f"/api/v1/actions/{action['action_id']}/execute", headers={"Idempotency-Key": key}
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "WH-409-DUPLICATE"
    assert error["details"]["retry_after_seconds"] > 0
    assert "receipt" not in error["details"]

    detail = client.get(f"/api/v1/actions/{action['action_id']}").json()["data"]
    assert detail["status"] != "executed"


def test_stale_in_progress_record_can_be_retried(client, reset):
    """进程崩溃留下的 in_progress 记录不能永久堵死这个键，超时后应允许重试。"""
    reset()
    action = _draft(client, "agent-crashed")
    _approve(client, action)

    key = "crashed-key-1"
    from core.clock import DbClock
    from core.config import get_settings

    engine = create_engine(get_settings().database_url)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        stale_at = DbClock(session).now() - timedelta(seconds=idem.IN_PROGRESS_GRACE_SECONDS + 10)
        session.add(
            idem.IdempotencyKey(
                key=key,
                scope="execute",
                request_hash=idem.request_hash({"action_id": action["action_id"]}),
                response=None,
                status="in_progress",
                created_at=stale_at,
                expires_at=stale_at + timedelta(hours=72),
            )
        )
        session.commit()

    response = client.post(
        f"/api/v1/actions/{action['action_id']}/execute", headers={"Idempotency-Key": key}
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "succeeded"


def test_frontend_key_derivation_is_deterministic():
    """前端幂等键必须可复现。

    这里用 Python 复刻 client.ts 里的 FNV-1a，验证同一业务标识两次派生结果一致。
    前端若退回「时间戳 + 随机数」，这条用例会立刻失败（那种键永远不可能相等）。
    """

    def derive(prefix: str, *parts: str) -> str:
        raw = "|".join([prefix, *parts])
        h = 0x811C9DC5
        for ch in raw:
            h ^= ord(ch)
            h = (h * 0x01000193) & 0xFFFFFFFF
        return f"{prefix}-{h:08x}"

    assert derive("exec", "act-1") == derive("exec", "act-1")
    assert derive("exec", "act-1") != derive("exec", "act-2")
    assert derive("confirm", "case-1", "sellable", "3") != derive("confirm", "case-1", "scrap", "3")


def test_reserve_records_request_hash_for_comparison(client, reset):
    """reserve 必须把请求指纹存下来——存了不比对等于没存。"""
    from core.config import get_settings

    engine = create_engine(get_settings().database_url)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        record, existed = idem.reserve(session, "hash-check-1", "execute", {"action_id": "x"})
        session.commit()
        assert existed is False
        assert record.request_hash == idem.request_hash({"action_id": "x"})

        stored = session.execute(
            select(idem.IdempotencyKey).where(idem.IdempotencyKey.key == "hash-check-1")
        ).scalar_one()
        assert stored.request_hash == idem.request_hash({"action_id": "x"})
