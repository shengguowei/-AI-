import { useState } from "react";
import { App as AntApp, Card, Col, Input, Modal, Row, Segmented, Space, Table, Tag, Typography } from "antd";
import { api } from "../../api/client";
import { PageTitle } from "../../components/AgentOutput";
import { useAuth } from "../../auth/AuthProvider";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyText, StatusTag, fmt, pct, useFin } from "./shared";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type Item = {
  settle_no: string;
  channel: string;
  store_name: string;
  period_start: string;
  period_end: string;
  currency: string;
  gross_sales: Money;
  platform_fee: Money;
  ad_fee: Money;
  refund_amount: Money;
  net_amount: Money;
  matched_payment: Money;
  diff_amount: Money;
  diff_status: string;
  status: string;
  status_label: string;
  diff_reason: string | null;
  confirmed_at: string | null;
  confirmed_by: string | null;
  age_days: number;
};
type Payload = {
  items: Item[];
  by_channel: { channel: string; count: number; gross: Money; net: Money; matched: Money; diff: Money; pending: number }[];
  totals: { count: number; net: Money; matched: Money; diff: Money; pending_count: number };
  can_settle: boolean;
  note: string;
};

const STATUS_MAP = {
  pending: { label: "待确认", color: "orange" },
  confirmed: { label: "已确认", color: "blue" },
  closed: { label: "已关账", color: "green" },
};

