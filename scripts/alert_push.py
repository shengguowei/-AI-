"""把未推送的告警发到企业微信（或任意兼容 webhook 的通道）。

为什么是独立脚本而不是塞进 API 进程：
- 推送要能**在服务挂掉之后继续跑**。告警最该到达的时候，往往正是主进程不健康的时候，
  把发送逻辑绑在业务进程里，等于让告警跟着故障一起消失；
- 它是一个可以 cron / systemd timer / 容器 sidecar 承载的独立循环，重启不影响业务。

用法：
    python scripts/alert_push.py --once              # 巡检一次 + 推送一次
    python scripts/alert_push.py --loop 60           # 常驻，每 60 秒一轮
    python scripts/alert_push.py --dry-run           # 只打印将要发送的内容
    python scripts/alert_push.py --test              # 发一条测试消息验证通道
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._bootstrap import boot  # noqa: E402


def _run_once(*, dry_run: bool, scan: bool) -> int:
    from core.clock import DbClock
    from core.db.session import get_session
    from core.obs import notify
    from core.obs.alerts import scan_overdue_approvals

    with get_session() as session:
        if scan:
            clock = DbClock(session)
            created = scan_overdue_approvals(session, now=clock.now())
            if created:
                print(f"巡检：新增超期审批告警 {created} 条")

        if dry_run:
            rows = notify.pending_alerts(session, limit=50)
            print(f"待推送 {len(rows)} 条")
            for row in rows:
                print("-" * 60)
                print(notify.format_message(row))
            return 0

        result = notify.deliver_pending(session)
        print(
            f"告警推送：待发 {result.pending} / 成功 {result.sent} / 失败 {result.failed}"
            + (f"（{result.skipped_reason}）" if result.skipped_reason else "")
        )
        # 有失败就返回非零，交给外层（cron / supervisor）去判断要不要报警
        return 0 if result.failed == 0 else 2


def _send_test() -> int:
    import httpx

    from core.obs import notify

    url = notify.webhook_from_env()
    if not url:
        print("未配置 ALERT_WEBHOOK_URL（形如 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx）")
        return 2
    payload = {
        "msgtype": "markdown",
        "markdown": {"content": "🔵 **告警通道自检**\n> 收到这条说明 webhook 配通了。\n> 时间：" + time.strftime("%Y-%m-%d %H:%M:%S")},
    }
    try:
        response = httpx.post(url, json=payload, timeout=5)
        body = response.json() if response.content else {}
    except (httpx.HTTPError, ValueError) as exc:
        print(f"发送失败：{type(exc).__name__}: {exc}")
        return 2
    if response.status_code == 200 and int(body.get("errcode", 0)) == 0:
        print("测试消息已发送，去群里看一眼")
        return 0
    print(f"发送失败：HTTP {response.status_code} {body}")
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(description="告警外发")
    parser.add_argument("--once", action="store_true", help="执行一轮（默认）")
    parser.add_argument("--loop", type=int, metavar="SECONDS", help="常驻循环，间隔秒数")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不发送")
    parser.add_argument("--no-scan", action="store_true", help="跳过巡检，只推送已有告警")
    parser.add_argument("--test", action="store_true", help="发一条测试消息")
    args = parser.parse_args()

    boot(seed_if_empty=False)

    if args.test:
        return _send_test()

    if args.loop:
        interval = max(args.loop, 5)
        print(f"告警外发循环启动，间隔 {interval}s（Ctrl-C 退出）")
        while True:
            try:
                _run_once(dry_run=args.dry_run, scan=not args.no_scan)
            except KeyboardInterrupt:
                return 0
            except Exception as exc:  # 单轮失败不能让整个循环退出
                print(f"本轮异常：{type(exc).__name__}: {exc}")
            time.sleep(interval)

    return _run_once(dry_run=args.dry_run, scan=not args.no_scan)


if __name__ == "__main__":
    raise SystemExit(main())
