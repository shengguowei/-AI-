"""演示站巡检：逐页打开，报告白屏、卡加载、JS 异常、网络错误的页面。

演示站是"易腐"的：前端一改，录好的快照就可能和组件对不上，表现是某页空白或
某块数据消失——这种问题不看一遍是发现不了的。所以每次重录快照、或者改了前端
之后，都应该跑一次。

    python demo/build_demo.py --base /
    python demo/verify_demo.py --base http://127.0.0.1:8020

需要 playwright（`pip install playwright`，浏览器用本机 Edge/Chrome 即可，不必下载内核）。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "demo"))

from record_snapshot import page_keys  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8020")
    ap.add_argument("--channel", default="msedge", help="msedge / chrome；留空用 playwright 自带内核")
    ap.add_argument("--shot-dir", default="", help="截图输出目录，留空则不截")
    args = ap.parse_args()

    keys = page_keys()
    token = json.loads((ROOT / "demo" / "api-snapshot.json").read_text(encoding="utf-8"))["routes"][
        "POST /api/v1/auth/login"
    ]["body"]["data"]["token"]

    shot_dir = pathlib.Path(args.shot_dir) if args.shot_dir else None
    if shot_dir:
        shot_dir.mkdir(parents=True, exist_ok=True)

    bad: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(**({"channel": args.channel} if args.channel else {}))
        ctx = browser.new_context(viewport={"width": 1600, "height": 1000}, locale="zh-CN")
        # 巡检只看渲染，不看登录流程——登录页单独验过，这里省掉一次表单交互
        ctx.add_init_script(f"try{{localStorage.setItem('wh.token','{token}');}}catch(e){{}}")
        page = ctx.new_page()

        errs: list[str] = []
        page.on("pageerror", lambda e: errs.append(str(e)[:160]))
        broken: list[str] = []

        def on_response(resp) -> None:
            if resp.status >= 400:
                broken.append(f"{resp.status} {resp.url}")

        page.on("response", on_response)

        page.goto(f"{args.base}/", wait_until="networkidle")
        page.wait_for_timeout(2000)
        if page.locator("text=部门工作台").count() == 0:
            # 这里原来只说"令牌无效或快照缺失"，但最常见的是资源 404：
            # 产物用 --base=/repo/ 构建，却被挂在根路径下，JS 全 404、页面全白。
            # 不把请求打出来，CI 上只能看到"未进入系统"，查起来非常绕。
            print("未进入系统：令牌无效、快照缺失，或页面资源没加载出来")
            for line in broken[:5]:
                print("  请求失败 " + line)
            head = page.inner_text("body")[:200].replace("\n", " / ")
            print(f"  正文（{len(head)} 字）：{head or '（空）'}")
            print("  提示：直接挂在根路径访问带 base 的产物会 72 页全白，见 PITFALLS.md 坑 5")
            return 1

        seen = 0
        lens: list[int] = []
        for key in keys:
            before = len(errs)
            page.goto(f"{args.base}/#/{key}", wait_until="networkidle")
            page.wait_for_timeout(1500)
            for _ in range(2):
                try:
                    skip = page.get_by_text("跳过", exact=True)
                    if skip.count():
                        skip.first.click(timeout=1000)
                        page.wait_for_timeout(300)
                except Exception:
                    break
            if shot_dir:
                page.screenshot(path=str(shot_dir / f"{key}.png"))

            text = page.inner_text("body")
            fresh = errs[before:]
            flags = []
            if len(text) < 400:
                flags.append("内容过少")
            if "加载中" in text and len(text) < 800:
                flags.append("卡在加载")
            if "无法连接后端" in text:
                flags.append("网络错误")
            if fresh:
                flags.append("JS异常:" + fresh[0][:60])
            lens.append(len(text))
            seen += 1
            if flags:
                bad.append(f"{key:<8} len={len(text):<5} " + " | ".join(flags))

        browser.close()

    print(f"巡检 {seen} 页，异常 {len(bad)} 页")
    for b in bad:
        print(" ", b)
    if lens:
        ordered = sorted(lens)
        print(f"正文长度 中位数={ordered[len(ordered) // 2]} 最小={ordered[0]} 最大={ordered[-1]}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
