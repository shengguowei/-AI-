"""P2b 验收截图：添店铺 → 建 pending 店 → 整页跳转沙箱同意页 → 回调 → 已授权。

整条链路都是真的：state 落库、同意页表单 POST、回调换令牌、加密落库、首次同步。
只有"平台"那一端是本地仿真的。

用独立的临时库（`data/_shot_p2b.db`），不污染演示库：截图会真的建店、真的写凭据。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from pathlib import Path

DB = Path(r"G:/跨境电商项目/wh-agent/data/_shot_p2b.db")
if DB.exists():
    DB.unlink()
# 必须在 import core.config 之前设置：Settings.load 会把 .env 灌进 os.environ，
# 但已有的环境变量优先，正好用来覆盖数据库路径。
os.environ["DATABASE_URL"] = "sqlite:///" + DB.as_posix()

import uvicorn  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PORT = 8023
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


def call(method: str, path: str, token: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())


def token_of(username: str, password: str = "Demo@2026") -> str:
    body = json.dumps({"username": username, "password": password}).encode()
    request = urllib.request.Request(
        f"{BASE}/api/v1/auth/login", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())["data"]["token"]


def main() -> None:
    server = serve()
    try:
        wait_ready()
        token = token_of("zhaomin")

        # 页面里配凭证这一步 P2a 已验收过，这里用接口预置一份已验证的亚马逊凭证，
        # 好让截图聚焦在"建店 → 跳转 → 回调"这段。
        call(
            "PUT",
            "/api/v1/stores/credentials/amazon",
            token,
            {"client_id": "amzn1.application-oa2-client.shot0002", "secret": "shot-client-secret-0002"},
        )
        verified = call("POST", "/api/v1/stores/credentials/amazon/verify", token)
        print("credential_verify=", verified["data"]["status"])

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1680, "height": 1120})
            errors: list[str] = []
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.add_init_script(f"localStorage.setItem('wh.token', {json.dumps(token)});")
            page.goto(f"{BASE}/#p43", wait_until="networkidle")
            page.wait_for_timeout(2200)
            skip = page.get_by_role("button", name="跳过")
            if skip.count():
                skip.first.click()
                page.wait_for_timeout(700)

            page.get_by_role("button", name="添加店铺").first.click()
            page.wait_for_timeout(600)
            page.locator(".ant-modal .ant-card", has_text="Amazon").first.click()
            page.wait_for_timeout(600)
            page.screenshot(path=str(OUT / "P2b_已有凭证可继续.png"))
            page.get_by_role("button", name="下一步").click()
            page.wait_for_timeout(500)

            page.get_by_placeholder("例如 Amazon-US-新店").fill("Amazon-US-OAuth店")
            page.screenshot(path=str(OUT / "P2b_选择跳转授权.png"))
            page.get_by_role("button", name="建店并去授权").click()

            # 整页跳转：先到沙箱同意页
            page.wait_for_url("**/stores/oauth/sandbox/authorize**", timeout=20000)
            page.wait_for_timeout(600)
            page.screenshot(path=str(OUT / "P2b_沙箱同意页.png"), full_page=True)
            consent_text = page.inner_text("body")

            page.get_by_role("button", name="同意并授权").click()
            # 同意 → 302 回调 → 302 回前端列表
            page.wait_for_url("**/?oauth=**", timeout=20000)
            page.wait_for_timeout(2500)
            page.screenshot(path=str(OUT / "P2b_授权完成回到列表.png"), full_page=True)

            rows = page.locator("tbody tr.ant-table-row")
            names = [rows.nth(i).inner_text().split("\n")[0] for i in range(rows.count())]
            new_row = next((item for item in names if "OAuth" in item), "")
            body_text = page.inner_text("body")
            print("consent_has_sandbox_notice=", "沙箱仿真页" in consent_text)
            print("consent_has_store=", "Amazon-US-OAuth店" in consent_text)
            print("rows=", rows.count())
            print("new_store_row=", new_row)
            print("success_toast=", "授权完成" in body_text)
            print("url_after=", page.url)
            print("console_errors=", [item for item in errors if "favicon" not in item][:5])
            browser.close()
    finally:
        server.should_exit = True
        time.sleep(1.5)


if __name__ == "__main__":
    main()
