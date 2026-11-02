"""登录、登出、当前身份、改密。

登录接口本身**不走 `Ctx` 依赖**——它正是用来换取身份的，如果它也要求身份，
就成了先有鸡还是先有蛋。代价是这个接口必须自己做会话管理与审计，
所以它只依赖 `get_db`，并显式记录 IP 与 User-Agent。
"""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from apps.api.deps import Ctx, get_db
from apps.api.envelope import build_meta, ok, respond
from core.auth import rbac, service
from core.auth.password import validate_password_strength
from core.auth.token import revoke_all_tokens
from core.config import get_settings
from core.errors import ApiError, invalid_argument
from core.ids import ulid

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)
    # 登录页选中的部门。可选是为了不破坏脚本/冒烟测试的旧调用方式；
    # 前端一律带上，后端在这个字段存在时强制校验归属。
    dept_code: str | None = Field(None, max_length=16)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


def _demo_hints_enabled() -> bool:
    """演示账号清单是否下发。

    默认在 dev / 无 AUTH_SECRET 的环境下开启，生产部署可用 `WH_DEMO_HINTS=0` 关掉。
    这个开关的意义不在于"藏密码"（初始口令本来就写在文档里），而在于避免
    在真实客户的登录页上出现"点一下就能进"的按钮。
    """
    flag = os.getenv("WH_DEMO_HINTS", "").strip()
    if flag in ("0", "false", "no"):
        return False
    return flag in ("1", "true", "yes") or not os.getenv("AUTH_SECRET", "").strip()


