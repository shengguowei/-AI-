"""CLI 演示：一条命令跑完 6 个 Agent，打印七段式结论与关键数字。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.agents.runner import AgentRunner  # noqa: E402
from core.clock import DbClock  # noqa: E402
from core.config import get_settings  # noqa: E402
from core.db.session import get_session  # noqa: E402
from mock.world import loader  # noqa: E402
from scripts._bootstrap import boot  # noqa: E402

CASES = [
    ("inventory_risk", {"sku": "SKU-A", "warehouse_code": "WH-A"}, {"horizon_days": 60}),
    ("discrepancy", {"sku": "SKU-A", "warehouse_code": "WH-A", "window_days": 7}, {}),
    ("aging_disposition", {"sku": "SKU-A", "warehouse_code": "WH-A", "age_threshold_days": 90}, {}),
    ("returns_grading", {"rma_no": "RMA-2026-0088"}, {}),
    # 财务域唯一一个 Agent：两期都留空，由口径层自己挑可比月份
    ("profit_attribution", {}, {}),
    # 运营域第一个 Agent：不指定 SKU，由口径层挑"最该看的那一个"（跌幅最大且样本够）
    ("sales_diagnosis", {}, {}),
]


def main() -> int:
    boot()
    settings = get_settings()
    with get_session() as session:
        loader.reset(session, DbClock(session), datasets=["sku_a_v1"])
        # 财务种子不在数据集 JSON 里，`reset` 只装库存与流水；
        # 归因要读渠道日汇总与费用单，所以这里单独补一次，否则跑出来是"两期都是 0"。
        from mock.world import catalog_ops_seed, fin_seed

        fin_seed.seed_finance(session, DbClock(session))
        # 运营种子同理：调价队列 / Listing / 平台订单不在数据集里，
        # 销量诊断少了它们会把「调价是否落地」「退款率」整块判成"没有这回事"。
        catalog_ops_seed.seed_catalog_ops(session, DbClock(session))
        session.commit()

    with get_session() as session:
        runner = AgentRunner(session, DbClock(session), settings)
        for agent, payload, options in CASES:
            result = runner.run(agent, payload, trigger="test", actor="demo", options=options)
            output = result["output"]
            print("=" * 78)
            print(f"{agent}  status={result['status']}  degraded={result['degraded']}  tools={len(result['tool_trace'])}")
            print("-" * 78)
            print(output["conclusion"])
            extras = output.get("extra", {})
            if agent == "inventory_risk":
                print(
                    f"  覆盖 {extras['coverage_days']} 天 | 缺口第 {extras['first_gap_day']} 天 {extras['first_gap_qty']:g} 件 | "
                    f"净需求 {extras['net_requirement']:g}→{extras['rounded_qty']} | 新 PO 第 {extras['new_po_sellable_day']} 天可售"
                )
            if agent == "discrepancy":
                print(f"  账面 {extras['book_qty']} / 实盘 {extras['actual_qty']} / 差异 {extras['diff_qty']} | 可信度 {extras['trust_score']}")
                for hyp in output["hypotheses"][:3]:
                    print(f"    {hyp['id']} {hyp['statement']} ({hyp['confidence']})")
            if agent == "aging_disposition":
                print(
                    f"  超 90 天 {extras['over_threshold']['qty']} 件（可售 {extras['over_threshold']['available']} / 不可售 {extras['over_threshold']['unsellable']}）"
                    f" | 持有成本 {extras['holding_cost_30d']} USD | 推荐 {extras['recommendation']}"
                )
            if agent == "returns_grading":
                print(
                    f"  三态 {extras['refund_status']}/{extras['physical_status']}/{extras['qc_status']} | 图像分 {extras['image_score']}"
                    f" | 可售增加 {extras['available_increased']}"
                )
            if agent == "profit_attribution":
                driver = extras.get("primary_driver") or {}
                print(
                    f"  {extras['baseline_period']} → {extras['current_period']} 净利变化 {extras['net_change']} USD"
                    f" | 主因 {driver.get('label', '（无）')} {driver.get('impact', '')}"
                    f" | 反向抵消 {extras['offset_amount']} | 残差 {extras['residual']}"
                )
            if agent == "sales_diagnosis":
                items = extras.get("items") or []
                ruled_out = [item["label"] for item in items if item.get("verdict") == "ruled_out"]
                unexplained = extras.get("unexplained_daily")
                print(
                    f"  {extras['sku']} 日均变化 {extras['delta_daily']} 件（{extras['change_rate']}）"
                    f" | 无法解释 {unexplained} 件/天"
                )
                print(f"  已排除：{'、'.join(ruled_out) or '（无）'}")
            print(f"  证据 {len(output['evidence'])} 条 | 动作 {len(output['actions'])} 项 | 待确认 {len(output['human_confirm'])} 条")
        session.commit()

    with get_session() as session:
        from mock.world import invariants

        results = invariants.check_all(session)
        ok = all(item["ok"] for item in results)
        print("=" * 78)
        print("不变量：" + ("全部通过" if ok else json.dumps([item for item in results if not item["ok"]], ensure_ascii=False)))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
