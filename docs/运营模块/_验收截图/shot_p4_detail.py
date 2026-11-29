"""P4 验收截图：店铺详情抽屉 × 三套主题 + 一条错误分支。

不新起一套做法：独立临时库（`data/_shot_p4.db`）、真跑服务、真点页面，
只有"平台"那一端是本地仿真的（与 `shot_p3_sync.py` 同一套）。

要证明的四件事：
1. **抽屉一个请求画完**：授权范围、令牌有效期、数据落位、最近同步、授权尝试、
   错误原文都在同一屏，没有三块各自转圈的区域；
2. **三套主题都能读**：经典浅色 / 科技深色 / 科技浅色下文字与标签都可读，
   控制台没有错误（深色下的白底卡片、浅色下的白字是这类页面最常见的问题）；
3. **错误分支说人话**：把令牌改成已过期，顶部提示要变成红色的
   「访问令牌已过期」并给出"先续期、续不上再授权"，而不是一句"同步失败"；
4. **详情不漏令牌**：响应与页面文本里都不该出现明文令牌或密文前缀。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

DB = Path(r"G:/跨境电商项目/wh-agent/data/_shot_p4.db")
if DB.exists():
    DB.unlink()
os.environ["DATABASE_URL"] = "sqlite:///" + DB.as_posix()
# 母钥从 `.env` 读，不要在这里另造一把：`STORE_TOKEN_KEY` 必须是 32 字节的 base64，
# 随手写一个字符串只会换来 503「不是合法的 base64」，而且排查时会以为是加密坏了。

import uvicorn  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PORT = 8025
BASE = f"http://127.0.0.1:{PORT}"
OUT = Path(r"G:/跨境电商项目/跨境电商/运营模块/_验收截图")
OUT.mkdir(parents=True, exist_ok=True)

STORE_NAME = "Amazon-US-详情店"
SANDBOX_TOKEN = "sbx_p4shot0001"

THEMES = [
    ("classic", "经典浅色", "P4_详情_经典浅色.png"),
    ("tech-dark", "科技深色", "P4_详情_科技深色.png"),
]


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


def expire_token(store_code: str) -> None:
    """把这家店的令牌改成"已过期"，为了截出错误分支。

    走库而不是走接口：没有"把令牌改成过期"这种接口，也不该有。
    """
    from sqlalchemy import select

    from core.db.models import Store, StoreCredential
    from core.db.session import session_scope

    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == store_code)).scalar_one()
        row = session.execute(
            select(StoreCredential).where(StoreCredential.store_id == store.id)
        ).scalar_one()
        row.expires_at = datetime.now(UTC) - timedelta(minutes=5)
        store.token_expires_at = datetime.now(UTC) - timedelta(minutes=5)
        store.sync_status = "failed"
        store.last_error = "orders: 平台返回 401 Unauthorized（invalid_access_token）"
        session.commit()


def open_detail(page, store_name: str) -> str:
    """点开某家店的详情抽屉，返回抽屉里的全部文本。"""
    rows = page.locator("tbody tr.ant-table-row")
    target = None
    for index in range(rows.count()):
        if store_name in rows.nth(index).inner_text():
            target = rows.nth(index)
            break
    assert target is not None, f"列表里没有 {store_name}"
    target.get_by_role("button", name="详情").click()
    page.wait_for_selector(".ant-drawer-content", state="visible", timeout=15000)
    # 等骨架屏消失，而不是等一个固定毫秒数：等 1.4 秒有时会在数据回来之前就截图，
    # 出来一张"正在加载"，只能靠人眼发现。
    page.wait_for_selector(".ant-drawer-content .ant-skeleton", state="detached", timeout=20000)
    page.wait_for_timeout(300)
    return page.locator(".ant-drawer-content").inner_text()


def main() -> None:
    server = serve()
    errors: list[str] = []
    try:
        wait_ready()
        token = token_of("zhaomin")
        call(
            "PUT",
            "/api/v1/stores/credentials/amazon",
            token,
            {"client_id": "amzn1.application-oa2-client.shot0004", "secret": "shot-client-secret-0004"},
        )
        print("verify=", call("POST", "/api/v1/stores/credentials/amazon/verify", token)["data"]["status"])

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)

            # ---- 先用经典浅色建一家店并走完一次真的跳转授权（拿到 scopes 与刷新令牌）
            page = browser.new_page(viewport={"width": 1680, "height": 1120})
            page.on("console", lambda msg: errors.append(f"classic: {msg.text}") if msg.type == "error" else None)
            page.add_init_script(f"localStorage.setItem('wh.token', {json.dumps(token)});")
            page.goto(f"{BASE}/#p43", wait_until="networkidle")
            page.wait_for_timeout(2000)
            skip = page.get_by_role("button", name="跳过")
            if skip.count():
                skip.first.click()
                page.wait_for_timeout(600)

            page.get_by_role("button", name="添加店铺").first.click()
            page.wait_for_timeout(500)
            page.locator(".ant-modal .ant-card", has_text="Amazon").first.click()
            page.wait_for_timeout(300)
            page.get_by_role("button", name="下一步").click()
            page.wait_for_timeout(300)
            page.get_by_placeholder("例如 Amazon-US-新店").fill(STORE_NAME)
            page.get_by_role("button", name="建店并去授权").click()
            page.wait_for_url("**/stores/oauth/sandbox/authorize**", timeout=20000)
            page.get_by_role("button", name="同意并授权").click()
            page.wait_for_url("**/?oauth=**", timeout=20000)
            # 等授权成功的 toast 自己消失（默认 3 秒）：它浮在右上角，
            # 抽屉截图的标题会被盖掉半行，而这张图是要放进验收记录的。
            page.wait_for_timeout(3800)

            text = open_detail(page, STORE_NAME)
            page.locator(".ant-drawer-content").screenshot(path=str(OUT / "P4_详情_经典浅色.png"))
            for needle in ("授权与令牌", "数据落位", "最近同步", "最近授权尝试", "最近错误", "授权正常"):
                print(f"classic_has[{needle}]=", needle in text)
            print("classic_scopes=", "listing:read" in text, "orders:read" in text)
            print("classic_window=", "近 30 天渠道日汇总" in text)
            print("classic_leak=", SANDBOX_TOKEN in text or "v1:" in text)

            # ---- 人工维护的平台：不该有任何授权类按钮，只留详情（这是方案里写死的一条）
            page.keyboard.press("Escape")
            # 等抽屉真的关掉。只等 600ms 有时它还在淡出，`open_detail` 会立刻拿到
            # 上一家店的 DOM，于是"人工维护"的断言在亚马逊店的内容上跑，必然为假。
            page.wait_for_selector(".ant-drawer-content", state="hidden", timeout=10000)
            manual_text = open_detail(page, "Walmart-US")
            page.locator(".ant-drawer-content").screenshot(path=str(OUT / "P4_详情_人工维护.png"))
            print("manual_banner=", "人工维护" in manual_text)
            # 断言"底部没有任何按钮"，而不是"文本里没有'同步'二字"：
            # 提示语里本来就有"没有可同步的令牌"，按字面判会误伤。
            print("manual_footer=", page.locator(".ant-drawer-footer").inner_text().strip())
            print("manual_no_buttons=", page.locator(".ant-drawer-footer button").count() == 0)

            # ---- 科技深色：同一家店，换主题再看一遍（深色下的对比度是重点）
            dark = browser.new_page(viewport={"width": 1680, "height": 1120})
            dark.on("console", lambda msg: errors.append(f"dark: {msg.text}") if msg.type == "error" else None)
            dark.add_init_script(f"localStorage.setItem('wh.token', {json.dumps(token)});")
            dark.add_init_script(
                "localStorage.setItem('wh.appearance.v1', "
                "JSON.stringify({theme:'tech-dark',density:'normal',width:'full',texture:true}));"
            )
            dark.goto(f"{BASE}/#p43", wait_until="networkidle")
            dark.wait_for_timeout(2200)
            skip = dark.get_by_role("button", name="跳过")
            if skip.count():
                skip.first.click()
                dark.wait_for_timeout(600)
            dark.screenshot(path=str(OUT / "P4_列表_科技深色.png"), full_page=True)
            open_detail(dark, STORE_NAME)
            dark.locator(".ant-drawer-content").screenshot(path=str(OUT / "P4_详情_科技深色.png"))

            # ---- 错误分支：把令牌改成已过期，科技浅色下看提示条
            items = call("GET", "/api/v1/stores", token)["data"]["items"]
            code = next(row["code"] for row in items if row["name"] == STORE_NAME)
            expire_token(code)

            light = browser.new_page(viewport={"width": 1680, "height": 1120})
            light.on("console", lambda msg: errors.append(f"light: {msg.text}") if msg.type == "error" else None)
            light.on("requestfailed", lambda req: print("REQFAIL:", req.url, req.failure))
            light.add_init_script(f"localStorage.setItem('wh.token', {json.dumps(token)});")
            light.add_init_script(
                "localStorage.setItem('wh.appearance.v1', "
                "JSON.stringify({theme:'tech-light',density:'normal',width:'full',texture:true}));"
            )
            light.goto(f"{BASE}/#p43", wait_until="networkidle")
            light.wait_for_timeout(2200)
            skip = light.get_by_role("button", name="跳过")
            if skip.count():
                skip.first.click()
                light.wait_for_timeout(600)
            error_text = open_detail(light, STORE_NAME)
            light.locator(".ant-drawer-content").screenshot(path=str(OUT / "P4_详情_错误分支.png"))
            print("expired_title=", "访问令牌已过期" in error_text)
            print("expired_advice=", "续期" in error_text)
            print("expired_error_raw=", "invalid_access_token" in error_text)

            real_errors = [item for item in errors if "favicon" not in item]
            print("console_errors=", real_errors[:6])
            browser.close()
    finally:
        server.should_exit = True
        time.sleep(1.5)


if __name__ == "__main__":
    main()
