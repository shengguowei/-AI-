"""P1 验收截图：在同一进程内起服务，登运营专员账号打开店铺管理页。

不依赖外部已启动的服务：沙箱会在命令结束时回收后台进程，起一个独立服务
再截图会拿到 connection refused，还不如在脚本里把服务拉起来。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

PORT = 8021
BASE = f"http://127.0.0.1:{PORT}"
OUT = Path(r"G:/跨境电商项目/跨境电商/运营模块/_验收截图")
OUT.mkdir(parents=True, exist_ok=True)


def serve() -> tuple[uvicorn.Server, threading.Thread]:
    from apps.api.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return server, thread


def wait_ready(timeout: float = 60.0) -> None:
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


def main() -> None:
    server, _thread = serve()
    try:
        wait_ready()
        token = token_of("zhaomin")
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1680, "height": 1050})
            errors: list[str] = []
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.add_init_script(f"localStorage.setItem('wh.token', {json.dumps(token)});")
            page.goto(f"{BASE}/#p43", wait_until="networkidle")
            page.wait_for_timeout(2500)

            skip = page.get_by_role("button", name="跳过")
            if skip.count():
                skip.first.click()
                page.wait_for_timeout(1000)

            page.screenshot(path=str(OUT / "P1_店铺管理_运营专员.png"))
            print("menu_visible=", page.locator(".ant-menu >> text=店铺管理").count() > 0)
            print("rows=", page.locator("tbody tr.ant-table-row").count())
            print("kpi=", page.locator(".kpi-card").count())
            print("console_errors=", [item for item in errors if "favicon" not in item][:5])
            browser.close()
    finally:
        server.should_exit = True
        time.sleep(1.5)


if __name__ == "__main__":
    main()
