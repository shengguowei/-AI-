"""把库里的告警推送到外部通道（企业微信群机器人）。

为什么必须外发：告警只写进自己的库，等于"出了事只有主动打开控制台的人才知道"。
值班的前提是**推送能到达人**，而不是页面里有一个红色的数字。

设计上的三个约束：
1. **失败不标记已推送**。标记了就等于"假装通知过了"，这是告警系统最坏的一种谎。
2. **按条推送，不合并成一坨**。合并会让"哪条是新出现的"看不出来，也会在一条超长时
   把其他条一起丢掉。
3. **推送内容里必须带 `alert_no`**。人是靠这个编号去系统里 ack 的；只给标题，
   接到消息的人还得自己翻页面找。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import AlertEvent

# 企业微信 markdown 单条上限 4096 字节；留 200 字节给固定前缀，正文按 3600 截。
MAX_CONTENT_BYTES = 3_600
DEFAULT_TIMEOUT = 5.0

SEVERITY_ICON = {"critical": "🔴", "warning": "🟠", "info": "🔵"}


@dataclass
class DeliveryResult:
    pending: int = 0
    sent: int = 0
    failed: int = 0
    skipped_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pending": self.pending,
            "sent": self.sent,
            "failed": self.failed,
            "skipped_reason": self.skipped_reason,
        }


def webhook_from_env() -> str:
    return os.getenv("ALERT_WEBHOOK_URL", "").strip()


def _truncate(text: str, limit: int = MAX_CONTENT_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    # 按字节截断可能切在多字节字符中间，decode 时丢尾即可，不要报错
    return raw[:limit].decode("utf-8", errors="ignore") + "…（已截断）"


def format_message(alert: AlertEvent) -> str:
    icon = SEVERITY_ICON.get(alert.severity, "⚪")
    lines = [
        f"{icon} **{alert.title}**",
        f"> 编号：`{alert.alert_no}`　级别：{alert.severity}",
        f"> 代码：`{alert.code}`",
        f"> 时间：{(alert.created_at or datetime.now(UTC)).strftime('%Y-%m-%d %H:%M:%S')} UTC",
    ]
    if alert.detail:
        lines.append("")
        lines.append(alert.detail)
    if alert.ref_type and alert.ref_id:
        lines.append("")
        lines.append(f"关联：{alert.ref_type} `{alert.ref_id}`")
    return _truncate("\n".join(lines))


def pending_alerts(session: Session, *, limit: int = 20) -> list[AlertEvent]:
    """未推送且未关闭的告警，按时间正序——先把旧的推出去，避免新告警把旧的挤掉。"""
    stmt = (
        select(AlertEvent)
        .where(AlertEvent.notified_at.is_(None), AlertEvent.status != "closed")
        .order_by(AlertEvent.created_at.asc(), AlertEvent.id)
        .limit(limit)
    )
    return list(session.execute(stmt).scalars().all())


def deliver_pending(
    session: Session,
    *,
    webhook: str | None = None,
    limit: int = 20,
    timeout: float = DEFAULT_TIMEOUT,
    transport: httpx.BaseTransport | None = None,
) -> DeliveryResult:
    """推送并在成功后写 `notified_at`。

    `transport` 是给测试注入的：告警通道的正确性不能靠"真的发一条到群里"来验证，
    那样既不可重复，也会在 CI 里给同事刷屏。
    """
    url = webhook or webhook_from_env()
    result = DeliveryResult()
    rows = pending_alerts(session, limit=limit)
    result.pending = len(rows)
    if not rows:
        return result
    if not url:
        result.skipped_reason = "未配置 ALERT_WEBHOOK_URL，告警只落库不外发"
        result.failed = len(rows)
        return result

    with httpx.Client(timeout=timeout, transport=transport) as client:
        for alert in rows:
            payload = {
                "msgtype": "markdown",
                "markdown": {"content": format_message(alert)},
            }
            try:
                response = client.post(url, json=payload)
                body = response.json() if response.content else {}
            except (httpx.HTTPError, ValueError):
                # 网络失败/返回非 JSON：这条留到下一轮重试，绝不标记已推送
                result.failed += 1
                continue
            # 企业微信即使 HTTP 200 也可能在体内报错（如 webhook 失效 errcode!=0）
            if response.status_code == 200 and int(body.get("errcode", 0)) == 0:
                alert.notified_at = datetime.now(UTC)
                session.flush()
                # 必须立刻提交，不能等外层会话结束：本脚本是常驻循环，
                # 不提交的话下一轮查出来还是"未推送"，同一批告警每 60 秒刷一次群。
                session.commit()
                result.sent += 1
            else:
                result.failed += 1

    return result
