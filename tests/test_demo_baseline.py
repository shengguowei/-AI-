"""演示基线必须自带业务单。

这组用例守的是一件很容易退化的事：**新装的系统打开就有东西可看**。

原先「待审批单 / 客服工单 / 促销方案 / 入库质检 / 差异单」全部依赖手动调
`/mock/demo-ops` 生成，所以刚 bootstrap 完的库里这些表都是空的——用户打开
工作台、账实差异页、补货页，看到的是一句提示 + 半屏空白，第一反应是
"这系统什么都没有"，而不是"这里还没有数据"。

把种子挪进 bootstrap 之后，需要一个测试盯着它：哪天有人图省事把 demo_ops
从 seed 里摘掉，这些用例会立刻红。
"""

from __future__ import annotations


def test_baseline_has_business_records(client, reset):
    """演示基线要有可看的业务单，而不是只有库存快照。

    用全量重置来重建基线，而不是依赖 session 级 client 的初始状态：
    前面的用例会各自 reset，库到这一步是什么样不可预知，测试不该赌顺序。
    """
    reset("all")
    discrepancies = client.get("/api/v1/discrepancies").json()["data"]
    assert discrepancies, "账实差异页会变成空页"

    approvals = client.get("/api/v1/approvals?status=pending").json()["data"]
    assert approvals, "工作台的「待我审批」会归零"

    tickets = client.get("/api/v1/service/tickets").json()["data"]
    assert tickets, "客服工单页会变成空页"


def test_discrepancy_baseline_covers_three_states(client, reset):
    """差异单要覆盖待复核 / 复核中 / 已闭环。

    只有 open 的列表会让人以为"差异永远不闭环"；看不到闭环长什么样，
    就没人愿意相信这套流程能走完。
    """
    reset("all")
    rows = client.get("/api/v1/discrepancies").json()["data"]
    statuses = {row["status"] for row in rows}
    assert {"open", "reviewing", "closed"} <= statuses, f"实际状态：{statuses}"

    for row in rows:
        # 一张差异单必须能回答"账面多少、实盘多少、差多少、压了多久"
        assert row["book_qty"] != row["actual_qty"] or row["diff_qty"] != 0
        assert isinstance(row["diff_amount"]["amount"], str)
        assert row["duration_days"] >= 0
        assert row["detected_at"]


def test_discrepancy_seed_is_idempotent(client, reset):
    """全量重置会重放演示单，但不能越放越多。

    重置是演示与答辩的常用动作，如果每次重置都多出一批单子，
    一上午演示下来列表会膨胀到没法看。
    """
    reset("all")
    first = len(client.get("/api/v1/discrepancies").json()["data"])
    reset("all")
    second = len(client.get("/api/v1/discrepancies").json()["data"])
    assert first == second, f"重置不幂等：{first} -> {second}"
    assert first >= 3
