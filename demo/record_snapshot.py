"""把后端真实响应录成静态快照，供 GitHub Pages 上的只读演示站使用。

做法：起一个有数据的后端 → 用无头浏览器逐页访问 → 把所有 /api/v1 的 JSON 响应
按「METHOD + 路径（含排序后的查询串）」存下来。前端在演示模式下由 demo-shim.js
按同一套键去查表，命中就直接返回，压根不发出网络请求。

为什么不在 CI 里跑：录制需要完整起库、灌数、真浏览器，比构建本身重一个量级，
而且录出来的东西应该被 review（能看到哪些接口有数据、哪些是空）。所以快照是
**提交进仓库的产物**，CI 只负责构建和上传。

用法：
    python demo/record_snapshot.py --base http://127.0.0.1:8010
前置：
    后端已起、已 init_db + seed，账号 admin / Demo@2026 可登录。

写盘守卫：录完先判断条数，低于 100 条、或比上一版缩水超过 20%，就**不写文件**并
返回 2，原快照保持不动。确实要变少时加 --allow-shrink（条数下限仍生效）。
原因与排查见 demo/PITFALLS.md。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "demo" / "api-snapshot.json"

# 单条响应体上限。个别报表接口一次返回几千行，全录进来会让快照膨胀到几十 MB，
# 而演示站没人真的翻第 40 页。超限的直接丢弃，前端会走"空列表"兜底。
MAX_BODY_BYTES = 400 * 1024

# 写盘守卫。原先这个脚本录完就无条件覆盖 api-snapshot.json，于是"前端产物是占位
# 文件"那种坏跑会把 139 条的基线换成 9 条，而退出码仍然是 0——见 PITFALLS.md 坑 1。
# 两个阈值都留了余量：正常增删页面在 10% 以内，跌破 100 条或缩水超过 20% 不可能是
# "页面变少了"，只会是录制环境出了问题（库没灌数、登录失败、页面报错）。
MIN_ROUTES = 100
MAX_SHRINK = 0.2


def snapshot_problem(
    count: int,
    previous: int,
    min_routes: int = MIN_ROUTES,
    max_shrink: float = MAX_SHRINK,
    allow_shrink: bool = False,
) -> str | None:
    """判断这次录制该不该写盘。返回原因（不该写）或 None（可以写）。

    纯函数，不碰文件，便于单测直接构造边界值。
    """
    if count < min_routes:
        return (
            f"只录到 {count} 条响应，低于下限 {min_routes}。"
            "最常见的原因是 apps/web/dist 是占位文件、或后端没起来——"
            "此时页面能打开但不发请求，脚本不会报错（PITFALLS.md 坑 1）"
        )
    if allow_shrink or not previous:
        return None
    floor = int(previous * (1 - max_shrink))
    if count < floor:
        return (
            f"这次 {count} 条，比上一版 {previous} 条少了 "
            f"{previous - count} 条（超过 {max_shrink:.0%}）。"
            "若是真的删了页面，加 --allow-shrink 重跑；否则先查录制环境（PITFALLS.md 坑 4）"
        )
    return None



def scrub(text: str) -> str:
    """抹掉快照里的本机绝对路径。

    有两个接口会把服务端真实路径吐给前端：数据集列表的 path、健康检查里
    "data 目录可写"的 detail。这些东西进公开仓库没有意义，只暴露了作者机器长什么样。
    """
    win = str(ROOT)
    return (
        text
        # JSON 正文里反斜杠是转义的（G:\\repo），得先按转义形式替换一次
        .replace(win.replace("\\", "\\\\"), "<repo>")
        .replace(win, "<repo>")
        .replace(ROOT.as_posix(), "<repo>")
    )


def page_keys() -> list[str]:
    """从页面注册表里取路由键。比从菜单 DOM 里爬稳，不受当前角色权限过滤影响。"""
    src = (ROOT / "apps/web/src/App.tsx").read_text(encoding="utf-8")
    block = src[src.index("const PAGES: PageDef[] = [") : src.index("const PAGE_BY_KEY")]
    return re.findall(r'^ +key: "([a-z0-9-]+)"', block, re.M)


def login(base: str, username: str, password: str) -> dict:
    body = json.dumps({"username": username, "password": password}).encode()
    req = urllib.request.Request(
        f"{base}/api/v1/auth/login",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def normalise(url: str) -> str:
    """把 URL 归一成快照键：只留 path + 排序后的查询串。

    origin 必须去掉（同一份快照要能服务 localhost、github.io、自定义域名三种环境）；
    查询串排序是因为前端传参顺序可能变，但语义相同。
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit

    parts = urlsplit(url)
    query = urlencode(sorted(parse_qsl(parts.query)))
    return parts.path + (f"?{query}" if query else "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8010")
    ap.add_argument("--username", default="admin")
    ap.add_argument("--password", default="Demo@2026")
    ap.add_argument("--wait-ms", type=int, default=2200)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument(
        "--min-routes",
        type=int,
        default=MIN_ROUTES,
        help=f"低于这个条数就不写盘（默认 {MIN_ROUTES}）",
    )
    ap.add_argument(
        "--max-shrink",
        type=float,
        default=MAX_SHRINK,
        help=f"相对上一版允许缩水的比例，超过就不写盘（默认 {MAX_SHRINK:.0%}）",
    )
    ap.add_argument(
        "--allow-shrink",
        action="store_true",
        help="确实要变少时用（例如页面被删了），跳过缩水检查；条数下限仍然生效",
    )
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    keys = page_keys()
    print(f"路由 {len(keys)} 个，先登录…", flush=True)
    auth = login(args.base, args.username, args.password)
    token = auth["data"]["token"]
    print(f"登录成功，token 长度 {len(token)}", flush=True)

    snapshots: dict[str, dict] = {}
    stats = {"ok": 0, "huge": 0, "bad": 0, "err": 0}
    seen_paths: dict[str, int] = {}

    def on_response(resp):
        url = resp.url
        if "/api/v1/" not in url:
            return
        if resp.request.method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            return
        # 错误响应不收录。404/500 的 body 里常带服务端绝对路径（比如"中台库不存在：
        # G:\...\data\hub.db"），录进公开仓库就是泄露；而且页面拿它也没用——
        # 拦截层遇到没数据的接口会自己找降级路径。
        if resp.status >= 400:
            stats["err"] += 1
            return
        try:
            body = resp.body()
        except Exception:
            stats["bad"] += 1
            return
        if len(body) > MAX_BODY_BYTES:
            stats["huge"] += 1
            return
        try:
            payload = json.loads(scrub(body.decode("utf-8")))
        except Exception:
            stats["bad"] += 1
            return
        key = f"{resp.request.method} {normalise(url)}"
        # 同一键只留第一次成功的结果：后面的可能是同一请求的重试，内容更差
        if key in snapshots and snapshots[key]["status"] < 400:
            return
        snapshots[key] = {"status": resp.status, "body": payload}
        seen_paths[key.split("?")[0]] = seen_paths.get(key.split("?")[0], 0) + 1
        stats["ok"] += 1

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge")
        ctx = browser.new_context(viewport={"width": 1600, "height": 1000}, locale="zh-CN")
        # 令牌在页面脚本执行前就写进去，省掉每页一次 UI 登录
        ctx.add_init_script(
            f"try{{localStorage.setItem('wh.token',{json.dumps(token)});"
            f"localStorage.setItem('wh.onboarded','1');}}catch(e){{}}"
        )
        page = ctx.new_page()
        page.on("response", on_response)

        first = True
        for i, key in enumerate(keys, 1):
            page.goto(f"{args.base}/#/{key}", wait_until="domcontentloaded")
            # 懒加载页面挂载后会连发一批请求，等它们落地
            page.wait_for_timeout(args.wait_ms)
            if first:
                # 首次进入有功能导览遮罩，会拦住后续页面的元素；点一次"跳过"它就不再出现
                for _ in range(3):
                    try:
                        skip = page.get_by_text("跳过", exact=True)
                        if skip.count():
                            skip.first.click(timeout=1500)
                            page.wait_for_timeout(400)
                            continue
                    except Exception:
                        pass
                    break
                first = False
            if i % 10 == 0 or i == len(keys):
                print(f"  {i}/{len(keys)}  快照 {len(snapshots)} 条", flush=True)

            # 中台监测默认读线上流水库，演示环境没有，会 404。它自带「演示数据」开关，
            # 打开后 source=demo，是内置样例库。两套都录下来，shim 那边做 404 → demo 降级。
            if key == "p42":
                try:
                    demo = page.get_by_text("演示数据", exact=True)
                    if demo.count():
                        demo.first.click(timeout=3000)
                        page.wait_for_timeout(1800)
                except Exception as exc:
                    print(f"  [warn] 中台页未切到演示源: {exc}", flush=True)

            # 商品页的竞品面板是**行内展开**，不点「对标」列，/competitors/* 一个请求
            # 都不会发出，演示站里点开面板只会提示"接口未录入"。优先点已绑定的行
            # （按钮文案是「对标 2」这种带计数的），它才会去拉指标、报告与证据。
            #
            # 先切 Tab：p24 被三个菜单复用（Listing / FBA 费差异 / 自动同步库存），
            # 路由进来落在哪个 Tab 取决于菜单项，默认常常是「自动同步库存」——
            # 那里根本没有 Listing 表，找「对标」永远找不到。
            if key == "p24":
                try:
                    tab = page.get_by_role("tab", name=re.compile(r"^Listing"))
                    if tab.count():
                        tab.first.click(timeout=3000)
                        page.wait_for_timeout(1500)
                    buttons = page.get_by_role("button", name=re.compile(r"^对标"))
                    picked = None
                    for idx in range(min(buttons.count(), 20)):
                        if " " in (buttons.nth(idx).inner_text() or "").strip():
                            picked = buttons.nth(idx)
                            break
                    if picked is None and buttons.count():
                        picked = buttons.first
                    if picked is not None:
                        picked.click(timeout=3000)
                        page.wait_for_timeout(2500)
                    else:
                        print("  [warn] 商品页没找到「对标」按钮", flush=True)
                except Exception as exc:
                    print(f"  [warn] 竞品面板未展开: {exc}", flush=True)

        browser.close()

    # ---- 补录登录页自己的接口 ----
    # 录制主路径是"注入令牌直接进系统"，这时登录页压根不渲染，它的接口一个都抓不到。
    # 其中 demo-accounts 少了会出事：前端拿到的是空壳，setAccounts(undefined) 之后
    # 在 accounts[0] 上崩掉整页。所以这里用 API 直连补齐，顺带保证 departments 一定在。
    def api_get(path: str) -> dict:
        req = urllib.request.Request(
            f"{args.base}/api/v1{path}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(scrub(resp.read().decode()))

    deps = api_get("/auth/departments")
    snapshots["GET /api/v1/auth/departments"] = {"status": 200, "body": deps}
    for dept in deps["data"]:
        code = dept["code"]
        query = f"dept_code={urllib.parse.quote(code)}"
        snapshots[f"GET /api/v1/auth/demo-accounts?{query}"] = {
            "status": 200,
            "body": api_get(f"/auth/demo-accounts?{query}"),
        }
    print(f"补录登录页接口：departments + {len(deps['data'])} 个部门的演示账号", flush=True)

    payload = {
        "_note": "由 demo/record_snapshot.py 生成，只读演示用；请勿手工编辑",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "routes": dict(sorted(snapshots.items())),
    }
    # 登录接口单独补一条：录制过程是注入令牌跳过登录的，浏览器里抓不到它。
    # 演示站里任何账号密码都会命中这条，回到同一个管理员身份——是刻意的，
    # 免得访客以为要注册才能看。
    payload["routes"]["POST /api/v1/auth/login"] = {"status": 200, "body": auth}

    out = pathlib.Path(args.out)
    # 写盘守卫放在写之前：一旦写下去，上一版好数据就没了（快照是提交物，
    # git 里还能找回，但"坏数据已经进了 CI 的产物"这件事会持续到有人发现为止）。
    previous = 0
    if out.exists():
        try:
            previous = len(json.loads(out.read_text(encoding="utf-8"))["routes"])
        except (json.JSONDecodeError, KeyError, TypeError):
            previous = 0
    problem = snapshot_problem(
        len(payload["routes"]), previous, args.min_routes, args.max_shrink, args.allow_shrink
    )
    if problem:
        print(f"\n✗ 拒绝写盘：{problem}", flush=True)
        print(f"  原快照未改动：{out}（上一版 {previous} 条）", flush=True)
        print("  确认要覆盖：加 --allow-shrink；只想查原因：见 demo/PITFALLS.md", flush=True)
        return 2

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    size_kb = out.stat().st_size / 1024
    print(
        f"\n完成：{len(snapshots)} 条，{size_kb:.0f} KB\n"
        f"  错误响应跳过 {stats['err']}，超限丢弃 {stats['huge']}，解析失败 {stats['bad']}，"
        f"涉及 {len(seen_paths)} 个接口路径",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
