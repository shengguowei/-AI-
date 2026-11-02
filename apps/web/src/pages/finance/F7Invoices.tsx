import { useState } from "react";
import { Card, Segmented, Space, Table, Tag, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyBlockView, MoneyText, StatusTag, fmt, pct, useFin } from "./shared";

const { Text } = Typography;

type Block = { by_currency: Record<string, string>; usd_total: string; unconverted: Record<string, string>; fx_date: string | null; unconverted_note: string | null };
type Item = {
  invoice_no: string;
  kind: string;
  kind_label: string;
  partner: { name: string };
  title: string;
  amount: { amount: string; currency: string };
  tax_rate: number;
  tax_amount: { amount: string; currency: string };
  invoice_date: string;
  status: string;
  status_label: string;
  linked_no: string | null;
  remark: string | null;
};
type Payload = {
  items: Item[];
  by_kind: { kind: string; label: string; count: number; amount: Block; tax: Block }[];
  totals: { count: number; amount: Block; tax: Block; missing_count: number; missing_amount: Block; missing_tax: Block };
  note: string;
};

const STATUS_MAP = {
  received: { label: "已收票", color: "blue" },
  verified: { label: "已认证", color: "green" },
  missing: { label: "已付未收票", color: "red" },
};

export default function F7Invoices() {
  const [kind, setKind] = useState("");
  const [status, setStatus] = useState("");
  const query = new URLSearchParams();
  if (kind) query.set("kind", kind);
  if (status) query.set("status", status);
  const { data, error, loading, reload } = useFin<Payload>(`/finance/invoices?${query.toString()}`, [kind, status]);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在取发票台账…">
      {data ? (
        <div>
          <PageTitle
            title="广告发票"
            desc="广告票、费用票、采购票、销项票统一台账。「已付未收票」是最要紧的一类：钱付出了、进项税抵不了，催回来就是实打实省钱。"
          />

          <KpiGrid cols={4}>
            <KpiCard title="发票合计" value={fmt(data.totals.amount.usd_total)} suffix="USD 合计" hint={`${data.totals.count} 张`} />
            <KpiCard title="可抵扣税额" value={fmt(data.totals.tax.usd_total)} suffix="USD 合计" hint="按「金额 ÷ (1+税率) × 税率」拆出" />
            <KpiCard
              title="已付未收票"
              value={data.totals.missing_count}
              suffix="张"
              tone={data.totals.missing_count ? "danger" : "normal"}
              hint={`涉及金额 ${fmt(data.totals.missing_amount.usd_total)} USD`}
            />
            <KpiCard
              title="缺票税额（抵不了）"
              value={fmt(data.totals.missing_tax.usd_total)}
              suffix="USD 合计"
              tone={Number(data.totals.missing_tax.usd_total) > 0 ? "danger" : "normal"}
              hint="催票后可补抵，所以它既是风险也是待办"
            />
          </KpiGrid>

          <Card size="small" title="按类别汇总" style={{ marginBottom: 12 }}>
            <Table
              size="small"
              rowKey="kind"
              pagination={false}
              dataSource={data.by_kind}
              columns={[
                { title: "类别", dataIndex: "label", width: 120 },
                { title: "张数", dataIndex: "count", width: 80, align: "right" },
                { title: "金额", dataIndex: "amount", align: "right", render: (value: Block) => <MoneyBlockView block={value} size={14} /> },
                { title: "税额", dataIndex: "tax", align: "right", render: (value: Block) => <MoneyBlockView block={value} size={14} /> },
              ]}
            />
          </Card>

          <Card
            size="small"
            title={
              <Space size={10} wrap>
                <Segmented
                  size="small"
                  value={kind}
                  onChange={(value) => setKind(String(value))}
                  options={[
                    { label: "全部类别", value: "" },
                    { label: "广告票", value: "ad" },
                    { label: "费用票", value: "expense" },
                    { label: "采购票", value: "purchase" },
                    { label: "销项票", value: "sales" },
                  ]}
                />
                <Segmented
                  size="small"
                  value={status}
                  onChange={(value) => setStatus(String(value))}
                  options={[
                    { label: "全部状态", value: "" },
                    { label: "已收票", value: "received" },
                    { label: "已认证", value: "verified" },
                    { label: "未收票", value: "missing" },
                  ]}
                />
              </Space>
            }
          >
            <Table<Item>
              size="small"
              rowKey="invoice_no"
              dataSource={data.items}
              pagination={{ pageSize: 12, size: "small" }}
              scroll={{ x: 1080 }}
              columns={[
                {
                  title: "发票号",
                  dataIndex: "invoice_no",
                  width: 170,
                  render: (value: string, row) => (
                    <div>
                      <div className="mono">{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.invoice_date}
                      </Text>
                    </div>
                  ),
                },
                { title: "类别", dataIndex: "kind_label", width: 100, render: (value: string) => <Tag bordered={false}>{value}</Tag> },
                {
                  title: "抬头 / 摘要",
                  dataIndex: "title",
                  render: (value: string, row) => (
                    <div>
                      <div>{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.partner.name}
                        {row.linked_no ? ` · 关联 ${row.linked_no}` : ""}
                      </Text>
                      {row.remark ? (
                        <div>
                          <Text type="danger" style={{ fontSize: 11 }}>
                            {row.remark}
                          </Text>
                        </div>
                      ) : null}
                    </div>
                  ),
                },
                { title: "金额", dataIndex: "amount", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "税率 / 税额",
                  key: "tax",
                  width: 140,
                  align: "right",
                  render: (_value, row) => (
                    <div>
                      <div>{pct(row.tax_rate, 0)}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        <MoneyText value={row.tax_amount} />
                      </Text>
                    </div>
                  ),
                },
                { title: "状态", dataIndex: "status", width: 120, render: (value: string) => <StatusTag value={value} map={STATUS_MAP} /> },
              ]}
            />
          </Card>

          <BasisNote>{data.note}</BasisNote>
        </div>
      ) : null}
    </FinPage>
  );
}
