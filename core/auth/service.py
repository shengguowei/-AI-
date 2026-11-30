"""认证与账号服务层。

这一层的存在理由：路由只做「解析请求 / 返回封套」，把「账号是否锁定、口令对不对、
令牌还能不能用」这些判断放进 service，好处是能脱离 HTTP 单测，
也避免同一套判断在三个路由里各写一遍然后慢慢长歪。

所有对外错误都收敛成**同一句话**「账号或口令不正确」。分开提示"用户不存在"与
"密码错误"是最常见也最没必要的漏洞——它把一个需要猜两件事的问题变成猜一件事。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from core.auth import rbac
from core.auth.password import hash_password, needs_rehash, verify_password
from core.auth.token import TokenError, issue_token, revoke_all_tokens, verify_token
from core.db.models import AppUser, DeptDef, ErasedIdentity, LoginAudit, PermissionDef, RoleDef, RolePermission
from core.errors import ApiError, forbidden, invalid_argument, not_found
from core.privacy.identity import subject_hash

# ---------------------------------------------------------------------------
# 锁定策略
# ---------------------------------------------------------------------------

MAX_FAILED_ATTEMPTS = 5
LOCK_MINUTES = 15
DEFAULT_TTL_SECONDS = 8 * 3600
INITIAL_PASSWORD = "Demo@2026"

# 用户不存在时也要算一次哈希，把「查无此人」和「密码错」的响应时间拉到同一量级。
# 否则攻击者可以用 70ms 与 0.2ms 的差异批量枚举有效账号。
_DUMMY_HASH = hash_password("timing-equalizer-not-a-real-account")

BAD_CREDENTIALS = "账号或口令不正确"
# 部门不符是另一类失败：口令已经对了，问题出在"你走错了门"。
# 这时给一句能指导动作的话，比丢一句"账号或口令不正确"让人反复试密码要有用。
DEPT_MISMATCH = "该账号不属于所选部门，请切换部门后重试"


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite 存回来的是 naive datetime，比较前必须补时区，否则 TypeError。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# 种子
# ---------------------------------------------------------------------------

DEMO_USERS: list[dict[str, str]] = [
    {"username": "admin", "display_name": "系统管理员", "dept": "SYS", "role": "admin", "email": "admin@demo.local"},
    {"username": "zhangwei", "display_name": "张伟", "dept": "EXEC", "role": "exec", "email": "zhangwei@demo.local"},
    {"username": "liuyang", "display_name": "刘洋", "dept": "WH", "role": "wh_manager", "email": "liuyang@demo.local"},
    {
        "username": "wangfang",
        "display_name": "王芳",
        "dept": "WH",
        "role": "wh_operator",
        "email": "wangfang@demo.local",
    },
    {"username": "chenhao", "display_name": "陈浩", "dept": "PUR", "role": "pur_buyer", "email": "chenhao@demo.local"},
    # 采购三级审批链的两个中间签字人。没有这两个账号，分级审批在演示时
    # 只能由 admin 代批——那正好绕过了这套机制想证明的东西。
    {"username": "linna", "display_name": "李娜", "dept": "PUR", "role": "pur_manager", "email": "linna@demo.local"},
    {"username": "zhengkai", "display_name": "郑凯", "dept": "PUR", "role": "pur_head", "email": "zhengkai@demo.local"},
    {
        "username": "zhaomin",
        "display_name": "赵敏",
        "dept": "OPS",
        "role": "ops_specialist",
        "email": "zhaomin@demo.local",
    },
    {"username": "sunli", "display_name": "孙丽", "dept": "CS", "role": "cs_agent", "email": "sunli@demo.local"},
    {
        "username": "zhouqiang",
        "display_name": "周强",
        "dept": "FIN",
        "role": "fin_analyst",
        "email": "zhouqiang@demo.local",
    },
    # 财务主管与财务分析是两个人，不是一个账号的两种权限：录单的人（周强）
    # 不该能改自己录错的历史数字，否则"改过"这件事就没有任何一道痕迹可指。
    # 演示"人工修正"时必须换成这个账号登录，403 才看得见。
    {
        "username": "chenjing",
        "display_name": "陈静",
        "dept": "FIN",
        "role": "fin_controller",
        "email": "chenjing@demo.local",
    },
    {
        "username": "wujun",
        "display_name": "吴军",
        "dept": "LOG",
        "role": "log_coordinator",
        "email": "wujun@demo.local",
    },
]


def seed_org(session: Session, *, now: datetime | None = None) -> dict[str, int]:
    """幂等地写入部门、角色、权限点与演示账号。

    幂等键分别是各自主键，所以重复调用只会补齐新增项，不会覆盖管理员改过的数据。
    这一点很重要：`mock/reset` 会重建业务数据，如果种子顺带把口令重置了，
    演示到一半重启服务就得重新登录，体验极差。
    """
    now = now or _now()
    created = {"dept": 0, "role": 0, "permission": 0, "grant": 0, "user": 0}

    existing_depts = {row.code for row in session.execute(select(DeptDef)).scalars()}
    for item in rbac.DEPARTMENTS:
        if item["code"] in existing_depts:
            continue
        session.add(
            DeptDef(
                code=item["code"],
                name=item["name"],
                short_name=item["short_name"],
                description=item["description"],
                color=item["color"],
                sort=item["sort"],
            )
        )
        created["dept"] += 1
    session.flush()

    existing_roles = {row.code for row in session.execute(select(RoleDef)).scalars()}
    for item in rbac.ROLES:
        if item["code"] in existing_roles:
            # 角色的名称与说明属于"文档"，随代码版本走；权限授予属于"配置"，
            # 归管理员。所以这里只同步文案，绝不动 role_permission——
            # 否则管理员半夜调好的权限会被下一次重启悄悄改回去。
            row = session.get(RoleDef, item["code"])
            if row is not None and (row.name, row.description, row.dept_code) != (
                item["name"],
                item["description"],
                item["dept"],
            ):
                row.name = item["name"]
                row.description = item["description"]
                row.dept_code = item["dept"]
            continue
        session.add(
            RoleDef(
                code=item["code"],
                name=item["name"],
                dept_code=item["dept"],
                description=item["description"],
                is_system=True,
                sort=0,
            )
        )
        created["role"] += 1
    session.flush()

    existing_perms = {row.code for row in session.execute(select(PermissionDef)).scalars()}
    for item in rbac.PERMISSIONS:
        if item["code"] in existing_perms:
            continue
        session.add(
            PermissionDef(
                code=item["code"],
                name=item["name"],
                group_name=item["group"],
                description=item["description"],
                sort=item["sort"],
            )
        )
        created["permission"] += 1
    session.flush()

    granted = {(row.role_code, row.permission_code) for row in session.execute(select(RolePermission)).scalars()}
    for item in rbac.ROLES:
        for perm in item["perms"]:
            if (item["code"], perm) in granted:
                continue
            session.add(RolePermission(role_code=item["code"], permission_code=perm, granted_at=now))
            created["grant"] += 1
    session.flush()

    existing_users = {row.username for row in session.execute(select(AppUser)).scalars()}
    for item in DEMO_USERS:
        if item["username"] in existing_users:
            continue
        session.add(
            AppUser(
                id=f"u-{item['username']}"[:32],
                username=item["username"],
                display_name=item["display_name"],
                email=item["email"],
                password_hash=hash_password(INITIAL_PASSWORD),
                dept_code=item["dept"],
                role_code=item["role"],
                status="active",
                must_change_password=False,
                token_version=0,
                failed_attempts=0,
                created_at=now,
                created_by="seed",
            )
        )
        created["user"] += 1
    session.flush()
    return created


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def get_user_by_username(session: Session, username: str) -> AppUser | None:
    return session.execute(select(AppUser).where(AppUser.username == username.strip().lower())).scalar_one_or_none()


def get_user(session: Session, user_id: str) -> AppUser:
    user = session.get(AppUser, user_id)
    if user is None:
        raise not_found("账号", user_id)
    return user


def permissions_of(session: Session, role_code: str) -> list[str]:
    """角色实际被授予的权限（以数据库为准，不读代码里的定义）。

    每次请求查一次库的代价在这个规模下可以忽略（SQLite 本地索引命中），
    换来的是「管理员改完权限立即生效」。如果哪天要缓存，缓存键必须带一个
    全局版本号，否则撤销权限不会立刻踢掉还在用旧菜单的人。
    """
    rows = session.execute(
        select(RolePermission.permission_code).where(RolePermission.role_code == role_code)
    ).scalars()
    return sorted(rows)


def group_permissions(codes: list[str]) -> list[dict[str, Any]]:
    """把权限点按业务域聚合成前端可直接渲染的清单。

    登录接口要回答的是「这个部门的这个角色能做什么」，而 `aging:run` 这种
    代码回答不了。分组顺序取 rbac 里定义的第一条权限的 sort，保证"仓储"
    永远排在"系统"前面，不会因为权限授予顺序变化而跳来跳去。
    """
    order: dict[str, int] = {}
    buckets: dict[str, list[str]] = {}
    for code in codes:
        item = rbac.PERMISSION_BY_CODE.get(code)
        group = item["group"] if item else "其他"
        if group not in buckets:
            buckets[group] = []
            order[group] = item["sort"] if item else 9999
        buckets[group].append(code)
    return [
        {"group": group, "codes": buckets[group], "count": len(buckets[group])}
        for group in sorted(buckets, key=lambda name: order[name])
    ]


def profile_of(session: Session, user: AppUser) -> dict[str, Any]:
    """登录后前端需要的全部身份信息，一次给全，省掉首屏三次请求。"""
    dept = session.get(DeptDef, user.dept_code)
    role = session.get(RoleDef, user.role_code)
    perms = permissions_of(session, user.role_code)
    return {
        "user_id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "dept": {
            "code": user.dept_code,
            "name": dept.name if dept else user.dept_code,
            "short_name": dept.short_name if dept else user.dept_code,
            "color": dept.color if dept else "default",
            "description": dept.description if dept else "",
        },
        "role": {
            "code": user.role_code,
            "name": role.name if role else user.role_code,
            "description": role.description if role else "",
        },
        "permissions": perms,
        "permission_groups": group_permissions(perms),
        "status": user.status,
        "must_change_password": user.must_change_password,
        "last_login_at": _aware(user.last_login_at).isoformat() if user.last_login_at else None,
    }


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------


@dataclass
class LoginResult:
    token: str
    expires_at: int
    profile: dict[str, Any]


def _audit(
    session: Session,
    *,
    username: str,
    user: AppUser | None,
    success: bool,
    reason: str,
    ip: str | None,
    user_agent: str | None,
    now: datetime,
    dept: str | None = None,
) -> None:
    # 部门不符时记「用户声称的部门」而不是他的真实部门：
    # 审计要回答的是"谁在敲哪个门"，真实归属在 user 表里本来就查得到。
    session.add(
        LoginAudit(
            id=f"la-{now.strftime('%Y%m%d%H%M%S')}-{username[:12]}-{int(now.timestamp() * 1000) % 100000}",
            username=username,
            user_id=user.id if user else None,
            dept_code=dept or (user.dept_code if user else None),
            success=success,
            reason=reason,
            ip=(ip or "")[:64] or None,
            user_agent=(user_agent or "")[:256] or None,
            at=now,
        )
    )


def authenticate(
    session: Session,
    *,
    username: str,
    password: str,
    secret: str,
    dept_code: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: datetime | None = None,
) -> LoginResult:
    """校验口令与部门归属并签发令牌。任何失败都抛 401，同时写一条审计。

    `dept_code` 是登录页选中的部门。它不改变"这个人是谁"，只回答
    "他是不是从这个部门的门走进来的"——同一个账号被别的部门入口登录，
    在真实组织里就是一件需要解释的事，所以直接在认证层拦掉并留痕。
    """
    now = now or _now()
    username = (username or "").strip().lower()

    def fail(
        reason: str, user: AppUser | None = None, *, message: str = BAD_CREDENTIALS, dept: str | None = None
    ) -> ApiError:
        _audit(
            session,
            username=username,
            user=user,
            success=False,
            reason=reason,
            ip=ip,
            user_agent=user_agent,
            now=now,
            dept=dept,
        )
        session.flush()
        return ApiError(401, "WH-401-UNAUTHENTICATED", message, {"reason": reason})

    user = get_user_by_username(session, username)
    if user is None:
        verify_password(password, _DUMMY_HASH)  # 时序对齐，见文件头
        raise fail("no_such_user")

    locked_until = _aware(user.locked_until)
    if locked_until and locked_until > now:
        # 锁定期间不校验口令，也不加计数：否则攻击者可以靠"锁了还继续试"延长锁定，
        # 把一次误锁变成永久锁死。
        raise fail("locked", user)

    if user.status != "active":
        raise fail("disabled", user)

    if not verify_password(password, user.password_hash):
        user.failed_attempts = int(user.failed_attempts or 0) + 1
        if user.failed_attempts >= MAX_FAILED_ATTEMPTS:
            user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            user.failed_attempts = 0  # 锁定期结束后重新计数，而不是一解锁就再锁
        raise fail("bad_password", user)

    # 部门校验**必须**放在口令之后。若先校验部门，攻击者拿一个已知错误的口令
    # 挨个部门试，就能靠"部门不符"与"口令错误"两种响应的差异判断出这个账号
    # 属于哪个部门——又是一次账号枚举。放到这里，能收到这条错误的人已经证明
    # 自己知道口令，此时告诉他走错了门不泄露任何东西。
    if dept_code:
        claimed = dept_code.strip().upper()
        if claimed != user.dept_code:
            # 不累加失败次数：口令是对的。否则知道口令的人用错部门连点五次，
            # 就能把同事的账号锁 15 分钟——一个不该存在的拒绝服务面。
            raise fail("dept_mismatch", user, message=DEPT_MISMATCH, dept=claimed)

    # 成功：清计数、升哈希、记录来源
    user.failed_attempts = 0
    user.locked_until = None
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = now
    user.last_login_ip = (ip or "")[:64] or None
    user.updated_at = now

    token, expires_at = issue_token(
        secret=secret,
        user_id=user.id,
        username=user.username,
        role=user.role_code,
        dept=user.dept_code,
        token_version=int(user.token_version or 0),
        ttl_seconds=ttl_seconds,
        now=int(now.timestamp()),
    )
    _audit(session, username=username, user=user, success=True, reason="ok", ip=ip, user_agent=user_agent, now=now)
    session.flush()
    return LoginResult(token=token, expires_at=expires_at, profile=profile_of(session, user))


def identity_from_token(session: Session, token: str, *, secret: str) -> tuple[AppUser, list[str]]:
    """令牌 → (账号, 权限)。令牌本身不携带权限，权限现查，保证撤销即时生效。"""
    try:
        claims = verify_token(token, secret=secret)
    except TokenError as exc:
        raise ApiError(401, "WH-401-UNAUTHENTICATED", exc.message, {"reason": exc.reason}) from exc

    user = session.get(AppUser, str(claims["sub"]))
    if user is None:
        raise ApiError(401, "WH-401-UNAUTHENTICATED", "账号不存在", {"reason": "user_gone"})
    if user.status != "active":
        raise ApiError(401, "WH-401-UNAUTHENTICATED", "账号已停用", {"reason": "disabled"})
    if int(claims.get("ver", -1)) != int(user.token_version or 0):
        # 改密 / 停用后旧令牌走到这里。这是「无状态令牌 + 版本号」方案的兑现点。
        raise ApiError(401, "WH-401-UNAUTHENTICATED", "登录状态已失效，请重新登录", {"reason": "stale_token"})
    return user, permissions_of(session, user.role_code)


# ---------------------------------------------------------------------------
# 账号管理
# ---------------------------------------------------------------------------


def create_user(
    session: Session,
    *,
    username: str,
    display_name: str,
    password: str,
    dept_code: str,
    role_code: str,
    email: str | None = None,
    phone: str | None = None,
    must_change_password: bool = True,
    created_by: str | None = None,
    now: datetime | None = None,
) -> AppUser:
    now = now or _now()
    username = (username or "").strip().lower()
    if len(username) < 3 or not username.replace("_", "").replace(".", "").isalnum():
        raise invalid_argument("用户名至少 3 位，且只能包含字母、数字、下划线、点")
    if get_user_by_username(session, username) is not None:
        raise ApiError(409, "WH-409-DUPLICATE", f"用户名 {username} 已存在", {"username": username})
    # 匿名化会把原用户名腾出来。只查 app_user 的话，注销账号的名字立刻能被别人
    # 注册，而历史流水里那些同名操作看上去就成了新人的行为——等于冒用。
    try:
        username_hash = subject_hash(username)
    except RuntimeError:
        # 开发档可以不配母钥；那时也不可能有注销台账。prod 档位会强制校验母钥，
        # 不会走到这条分支——不能让"脱敏查重"反过来挡住所有账号创建。
        username_hash = ""
    if username_hash:
        erased = session.execute(select(ErasedIdentity.id).where(ErasedIdentity.username_hash == username_hash)).first()
        if erased is not None:
            raise ApiError(
                409,
                "WH-409-DUPLICATE",
                f"用户名 {username} 已注销，不能重新注册",
                {"username": username, "reason": "erased_identity"},
            )
    if session.get(DeptDef, dept_code) is None:
        raise invalid_argument(f"部门 {dept_code} 不存在")
    role = session.get(RoleDef, role_code)
    if role is None:
        raise invalid_argument(f"角色 {role_code} 不存在")
    if role.dept_code != dept_code:
        # 允许跨部门配置会把「部门」这个概念彻底架空：客服部的人挂着财务角色，
        # 审计时就无法回答"这个部门到底谁有权限"。
        raise invalid_argument(f"角色 {role_code} 属于 {role.dept_code}，不能分配给 {dept_code} 的账号")

    from core.ids import ulid

    user = AppUser(
        id=ulid(),
        username=username,
        display_name=(display_name or username).strip(),
        email=email,
        phone=phone,
        password_hash=hash_password(password),
        dept_code=dept_code,
        role_code=role_code,
        status="active",
        must_change_password=must_change_password,
        token_version=0,
        failed_attempts=0,
        created_at=now,
        updated_at=now,
        created_by=created_by,
    )
    session.add(user)
    session.flush()
    return user


def update_user(
    session: Session,
    user_id: str,
    *,
    display_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    dept_code: str | None = None,
    role_code: str | None = None,
    status: str | None = None,
    now: datetime | None = None,
) -> AppUser:
    """改资料 / 调岗 / 停用。任何影响权限来源的变更都会让旧令牌失效。"""
    now = now or _now()
    user = get_user(session, user_id)
    touched_identity = False

    if display_name is not None:
        user.display_name = display_name.strip()
    if email is not None:
        user.email = email
    if phone is not None:
        user.phone = phone

    if dept_code is not None and dept_code != user.dept_code:
        if session.get(DeptDef, dept_code) is None:
            raise invalid_argument(f"部门 {dept_code} 不存在")
        user.dept_code = dept_code
        touched_identity = True

    if role_code is not None and role_code != user.role_code:
        role = session.get(RoleDef, role_code)
        if role is None:
            raise invalid_argument(f"角色 {role_code} 不存在")
        if role.dept_code != user.dept_code:
            raise invalid_argument(f"角色 {role_code} 属于 {role.dept_code}，不能分配给 {user.dept_code} 的账号")
        user.role_code = role_code
        touched_identity = True

    if status is not None:
        if status not in ("active", "disabled"):
            raise invalid_argument("状态只能是 active 或 disabled")
        if status != user.status:
            user.status = status
            touched_identity = True

    if touched_identity:
        # 调岗、改角色、停用都属于"这个人现在代表什么"发生了变化，
        # 旧令牌里的 rol / dep 声明已经过期，必须连同版本号一起作废。
        revoke_all_tokens(user)
        user.failed_attempts = 0
        user.locked_until = None

    user.updated_at = now
    session.flush()
    return user


def reset_password(
    session: Session,
    user_id: str,
    *,
    new_password: str | None = None,
    now: datetime | None = None,
) -> str:
    """管理员重置口令，返回新口令（仅在生成时才有值）。旧令牌全部失效。"""
    now = now or _now()
    user = get_user(session, user_id)
    password = new_password or INITIAL_PASSWORD
    user.password_hash = hash_password(password)
    user.must_change_password = True
    user.failed_attempts = 0
    user.locked_until = None
    revoke_all_tokens(user)
    user.updated_at = now
    session.flush()
    return password


def change_password(
    session: Session,
    user: AppUser,
    *,
    old_password: str,
    new_password: str,
    now: datetime | None = None,
) -> None:
    now = now or _now()
    if not verify_password(old_password, user.password_hash):
        raise ApiError(401, "WH-401-UNAUTHENTICATED", "原口令不正确", {"reason": "bad_password"})
    if old_password == new_password:
        raise invalid_argument("新口令不能与原口令相同")
    user.password_hash = hash_password(new_password)
    user.must_change_password = False
    revoke_all_tokens(user)
    user.updated_at = now
    session.flush()


def list_users(session: Session, *, dept_code: str | None = None, keyword: str | None = None) -> list[dict[str, Any]]:
    # 按部门的业务顺序排（仓储→采购→运营→客服→财务→物流→管理层→系统），
    # 而不是按 dept_code 字母序——后者在演示时会呈现一个看起来随机的顺序，
    # 评审第一反应是"你们这个列表是不是没排序"。
    stmt = select(AppUser).join(DeptDef, DeptDef.code == AppUser.dept_code).order_by(DeptDef.sort, AppUser.username)
    if dept_code:
        stmt = stmt.where(AppUser.dept_code == dept_code)
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(
            func.lower(AppUser.username).like(like.lower()) | func.lower(AppUser.display_name).like(like.lower())
        )
    rows = session.execute(stmt).scalars().all()
    return [user_row(session, row) for row in rows]


def user_row(session: Session, user: AppUser) -> dict[str, Any]:
    dept = session.get(DeptDef, user.dept_code)
    role = session.get(RoleDef, user.role_code)
    locked_until = _aware(user.locked_until)
    return {
        "user_id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "phone": user.phone,
        "dept_code": user.dept_code,
        "dept_name": dept.name if dept else user.dept_code,
        "role_code": user.role_code,
        "role_name": role.name if role else user.role_code,
        "status": user.status,
        "must_change_password": user.must_change_password,
        "failed_attempts": user.failed_attempts,
        "locked": bool(locked_until and locked_until > _now()),
        "locked_until": locked_until.isoformat() if locked_until else None,
        "last_login_at": _aware(user.last_login_at).isoformat() if user.last_login_at else None,
        "last_login_ip": user.last_login_ip,
        "created_at": _aware(user.created_at).isoformat() if user.created_at else None,
    }


def delete_user(session: Session, user_id: str, *, actor: str) -> None:
    """删除账号。内置 admin 与"自己"不允许删——自删会让系统再也进不去。"""
    user = get_user(session, user_id)
    if user.username == "admin":
        raise forbidden("内置管理员账号不可删除", username=user.username)
    if user.username == actor:
        raise forbidden("不能删除自己的账号", username=user.username)
    session.execute(delete(AppUser).where(AppUser.id == user_id))
    session.flush()


# ---------------------------------------------------------------------------
# 角色与权限
# ---------------------------------------------------------------------------


def list_departments(session: Session) -> list[dict[str, Any]]:
    depts = session.execute(select(DeptDef).order_by(DeptDef.sort)).scalars().all()
    role_counts = dict(
        session.execute(select(RoleDef.dept_code, func.count(RoleDef.code)).group_by(RoleDef.dept_code)).all()
    )
    user_counts = dict(
        session.execute(
            select(AppUser.dept_code, func.count(AppUser.id))
            .where(AppUser.status == "active")
            .group_by(AppUser.dept_code)
        ).all()
    )
    return [
        {
            "code": row.code,
            "name": row.name,
            "short_name": row.short_name,
            "description": row.description,
            "color": row.color,
            "role_count": role_counts.get(row.code, 0),
            "user_count": user_counts.get(row.code, 0),
        }
        for row in depts
    ]


def list_roles(session: Session) -> list[dict[str, Any]]:
    roles = session.execute(select(RoleDef).order_by(RoleDef.dept_code, RoleDef.code)).scalars().all()
    depts = {row.code: row for row in session.execute(select(DeptDef)).scalars()}
    grants: dict[str, list[str]] = {}
    for row in session.execute(select(RolePermission)).scalars():
        grants.setdefault(row.role_code, []).append(row.permission_code)
    user_counts = dict(
        session.execute(select(AppUser.role_code, func.count(AppUser.id)).group_by(AppUser.role_code)).all()
    )
    return [
        {
            "code": row.code,
            "name": row.name,
            "dept_code": row.dept_code,
            # 前端角色列表要按部门分组显示，把名字一起带出去，
            # 省掉一次"为了显示部门名再去请求部门接口"的往返——那个接口
            # 还要求 user:manage，纯 role:manage 的用户会直接 403。
            "dept_name": depts[row.dept_code].name if row.dept_code in depts else row.dept_code,
            "dept_color": depts[row.dept_code].color if row.dept_code in depts else "default",
            "description": row.description,
            "is_system": row.is_system,
            "permissions": sorted(grants.get(row.code, [])),
            "user_count": user_counts.get(row.code, 0),
        }
        for row in roles
    ]


def list_permissions(session: Session) -> list[dict[str, Any]]:
    rows = session.execute(select(PermissionDef).order_by(PermissionDef.sort)).scalars().all()
    return [
        {
            "code": row.code,
            "name": row.name,
            "group": row.group_name,
            "description": row.description,
            # 表里没有"是否已落地"这一列：它描述的是代码侧的实现进度，
            # 不是某个租户的数据。从 rbac 定义里带出来，免得给库加一列枚举。
            "reserved": bool(rbac.PERMISSION_BY_CODE.get(row.code, {}).get("reserved", False)),
        }
        for row in rows
    ]


def set_role_permissions(
    session: Session,
    role_code: str,
    permission_codes: list[str],
    *,
    actor: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """整体替换某角色的权限集合。

    用「整体替换」而不是「增删两条」，是因为前端的权限矩阵是一张勾选表：
    用户按下保存时看到的是一个完整的勾选状态，服务端就应该按这个完整状态落库。
    增量接口在这里只会带来"我取消了但没生效"这类争议。
    """
    now = now or _now()
    role = session.get(RoleDef, role_code)
    if role is None:
        raise not_found("角色", role_code)
    if role_code == "admin":
        raise forbidden("内置管理员的权限不可修改——否则系统可能失去唯一的全权账号", role=role_code)

    known = {row.code for row in session.execute(select(PermissionDef)).scalars()}
    unknown = sorted(set(permission_codes) - known)
    if unknown:
        raise invalid_argument(f"未知权限点：{', '.join(unknown)}")

    session.execute(delete(RolePermission).where(RolePermission.role_code == role_code))
    for code in sorted(set(permission_codes)):
        session.add(RolePermission(role_code=role_code, permission_code=code, granted_at=now))

    # 权限变了，所有持有该角色的人必须重新登录拿新令牌——
    # 令牌里不含权限，但前端菜单是登录时缓存的，不踢就会看到旧菜单。
    for user in session.execute(select(AppUser).where(AppUser.role_code == role_code)).scalars():
        revoke_all_tokens(user)
    session.flush()
    return {"role": role_code, "permissions": sorted(set(permission_codes)), "by": actor}


def login_audits(session: Session, *, limit: int = 50, username: str | None = None) -> list[dict[str, Any]]:
    stmt = select(LoginAudit).order_by(LoginAudit.at.desc(), LoginAudit.id.desc()).limit(min(limit, 200))
    if username:
        stmt = stmt.where(LoginAudit.username == username.strip().lower())
    return [
        {
            "username": row.username,
            "user_id": row.user_id,
            "dept_code": row.dept_code,
            "success": row.success,
            "reason": row.reason,
            "ip": row.ip,
            "user_agent": row.user_agent,
            "at": _aware(row.at).isoformat() if row.at else None,
        }
        for row in session.execute(stmt).scalars()
    ]
