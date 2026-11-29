"""演示快照的静态闸门：只看提交物，不启动浏览器。

为什么需要这一层：`demo/api-snapshot.json` 是**提交物**，而录制脚本一次坏跑就会把
它整个覆盖掉——前端产物是占位文件时只能录到个位数响应，脚本却照样写盘。录制脚本
本身已经加了守门（`record_snapshot.snapshot_problem`），但坏数据仍可能被手工提交、
或有人加 `--allow-shrink` 强推。CI 上再放一道只看文件的检查，几十毫秒的代价，
挡住的是"演示站打开一片空白、只有访客先发现"这类错误。

检查项与 `demo/PITFALLS.md` 的失效类型一一对应：

1. 结构：顶层字段齐全，每条 route 都有可用的 status 与 body；
2. 体量：条数不低于阈值（默认 100，当前基线 139 条 / 122 个路径）——坑 1；
3. 覆盖：登录、部门、店铺四件套必须在册，缺了对应页面就是空白；
4. 母钥：`stores/credentials` 的 `master_key_ready` 必须为 true——坑 4；
5. 泄露：快照里不能出现本机绝对路径（录制脚本有 scrub，这里兜底）。

用法：
    python demo/check_snapshot.py                 # 校验仓库里的快照
    python demo/check_snapshot.py --min-routes 120
    python demo/check_snapshot.py --snapshot /tmp/x.json
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "demo" / "api-snapshot.json"

# 阈值定在 100 而不是 139：正常录制会随页面增减小幅波动，卡死 139 会让每次
# 加页面都要改这个数；但跌到 100 以下不可能是"正常的页面减少"，只会是坏录制。
MIN_ROUTES = 100

REQUIRED_ROUTES = (
    "POST /api/v1/auth/login",
    "GET /api/v1/auth/departments",
    "GET /api/v1/stores",
    "GET /api/v1/stores/credentials",
    "GET /api/v1/stores/options",
    "GET /api/v1/stores/platforms",
)

# 本机绝对路径的特征。JSON 里反斜杠是转义的，所以 Windows 路径在原文里长成 `G:\\repo`。
LEAK_PATTERNS = (
    (re.compile(r"[A-Za-z]:\\\\"), "Windows 绝对路径"),
    (re.compile(r"/home/[A-Za-z0-9_.-]+/"), "Linux 家目录"),
    (re.compile(r"/Users/[A-Za-z0-9_.-]+/"), "macOS 家目录"),
)

GENERATED_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def validate(payload: Any, min_routes: int = MIN_ROUTES) -> list[str]:
    """返回问题清单；空列表表示通过。不抛异常，便于单测构造各种坏样本。"""
    if not isinstance(payload, dict):
        return [f"顶层不是对象，而是 {type(payload).__name__}"]

    routes = payload.get("routes")
    if not isinstance(routes, dict):
        return ["缺少 routes 对象（快照结构不对）"]

    problems: list[str] = []
    for field in ("_note", "generated_at"):
        if not payload.get(field):
            problems.append(f"缺少顶层字段 {field}")
    stamp = str(payload.get("generated_at", ""))
    if payload.get("generated_at") and not GENERATED_AT.fullmatch(stamp):
        problems.append(f"generated_at 格式不对：{stamp!r}，应形如 2026-11-29T17:43:47")

    if len(routes) < min_routes:
        problems.append(
            f"只有 {len(routes)} 条响应，低于阈值 {min_routes}（基线 139）。"
            "大概率录制时 apps/web/dist 是占位文件，见 PITFALLS.md 坑 1"
        )

    for key in REQUIRED_ROUTES:
        if key not in routes:
            problems.append(f"缺少必需端点 {key}（对应页面会空白）")

    for key, entry in routes.items():
        if not isinstance(entry, dict):
            problems.append(f"{key} 的值不是对象")
            continue
        status = entry.get("status")
        if not isinstance(status, int) or not 200 <= status < 400:
            problems.append(f"{key} 的 status 不是 2xx/3xx：{status!r}")
        if "body" not in entry:
            problems.append(f"{key} 缺少 body")

    cred = routes.get("GET /api/v1/stores/credentials")
    if isinstance(cred, dict):
        data = (cred.get("body") or {}).get("data") or {}
        if data.get("master_key_ready") is not True:
            problems.append(
                "stores/credentials 的 master_key_ready 不是 true：录制环境没配 "
                "STORE_TOKEN_KEY，快照会让访客以为凭证功能不可用（PITFALLS.md 坑 4）"
            )

    login = routes.get("POST /api/v1/auth/login")
    if isinstance(login, dict):
        token = ((login.get("body") or {}).get("data") or {}).get("token")
        if not token:
            problems.append("登录接口的响应里没有 token，演示站进不去")

    raw = json.dumps(payload, ensure_ascii=False)
    for pattern, label in LEAK_PATTERNS:
        found = pattern.search(raw)
        if found:
            problems.append(f"疑似泄露{label}：{found.group(0)[:40]}")

    return problems


def summarize(payload: dict) -> str:
    """条数与路径数。

    路径数会比录制日志多 2：登录页的 `auth/login` 与 `auth/departments` 是录制结束后
    用 API 直连补进去的（浏览器里被注入令牌跳过了登录），不经过 `seen_paths`。
    两个数都对，只是口径不同，这里写清楚免得下次有人当成 bug 查。
    """
    routes = payload["routes"]
    paths = {key.split("?")[0].split(" ", 1)[-1] for key in routes}
    return f"{len(routes)} 条响应 / {len(paths)} 个路径（录制日志报 {len(paths) - 2}，差 2 条补录）"


def main() -> int:
    ap = argparse.ArgumentParser(description="校验演示快照的完整性")
    ap.add_argument("--snapshot", default=str(SNAPSHOT))
    ap.add_argument("--min-routes", type=int, default=MIN_ROUTES)
    args = ap.parse_args()

    path = pathlib.Path(args.snapshot)
    if not path.exists():
        print(f"✗ 找不到快照：{path}")
        return 1
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"✗ 快照不是合法 JSON：{exc}")
        return 1

    problems = validate(payload, args.min_routes)
    if problems:
        print(f"✗ 快照校验不通过（{len(problems)} 项）：")
        for item in problems:
            print("   - " + item)
        print("  重新录制：见 demo/RECORDING.md；失效原因：见 demo/PITFALLS.md")
        return 1

    print(f"✓ 快照校验通过：{summarize(payload)}，母钥已配，无本机路径")
    return 0


if __name__ == "__main__":
    sys.exit(main())
