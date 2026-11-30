"""保留期表的加载与执行。

表里的数据**不是研发写的**：`deploy/privacy/retention.yaml` 由法务提供，
代码只做三件事——校验形状、按规则查有没有未到期的记录、给出阻挡理由。
`approved: false` 时视为无有效规则，并默认阻挡所有删除；这样"表还没填"
不会被误读成"什么都可以删"。

没支持的数据类型不会静默放行：返回"需人工确认"并阻挡。安全默认值必须
偏向不删除——删除不可逆，慢一天可以补，删错了补不回来。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import ActionLog, AppFile, Approval, FinPaymentRequest, LoginAudit

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_FILE = ROOT / "deploy" / "privacy" / "retention.yaml"


@dataclass(frozen=True)
class RetentionRule:
    data_type: str
    label: str
    retention_days: int
    legal_basis: str
    blocks_erase: bool

    def cutoff(self, now: datetime) -> datetime:
        return now - timedelta(days=self.retention_days)


@dataclass(frozen=True)
class RetentionPolicy:
    source: str
    approved: bool
    default_blocks_erase: bool
    rules: tuple[RetentionRule, ...]

    @property
    def effective_rules(self) -> tuple[RetentionRule, ...]:
        return self.rules if self.approved else ()


def _empty_policy(path: Path, reason: str) -> RetentionPolicy:
    return RetentionPolicy(
        source=str(path),
        approved=False,
        default_blocks_erase=True,
        rules=(),
    )


def load_policy(path: Path | None = None) -> RetentionPolicy:
    """读表并校验形状。坏表按"未批准"处理，不让一份写错的 yaml 变成放行。"""
    file = path or DEFAULT_POLICY_FILE
    if not file.exists():
        return _empty_policy(file, "文件不存在")
    try:
        raw: Any = yaml.safe_load(file.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return _empty_policy(file, "无法解析")
    if not isinstance(raw, dict) or raw.get("version") != 1:
        return _empty_policy(file, "版本不支持")

    rules: list[RetentionRule] = []
    seen: set[str] = set()
    for item in raw.get("rules") or []:
        if not isinstance(item, dict):
            return _empty_policy(file, "规则不是对象")
        data_type = str(item.get("data_type") or "").strip()
        days = item.get("retention_days")
        if not data_type or data_type in seen:
            return _empty_policy(file, "data_type 为空或重复")
        if not isinstance(days, int) or isinstance(days, bool) or days < 0:
            return _empty_policy(file, f"{data_type} 的 retention_days 非法")
        seen.add(data_type)
        rules.append(
            RetentionRule(
                data_type=data_type,
                label=str(item.get("label") or data_type),
                retention_days=days,
                legal_basis=str(item.get("legal_basis") or ""),
                blocks_erase=bool(item.get("blocks_erase", True)),
            )
        )

    return RetentionPolicy(
        source=str(file),
        approved=bool(raw.get("approved", False)),
        default_blocks_erase=bool(raw.get("default_blocks_erase", True)),
        rules=tuple(rules),
    )


def _count_active(
    session: Session,
    model: Any,
    actor_column: Any,
    actor: str,
    cutoff: datetime,
    *,
    deleted_column: Any | None = None,
) -> int:
    stmt = select(func.count()).select_from(model).where(actor_column == actor)
    stmt = stmt.where(model.created_at > cutoff) if hasattr(model, "created_at") else stmt
    if deleted_column is not None:
        stmt = stmt.where(deleted_column.is_(None))
    return int(session.execute(stmt).scalar_one() or 0)


CHECKERS: dict[str, Callable[[Session, str, datetime], int]] = {
    "audit_log": lambda s, a, c: _count_active(s, ActionLog, ActionLog.decision_by, a, c),
    "login_audit": lambda s, a, c: int(session_count(s, LoginAudit, LoginAudit.username, a, c, LoginAudit.at)),
    "attachment": lambda s, a, c: _count_active(s, AppFile, AppFile.uploaded_by, a, c, AppFile.deleted_at),
    "approval": lambda s, a, c: _count_active(s, Approval, Approval.requested_by, a, c),
    "finance_document": lambda s, a, c: _count_active(s, FinPaymentRequest, FinPaymentRequest.applicant, a, c),
}


def session_count(session: Session, model: Any, column: Any, actor: str, cutoff: datetime, at_column: Any) -> int:
    return int(
        session.execute(select(func.count()).select_from(model).where(column == actor, at_column > cutoff)).scalar_one()
        or 0
    )


def evaluate(
    session: Session, policy: RetentionPolicy, *, username: str, user_id: str, now: datetime
) -> list[dict[str, str]]:
    """返回阻挡理由列表；空列表表示没有保留义务挡着。

    `user_id` 目前不参与查询（现有业务表都以 username 记操作人），保留在签名里
    是为了法务表补充"按主体 id 关联"的规则时不必改调用方。
    """
    if not policy.approved:
        if not policy.default_blocks_erase:
            return []
        return [
            {
                "data_type": "policy",
                "label": "保留期表未获法务批准",
                "legal_basis": "deploy/privacy/retention.yaml 的 approved=false",
                "detail": "按安全默认阻挡删除；填表并签字后再执行",
                "retention_until": "",
            }
        ]

    blockers: list[dict[str, str]] = []
    for rule in policy.effective_rules:
        if not rule.blocks_erase:
            continue
        checker = CHECKERS.get(rule.data_type)
        if checker is None:
            blockers.append(
                {
                    "data_type": rule.data_type,
                    "label": rule.label,
                    "legal_basis": rule.legal_basis,
                    "detail": "尚无自动检查器，需人工确认后才能删除",
                    "retention_until": "",
                }
            )
            continue
        count = checker(session, username, rule.cutoff(now))
        if count:
            blockers.append(
                {
                    "data_type": rule.data_type,
                    "label": rule.label,
                    "legal_basis": rule.legal_basis,
                    "detail": f"仍有 {count} 条未过保留期（{rule.retention_days} 天）的记录",
                    "retention_until": rule.cutoff(now).isoformat(),
                }
            )
    return blockers
