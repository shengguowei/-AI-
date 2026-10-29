"""运维小工具：巡检、看告警、看黄金指标。

不依赖 HTTP（直接读库），所以服务挂了也能用——这正是运维最需要它的时候。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._bootstrap import boot  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="告警巡检与指标查看")
    parser.add_argument("--scan", action="store_true", help="触发一次巡检（超期审批 / 不变量）")
    parser.add_argument("--list", action="store_true", help="列出未关闭告警")
    parser.add_argument("--summary", action="store_true", help="打印黄金指标")
    parser.add_argument("--window", type=int, default=60, help="指标窗口（分钟）")
    args = parser.parse_args()

    boot(seed_if_empty=False)

    from core.clock import DbClock
    from core.db.session import get_session
    from core.obs.alerts import list_alerts, scan_overdue_approvals, to_dict
    from core.obs.metrics import summary

    if not (args.scan or args.list or args.summary):
        args.summary = True

    with get_session() as session:
        clock = DbClock(session)
        if args.scan:
            created = scan_overdue_approvals(session, now=clock.now())
            print(f"巡检完成：新增超期审批告警 {created} 条")

        if args.list:
            rows = list_alerts(session, status="open", limit=50)
            if not rows:
                print("没有未确认告警")
            for row in rows:
                item = to_dict(row)
                print(f"[{item['severity']:8}] {item['alert_no']} {item['code']:20} {item['title']} | {item['detail'][:80]}")

        if args.summary:
            data = summary(session, window_minutes=args.window)
            runs = data["runs"]
            print(f"窗口 {args.window} 分钟")
            print(f"  运行 {runs['total']} 次（成功 {runs['succeeded']} / 失败 {runs['failed']} / 降级 {runs['degraded']}）")
            print(f"  成功率 {runs['success_rate']} | P50 {runs['p50_ms']}ms | P95 {runs['p95_ms']}ms | P99 {runs['p99_ms']}ms")
            print(f"  工具 {data['tools']['total']} 次 | 失败率 {data['tools']['fail_rate']} | P95 {data['tools']['p95_ms']}ms")
            print(f"  待审批 {data['approvals']['pending']}（超期 {data['approvals']['overdue']}）")
            print(f"  未确认告警 {data['alerts']['open']} | 人工修订 {data['revisions']}")
            print(f"  饱和度 {data['saturation']['level']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
