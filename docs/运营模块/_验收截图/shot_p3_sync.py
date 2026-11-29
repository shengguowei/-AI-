"""P3 验收截图：授权 → 同步（Listing + 近 30 天日汇总）→ 记录 → 续期。

与 P2b 的截图脚本同一套做法：独立临时库（`data/_shot_p3.db`）、真跑服务、
真点页面，只有"平台"那一端是本地仿真的。

要证明的四件事：
1. 同步真的写进去了——页面上该店「本月订单 / 本月 GMV」不再是 0，同步记录里
   Listing 与日汇总各写了多少行都能逐段看到；
2. 二次同步幂等——再点一次，行数不增（脚本用接口对两次同步后的行数）；
3. 令牌列能回答"还有多久过期、会不会自动续"；
4. 「续期」按钮真的能换掉令牌，且提示里说了这件事。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from pathlib import Path

DB = Path(r"G:/跨境电商项目/wh-agent/data/_shot_p3.db")
if DB.exists():
    DB.unlink()
os.environ["DATABASE_URL"] = "sqlite:///" + DB.as_posix()

import uvicorn  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PORT = 8024
BASE = f"http://127.0.0.1:{PORT}"
OUT = Path(r"G:/跨境电商项目/跨境电商/运营模块/_验收截图")
OUT.mkdir(parents=True, exist_ok=True)

STORE_NAME = "Amazon-US-同步店"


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

        call(
            "PUT",
            "/api/v1/stores/credentials/amazon",
            token,
            {"client_id": "amzn1.application-oa2-client.shot0003", "secret": "shot-client-secret-0003"},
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

            # 建店并走一次真的跳转授权（拿到 refresh_token，页面上才会出现「续期」）
            page.get_by_role("button", name="添加店铺").first.click()
            page.wait_for_timeout(600)
            page.locator(".ant-modal .ant-card", has_text="Amazon").first.click()
            page.wait_for_timeout(400)
            page.get_by_role("button", name="下一步").click()
            page.wait_for_timeout(400)
            page.get_by_placeholder("例如 Amazon-US-新店").fill(STORE_NAME)
            page.get_by_role("button", name="建店并去授权").click()
            page.wait_for_url("**/stores/oauth/sandbox/authorize**", timeout=20000)
            page.get_by_role("button", name="同意并授权").click()
            page.wait_for_url("**/?oauth=**", timeout=20000)
            page.wait_for_timeout(2600)

            rows = page.locator("tbody tr.ant-table-row")
            target = None
            for index in range(rows.count()):
                if STORE_NAME in rows.nth(index).inner_text():
                    target = rows.nth(index)
                    break
            assert target is not None, "列表里没有新店"
            row_text = target.inner_text().replace("\n", " | ")
            print("row_after_auth=", row_text)

            # 同步记录：逐段看 profile / listing / orders 各写了多少
            target.get_by_role("button", name="记录").click()
            page.wait_for_timeout(1200)
            page.screenshot(path=str(OUT / "P3_同步记录.png"), full_page=True)
            modal_text = page.locator(".ant-modal").inner_text()
            print("modal_has_listing=", "Listing" in modal_text)
            print("modal_has_orders=", "渠道日汇总" in modal_text or "日汇总" in modal_text)
            page.keyboard.press("Escape")
            page.wait_for_timeout(600)

            # 手动同步一次：提示里带行数与是否续期
            target.get_by_role("button", name="同步").click()
            page.wait_for_timeout(2400)
            page.screenshot(path=str(OUT / "P3_同步完成.png"), full_page=True)
            toast_ok = "同步完成" in page.inner_text("body")

            # 续期：只有 auto_refresh 的店才有这个按钮
            refresh_button = target.get_by_role("button", name="续期")
            has_refresh = refresh_button.count() > 0
            if has_refresh:
                refresh_button.first.click()
                page.wait_for_timeout(1800)
                page.screenshot(path=str(OUT / "P3_令牌续期.png"), full_page=True)
            print("has_refresh_button=", has_refresh)
            print("toast_sync_ok=", toast_ok)

            detail = call("GET", "/api/v1/stores", token)["data"]["items"]
            item = next(row for row in detail if row["name"] == STORE_NAME)
            print("token_state=", item["token_state"], "auto_refresh=", item["auto_refresh"])
            print("month_orders=", item["month_orders"], "month_gmv=", item["month_gmv"])

            runs = call("GET", f"/api/v1/stores/{item['code']}/sync-runs", token)["data"]["items"]
            latest = runs[0]
            print("run_status=", latest["status"], "rows=", latest["rows_updated"], "/", latest["rows_in"])
            print("steps=", [(step["kind"], step["status"], step["rows_updated"]) for step in latest["steps"]])

            # 幂等：第二次同步后行数不变（页面上的 GMV 也不该翻倍）
            before = (latest["rows_in"], item["month_gmv"])
            again = call("POST", f"/api/v1/stores/{item['code']}/sync", token)
            after_run = again["data"]["run"]
            after_store = again["data"]["store"]
            print("idempotent_rows=", before[0] == after_run["rows_in"], "gmv_stable=", before[1] == after_store["month_gmv"])

            print("console_errors=", [item for item in errors if "favicon" not in item][:5])
            browser.close()
    finally:
        server.should_exit = True
        time.sleep(1.5)


if __name__ == "__main__":
    main()