@router.post("/login")
def login(
    payload: LoginRequest,
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> dict:
    settings = get_settings()
    try:
        result = service.authenticate(
            session,
            username=payload.username,
            password=payload.password,
            secret=settings.auth_secret,
            dept_code=payload.dept_code,
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
            ttl_seconds=settings.token_ttl_seconds,
        )
    except ApiError:
        # 登录失败要留痕，但失败响应会让整个请求回滚（见 deps.finalize_request）。
        # 「谁在什么时候用哪个 IP 试了哪个账号」恰恰是安全审计最该留下的东西，
        # 所以这里单独提交一次——本次请求除了这条审计与失败计数，没有别的写入。
        session.commit()
        raise
    trace_id = getattr(request.state, "trace_id", None) or ulid()
    return ok(
        {
            "token": result.token,
            "token_type": "Bearer",
            "expires_at": result.expires_at,
            "profile": result.profile,
        },
        # 登录响应刻意不查业务快照：登录不该因为快照表为空而失败。
        build_meta(trace_id=trace_id, session=None),
    )


@router.post("/logout")
def logout(ctx: Ctx) -> dict:
    """登出 = 把该账号的令牌版本 +1。

    不做"把令牌加黑名单"，因为版本号方案天然覆盖了它：一条 UPDATE 就让
    这个账号在所有设备上的所有历史令牌同时失效，不需要额外维护一张
    会无限增长的黑名单表。
    """
    user = service.get_user(ctx.session, ctx.user_id) if ctx.user_id else None
    if user is not None:
        revoke_all_tokens(user)
        ctx.session.flush()
    return respond(ctx, {"ok": True})


@router.get("/me")
def me(ctx: Ctx) -> dict:
    """当前身份。前端每次刷新都调它来重建菜单——不信任 localStorage 里的副本。"""
    if not ctx.user_id:
        # dev / token 模式没有真实账号，返回一个由静态身份拼出来的等价结构，
        # 让前端逻辑只有一条分支。
        return respond(
            ctx,
            {
                "user_id": "",
                "username": ctx.username,
                "display_name": ctx.display_name,
                "email": None,
                "dept": {
                    "code": ctx.dept,
                    "name": rbac.DEPT_BY_CODE.get(ctx.dept, {}).get("name", ctx.dept or "静态账号"),
                    "short_name": rbac.DEPT_BY_CODE.get(ctx.dept, {}).get("short_name", ctx.dept or "静态"),
                    "color": rbac.DEPT_BY_CODE.get(ctx.dept, {}).get("color", "default"),
                    "description": "",
                },
                "role": {"code": ctx.role, "name": ctx.role, "description": "静态令牌 / 调试身份"},
                "permissions": sorted(ctx.permissions),
                "permission_groups": service.group_permissions(sorted(ctx.permissions)),
                "status": "active",
                "must_change_password": False,
                "last_login_at": None,
            },
        )
    user = service.get_user(ctx.session, ctx.user_id)
    return respond(ctx, service.profile_of(ctx.session, user))


@router.post("/password")
def change_password(payload: ChangePasswordRequest, ctx: Ctx) -> dict:
    if not ctx.user_id:
        raise invalid_argument("静态令牌身份不支持改密，请使用登录账号")
    problems = validate_password_strength(payload.new_password)
    if problems:
        raise invalid_argument("新口令不符合要求：" + "；".join(problems))
    user = service.get_user(ctx.session, ctx.user_id)
    service.change_password(
        ctx.session,
        user,
        old_password=payload.old_password,
        new_password=payload.new_password,
    )
    # 改密会让当前令牌一起失效，前端必须重新登录。这里明说，避免前端以为
    # 只是"操作成功"然后下一个请求突然 401 让人困惑。
    return respond(ctx, {"ok": True, "relogin_required": True})


@router.get("/permissions")
def permission_dictionary(ctx: Ctx) -> dict:
    """权限点字典：把 `replenishment:run` 这样的代码翻成中文名与说明。

    任何登录用户都能读——它描述的是"系统里有哪些权限"，不是"谁被授予了哪些"。
    普通用户需要它才能在自己的账号页看到"我到底能做什么"，而不是一串英文冒号。
    """
    ctx.require("read")
    groups: dict[str, list[dict]] = {}
    for item in rbac.PERMISSIONS:
        groups.setdefault(item["group"], []).append(
            {"code": item["code"], "name": item["name"], "description": item["description"]}
        )
    return respond(ctx, groups)


@router.get("/departments")
def public_departments(session: Annotated[Session, Depends(get_db)], request: Request) -> dict:
    """登录页用的部门清单（公开）。

    只暴露部门名称与职责描述，不含任何人员或权限信息。
    """
    rows = service.list_departments(session)
    trace_id = getattr(request.state, "trace_id", None) or ulid()
    return ok(rows, build_meta(trace_id=trace_id, session=None))


@router.get("/demo-accounts")
def demo_accounts(
    session: Annotated[Session, Depends(get_db)],
    request: Request,
    dept_code: str | None = None,
) -> dict:
    """演示账号：姓名 + 部门 + 角色 + 口令。

    这是本系统唯一一处"主动暴露口令"的地方，且受 `_demo_hints_enabled()` 控制。
    它存在的理由是答辩场景需要快速切换身份，而不是让评审真的去记九个账号。

    `dept_code` 用于让登录页只取当前选中部门的账号——把「分部门登录」这件事
    做在接口上，而不是让前端拉全量再自己过滤：部门清单一旦变大，全量下发
    就等于把组织架构和所有人的角色一起交给了未登录页面。
    """
    trace_id = getattr(request.state, "trace_id", None) or ulid()
    if not _demo_hints_enabled():
        return ok({"enabled": False, "accounts": []}, build_meta(trace_id=trace_id, session=None))

    wanted = (dept_code or "").strip().upper() or None
    accounts = []
    for item in service.DEMO_USERS:
        user = service.get_user_by_username(session, item["username"])
        if user is None:
            continue
        if wanted and user.dept_code != wanted:
            continue
        dept = rbac.DEPT_BY_CODE.get(user.dept_code, {})
        role = rbac.ROLE_BY_CODE.get(user.role_code, {})
        accounts.append(
            {
                "username": user.username,
                "display_name": user.display_name,
                "password": service.INITIAL_PASSWORD,
                "dept_code": user.dept_code,
                "dept_name": dept.get("name", user.dept_code),
                "dept_color": dept.get("color", "default"),
                "role_code": user.role_code,
                "role_name": role.get("name", user.role_code),
                "permission_count": len(service.permissions_of(session, user.role_code)),
            }
        )
    return ok({"enabled": True, "accounts": accounts}, build_meta(trace_id=trace_id, session=None))
