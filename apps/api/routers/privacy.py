"""个人信息权利接口：导出、受理、批准、执行删除。

权限分两档：`privacy:read` 只能导出与受理，`privacy:erase` 才能批准与执行。
批准人与受理人必须是**不同账号**，这条在 `core/privacy/service.py` 按 user_id
校验——权限矩阵描述"能做什么"，描述不了"必须是两个人"。

删除请求在法务保留期表未获批准时会转 `blocked_retention` 并返回阻挡理由；
这不是失败响应，处理人能看到"为什么没删、什么时候能删"。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from apps.api import audit
from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.config import get_settings
from core.privacy.service import approve_request, build_export, create_request, execute_erase, get_request

router = APIRouter(prefix="/privacy", tags=["privacy"])


class PrivacyRequestCreate(BaseModel):
    subject: str = Field(min_length=1, description="主体用户名")
    kind: str = Field(description="export / erase")
    legal_basis: str = Field(default="", description="依据条款原文，由受理人填写")


class ErasePayload(BaseModel):
    request_no: str = Field(min_length=1)


@router.get("/export")
def export_subject(ctx: Ctx, subject: str = Query(min_length=1)) -> Response:
    """导出主体档案 + 以其为操作人的审计/运行/审批/附件清单。

    响应直接是 zip（不是统一 envelope）：它是给人下载的文件，套一层 JSON
    会让浏览器拿到的 Content-Type 完全不对。导出动作本身写审计链。
    """
    ctx.require_perm("privacy:read")
    bundle = build_export(ctx.session, username=subject, now=ctx.clock.now())
    audit.record(
        ctx,
        "privacy_exported",
        {"subject_hash": bundle.manifest["subject_hash"], "counts": bundle.manifest["counts"]},
    )
    return Response(
        content=bundle.data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{bundle.filename}"'},
    )


@router.post("/requests")
def create_privacy_request(payload: PrivacyRequestCreate, ctx: Ctx) -> dict:
    ctx.require_perm("privacy:read")
    days = get_settings().privacy_request_days
    request = create_request(
        ctx.session,
        username=payload.subject,
        kind=payload.kind,
        legal_basis=payload.legal_basis,
        handler=ctx.actor,
        now=ctx.clock.now(),
        days=days,
    )
    audit.record(
        ctx,
        "privacy_request_received",
        {"request_no": request.request_no, "kind": request.kind, "due_at": request.due_at.isoformat()},
    )
    return respond(ctx, _request_row(request))


@router.get("/requests/{request_no}")
def get_privacy_request(request_no: str, ctx: Ctx) -> dict:
    ctx.require_perm("privacy:read")
    return respond(ctx, _request_row(get_request(ctx.session, request_no)))


@router.post("/requests/{request_no}/approve")
def approve_privacy_request(request_no: str, ctx: Ctx) -> dict:
    ctx.require_perm("privacy:erase")
    request = approve_request(ctx.session, request_no, approver=ctx.actor, approver_id=ctx.user_id, now=ctx.clock.now())
    audit.record(ctx, "privacy_request_approved", {"request_no": request.request_no, "approver": ctx.actor})
    return respond(ctx, _request_row(request))


@router.post("/erase")
def erase(payload: ErasePayload, ctx: Ctx) -> dict:
    ctx.require_perm("privacy:erase")
    settings = get_settings()
    policy_file = Path(settings.privacy_retention_file)
    if not policy_file.is_absolute():
        policy_file = settings.root / policy_file
    result = execute_erase(
        ctx.session,
        payload.request_no,
        actor=ctx.actor,
        now=ctx.clock.now(),
        policy_file=policy_file,
    )
    # 只在成功后追加：审计链是对抗删除的，写一条"删除了但没删成"的记录
    # 比没写更糟——事后无法解释为什么日志说删了、账号还在。
    audit.record(ctx, "privacy_erase_executed", result)
    return respond(ctx, result)


def _request_row(request) -> dict:
    return {
        "request_no": request.request_no,
        "subject_id": request.subject_id,
        "kind": request.kind,
        "status": request.status,
        "legal_basis": request.legal_basis,
        "handler": request.handler,
        "approver": request.approver,
        "reason": request.reason,
        "received_at": request.received_at.isoformat(),
        "due_at": request.due_at.isoformat(),
        "decided_at": request.decided_at.isoformat() if request.decided_at else None,
        "completed_at": request.completed_at.isoformat() if request.completed_at else None,
    }
