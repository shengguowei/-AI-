"""把前端构建成可静态托管的只读演示站（GitHub Pages 用）。

产物目录 dist-demo/ 是完整的静态站点：前端 bundle + 快照 + 拦截层 + .nojekyll，
丢给任何静态托管都能跑，不需要后端。

    python demo/build_demo.py --base /<repo>/   # 例如 https://<user>.github.io/<repo>/
    python demo/build_demo.py --base /          # 本地预览

--base 必须和实际部署路径一致：前端产物里的资源是绝对路径，base 错了就是白屏。
CI 里用 `--base "/${GITHUB_REPOSITORY#*/}/"` 自动取仓库名，换仓库名不用改代码
（仓库改名后重新跑一次 pages 工作流即可，base 会跟着变）。
"""

from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEB = ROOT / "apps" / "web"
DEMO = ROOT / "demo"
OUT = ROOT / "dist-demo"


def normalize_base(raw: str) -> str:
    """把 --base 归一成 `/xxx/`；被路径转换过的直接报错。

    坑 3：Git Bash（MSYS2）会把以 `/` 开头的参数当 POSIX 路径，转成 Windows 绝对路径。
    `--base /` 到 Python 里已是 `D:/Program Files/PortableGit/`，产物里 shim 的引用
    随之指向本机，本地预览白屏、线上 404，而构建本身不报错。

    这里宁可报错也不猜：看见盘符、反斜杠或 file: 前缀，就说明调用方式不对，
    猜出来的 base 只会把错误推到更晚的地方。
    """
    value = raw.strip()
    if re.match(r"^[A-Za-z]:", value):
        raise ValueError(
            f"--base 被转成 Windows 路径了：{value!r}。"
            "Git Bash 下请用 `--base=/...` 并加环境变量 MSYS_NO_PATHCONV=1"
        )
    if "\\" in value:
        raise ValueError(f"--base 不能含反斜杠：{value!r}，部署路径必须用 /")
    if value.startswith("file:"):
        raise ValueError(f"--base 不能是 file: 协议：{value!r}")
    if not value.startswith("/"):
        raise ValueError(f"--base 必须以 / 开头：{value!r}")
    return value.rstrip("/") + "/"


def run(cmd: list[str], cwd: pathlib.Path) -> None:
    print(f"$ {' '.join(cmd)}  (cwd={cwd})", flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd), shell=False)
    if proc.returncode != 0:
        sys.exit(f"构建失败，退出码 {proc.returncode}")


def npm() -> str:
    """Windows 上 npm 是 npm.cmd，直接写 "npm" 走 CreateProcess 会找不到。"""
    found = shutil.which("npm")
    if not found:
        sys.exit("找不到 npm，请先安装 Node 20+")
    return found


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="/", help="部署路径前缀，如 /my-repo/（必须 / 开头 / 结尾）")
    ap.add_argument("--skip-build", action="store_true", help="复用已有 apps/web/dist")
    args = ap.parse_args()

    try:
        args.base = normalize_base(args.base)
    except ValueError as exc:
        sys.exit(f"✗ {exc}")

    snapshot = DEMO / "api-snapshot.json"
    if not snapshot.exists():
        sys.exit("缺少 demo/api-snapshot.json，先跑 demo/record_snapshot.py")

    if not args.skip_build:
        # outDir 指到仓库根的 dist-demo；vite 对外部目录要求显式 --emptyOutDir
        run(
            [
                npm(),
                "run",
                "build",
                "--",
                f"--base={args.base}",
                "--outDir",
                "../../dist-demo",
                "--emptyOutDir",
            ],
            WEB,
        )
    else:
        # CI 里上一步已经用 vite 直接产出 dist-demo，这里只补演示层
        if not OUT.exists():
            sys.exit("dist-demo 不存在，去掉 --skip-build 让脚本自己构建")

    if not OUT.exists():
        sys.exit("构建产物 dist-demo 不存在")

    # 拦截层必须在主 bundle 之前执行，否则第一个请求已经打出去了
    for name in ("demo-shim.js", "api-snapshot.json"):
        shutil.copy2(DEMO / name, OUT / name)

    index = OUT / "index.html"
    html = index.read_text(encoding="utf-8")
    base = args.base.rstrip("/")
    tag = f'<script src="{base}/demo-shim.js"></script>'
    if "demo-shim.js" not in html:
        # 必须插在 charset 声明之后：charset 之前的脚本会先按默认编码解析，
        # 里面那几个中文注释就成乱码了。也必须排在主 bundle 之前，否则
        # 第一个请求已经按真接口发出去了。
        lower = html.lower()
        anchor = lower.find("<meta charset")
        if anchor >= 0:
            pos = html.find(">", anchor) + 1
        else:
            head = lower.find("<head>")
            pos = head + len("<head>") if head >= 0 else 0
        html = html[:pos] + "\n    " + tag + html[pos:]
        index.write_text(html, encoding="utf-8")

    # GitHub Pages 默认走 Jekyll，会把以下划线开头的目录吞掉；.nojekyll 关掉它
    (OUT / ".nojekyll").write_text("", encoding="utf-8")

    total = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file())
    files = sum(1 for f in OUT.rglob("*") if f.is_file())
    print(f"\n完成：{OUT}\n  {files} 个文件，{total / 1024 / 1024:.1f} MB，base={args.base}")
    print(f"  本地预览：cd {OUT} && python -m http.server 8020")
    return 0


if __name__ == "__main__":
    sys.exit(main())
