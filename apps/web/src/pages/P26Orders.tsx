import { useState } from "react";
import { Alert, Card, Col, Input, Row, Select, Space, Table, Tabs, Tag, Tooltip, Typography } from "antd";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, MoneyText } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 订单中心：平台订单 + 售后订单。
 *
 * `status` 与 `ship_status` 是两个维度，这一点必须写在页面上：
 * 前者是客户侧生命周期（付了没、签收没），后者是我方履约进度（标发没、交运没）。
 * 已签收但系统显示待标发是**正常现象**——签收是平台回传的，标发是我方动作，
 * 两条链路本来就不同步。合并成一个字段，页面会互相打架。
 */

type OrderRow = {
  order_no: string;
  channel: string;
  store_name: string;
  sku: string;
  qty: number;
  currency: string;
  item_amount: number;
  refund_amount: number;
  status: string;
  fulfillment: string;
  ship_status: string;
  tracking_no: string | null;
  carrier: string | null;
  buyer_country: string;
  ordered_at: string | null;
  promised_ship_at: string | null;
  shipped_at: string | null;
  late_hours: number;
  is_late: boolean;
  tracking_missing: boolean;
  issue?: string;
  risk?: string | null;
};

type OrderData = {
  items: OrderRow[];
  summary: {
    total: number;
    gmv: number;
    refund: number;
    fba: number;
    fbm: number;
    pending_ship: number;
    late: number;
    tracking_missing: number;
  };
  window_days?: number;
};

type AfterSaleData = {
  items: OrderRow[];
  summary: { total: number; refund_amount: number; after_sale: number; refunded: number; risk: number };
};

const STATUS_TEXT: Record<string, string> = {
  paid: "已付款",
  shipped: "已发货",
  delivered: "已签收",
  refunded: "已退款",
  cancelled: "已取消",
  after_sale: "售后中",
};

const SHIP_TEXT: Record<string, { color: string; text: string }> = {
  pending: { color: "orange", text: "待标发" },
  labeled: { color: "blue", text: "已出单" },
  shipped: { color: "green", text: "已交运" },
  exception: { color: "red", text: "异常" },
  not_required: { color: "default", text: "FBA 无需标发" },
};

