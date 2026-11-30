"""G2 静态检查：知识库域不允许出现绕过 TenantScope 的裸查询。

规则：在 core/knowledge/ 与 apps/api/routers/knowledge.py 里，函数体内
出现 `select(Kb` / `session.query(Kb` / `db.query(Kb` 时，函数源码必须
含 `tenant`（谓词）或 `scope`（TenantScope）字样——少了就是一条没有
租户谓词的查询，SQLite 没有 RLS，它只会在生产库出现第二个租户那天爆。

用法：`python scripts/lint_tenant.py`，退出码 0/1。CI 在 backend job 里
排在 pytest 之前（新增检查点：接入方式见 运营模块/技术实现.md 知识库段）。

已知放行：core/knowledge/repo.py 的租户/成员静态方法（tenant_by_code /
list_tenants / membership / memberships_of_user / log_query）函数名与
参数本身就带 tenant 语义，能通过本检查；它们不落在"某个租户的数据"
上，而是定义租户边界本身。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_PATHS = [
    ROOT / "core" / "knowledge",
    ROOT / "apps" / "api" / "routers" / "knowledge.py",
]
QUERY_RE = re.compile(r"(?:select|query)\(\s*(?:Kb[A-Z]\w*)")
FUNC_RE = re.compile(r"^(\s*)def\s+(\w+)", re.MULTILINE)


def _violations(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    problems: list[str] = []
    matches = list(FUNC_RE.finditer(source))
    for i, match in enumerate(matches):
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(source)
        body = source[start:end]
        if not QUERY_RE.search(body):
            continue
        func_name = match.group(2)
        if "tenant" in body.lower() or "scope" in body.lower() or "tenant" in func_name.lower():
            continue
        problems.append(f"{path.relative_to(ROOT)}:{source[:match.start()].count(chr(10)) + 1} def {func_name}")
    return problems


def main() -> int:
    problems: list[str] = []
    for path in SCAN_PATHS:
        if path.is_dir():
            for item in sorted(path.glob("*.py")):
                problems.extend(_violations(item))
        elif path.exists():
            problems.extend(_violations(path))
    if problems:
        print("G2 违规：以下函数包含 kb 表查询但缺少租户谓词/Scope 证据：")
        for item in problems:
            print(f"  - {item}")
        return 1
    print("lint_tenant: OK（知识库域未发现绕过 TenantScope 的裸查询）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
