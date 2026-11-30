"""个人信息导出的组装与删除请求的状态机。

这里的两条硬规矩写在代码里，不靠调用方自觉：

1. **删除不是 `DELETE`。** 账号只做匿名化 + 停用 + 踢下线，历史单据上的操作人
   保留原 id。物理删号会让审计链里出现悬空的人，还会把用户名腾出来给别人冒用。
2. **审计链只追加。** 本模块从不改写 `ActionLog`，也不补算它的 hash；
   执行结果由调用方在成功后追加一条审计，链自己会封存。

保留期未获法务批准时一律阻挡（`retention.evaluate` 的安全默认）。
这不是"功能没做完"，而是删除不可逆——口径未定就执行，属于拿用户数据赌。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import secrets
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.auth.service import get_user_by_username, hash_password
from core.db.models import ActionLog, AgentRun, AppFile, Approval, AppUser, ErasedIdentity, PrivacyRequest
from core.db.sequence import next_code
from core.errors import forbidden, invalid_argument, not_found
from core.ids import ulid
from core.privacy.identity import ERASED_DISPLAY, erased_username, subject_hash
from core.privacy.retention import RetentionPolicy, evaluate, load_policy

EXPORT_LIMIT = 5000
REQUEST_DAYS = 30


@dataclass(frozen=True)
class ExportBundle:
    data: bytes
    filename: str
    manifest: dict[str, Any]


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return str(value)


def _rows(models: list[Any], columns: list[str]) -> tuple[str, list[list[str]]]:
    return ",".join(columns), [[_cell(getattr(row, name, None)) for name in columns] for row in models]


def _csv_bytes(header: str, rows: list[list[str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header.split(",") if header else [])
    writer.writerows(rows)
    # BOM：导出包的第一用户是财务，中文 Windows 的 Excel 不认 UTF-8 裸 CSV
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_export(session: Session, *, username: str, now: datetime) -> ExportBundle:
    """按主体导出。条数写进 manifest，缺哪张表一眼可见。"""
    user = get_user_by_username(session, username)
    if user is None:
        raise not_found("用户", username)

    profile = {
        key: _cell(getattr(user, key, None))
        for key in (
            "id",
            "username",
            "display_name",
            "email",
            "phone",
            "dept_code",
            "role_code",
            "status",
            "created_at",
            "last_login_at",
        )
    }
    # 密码哈希不进导出包：它不属于"个人信息"，而是凭据；放进 zip 只会制造
    # 一个新的、更难管的凭据副本。
    profile_bytes = json.dumps(profile, ensure_ascii=False, indent=2).encode("utf-8")

    logs = list(
        session.execute(
            select(ActionLog)
            .where(ActionLog.decision_by == username)
            .order_by(ActionLog.created_at, ActionLog.id)
            .limit(EXPORT_LIMIT)
        ).scalars()
    )
    trace_ids = {log.trace_id for log in logs if log.trace_id}
    runs = (
        list(
            session.execute(
                select(AgentRun)
                .where(AgentRun.trace_id.in_(trace_ids))
                .order_by(AgentRun.created_at, AgentRun.id)
                .limit(EXPORT_LIMIT)
            ).scalars()
        )
        if trace_ids
        else []
    )
    approvals = list(
        session.execute(
            select(Approval)
            .where((Approval.requested_by == username) | (Approval.decided_by == username))
            .order_by(Approval.created_at, Approval.id)
            .limit(EXPORT_LIMIT)
        ).scalars()
    )
    files = list(
        session.execute(
            select(AppFile).where(AppFile.uploaded_by == username).order_by(AppFile.created_at, AppFile.id).limit(EXPORT_LIMIT)
        ).scalars()
    )

    header, log_rows = _rows(
        logs, ["log_no", "decision", "decision_by", "decision_at", "evidence", "trace_id", "created_at"]
    )
    run_header, run_rows = _rows(
        runs, ["run_id", "agent", "trigger", "status", "trace_id", "degraded", "duration_ms", "created_at"]
    )
    approval_header, approval_rows = _rows(
        approvals,
        ["approval_no", "biz_type", "biz_id", "status", "requested_by", "decided_by", "decided_at", "created_at"],
    )
    file_header, file_rows = _rows(
        files, ["file_no", "filename", "content_type", "size_bytes", "sha256", "biz_type", "biz_ref", "created_at"]
    )

    parts: dict[str, bytes] = {
        "profile.json": profile_bytes,
        "action_log.csv": _csv_bytes(header, log_rows),
        "agent_run.csv": _csv_bytes(run_header, run_rows),
        "approval.csv": _csv_bytes(approval_header, approval_rows),
        "files.csv": _csv_bytes(file_header, file_rows),
    }
    manifest = {
        "subject_id": user.id,
        # 明文用户名只出现在 profile.json（主体本人有权看），manifest 用 hash 便于核对
        "subject_hash": subject_hash(username),
        "generated_at": now.isoformat(),
        "counts": {
            "profile": 1,
            "action_log": len(log_rows),
            "agent_run": len(run_rows),
            "approval": len(approval_rows),
            "files": len(file_rows),
        },
        "truncated_at": EXPORT_LIMIT,
        "note": "本次导出动作本身写在审计链里，action_log 条数不含该动作",
        "files": {name: _sha(data) for name, data in sorted(parts.items())},
    }
    parts["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(parts.items()):
            archive.writestr(name, data)
    return ExportBundle(
        data=buffer.getvalue(),
        filename=f"privacy-export-{now.strftime('%Y%m%d%H%M%S')}.zip",
        manifest=manifest,
    )


def create_request(
    session: Session,
    *,
    username: str,
    kind: str,
    legal_basis: str,
    handler: str,
    now: datetime,
    days: int = REQUEST_DAYS,
    sequence_name: str = "privacy.request",
) -> PrivacyRequest:
    """受理一个请求。handler 是受理人，之后只能由他执行，批准人必须是另一个人。"""
    if kind not in ("export", "erase"):
        raise invalid_argument("请求类型只能是 export 或 erase")
    user = get_user_by_username(session, username)
    if user is None:
        raise not_found("用户", username)
    request = PrivacyRequest(
        id=ulid(),
        request_no=next_code(session, sequence_name, prefix="PR", width=6),
        subject_id=user.id,
        username_hash=subject_hash(user.username),
        kind=kind,
        status="received",
        legal_basis=legal_basis.strip(),
        handler=handler,
        received_at=now,
        due_at=now + timedelta(days=days),
        created_at=now,
    )
    session.add(request)
    session.flush()
    return request


def get_request(session: Session, request_no: str) -> PrivacyRequest:
    request = session.execute(
        select(PrivacyRequest).where(PrivacyRequest.request_no == request_no)
    ).scalar_one_or_none()
    if request is None:
        raise not_found("隐私请求", request_no)
    return request


def approve_request(
    session: Session, request_no: str, *, approver: str, approver_id: str, now: datetime
) -> PrivacyRequest:
    """批准。批准人不能是受理人——同一个人既受理又批准，等于没有审批。"""
    request = get_request(session, request_no)
    if request.status != "received":
        raise invalid_argument(f"请求当前状态 {request.status}，不能批准")
    # jwt 模式按 user_id 判（改名也不影响）；dev / token 模式没有 user_id，
    # 退回 actor 字符串——它在这两种模式下就是身份本身。
    approver_identity = approver_id or approver
    if not approver_identity:
        raise forbidden("批准动作必须携带可识别的账号")
    handler = get_user_by_username(session, request.handler)
    handler_identity = handler.id if handler is not None else request.handler
    if approver_identity == handler_identity or approver == request.handler:
        raise forbidden("批准人不能是受理人", request_no=request_no)
    request.status = "approved"
    request.approver = approver
    request.decided_at = now
    session.flush()
    return request


def execute_erase(
    session: Session,
    request_no: str,
    *,
    actor: str,
    now: datetime,
    policy: RetentionPolicy | None = None,
    policy_file: Path | None = None,
) -> dict[str, Any]:
    """匿名化 + 停用。成功返回给调用方用于写审计的证据。

    保留期阻挡时不抛错：请求转到 `blocked_retention` 并写清依据，
    处理人能看到"为什么没删、什么时候能删"，而不是收到一个 400 后自己去猜。
    """
    request = get_request(session, request_no)
    if request.kind != "erase":
        raise invalid_argument("只有删除请求可以执行匿名化")
    if request.status != "approved":
        raise invalid_argument(f"请求当前状态 {request.status}，不能执行")
    if actor != request.handler:
        raise forbidden("只能由受理人执行删除", request_no=request_no)
    if now > request.due_at:
        request.status = "expired"
        session.flush()
        raise invalid_argument(f"请求已超过 {REQUEST_DAYS} 天时限")

    user = session.get(AppUser, request.subject_id)
    if user is None:
        raise not_found("用户", request.subject_id)
    original_username = user.username

    active_policy = policy or load_policy(policy_file)
    blockers = evaluate(session, active_policy, username=original_username, user_id=user.id, now=now)
    if blockers:
        request.status = "blocked_retention"
        request.reason = json.dumps(blockers, ensure_ascii=False)
        request.completed_at = now
        session.flush()
        return {"request_no": request_no, "status": request.status, "blockers": blockers}

    erased = erased_username(original_username)
    user.username = erased
    user.email = erased
    user.phone = ""
    user.display_name = ERASED_DISPLAY
    user.password_hash = hash_password(secrets.token_urlsafe(32))
    user.status = "disabled"
    user.token_version += 1
    user.last_login_ip = None
    user.last_login_at = None
    user.updated_at = now

    session.add(
        ErasedIdentity(
            id=ulid(),
            username_hash=subject_hash(original_username),
            user_id=user.id,
            request_no=request_no,
            erased_at=now,
            created_at=now,
        )
    )
    request.status = "completed"
    request.reason = "匿名化账号、停用并递增 token_version；历史单据保留操作人 id，审计链只追加"
    request.completed_at = now
    session.flush()
    return {
        "request_no": request_no,
        "status": request.status,
        "subject_id": user.id,
        "erased_username": erased,
        "token_version": user.token_version,
    }


def erased_usernames(session: Session, usernames: list[str]) -> set[str]:
    """挑出历史操作人中已注销的那些，供查询接口显示"已注销用户"。

    库里的明文不动（审计链不能改），只在读的时候按 hash 台账判断该显示什么。
    母钥缺失时返回空集：脱敏失败不该让审计查询整体报错，那会逼着人去直连数据库。
    """
    if not usernames:
        return set()
    try:
        mapping = {subject_hash(name): name for name in set(usernames)}
    except RuntimeError:
        return set()
    rows = (
        session.execute(select(ErasedIdentity.username_hash).where(ErasedIdentity.username_hash.in_(list(mapping))))
        .scalars()
        .all()
    )
    return {mapping[value] for value in rows}
