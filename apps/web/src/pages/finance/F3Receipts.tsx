import { useState } from "react";
import { App as AntApp, Card, Segmented, Space, Table, Typography } from "antd";
import { api } from "../../api/client";
import { PageTitle } from "../../components/AgentOutput";
import { useAuth } from "../../auth/AuthProvider";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyBlockView, MoneyText, StatusTag, fmt, useFin } from "./shared";

const { Text } = Typography;

type Block = { by_currency: Record<string, string>; usd_total: string; unconverted: Record<string, string>; fx_date: string | null; unconverted_note: string | null };
type Item = {
  receipt_no: string;
  title: string;
  source: string;
  partner: { name: string };
  amount: { amount: string; currency: string };
  status: string;
  status_label: string;
  received_date: string;
  bank_account: string | null;
  linked_no: string | null;
  remark: string | null;
  confirmed_at: string | null;
};
type Payload = {
  items: Item[];
  facets: { status: { status: string; label: string; count: number; amount: Block }[] };
  totals: { count: number; amount: Block };
  can_settle: boolean;
  note: string;
};

const STATUS_MAP = {
  pending: { label: "待到账", color: "orange" },
  confirmed: { label: "已到账", color: "green" },
  unmatched: { label: "已到账未匹配", color: "red" },
};

const SOURCE_LABEL: Record<string, string> = {
  platform: "平台回款",
  insurance: "保险理赔",
  subsidy: "补贴",
  customer: "客户补款",
  other: "其他",
};

export default function F3Receipts() {
  const { has } = useAuth();
  const { message } = AntApp.useApp();
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState("");
  const { data, error, loading, reload } = useFin<Payload>(`/finance/receipts${status ? `?status=${status}` : ""}`, [status]);

  const confirm = async (no: string) => {
    setBusy(no);
    try {
      await api.post(`/finance/receipts/${no}/confirm`);
      message.success(`${no} 已确认到账，并写入往来流水`);
      reload();
    } catch (caught) {
      message.error((caught as { message?: string }).message || "确认失败");
    } finally {
      setBusy("");
    }
  };

  const pendingCount = data?.facets.status.find((facet) => facet.status === "pending")?.count ?? 0;
  const unmatchedCount = data?.facets.status.find((facet) => facet.status === "unmatched")?.count ?? 0;

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在取收款单…">
      {data ? (
        <div>
          <PageTitle
            title="收款单"
            desc="钱进来的那一侧。平台回款、理赔、客户补款都在这里；「已到账未匹配」是钱到了但找不到对应结算单的那一类，最需要处理。"
          />

          <KpiGrid cols={3}>
            <KpiCard
              title="收款合计"
              value={fmt(data.totals.amount.usd_total)}
              suffix="USD 合计"
              hint={`${data.totals.count} 笔 · ${Object.keys(data.totals.amount.by_currency).join(" / ") || "—"}`}
            />
            <KpiCard title="待到账" value={pendingCount} suffix="笔" tone={pendingCount ? "warn" : "normal"} hint="平台已通知、银行流水未到，仍计入应收" />
            <KpiCard
              title="已到账未匹配"
              value={unmatchedCount}
              suffix="笔"
              tone={unmatchedCount ? "danger" : "normal"}
              hint="钱到了但没对上结算单，需人工核对"
            />
          </KpiGrid>

          <Card
            size="small"
            title={
              <Segmented
                size="small"
                value={status}
                onChange={(value) => setStatus(String(value))}
                options={[
                  { label: "全部", value: "" },
                  ...data.facets.status.map((facet) => ({ label: `${facet.label} ${facet.count}`, value: facet.status })),
                ]}
              />
            }
            extra={
              <Space size={8}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  当前筛选合计
                </Text>
                <MoneyBlockView block={data.totals.amount} size={14} />
              </Space>
            }
          >
            <Table<Item>
              size="small"
              rowKey="receipt_no"
              dataSource={data.items}
              pagination={{ pageSize: 12, size: "small" }}
              scroll={{ x: 1080 }}
              columns={[
                {
                  title: "收款单号",
                  dataIndex: "receipt_no",
                  width: 140,
                  render: (value: string, row) => (
                    <div>
                      <div className="mono">{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.received_date}
                      </Text>
                    </div>
                  ),
                },
                {
                  title: "摘要",
                  dataIndex: "title",
                  render: (value: string, row) => (
                    <div>
                      <div>{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {SOURCE_LABEL[row.source] || row.source}
                        {row.linked_no ? ` · 关联 ${row.linked_no}` : ""}
                        {row.remark ? ` · ${row.remark}` : ""}
                      </Text>
                    </div>
                  ),
                },
                { title: "往来单位", dataIndex: "partner", width: 200, render: (value: { name: string }) => value.name },
                { title: "金额", dataIndex: "amount", width: 140, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "收款账户", dataIndex: "bank_account", width: 190, render: (value: string | null) => value || "—" },
                { title: "状态", dataIndex: "status", width: 130, render: (value: string) => <StatusTag value={value} map={STATUS_MAP} /> },
                {
                  title: "操作",
                  key: "action",
                  width: 110,
                  render: (_value, row) => {
                    if (row.status === "confirmed") return <Text type="secondary" style={{ fontSize: 12 }}>已确认</Text>;
                    if (!has("finance:settle")) return <Text type="secondary" style={{ fontSize: 12 }}>需结算权限</Text>;
                    return (
                      <button
                        type="button"
                        className="todo-action"
                        disabled={busy === row.receipt_no}
                        onClick={() => confirm(row.receipt_no)}
                      >
                        {busy === row.receipt_no ? "处理中…" : "确认到账"}
                      </button>
                    );
                  },
                },
              ]}
            />
          </Card>

          <BasisNote>{data.note}</BasisNote>
        </div>
      ) : null}
    </FinPage>
  );
}
