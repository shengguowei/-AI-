"""组织与账号管理：部门、角色、权限矩阵、账号生命周期。

这一组接口与业务接口的分界线很清楚：**它们管的是"谁能进来、进来能看到什么"**，
所以全部强制走后端权限校验（`user:manage` / `role:manage`），不依赖前端隐藏菜单。

这是本次改造里唯一一处没有按"菜单级隔离"简化处理的地方，理由是：
如果连账号管理都能被前端绕过，那么前面所有部门划分都只是界面上的装饰，
任何人都可以给自己开一个管理员账号，再刷新一下页面——隔离就没发生过。
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.auth import service
from core.auth.password import validate_password_strength
from core.errors import gone, invalid_argument

router = APIRouter(prefix="/org", tags=["org"])


class CreateUserRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    display_name: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)
    dept_code: str = Field(..., min_length=2, max_length=16)
    role_code: str = Field(..., min_length=2, max_length=32)
    email: str | None = None
    phone: str | None = None
    must_change_password: bool = True


class UpdateUserRequest(BaseModel):
    display_name: str | None = Field(None, min_length=1, max_length=64)
    email: str | None = None
    phone: str | None = None
    dept_code: str | None = None
    role_code: str | None = None
    status: str | None = None


class ResetPasswordRequest(BaseModel):
    new_password: str | None = Field(None, min_length=8, max_length=128)


class SetPermissionsRequest(BaseModel):
    permissions: list[str]


@router.get("/departments")
def departments(ctx: Ctx) -> dict:
    ctx.require_perm("user:manage")
    return respond(ctx, service.list_departments(ctx.session))


@router.get("/roles")
def roles(ctx: Ctx) -> dict:
    # 用户表单要选角色，所以"能管用户"就必须能读角色清单。
    if not (ctx.has_perm("user:manage") or ctx.has_perm("role:manage")):
        ctx.require_perm("role:manage")
    return respond(ctx, service.list_roles(ctx.session))


@router.get("/permissions")
def permissions(ctx: Ctx) -> dict:
    ctx.require_perm("role:manage")
    return respond(ctx, service.list_permissions(ctx.session))


@router.put("/roles/{role_code}/permissions")
def set_permissions(role_code: str, payload: SetPermissionsRequest, ctx: Ctx) -> dict:
    ctx.require_perm("role:manage")
    data = service.set_role_permissions(
        ctx.session,
        role_code,
        payload.permissions,
        actor=ctx.actor,
    )
    return respond(ctx, data)


@router.get("/users")
def users(ctx: Ctx, dept_code: str | None = None, keyword: str | None = None) -> dict:
    ctx.require_perm("user:manage")
    return respond(ctx, service.list_users(ctx.session, dept_code=dept_code, keyword=keyword))


@router.post("/users")
def create_user(payload: CreateUserRequest, ctx: Ctx) -> dict:
    ctx.require_perm("user:manage")
    problems = validate_password_strength(payload.password)
    if problems:
        raise invalid_argument("初始口令不符合要求：" + "；".join(problems))
    user = service.create_user(
        ctx.session,
        username=payload.username,
        display_name=payload.display_name,
        password=payload.password,
        dept_code=payload.dept_code,
        role_code=payload.role_code,
        email=payload.email,
        phone=payload.phone,
        must_change_password=payload.must_change_password,
        created_by=ctx.actor,
    )
    return respond(ctx, service.user_row(ctx.session, user))


@router.patch("/users/{user_id}")
def update_user(user_id: str, payload: UpdateUserRequest, ctx: Ctx) -> dict:
    ctx.require_perm("user:manage")
    user = service.update_user(
        ctx.session,
        user_id,
        display_name=payload.display_name,
        email=payload.email,
        phone=payload.phone,
        dept_code=payload.dept_code,
        role_code=payload.role_code,
        status=payload.status,
    )
    return respond(ctx, service.user_row(ctx.session, user))


@router.delete("/users/{user_id}")
def delete_user(user_id: str, ctx: Ctx) -> dict:
    """物理删号已停用，保留路由只为给老调用方一个明确的 410 与替代路径。

    直接删行会把审计链上的 decision_by 变成悬空用户名，还会把用户名腾出来
    让别人注册冒用。账号注销一律走 /privacy 的申请→批准→匿名化流程。
    """
    ctx.require_perm("user:manage")
    raise gone(
        "账号物理删除已停用",
        "请走个人信息删除流程：申请 → 批准 → 执行匿名化；历史单据保留操作人 id",
        request_flow="POST /api/v1/privacy/requests → POST /api/v1/privacy/requests/{no}/approve → POST /api/v1/privacy/erase",
    )


@router.post("/users/{user_id}/reset-password")
def reset_password(user_id: str, payload: ResetPasswordRequest, ctx: Ctx) -> dict:
    ctx.require_perm("user:manage")
    if payload.new_password:
        problems = validate_password_strength(payload.new_password)
        if problems:
            raise invalid_argument("新口令不符合要求：" + "；".join(problems))
    password = service.reset_password(ctx.session, user_id, new_password=payload.new_password)
    user = service.get_user(ctx.session, user_id)
    return respond(
        ctx,
        {
            "user_id": user_id,
            "username": user.username,
            # 重置后的口令只在这里返回一次，前端必须当场展示给管理员。
            # 库里只有哈希，事后再问是问不出来的。
            "password": password,
            "must_change_password": True,
            "tokens_revoked": True,
        },
    )


@router.get("/login-audits")
def login_audits(ctx: Ctx, limit: int = 50, username: str | None = None) -> dict:
    if not (ctx.has_perm("user:manage") or ctx.has_perm("audit:read")):
        ctx.require_perm("user:manage")
    return respond(ctx, service.login_audits(ctx.session, limit=limit, username=username))
