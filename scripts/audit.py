"""依赖漏洞审计：把 pip-audit 从"参考信息"变成"门禁"，同时留一条带期限的豁免通道。

为什么不直接硬拦：首次启用时几乎必然撞上一个"传递依赖刚公布、上游还没修"的漏洞。
硬拦的结果是发布被卡住，而卡住并不能让上游更快修，最后大家学会的技能是"点重跑"——
门禁变成摆设。所以反过来做：

  - 确实修不了（无补丁、或升级会破坏兼容）的漏洞写进 `security/audit-baseline.txt`；
  - 每条都要写**复核日期**与不能修的理由；
  - 到了复核日期还没重新判断，脚本自己失败。

豁免不是永久许可证，是"到这天必须有人再看一眼"。

用法：

    python scripts/audit.py                 # 按基线跑 pip-audit（需要 pip-audit 已安装）
    python scripts/audit.py --check-expiry   # 只检查基线本身（离线，preflight 也会调）

基线格式（一行一条，空白分隔，最后一列是自由文本）：

    GHSA-xxxx-xxxx-xxxx  pyyaml  6.0.1  2027-01-31  仅 dev 依赖，上游 7.0 未发布

以 `#` 开头是注释，空行忽略。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "security" / "audit-baseline.txt"


@dataclass(frozen=True)
class Entry:
    vuln_id: str
    package: str
    version: str
    review_by: date
    reason: str

    def expired(self, today: date | None = None) -> bool:
        return self.review_by < (today or date.today())


def load_baseline(path: Path = BASELINE) -> list[Entry]:
    """解析基线。格式错了直接抛，不做"猜一猜"——基线写歪等于门禁写歪。"""
    if not path.exists():
        return []
    entries: list[Entry] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(maxsplit=4)
        if len(parts) < 5:
            raise ValueError(f"{path.name}:{lineno} 需要 5 列（ID 包 版本 复核日期 理由），实际 {len(parts)} 列")
        vuln_id, package, version, review_by, reason = parts
        try:
            parsed = datetime.strptime(review_by, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"{path.name}:{lineno} 复核日期 {review_by!r} 不是 YYYY-MM-DD") from exc
        entries.append(Entry(vuln_id, package, version, parsed, reason))
    return entries


def check_expiry(entries: list[Entry], today: date | None = None) -> list[str]:
    """返回过期条目的人类可读描述；空列表表示都在有效期内。"""
    today = today or date.today()
    return [
        f"{item.vuln_id}（{item.package} {item.version}）复核日期 {item.review_by} 已过，理由：{item.reason}"
        for item in entries
        if item.expired(today)
    ]


def _pip_audit_cmd(entries: list[Entry]) -> list[str]:
    cmd = [sys.executable, "-m", "pip_audit", "--skip-editable", "--progress-spinner", "off"]
    for item in entries:
        cmd += ["--ignore-vuln", item.vuln_id]
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="依赖漏洞审计（带期限的豁免基线）")
    parser.add_argument("--baseline", default=str(BASELINE), help="基线文件路径")
    parser.add_argument("--check-expiry", action="store_true", help="只检查基线复核日期，不跑 pip-audit")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出 pip-audit 结果（便于留存基线）")
    args = parser.parse_args(argv)

    path = Path(args.baseline)
    try:
        entries = load_baseline(path)
    except ValueError as exc:
        print(f"✗ 基线格式错误：{exc}")
        return 2

    expired = check_expiry(entries)
    if expired:
        # 先报过期：基线本身失效时，后面"审计通过"是没有意义的。
        print(f"✗ 基线里有 {len(expired)} 条豁免已过期，请重新判断后更新复核日期：")
        for item in expired:
            print(f"  - {item}")
        return 2

    if args.check_expiry:
        print(f"基线 {len(entries)} 条豁免，均在有效期内")
        return 0

    if entries:
        print(f"基线豁免 {len(entries)} 条：" + "、".join(f"{e.vuln_id}/{e.package}" for e in entries))

    try:
        proc = subprocess.run(_pip_audit_cmd(entries), cwd=ROOT, capture_output=True, text=True)
    except FileNotFoundError:
        print("✗ 找不到 pip-audit。安装：uv run --with pip-audit python scripts/audit.py")
        return 2

    output = proc.stdout.strip()
    if args.json:
        print(output)
    if proc.returncode == 0:
        print("✓ 依赖审计通过（无基线外漏洞）")
        return 0

    print(output or proc.stderr.strip())
    print("✗ 发现基线之外的漏洞。修不了的那条请写进 security/audit-baseline.txt，")
    print("  并给出复核日期——不要为了让它变绿而随手加 --ignore-vuln。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
