import { useState } from "react";
import { Alert, Button, Card, Col, Input, Modal, Row, Select, Space, Switch, Table, Tabs, Tag, Typography, message } from "antd";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 自发货：待标发 → 标发 → 追踪，外加订单规则。
 *
 * 三块合在一页，是因为它们是一个连续动作：看哪些该发 → 发出去 → 规则决定下次能不能自动发。
 * 分成三页会让"为什么这单没自动标发"这个问题要跨三个页面才能回答。
 *
 * 标发是本系统里少数**会对外产生事实**的动作：点了标发，包裹就真的寄出去了。
 * 所以 `tracking_no` 是硬校验——没有号就点已发货，客服第二天会接到"我的包裹在哪"，
 * 而系统里除了一个时间戳什么都拿不出来。
 */

type PendingRow = {
  order_no: string;
  store_name: string;
  sku: string;
  qty: number;
  currency: string;
  item_amount: number;
  status: string;
  ship_status: string;
  carrier: string | null;
  promised_ship_at: string | null;
  late_hours: number;
  is_late: boolean;
};

type PendingData = { items: PendingRow[]; summary: { total: number; late: number; due_today: number } };

type RuleRow = {
  rule_no: string;
  name: string;
  priority: number;
  condition_text: string;
  action_text: string;
  action_type: string;
  enabled: boolean;
  hit_count: number;
  last_hit_at: string | null;
  never_hit: boolean;
};

type RuleData = { items: RuleRow[]; summary: { total: number; enabled: number; never_hit: number } };

type ChannelData = { items: PendingRow[]; summary: { total: number; pending_ship: number } };

const CARRIERS = ["UPS", "USPS", "FedEx", "DHL"];