export default function F5Settlement() {
  const { has } = useAuth();
  const { message } = AntApp.useApp();
  const [status, setStatus] = useState("");
  const [target, setTarget] = useState<Item | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const { data, error, loading, reload } = useFin<Payload>(`/finance/settlements${status ? `?status=${status}` : ""}`, [status]);

  const open = (row: Item) => {
    setTarget(row);
    setReason(row.diff_reason || "");
  };

  const submit = async () => {
    if (!target) return;
    setBusy(true);
    try {
      await api.post(`/finance/settlements/${target.settle_no}/confirm`, reason ? { diff_reason: reason } : {});
      message.success(`${target.settle_no} 已确认`);
      setTarget(null);
      reload();
    } catch (caught) {
      message.error((caught as { message?: string }).message || "确认失败");
    } finally {
      setBusy(false);
    }
  };

  const diff = Number(data?.totals.diff.amount || 0);
  const diffRatio = data && Number(data.totals.net.amount) ? Math.abs(diff) / Number(data.totals.net.amount) : 0;

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在核对平台应结与银行实收…">
      {data ? (
        <div>
          <PageTitle
            title="结算中心"
            desc="平台一个账期该给我多少、实际到账多少。差额必须能解释——差 18.40 也要写清是手续费、汇差还是平台少打款，否则三个月后没人说得清。"
          />

          <KpiGrid cols={4}>
            <KpiCard title="应结合计" value={fmt(data.totals.net.amount)} suffix="USD" hint={`${data.totals.count} 个账期`} />
            <KpiCard title="银行实收" value={fmt(data.totals.matched.amount)} suffix="USD" hint="与结算单匹配的到账金额" />
            <KpiCard
              title="差额（应结 - 实收）"
              value={fmt(diff)}
              suffix="USD"
              tone={Math.abs(diff) > 1 ? "danger" : "normal"}
              hint={diffRatio ? `占应结 ${pct(diffRatio, 2)} · 非 0 必须写原因才能确认` : "账平"}
            />
            <KpiCard
              title="待确认账期"
              value={data.totals.pending_count}
              suffix="个"
              tone={data.totals.pending_count ? "warn" : "normal"}
              hint="确认后才会进入应收核销"
            />
          </KpiGrid>

          <Card size="small" title="按渠道汇总" style={{ marginBottom: 12 }}>
            <Table
              size="small"
              rowKey="channel"
              pagination={false}
              dataSource={data.by_channel}
              columns={[
                { title: "渠道", dataIndex: "channel", width: 110 },
                { title: "账期数", dataIndex: "count", width: 80, align: "right" },
                { title: "成交额", dataIndex: "gross", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "应结", dataIndex: "net", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "实收", dataIndex: "matched", align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "差额",
                  dataIndex: "diff",
                  align: "right",
                  render: (value: Money) => (
                    <Text type={Math.abs(Number(value.amount)) > 1 ? "danger" : undefined}>
                      <MoneyText value={value} />
                    </Text>
                  ),
                },
                { title: "待确认", dataIndex: "pending", width: 90, align: "right" },
              ]}
            />
          </Card>

          <Card
            size="small"
            title={
              <Segmented
                size="small"
                value={status}
                onChange={(value) => setStatus(String(value))}
                options={[
                  { label: "全部", value: "" },
                  { label: "待确认", value: "pending" },
                  { label: "已确认", value: "confirmed" },
                  { label: "已关账", value: "closed" },
                ]}
              />
            }
          >
            <Table<Item>
              size="small"
              rowKey="settle_no"
              dataSource={data.items}
              pagination={{ pageSize: 10, size: "small" }}
              scroll={{ x: 1280 }}
              columns={[
                {
                  title: "结算单",
                  dataIndex: "settle_no",
                  width: 150,
                  render: (value: string, row) => (
                    <div>
                      <div className="mono">{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.period_start} ~ {row.period_end}
                      </Text>
                    </div>
                  ),
                },
                { title: "店铺", dataIndex: "store_name", width: 160 },
                { title: "成交额", dataIndex: "gross_sales", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "退款", dataIndex: "refund_amount", width: 110, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "平台佣金", dataIndex: "platform_fee", width: 120, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "广告费", dataIndex: "ad_fee", width: 110, align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "应结",
                  dataIndex: "net_amount",
                  width: 130,
                  align: "right",
                  render: (value) => (
                    <Text strong>
                      <MoneyText value={value} />
                    </Text>
                  ),
                },
                { title: "实收", dataIndex: "matched_payment", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "差额",
                  dataIndex: "diff_amount",
                  width: 150,
                  align: "right",
                  render: (value: Money, row) => (
                    <div>
                      <Text type={row.diff_status === "平" ? "success" : "danger"}>
                        <MoneyText value={value} />
                      </Text>
                      {row.diff_reason ? (
                        <div>
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            {row.diff_reason}
                          </Text>
                        </div>
                      ) : null}
                    </div>
                  ),
                },
                { title: "状态", dataIndex: "status", width: 100, render: (value: string) => <StatusTag value={value} map={STATUS_MAP} /> },
                {
                  title: "操作",
                  key: "action",
                  width: 100,
                  render: (_value, row) => {
                    if (row.status !== "pending") {
                      return (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {row.confirmed_by ? `${row.confirmed_by} 已确认` : "已处理"}
                        </Text>
                      );
                    }
                    if (!has("finance:settle")) return <Text type="secondary" style={{ fontSize: 12 }}>需结算权限</Text>;
                    return (
                      <button type="button" className="todo-action" onClick={() => open(row)}>
                        确认
                      </button>
                    );
                  },
                },
              ]}
            />
          </Card>

          <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
            <Col span={24}>
              <BasisNote>{data.note}</BasisNote>
            </Col>
          </Row>

          <Modal
            open={Boolean(target)}
            title={target ? `确认结算 ${target.settle_no}` : ""}
            onCancel={() => setTarget(null)}
            onOk={submit}
            confirmLoading={busy}
            okText="确认结算"
            cancelText="取消"
          >
            {target ? (
              <Space direction="vertical" size={10} style={{ width: "100%" }}>
                <div>
                  <Text type="secondary">店铺 / 账期</Text>
                  <div>
                    {target.store_name} · {target.period_start} ~ {target.period_end}
                  </div>
                </div>
                <div>
                  <Text type="secondary">应结 / 实收 / 差额</Text>
                  <div className="mono">
                    {fmt(target.net_amount.amount)} / {fmt(target.matched_payment.amount)} /{" "}
                    <Text type={Math.abs(Number(target.diff_amount.amount)) > 0.01 ? "danger" : "success"}>
                      {fmt(target.diff_amount.amount)}
                    </Text>
                  </div>
                </div>
                {Math.abs(Number(target.diff_amount.amount)) > 0.01 ? (
                  <div>
                    <Text type="danger" style={{ fontSize: 12 }}>
                      差额不为 0，必须填写原因才能确认
                    </Text>
                    <Input.TextArea
                      rows={3}
                      value={reason}
                      onChange={(event) => setReason(event.target.value)}
                      placeholder="例如：平台手续费尾差，按平台当日中间价换算与合同价差 18.40"
                    />
                  </div>
                ) : (
                  <Tag bordered={false} color="green">
                    账已平，可直接确认
                  </Tag>
                )}
              </Space>
            ) : null}
          </Modal>
        </div>
      ) : null}
    </FinPage>
  );
}
