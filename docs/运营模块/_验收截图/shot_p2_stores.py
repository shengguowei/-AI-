"""P2 验收截图：平台凭证录入 → 验证 → 建店绑定令牌 → 列表出现已授权店铺。

用独立的临时库（`data/_shot_p2.db`），不污染演示库：截图过程会真的建一家店、
真的写一份加密凭证，落在 wh.db 里会变成"演示数据里多了一家奇怪的店"。

服务在本进程内起，退出时回收——沙箱会在命令结束时杀掉后台进程，
"先起服务再截图"的写法经常拿到 connection refused。

两个身份各截一遍：
- `zhaomin`（运营专员，store:read + store:manage）：走完整的添加店铺流程；
- `zhangwei`（高管，只有 store:read）：验证按钮被禁用、操作列显示"只读"。
  这一遍不是凑数——P2 首轮截图就是拿 zhangwei 跑的，点下去 403，
  说明"按钮没按权限门控"这个缺陷真实存在过。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from pathlib import Path

DB = Path(r"G:/跨境电商项目/wh-agent/data/_shot_p2.db")
if DB.exists():
    DB.unlink()
# 必须在 import core.config 之前设置：Settings.load 会把 .env 灌进 os.environ，
# 但已有的环境变量优先，正好用来覆盖数据库路径。
os.environ["DATABASE_URL"] = "sqlite:///" + DB.as_posix()

import uvicorn  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PORT = 8022
BASE = f"http://127.0.0.1:{PORT}"
OUT = Path(r"G:/跨境电商项目/跨境电商/运营模块/_验收截图")
OUT.mkdir(parents=True, exist_ok=True)


def serve():
    from apps.api.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    return server


def wait_ready(timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/api/v1/health", timeout=2):
                return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("服务未在预期时间内就绪")


def token_of(username: str, password: str = "Demo@2026") -> str:
    body = json.dumps({"username": username, "password": password}).encode()
    request = urllib.request.Request(
        f"{BASE}/api/v1/auth/login", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())["data"]["token"]


def open_page(browser, token: str):
    page = browser.new_page(viewport={"width": 1680, "height": 1120})
    errors: list[str] = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.add_init_script(f"localStorage.setItem('wh.token', {json.dumps(token)});")
    page.goto(f"{BASE}/#p43", wait_until="networkidle")
    page.wait_for_timeout(2500)
    skip = page.get_by_role("button", name="跳过")
    if skip.count():
        skip.first.click()
        page.wait_for_timeout(800)
    return page, errors


def main() -> None:
    server = serve()
    try:
        wait_ready()
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)

            # —— 运营专员：完整添加流程 ——
            page, errors = open_page(browser, token_of("zhaomin"))
            page.screenshot(path=str(OUT / "P2_凭证面板.png"), full_page=True)

            page.get_by_role("button", name="添加店铺").first.click()
            page.wait_for_timeout(700)
            page.screenshot(path=str(OUT / "P2_添加店铺_选平台.png"))

            page.locator(".ant-modal .ant-card", has_text="Amazon").first.click()
            page.wait_for_timeout(500)
            inputs = page.locator(".ant-modal input")
            inputs.nth(0).fill("amzn1.application-oa2-client.shot0001")
            inputs.nth(1).fill("shot-client-secret-0001")
            page.get_by_role("button", name="保存并验证").click()
            page.wait_for_timeout(1800)
            page.screenshot(path=str(OUT / "P2_凭证验证通过.png"))
            # 断言文案取弹窗里的那句「凭证已验证」：面板里的「凭证有效」在弹窗关闭后才出现，
            # 拿它做断言会在正确的流程上误报 False。
            ok_alert = page.locator(".ant-modal >> text=凭证已验证").count() > 0

            page.get_by_role("button", name="下一步").click()
            page.wait_for_timeout(500)
            page.get_by_placeholder("例如 Amazon-US-新店").fill("Amazon-US-截图店")
            page.get_by_placeholder("sbx_demo1234").fill("sbx_shot1234")
            page.get_by_role("button", name="绑定令牌并添加").click()
            page.wait_for_timeout(2600)
            page.screenshot(path=str(OUT / "P2_新店已授权.png"), full_page=True)

            rows = page.locator("tbody tr.ant-table-row")
            names = [rows.nth(i).inner_text().split("\n")[0] for i in range(rows.count())]
            print("verify_ok_alert=", ok_alert)
            print("rows=", rows.count())
            print("has_new_store=", any("Amazon-US-截图店" in item for item in names))
            print("names=", names)
            print("console_errors=", [item for item in errors if "favicon" not in item][:5])

            # —— 高管：只读门控 ——
            viewer, viewer_errors = open_page(browser, token_of("zhangwei"))
            viewer.screenshot(path=str(OUT / "P2_只读视图.png"), full_page=True)
            add_btn = viewer.get_by_role("button", name="添加店铺").first
            print("readonly_add_disabled=", add_btn.is_disabled())
            print("readonly_hint=", viewer.locator("text=只读视图").count() > 0)
            print("readonly_console_errors=", [item for item in viewer_errors if "favicon" not in item][:5])

            browser.close()
    finally:
        server.should_exit = True
        time.sleep(1.5)


if __name__ == "__main__":
    main()