export default function P27Shipment({ initialTab }: { initialTab?: string }) {
  const [tab, setTab] = useState(initialTab || "ship");
  const [target, setTarget] = useState<PendingRow | null>(null);
  const [carrier, setCarrier] = useState("UPS");
  const [tracking, setTracking] = useState("");
  const [busy, setBusy] = useState<string | null>(null);

  const pending = useAsync<PendingData>(() => fetchData<PendingData>("/orders/pending-ship"), []);
  const rules = useAsync<RuleData>(() => fetchData<RuleData>("/orders/rules"), []);
  const fbm = useAsync<ChannelData>(() => fetchData<ChannelData>("/orders/channel?fulfillment=FBM&days=60"), []);

  const doShip = async () => {
    if (!target) return;
    if (tracking.trim().length < 6) {
      message.error("跟踪号至少 6 位。没有跟踪号就标发，客服查不到包裹。");
      return;
    }
    setBusy(target.order_no);
    try {
      const { data: result } = await api.post<{ shipped: { sku: string }[]; late_count: number }>(
        `/orders/channel/${target.order_no}/ship`,
        { carrier, tracking_no: tracking.trim() },
      );
      message.success(
        result.late_count > 0 ? `已标发 ${result.shipped.length} 行，其中 ${result.late_count} 行迟发已记录` : `已标发 ${result.shipped.length} 行`,
      );
      setTarget(null);
      setTracking("");
      pending.reload();
      fbm.reload();
    } catch (error) {
      message.error((error as { message?: string }).message || "标发失败");
    } finally {
      setBusy(null);
    }
  };

  const toggleRule = async (row: RuleRow) => {
    setBusy(row.rule_no);
    try {
      await api.post(`/orders/rules/${row.rule_no}/toggle`);
      message.success(row.enabled ? "已停用" : "已启用");
      rules.reload();
    } catch (error) {
      message.error((error as { message?: string }).message || "操作失败");
    } finally {
      setBusy(null);
    }
  };

  if (pending.loading && !pending.data) return <LoadingState />;
  if (pending.error) return <ErrorState error={pending.error} onRetry={pending.reload} />;

  const summary = pending.data!.summary;

  const pendingColumns = [
    {
      title: "订单号",
      dataIndex: "order_no",
      width: 150,
      render: (value: string) => <Text copyable={{ text: value }}>{value}</Text>,
    },
    { title: "店铺", dataIndex: "store_name", width: 150 },
    { title: "SKU", dataIndex: "sku", width: 100 },
    { title: "数量", dataIndex: "qty", width: 70, align: "right" as const },
    {
      title: "承诺发货",
      dataIndex: "promised_ship_at",
      width: 160,
      render: (value: string | null, row: PendingRow) => (
        <Space size={4}>
          <span>{value ? value.slice(0, 16).replace("T", " ") : "—"}</span>
          {row.is_late ? <Tag color="red">超 {Math.round(row.late_hours)}h</Tag> : null}
        </Space>
      ),
    },
    {
      title: "",
      width: 90,
      render: (_: unknown, row: PendingRow) => (
        <Button size="small" type="primary" ghost onClick={() => setTarget(row)}>
          标发
        </Button>
      ),
    },
  ];

  return (
    <div>
      <PageTitle title="自发货" desc="待标发、订单与发货规则；标发需要承运商与跟踪号" />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={6}>
          <KpiCard title="待标发" value={summary.total} suffix="行" hint="自发货未发货" />
        </Col>
        <Col span={6}>
          <KpiCard title="已超期" value={summary.late} suffix="行" hint="迟发影响账号健康" />
        </Col>
        <Col span={6}>
          <KpiCard title="24h 内到期" value={summary.due_today} suffix="行" hint="今天必须处理" />
        </Col>
        <Col span={6}>
          <KpiCard
            title="规则命中 0 次"
            value={rules.data?.summary.never_hit ?? "—"}
            suffix="条"
            hint="上线 30 天没命中，该复查"
          />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            {
              key: "ship",
              label: `待标发（${summary.total}）`,
              children: (
                <Table<PendingRow>
                  rowKey={(row) => `${row.order_no}-${row.sku}`}
                  size="small"
                  dataSource={pending.data!.items}
                  pagination={{ pageSize: 12, hideOnSinglePage: true }}
                  locale={{ emptyText: "没有待标发的订单" }}
                  columns={pendingColumns}
                />
              ),
            },
            {
              key: "orders",
              label: `全部自发货（${fbm.data?.summary.total ?? 0}）`,
              children: (
                <Table<PendingRow>
                  rowKey={(row) => `${row.order_no}-${row.sku}`}
                  size="small"
                  dataSource={fbm.data?.items || []}
                  pagination={{ pageSize: 12, hideOnSinglePage: true }}
                  columns={pendingColumns}
                />
              ),
            },
            {
              key: "rules",
              label: `订单规则（${rules.data?.summary.total ?? 0}）`,
              children: (
                <>
                  <Alert
                    type="info"
                    showIcon
                    style={{ marginBottom: 12 }}
                    message="命中次数决定一条规则是不是死规则"
                    description="上线 30 天 0 命中的规则等于一段死代码，但它在界面上看起来和有用的规则一模一样。"
                  />
                  <Table<RuleRow>
                    rowKey="rule_no"
                    size="small"
                    dataSource={rules.data?.items || []}
                    pagination={false}
                    columns={[
                      { title: "优先级", dataIndex: "priority", width: 80, align: "right" as const },
                      {
                        title: "规则",
                        width: 240,
                        render: (_: unknown, row: RuleRow) => (
                          <Space direction="vertical" size={0}>
                            <Text strong>{row.name}</Text>
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {row.rule_no}
                            </Text>
                          </Space>
                        ),
                      },
                      { title: "条件", dataIndex: "condition_text", width: 240 },
                      { title: "动作", dataIndex: "action_text", width: 200 },
                      {
                        title: "命中",
                        dataIndex: "hit_count",
                        width: 90,
                        align: "right" as const,
                        render: (value: number) => (value === 0 ? <Text type="warning">0</Text> : value),
                      },
                      {
                        title: "启用",
                        width: 80,
                        render: (_: unknown, row: RuleRow) => (
                          <Switch size="small" checked={row.enabled} loading={busy === row.rule_no} onChange={() => toggleRule(row)} />
                        ),
                      },
                    ]}
                  />
                </>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title={target ? `标发 · ${target.order_no}` : ""}
        open={Boolean(target)}
        onCancel={() => setTarget(null)}
        onOk={doShip}
        confirmLoading={busy === target?.order_no}
        okText="确认标发"
      >
        {target ? (
          <>
            <Alert
              type={target.is_late ? "error" : "info"}
              showIcon
              style={{ marginBottom: 12 }}
              message={target.is_late ? `已超承诺时间 ${Math.round(target.late_hours)} 小时，本次标发会记一笔迟发` : "未超承诺时间"}
              description="迟发率是账号健康指标，不是体验问题。"
            />
            <Space direction="vertical" style={{ width: "100%" }}>
              <div>
                <Text type="secondary">商品</Text>
                <div>
                  {target.sku} × {target.qty}
                </div>
              </div>
              <div>
                <Text type="secondary">承运商</Text>
                <Select style={{ width: "100%" }} value={carrier} onChange={setCarrier} options={CARRIERS.map((item) => ({ value: item, label: item }))} />
              </div>
              <div>
                <Text type="secondary">跟踪号</Text>
                <Input value={tracking} onChange={(event) => setTracking(event.target.value)} placeholder="至少 6 位，必填" />
              </div>
            </Space>
          </>
        ) : null}
      </Modal>
    </div>
  );
}
