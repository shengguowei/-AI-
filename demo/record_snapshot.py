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
