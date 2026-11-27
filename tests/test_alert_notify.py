"""告警外发：发出去的才叫告警，没发出去的只是数据库里的一行。

重点验证两件事：
1. 发送失败时**不能**标记已推送——否则下一轮不会再试，这条告警就永久消失了；
2. 企业微信"HTTP 200 + errcode!=0"也算失败，这类响应最容易被误判成成功。
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
from sqlalchemy import select, update

from core.db.models import AlertEvent
from core.db.session import get_session
from core.ids import ulid
from core.obs import notify


def _drain(session) -> None:
    """把之前用例留下的待推送告警标记成已推送。

    `client` 夹具是 session 级的，DB 在用例之间是共享的。不清场的话，
    "只推 1 条"这类断言会被上一条用例遗留的告警打乱，失败信息还会指向无关的地方。
    只改 notified_at、不删行，避免影响 test_observability 之类依赖告警计数的用例。
    """
    session.execute(
        update(AlertEvent)
        .where(AlertEvent.notified_at.is_(None))
        .values(notified_at=datetime.now(UTC))
    )
    session.commit()


def _add_alert(session, *, status: str = "open", code: str = "LLM_UNAVAILABLE") -> AlertEvent:
    alert = AlertEvent(
        id=ulid(),
        alert_no=f"ALERT-{ulid()[-6:]}",
        code=code,
        severity="critical",
        title="LLM 不可用",
        detail="上游连续 5 次 502",
        status=status,
        dedup_key=f"test:{ulid()}",
        created_at=datetime.now(UTC),
    )
    session.add(alert)
    session.flush()
    # get_session() 不做自动提交；不提交的话下一个会话读不到这条，
    # 用例会变成在测"未落库的行"，而生产里告警一定是已落库的。
    session.commit()
    return alert


def test_successful_push_marks_notified_and_skips_next_round(client):
    text = ""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal text
        text = request.read().decode("utf-8")
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    with get_session() as session:
        _drain(session)
        alert = _add_alert(session)
        result = notify.deliver_pending(
            session,
            webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            transport=httpx.MockTransport(handler),
        )
        assert result.sent == 1 and result.failed == 0
        assert alert.notified_at is not None

        # 已推送的不该在下一轮再发一次：重复推送会被群成员当成新故障
        again = notify.deliver_pending(
            session,
            webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            transport=httpx.MockTransport(handler),
        )
        assert again.pending == 0

    # 消息正文里必须带编号，人才能拿着它去系统里 ack
    assert alert.alert_no in text
    assert "LLM 不可用" in text


def test_business_error_in_body_is_treated_as_failure(client):
    def handler(_request: httpx.Request) -> httpx.Response:
        # 企业微信 webhook 失效时就是这种响应：HTTP 200，但 errcode 非 0
        return httpx.Response(200, json={"errcode": 93000, "errmsg": "invalid webhook url"})

    with get_session() as session:
        _drain(session)
        alert = _add_alert(session)
        result = notify.deliver_pending(
            session, webhook="https://example.invalid/hook", transport=httpx.MockTransport(handler)
        )
        assert result.failed == 1 and result.sent == 0
        assert alert.notified_at is None


def test_network_error_leaves_alert_pending_for_retry(client):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with get_session() as session:
        _drain(session)
        alert = _add_alert(session)
        result = notify.deliver_pending(
            session, webhook="https://example.invalid/hook", transport=httpx.MockTransport(handler)
        )
        assert result.failed == 1
        assert alert.notified_at is None

    # 新开一个会话再读：证明"没标记"是落库状态，不是当前会话里的对象属性
    with get_session() as session:
        row = session.execute(select(AlertEvent).where(AlertEvent.id == alert.id)).scalar_one()
        assert row.notified_at is None


def test_missing_webhook_is_reported_not_silently_skipped(client):
    with get_session() as session:
        _drain(session)
        _add_alert(session)
        result = notify.deliver_pending(session, webhook="")
        # 没配通道时既不能假装成功，也不能把消息丢掉：明确报 failed 并给原因
        assert result.failed >= 1
        assert "ALERT_WEBHOOK_URL" in result.skipped_reason


def test_closed_alerts_are_not_pushed(client):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("已关闭的告警不该被推送")

    with get_session() as session:
        _drain(session)
        _add_alert(session, status="closed")
        result = notify.deliver_pending(
            session, webhook="https://example.invalid/hook", transport=httpx.MockTransport(handler)
        )
        assert result.pending == 0


def test_message_is_truncated_to_wecom_limit():
    long_alert = AlertEvent(
        id=ulid(),
        alert_no="ALERT-TRUNC",
        code="X",
        severity="warning",
        title="超长",
        detail="很长的正文" * 2000,
        status="open",
        created_at=datetime.now(UTC),
    )
    message = notify.format_message(long_alert)
    # 企业微信单条上限 4096 字节，超了会整条被拒
    assert len(message.encode("utf-8")) <= notify.MAX_CONTENT_BYTES + 32
    assert "已截断" in message
