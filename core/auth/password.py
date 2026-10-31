"""口令哈希：PBKDF2-HMAC-SHA256。

存储格式：`pbkdf2_sha256$<迭代次数>$<salt_b64>$<hash_b64>`

三个刻意的选择：

1. **迭代次数写进字符串**。以后调高代价参数（现在 21 万次，约 60~90ms/次）时，
   旧口令仍能按它自己的次数验证通过，不需要强制全员改密。
2. **盐随机 16 字节**，同一口令两次哈希结果不同。否则「两个员工口令相同」这件事
   在库里一眼可见，泄露一张表等于泄露一批账号的关联关系。
3. **比较用 `compare_digest`**。`==` 在字节比较时会短路，理论上可通过响应时间
   逐字节猜出哈希前缀，属于典型的时序侧信道。

迭代次数不是越高越好：登录接口在公网暴露时，过高的迭代次数会把暴力破解的
代价转移成自己的 CPU 打满（DoS 放大）。21 万次是 2024 年 OWASP 对
PBKDF2-HMAC-SHA256 的推荐下限量级。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

ALGO = "pbkdf2_sha256"
ITERATIONS = 210_000
SALT_BYTES = 16
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128

# 明文口令上限 128：PBKDF2 的计算量只与迭代次数有关，与口令长度无关，
# 但超长字符串会让哈希前的编码本身成为轻微的 CPU 放大面，仍值得设上限。


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def hash_password(password: str, *, iterations: int = ITERATIONS) -> str:
    """生成口令哈希。空口令直接拒绝，不允许出现「能登录的空账号」。"""
    if not password:
        raise ValueError("口令不能为空")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"口令长度不得超过 {MAX_PASSWORD_LENGTH}")
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{ALGO}${iterations}${_b64e(salt)}${_b64e(digest)}"


def verify_password(password: str, stored: str) -> bool:
    """校验口令。任何格式异常一律判失败，绝不抛异常——否则畸形哈希会把登录接口打成 500。"""
    if not password or not stored:
        return False
    try:
        algo, raw_iter, raw_salt, raw_hash = stored.split("$", 3)
    except ValueError:
        return False
    if algo != ALGO:
        return False
    try:
        iterations = int(raw_iter)
        salt = _b64d(raw_salt)
        expected = _b64d(raw_hash)
    except (ValueError, TypeError):
        return False
    if iterations <= 0 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def needs_rehash(stored: str, *, iterations: int = ITERATIONS) -> bool:
    """存量哈希的代价参数是否已落后于当前标准。登录成功时顺带升级。"""
    try:
        algo, raw_iter, _salt, _hash = stored.split("$", 3)
    except ValueError:
        return True
    if algo != ALGO:
        return True
    try:
        return int(raw_iter) < iterations
    except ValueError:
        return True


def validate_password_strength(password: str) -> list[str]:
    """口令强度检查，返回问题列表（空列表表示通过）。

    规则刻意保持「能被一句话说清」：8 位以上，且至少三类字符。不强制大小写数字
    符号全家桶——那会把用户推向 `Passw0rd!` 这种可预测的变形，反而不如长口令。
    """
    problems: list[str] = []
    if len(password) < MIN_PASSWORD_LENGTH:
        problems.append(f"长度至少 {MIN_PASSWORD_LENGTH} 位")
    if len(password) > MAX_PASSWORD_LENGTH:
        problems.append(f"长度不得超过 {MAX_PASSWORD_LENGTH} 位")
    classes = sum(
        [
            any(ch.islower() for ch in password),
            any(ch.isupper() for ch in password),
            any(ch.isdigit() for ch in password),
            any(not ch.isalnum() for ch in password),
        ]
    )
    if classes < 3:
        problems.append("需包含大写字母、小写字母、数字、符号中的至少三类")
    if password.lower() in {"password", "12345678", "password123", "passw0rd!", "qwerty123"}:
        problems.append("口令过于常见")
    return problems
