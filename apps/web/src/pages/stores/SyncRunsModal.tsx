import { useEffect, useState } from "react";
import { Empty, Modal, Space, Table, Tag, Typography } from "antd";
import { fetchData } from "../../api/client";
import { StoreRow, SyncRun, SyncStep } from "./types";

const { Text } = Typography;

/**
 * 同步记录：一次同步做了什么，逐段看。
 *
 * 为什么不是"一行一条日志"：同步是三步的组合（资料 / Listing / 日汇总），
 * 只看一行 `status=partial` 回答不了"是哪一段没成"。这一步恰好是运营下一步
 * 动作的依据——Listing 被挡是因为来源等级，订单被挡是因为那几天已关账，
 * 处理方式完全不同。
 *
 * `token` 这一段只在续期发生时才出现：它是过程事件，不是数据步骤，
 * 但它解释了"为什么这次多花了一次平台往返"。
 */
const STEP_LABEL: Record<string, string> = {
  token: "令牌",
  profile: "店铺资料",
  listing: "Listing",
  orders: "渠道日汇总",
};

const STATUS_TONE: Record<string, string> = {
  ok: "green",
  partial: "gold",
  failed: "red",
  running: "blue",
};

const STATUS_TEXT: Record<string, string> = {
  ok: "成功",
  partial: "部分成功",
  failed: "失败",
  running: "进行中",
};

const KIND_TEXT: Record<string, string> = {
  all: "全部",
  profile: "资料",
  listing: "Listing",
  orders: "日汇总",
};

const TRIGGER_TEXT: Record<string, string> = {
  after_auth: "授权后",
  manual: "手动",
  // 与 `format.ts` 的同一份词表保持一致：后端常量是 `scheduled`。
  scheduled: "定时巡检",
};

function stepSummary(step: SyncStep): string {
  const label = STEP_LABEL[step.kind] || step.kind;
  if (step.status === "failed") return `${label} 失败`;
  const extra: string[] = [];
  if (step.created) extra.push(`新增 ${step.created}`);
  if (step.updated) extra.push(`更新 ${step.updated}`);
  if (step.unchanged) extra.push(`未变 ${step.unchanged}`);
  if (step.skipped) extra.push(`跳过 ${step.skipped}`);
  const tail = extra.length ? `（${extra.join(" · ")}）` : "";
  return `${label} ${step.rows_updated}/${step.rows_in}${tail}`;
}

function shortTime(value: string | null): string {
  if (!value) return "—";
  return value.replace("T", " ").slice(0, 16);
}

export function SyncRunsModal({
  store,
  open,
  onClose,
}: {
  store: StoreRow | null;
  open: boolean;
  onClose: () => void;
}) {
  const [runs, setRuns] = useState<SyncRun[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!open || !store) return;
    let alive = true;
    setLoading(true);
    fetchData<{ items: SyncRun[] }>(`/stores/${store.code}/sync-runs?limit=10`)
      .then((data) => {
        if (alive) setRuns(data.items);
      })
      .catch(() => {
        if (alive) setRuns([]);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [open, store]);

  return (
    <Modal
      title={store ? `${store.name} · 同步记录` : "同步记录"}
      open={open}
      onCancel={onClose}
      footer={null}
      width={920}
      destroyOnClose
    >
      <Table<SyncRun>
        rowKey="run_no"
        size="small"
        loading={loading}
        dataSource={runs}
        pagination={false}
        locale={{ emptyText: <Empty description="还没有同步记录" image={Empty.PRESENTED_IMAGE_SIMPLE} /> }}
        columns={[
          {
            title: "时间",
            dataIndex: "started_at",
            width: 140,
            render: (value: string | null) => <Text style={{ fontSize: 12 }}>{shortTime(value)}</Text>,
          },
          {
            title: "范围",
            dataIndex: "kind",
            width: 110,
            render: (value: string, row) => (
              <Space size={4}>
                <span>{KIND_TEXT[value] || value}</span>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {TRIGGER_TEXT[row.trigger] || row.trigger}
                </Text>
              </Space>
            ),
          },
          {
            title: "结论",
            dataIndex: "status",
            width: 90,
            render: (value: string) => <Tag color={STATUS_TONE[value] || "default"}>{STATUS_TEXT[value] || value}</Tag>,
          },
          {
            title: "明细",
            dataIndex: "steps",
            // 明细是这张表的主体：每段一行，读的是"哪一段写了多少、为什么跳过"。
            // 不给它固定宽度，让它吃掉剩余空间；前四列窄，挤压的是它。
            onCell: () => ({ style: { minWidth: 380 } }),
            render: (_: unknown, row: SyncRun) => (
              <Space direction="vertical" size={2} style={{ width: "100%" }}>
                {(row.steps || []).map((step, index) => (
                  <Space key={`${step.kind}-${index}`} size={6}>
                    <Tag
                      color={STATUS_TONE[step.status] || "default"}
                      style={{ marginInlineEnd: 0 }}
                    >
                      {stepSummary(step)}
                    </Tag>
                    {step.detail ? (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {step.detail}
                      </Text>
                    ) : null}
                  </Space>
                ))}
                {row.error ? (
                  <Text type="danger" style={{ fontSize: 12 }}>
                    {row.error}
                  </Text>
                ) : null}
              </Space>
            ),
          },
        ]}
      />
    </Modal>
  );
}