export default function P26Orders({ initialTab }: { initialTab?: string }) {
  const [tab, setTab] = useState(initialTab || "list");
  const [status, setStatus] = useState<string | undefined>();
  const [fulfillment, setFulfillment] = useState<string | undefined>();
  const [keyword, setKeyword] = useState("");

  const query = new URLSearchParams({ days: "60" });
  if (status) query.set("status", status);
  if (fulfillment) query.set("fulfillment", fulfillment);
  if (keyword) query.set("keyword", keyword);
  const queryString = query.toString();

  const orders = useAsync<OrderData>(() => fetchData<OrderData>(`/orders/channel?${queryString}`), [queryString]);
  const afterSales = useAsync<AfterSaleData>(() => fetchData<AfterSaleData>("/orders/after-sales"), []);

  if (orders.loading && !orders.data) return <LoadingState />;
  if (orders.error) return <ErrorState error={orders.error} onRetry={orders.reload} />;

  const summary = orders.data!.summary;

  const listColumns = [
    {
      title: "订单号",
      dataIndex: "order_no",
      width: 150,
      render: (value: string) => <Text copyable={{ text: value }}>{value}</Text>,
    },
    { title: "店铺", dataIndex: "store_name", width: 140 },
    { title: "SKU", dataIndex: "sku", width: 100 },
    { title: "数量", dataIndex: "qty", width: 70, align: "right" as const },
    {
      title: "金额",
      dataIndex: "item_amount",
      width: 110,
      align: "right" as const,
      render: (value: number, row: OrderRow) => <MoneyText value={`${value.toFixed(2)} ${row.currency}`} />,
    },
    {
      title: "订单状态",
      dataIndex: "status",
      width: 100,
      render: (value: string) => <Tag>{STATUS_TEXT[value] || value}</Tag>,
    },
    {
      title: "履约",
      dataIndex: "fulfillment",
      width: 80,
      render: (value: string) => <Tag color={value === "FBA" ? "blue" : "purple"}>{value}</Tag>,
    },
    {
      title: "发货进度",
      dataIndex: "ship_status",
      width: 150,
      render: (value: string, row: OrderRow) => (
        <Space size={4}>
          <Tag color={SHIP_TEXT[value]?.color}>{SHIP_TEXT[value]?.text || value}</Tag>
          {row.is_late ? <Tooltip title={`已超承诺时间 ${row.late_hours} 小时`}><Tag color="red">迟发</Tag></Tooltip> : null}
          {row.tracking_missing ? <Tag color="orange">无跟踪号</Tag> : null}
        </Space>
      ),
    },
    {
      title: "承诺发货",
      dataIndex: "promised_ship_at",
      width: 150,
      render: (value: string | null) => (value ? value.slice(0, 16).replace("T", " ") : "—"),
    },
  ];

  const afterSaleColumns = [
    ...listColumns.slice(0, 5),
    {
      title: "问题",
      width: 240,
      render: (_: unknown, row: OrderRow) => (
        <Space direction="vertical" size={0}>
          <Tag color={row.status === "refunded" ? "red" : "orange"}>{row.issue}</Tag>
          {row.risk ? (
            <Text type="danger" style={{ fontSize: 12 }}>
              {row.risk}
            </Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "退款金额",
      dataIndex: "refund_amount",
      width: 110,
      align: "right" as const,
      render: (value: number) => <MoneyText value={value.toFixed(2)} />,
    },
  ];

  return (
    <div>
      <PageTitle title="订单中心" desc="平台订单生命周期与售后订单；发货进度是独立维度" />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard title="订单行" value={summary.total} suffix="行" hint="最近 60 天" />
        </Col>
        <Col span={4}>
          <KpiCard title="成交额" value={`$${summary.gmv.toFixed(0)}`} hint="商品金额合计" />
        </Col>
        <Col span={4}>
          <KpiCard title="FBA / FBM" value={`${summary.fba} / ${summary.fbm}`} hint="平台仓 / 自发货" />
        </Col>
        <Col span={4}>
          <KpiCard title="待标发" value={summary.pending_ship} suffix="行" hint="自发货未发货" />
        </Col>
        <Col span={4}>
          <KpiCard title="迟发" value={summary.late} suffix="行" hint="已过承诺发货时间" />
        </Col>
        <Col span={4}>
          <KpiCard title="无跟踪号" value={summary.tracking_missing} suffix="行" hint="状态已推但号没回传" />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            {
              key: "list",
              label: `订单列表（${summary.total}）`,
              children: (
                <>
                  <Space style={{ marginBottom: 12 }} wrap>
                    <Input.Search
                      placeholder="订单号 / SKU / 跟踪号"
                      style={{ width: 240 }}
                      allowClear
                      onSearch={setKeyword}
                    />
                    <Select
                      placeholder="订单状态"
                      allowClear
                      style={{ width: 130 }}
                      value={status}
                      onChange={setStatus}
                      options={Object.entries(STATUS_TEXT).map(([value, label]) => ({ value, label }))}
                    />
                    <Select
                      placeholder="履约方式"
                      allowClear
                      style={{ width: 130 }}
                      value={fulfillment}
                      onChange={setFulfillment}
                      options={[
                        { value: "FBA", label: "FBA" },
                        { value: "FBM", label: "FBM 自发货" },
                      ]}
                    />
                  </Space>
                  <Table<OrderRow>
                    rowKey={(row) => `${row.order_no}-${row.sku}`}
                    size="small"
                    dataSource={orders.data!.items}
                    pagination={{ pageSize: 12, hideOnSinglePage: true }}
                    columns={listColumns}
                  />
                </>
              ),
            },
            {
              key: "after",
              label: `售后订单（${afterSales.data?.summary.total ?? 0}）`,
              children: afterSales.data ? (
                <>
                  <Alert
                    type="warning"
                    showIcon
                    style={{ marginBottom: 12 }}
                    message={`已发货后退款的 ${afterSales.data.summary.risk} 行需要确认货物是否回仓`}
                    description="钱退了、货寄出去了 = 双重损失。这类行单独标出来，而不是混在退款总额里。"
                  />
                  <Table<OrderRow>
                    rowKey={(row) => `${row.order_no}-${row.sku}`}
                    size="small"
                    dataSource={afterSales.data.items}
                    pagination={{ pageSize: 10, hideOnSinglePage: true }}
                    columns={afterSaleColumns}
                  />
                </>
              ) : (
                <LoadingState />
              ),
            },
          ]}
        />
      </Card>
    </div>
  );
}
