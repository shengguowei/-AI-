import { useState } from "react";
import { Alert, Card, Col, Row, Slider, Space, Table, Tag, Typography } from "antd";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, LevelTag } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 缺货看板：断货倒计时 → 最晚下单日 → 还来不来得及。
 *
 * 这一页只比 A1 的库存风险多算一列「最晚下单日 = 断货日 − 交期均值」。
 * 多这一列的理由很实在：采购员看到"9 天后断货"没有行动感，看到"最晚后天必须下单"
 * 才知道今天要干什么；看到"已经来不及了"，才知道该改调拨或走空运，而不是继续下单。
 *
 * 口径刻意复用 A1：如果这里另写一套净需求算法，同一个 SKU 会在三个页面给出三个断货日，
 * 而评审时一眼就能看出系统自相矛盾。
 */

type StockoutRow = {
  sku: string;
  warehouse_code: string;
  level: string;
  available_qty: number;
  in_transit_qty: number;
  daily_qty: number;
  coverage_days: number | null;
  gap_date: string;
  gap_qty: number | null;
  days_to_gap: number;
  leadtime_days: number | null;
  latest_order_date: string | null;
  too_late: boolean;
  in_transit_can_help: boolean;
};

type StockoutData = {
  items: StockoutRow[];
  summary: { total: number; within_7: number; within_30: number; too_late: number; no_leadtime: number };
  basis: string;
};

export default function P28Stockout() {
  const [horizon, setHorizon] = useState(30);
  const data = useAsync<StockoutData>(() => fetchData<StockoutData>(`/orders/stockout?horizon_days=${horizon}`), [horizon]);

  if (data.loading && !data.data) return <LoadingState />;
  if (data.error) return <ErrorState error={data.error} onRetry={data.reload} />;

  const summary = data.data!.summary;

  return (
    <div>
      <PageTitle title="缺货看板" desc="断货倒计时与最晚下单日；口径与库存风险（A1）一致" />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard title={`${horizon} 天内断货`} value={summary.total} suffix="个" hint="SKU × 仓" />
        </Col>
        <Col span={4}>
          <KpiCard title="7 天内" value={summary.within_7} suffix="个" hint="本周必须动作" />
        </Col>
        <Col span={5}>
          <KpiCard title="下单也来不及" value={summary.too_late} suffix="个" hint="需调拨 / 空运 / 接受断货" />
        </Col>
        <Col span={5}>
          <KpiCard title="交期缺失" value={summary.no_leadtime} suffix="个" hint="算不出最晚下单日" />
        </Col>
        <Col span={6}>
          <div style={{ padding: "8px 0" }}>
            <Text type="secondary">预警窗口：{horizon} 天</Text>
            <Slider min={7} max={90} value={horizon} onChange={setHorizon} tooltip={{ formatter: (value) => `${value} 天` }} />
          </div>
        </Col>
      </Row>

      <Card size="small">
        <Alert type="info" showIcon style={{ marginBottom: 12 }} message={data.data!.basis} />
        <Table<StockoutRow>
          rowKey={(row) => `${row.sku}-${row.warehouse_code}`}
          size="small"
          dataSource={data.data!.items}
          pagination={{ pageSize: 12, hideOnSinglePage: true }}
          locale={{ emptyText: "窗口内没有断货风险" }}
          columns={[
            { title: "SKU", dataIndex: "sku", width: 100, render: (value: string) => <Text strong>{value}</Text> },
            { title: "仓", dataIndex: "warehouse_code", width: 80 },
            { title: "等级", dataIndex: "level", width: 80, render: (value: string) => <LevelTag level={value} /> },
            { title: "可用", dataIndex: "available_qty", width: 80, align: "right" as const },
            { title: "在途", dataIndex: "in_transit_qty", width: 80, align: "right" as const },
            {
              title: "覆盖天数",
              dataIndex: "coverage_days",
              width: 100,
              align: "right" as const,
              render: (value: number | null) => (value === null ? "—" : `${value} 天`),
            },
            {
              title: "断货日",
              width: 160,
              render: (_: unknown, row: StockoutRow) => (
                <Space size={4}>
                  <span>{row.gap_date}</span>
                  <Tag color={row.days_to_gap <= 7 ? "red" : row.days_to_gap <= 14 ? "orange" : "default"}>
                    {row.days_to_gap} 天
                  </Tag>
                </Space>
              ),
            },
            {
              title: "缺口",
              dataIndex: "gap_qty",
              width: 90,
              align: "right" as const,
              render: (value: number | null) => (value === null ? "—" : value),
            },
            {
              title: "交期",
              dataIndex: "leadtime_days",
              width: 90,
              align: "right" as const,
              render: (value: number | null) => (value === null ? <Text type="warning">缺失</Text> : `${value} 天`),
            },
            {
              title: "最晚下单日",
              width: 190,
              render: (_: unknown, row: StockoutRow) =>
                row.latest_order_date === null ? (
                  <Text type="secondary">—</Text>
                ) : row.too_late ? (
                  <Space size={4}>
                    <span>{row.latest_order_date}</span>
                    <Tag color="red">已过</Tag>
                  </Space>
                ) : (
                  <Space size={4}>
                    <span>{row.latest_order_date}</span>
                    <Tag color="blue">可下单</Tag>
                  </Space>
                ),
            },
            {
              title: "在途可救",
              dataIndex: "in_transit_can_help",
              width: 100,
              render: (value: boolean) => (value ? <Tag color="green">有在途</Tag> : <Text type="secondary">无</Text>),
            },
          ]}
        />
      </Card>
    </div>
  );
}
