"""会话令牌：JWT（HS256），标准库实现。

为什么是「无状态 JWT + 版本号」而不是服务端 session 表：

- 无状态令牌让**多进程/多机部署不需要共享 session 存储**，重启服务不会把所有人踢下线；
- 但纯无状态有个致命缺口：改了密码、停用了账号、开除了员工，旧令牌仍然有效到过期为止。
  所以每个用户在库里带一个 `token_version`，令牌签发时把它写进 `ver` 声明，
  校验时比对——版本号一变，该用户所有历史令牌立刻作废。这正是「立即撤销」与
  「无需查表」之间那个可用的折中点：每次请求只读一次用户行，本来就要读。

安全约束（写死在这里，不接受调用方覆盖）：
1. 只允许 `alg=HS256`。`none` 与 RS256 一律拒绝——JWT 历史上最著名的漏洞就是
   客户端把头部的 `alg` 改成 `none` 骗过校验。
2. 签名比较用 `compare_digest`，防时序侧信道。
3. `exp` 缺失视为无效。没有过期时间的令牌等于永久后门。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

ALGORITHM = "HS256"
DEFAULT_TTL_SECONDS = 8 * 3600  # 一个工作日
CLOCK_SKEW_SECONDS = 30  # 容忍客户端与服务端的轻微时钟漂移


class TokenError(Exception):
    """令牌无效。`reason` 用于审计与前端区分「过期」和「伪造」。"""

    def __init__(self, reason: str, message: str = "令牌无效") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign(signing_input: str, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    return _b64u_encode(digest)


def issue_token(
    *,
    secret: str,
    user_id: str,
    username: str,
    role: str,
    dept: str,
    token_version: int,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: int | None = None,
) -> tuple[str, int]:
    """签发令牌，返回 (token, 过期时间戳)。

    `token_version` 不叫 `ver` 之外的任何名字，是为了和库字段一一对应，
    读代码的人不用在脑子里做一次翻译。
    """
    issued_at = int(now if now is not None else time.time())
    expires_at = issued_at + int(ttl_seconds)
    header = {"alg": ALGORITHM, "typ": "JWT"}
    payload = {
        "sub": user_id,
        "usr": username,
        "rol": role,
        "dep": dept,
        "ver": int(token_version),
        "iat": issued_at,
        "exp": expires_at,
        "jti": secrets.token_hex(8),
    }
    segments = [
        _b64u_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode()),
        _b64u_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()),
    ]
    signing_input = ".".join(segments)
    return f"{signing_input}.{_sign(signing_input, secret)}", expires_at


def verify_token(token: str, *, secret: str, now: int | None = None) -> dict[str, Any]:
    """校验并返回 claims。任何异常路径都抛 `TokenError`，调用方据此回 401。"""
    if not token or token.count(".") != 2:
        raise TokenError("malformed", "令牌格式不正确")

    raw_header, raw_payload, raw_signature = token.split(".")

    # 先验签名，再解内容。顺序不能反：先解析载荷意味着未经验证的数据进入了业务逻辑。
    expected = _sign(f"{raw_header}.{raw_payload}", secret)
    if not hmac.compare_digest(expected, raw_signature):
        raise TokenError("bad_signature", "令牌签名不匹配")

    try:
        header = json.loads(_b64u_decode(raw_header))
        payload = json.loads(_b64u_decode(raw_payload))
    except (ValueError, TypeError) as exc:
        raise TokenError("malformed", "令牌内容不是合法 JSON") from exc

    if not isinstance(header, dict) or header.get("alg") != ALGORITHM:
        # alg=none / RS256 混淆攻击的唯一有效防线
        raise TokenError("bad_alg", "不支持的签名算法")

    if not isinstance(payload, dict):
        raise TokenError("malformed", "令牌载荷格式不正确")

    exp = payload.get("exp")
    if not isinstance(exp, int):
        raise TokenError("no_expiry", "令牌缺少过期时间")
    current = int(now if now is not None else time.time())
    if current > exp + CLOCK_SKEW_SECONDS:
        raise TokenError("expired", "登录已过期，请重新登录")
    if isinstance(payload.get("iat"), int) and payload["iat"] > current + CLOCK_SKEW_SECONDS:
        raise TokenError("bad_iat", "令牌签发时间在未来")

    for required in ("sub", "usr", "rol", "dep", "ver"):
        if payload.get(required) in (None, ""):
            raise TokenError("incomplete", f"令牌缺少声明 {required}")

    return payload


def revoke_all_tokens(user: Any) -> None:
    """让该用户已签发的全部令牌失效。

    改密、重置、停用、登出四件事共用这一个动作，因为它们的语义完全一致：
    「从这一刻起，旧凭据不再被承认」。
    """
    user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
