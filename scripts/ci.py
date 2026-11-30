"""一键本地 CI：把「提交前到底该跑什么」固化成一条命令。

为什么不用 shell 串一堆 `&&`：
1. **失败要看得懂**：只报某个命令 exit 1 等于没说，这里每步给出耗时与失败阶段；
2. **该跳过的要跳过**：没装 npm 的环境不该让后端流水线跟着红；
3. **结果要能贴**：末尾一行汇总，答辩/交接时可以直接截图。

阶段顺序按「越便宜越靠前」排：静态检查 30 秒内出结果，不必等 40 秒的测试跑完才发现 import 写错。

用法：
    python scripts/ci.py            # 全量
    python scripts/ci.py --fast     # 跳过前端构建（只做后端）
"""

from __future__ import annotations

import argparse
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


def _redis_reachable(host: str = "127.0.0.1", port: int = 6379, timeout: float = 0.5) -> bool:
    """只探端口，不探鉴权。

    这里要回答的是"有没有起 Redis"，不是"密码对不对"——密码错了会让用例直接红，
    那是比 skip 更该看到的信号，不该被这个探活吞掉。
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def lint_imports_cmd() -> list[str] | None:
    """import-linter 只提供控制台脚本，没有 `python -m` 入口。

    之前写成 `python -m lint_imports`，结果这一步永远「跳过」而汇总还显示通过——
    架构契约是这套底座的核心承诺，绝不能用一句警告带过。
    """
    candidates = [
        Path(PY).parent / ("lint-imports.exe" if sys.platform == "win32" else "lint-imports"),
        Path(PY).parent / "lint-imports",
    ]
    for candidate in candidates:
        if candidate.exists():
            return [str(candidate)]
    found = shutil.which("lint-imports")
    return [found] if found else None


def run(name: str, command: list[str], cwd: Path | None = None) -> tuple[bool, float, str]:
    started = time.perf_counter()
    print(f"\n▶ {name}\n  $ {' '.join(command)}")
    try:
        result = subprocess.run(command, cwd=cwd or ROOT, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return False, time.perf_counter() - started, "超时（>900s）"
    elapsed = time.perf_counter() - started
    output = (result.stdout or "") + (result.stderr or "")
    tail = "\n".join(output.strip().splitlines()[-25:])
    if result.returncode != 0:
        print(tail)
    return result.returncode == 0, elapsed, tail


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 CI")
    parser.add_argument("--fast", action="store_true", help="跳过前端构建")
    args = parser.parse_args()

    contracts = lint_imports_cmd()
    if contracts is None:
        print("✗ 找不到 lint-imports（import-linter 未安装）：分层契约无法校验，CI 不通过")
        return 1

    # 可选依赖自检：pyproject 把 cryptography 放在 `stores` extra 里，安装命令漏写这个
    # extra 时不会报"缺包"，而是 60 余条店铺用例集体 503（`工具 store_credential 不可用`），
    # 看上去像业务 bug。2026-11-29 就这样红过一次，所以把它变成第一道明确的门。
    probe = subprocess.run(
        [PY, "-c", "import cryptography"], cwd=ROOT, capture_output=True, text=True
    )
    if probe.returncode != 0:
        print("✗ 缺少 cryptography（店铺凭证 AES-256-GCM 的加解密依赖）")
        print("  安装：uv sync --locked --extra dev --extra pg --extra stores")
        print("  （依赖由 uv.lock 决定；用 pip install -e \".[dev,stores]\" 会绕过锁，")
        print("   版本随当天 PyPI 漂移，本地与 CI 就对不上）")
        print("  说明：店铺域缺它时接口按设计返回 503、不回落明文，")
        print("       所以这 60 余条用例会红，而不是被跳过。")
        return 1

    stages: list[tuple[str, list[str], Path | None, bool]] = [
        ("静态检查 ruff", [PY, "-m", "ruff", "check", "."], None, True),
        ("分层依赖契约", contracts, None, True),
    ]

    # 演示站的提交物闸门。快照被坏录制覆盖、或 base 被 Git Bash 转成 Windows 路径，
    # 这两类问题在本地构建日志里都看不出来（退出码 0、产物也在），只有打开站点才知道。
    # 纯 JSON 校验 + 纯函数单测，加起来两秒，所以排在测试之前当第一道门。
    # 主仓没有 demo/ 目录，这里自动跳过。
    if (ROOT / "demo").exists():
        stages.append(("演示快照闸门", [PY, "demo/check_snapshot.py"], None, True))
        stages.append((
            "演示护栏单测",
            [PY, "-m", "pytest", "tests/test_demo_guards.py", "-p", "no:cacheprovider"],
            None,
            True,
        ))

    # 前端构建排在测试之前：test_serving.py 要验证 SPA 兜底与安全头，
    # 没有 dist 就会静默 skip —— 「跳过」在 CI 里等于没测。
    web = ROOT / "apps" / "web"
    if not args.fast and web.exists() and (web / "node_modules").exists():
        npm = shutil.which("npm")
        npx = shutil.which("npx")
        if npm:
            stages.append(("前端构建 tsc+vite", [npm, "run", "--silent", "build"], web, True))
            # 前端口径测试（金额累加 / 四舍五入 / 多币种 / 百分比）。
            # 排在构建之后：构建先保证类型没问题，再谈逻辑。
            stages.append(("前端口径测试 vitest", [npm, "run", "--silent", "test"], web, True))
        elif npx:
            stages.append(("前端构建 tsc+vite", [npx, "tsc", "--noEmit"], web, True))
    elif not args.fast:
        print("⚠ 未找到 apps/web/node_modules，跳过前端构建（先 cd apps/web && npm install）")
        print("  注意：SPA 兜底与安全头用例会因此 skip，本次结果不代表静态托管可用")

    # 中台约 40 条用例依赖真实 Redis（配额键 / Stream / 意图缓存 / 指标）。
    # 没有 Redis 时它们 skip 而不是失败，于是本地「全绿」但中台一段都没跑过。
    # 这和上面 dist 的情形是同一个坑，所以同样在这里明说，而不是让它安静跳过。
    if not _redis_reachable():
        print("⚠ 未发现 127.0.0.1:6379 的 Redis，中台约 40 条用例会 skip")
        print("  起法：docker compose -f docker-compose.yml up -d redis（或 deploy/docker-compose.hub.yml）")

    # 覆盖率与远端 CI 一致（门槛在 pyproject 的 fail_under = 80）：
    # 本地不跑的话，等推到远端才发现自己拉低了覆盖率，回改的成本更高。
    stages.append((
        "单元 + 集成测试（覆盖率 ≥80%）",
        [PY, "-m", "pytest", "-rs", "--cov=core", "--cov=apps", "--cov=modules", "--cov-report=term:skip-covered"],
        None,
        True,
    ))
    stages.append(("C1–C12 验收与不变量", [PY, "scripts/verify.py"], None, True))
    # 迁移演练放进本地 CI：它跑的是"真实旧备份 + 补列 + 行数核对 + 二次幂等"，
    # 比单测更接近上线时真正会做的动作。没有备份时脚本自己退出 2，按可选阶段处理。
    stages.append(("迁移演练", [PY, "scripts/migrate_drill.py"], None, False))

    results: list[tuple[str, bool, float, bool]] = []
    for name, command, cwd, required in stages:
        ok, elapsed, _ = run(name, command, cwd)
        results.append((name, ok, elapsed, required))
        if not ok and required:
            print(f"\n✗ 关键阶段失败，后续阶段不再执行：{name}")
            break

    print("\n" + "=" * 62)
    passed = skipped = failed = 0
    for name, ok, elapsed, required in results:
        if ok:
            passed += 1
            mark = "✓"
        elif required:
            failed += 1
            mark = "✗"
        else:
            skipped += 1
            mark = "⚠"
        print(f" {mark} {name:<24} {elapsed:6.1f}s")
    print("=" * 62)
    # 三态分开报：跳过不等于通过，含糊的「N/N 通过」会让人误以为全跑了
    print(f"通过 {passed} · 失败 {failed} · 跳过 {skipped}（共 {len(results)} 步）")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
