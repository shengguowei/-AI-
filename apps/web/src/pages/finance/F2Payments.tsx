import { useState } from "react";
import { Card, Input, Segmented, Space, Table, Tag, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyBlockView, MoneyText, StatusTag, fmt, useFin } from "./shared";

const { Text } = Typography;

type Block = { by_currency: Record<string, string>; usd_total: string; unconverted: Record<string, string>; fx_date: string | null; unconverted_note: string | null };
type Facet = { status?: string; category?: string; label: string; count: number; amount: Block };
type Item = {
  req_no: string;
  title: string;
  category_label: string;
  partner: { name: string; settlement_days?: number };
  amount: { amount: string; currency: string };
  status: string;
  status_label: string;
  applicant: string;
  apply_date: string;
  due_date: string;
  overdue_days: number;
  invoice_status: string;
  linked_no: string | null;
  reject_reason: string | null;
  paid_at: string | null;
  voucher_no: string | null;
};
type Payload = {
  items: Item[];
  facets: { status: Facet[]; category: Facet[] };
  totals: { count: number; matched: number; amount: Block };
  note: string;
};

const STATUS_MAP = {
  draft: { label: "草稿", color: "default" },
  pending: { label: "待审批", color: "orange" },
  approved: { label: "已批准待付款", color: "blue" },
  paid: { label: "已付款", color: "green" },
  rejected: { label: "已驳回", color: "red" },
  withdrawn: { label: "已撤回", color: "default" },
};

const INVOICE_MAP: Record<string, { label: string; color: string }> = {
  none: { label: "无需发票", color: "default" },
  pending: { label: "待收票", color: "orange" },
  received: { label: "已收票", color: "green" },
};

export default function F2Payments() {
  const [status, setStatus] = useState<string>("");
  const [keyword, setKeyword] = useState<string>("");
  const query = new URLSearchParams();
  if (status) query.set("status", status);
  if (keyword.trim()) query.set("keyword", keyword.trim());
  const { data, error, loading, reload } = useFin<Payload>(`/finance/payment-requests?${query.toString()}`, [status, keyword]);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在取请款单台账…">
      {data ? (
        <div>
          <PageTitle
            title="请款单"
            desc="全部请款单台账。按状态/类别筛之前就能看到每个状态有多少张、多少钱——先知道量级，再决定点哪个筛选项。"
          />

          <KpiGrid cols={4}>
            {data.facets.status.slice(0, 4).map((facet) => (
              <div key={facet.status} style={{ cursor: "pointer" }} onClick={() => setStatus(facet.status || "")}>
                <KpiCard
                  title={`${facet.label}（${facet.count} 张）`}
                  value={fmt(facet.amount.usd_total)}
                  suffix="USD"
                  hint={Object.keys(facet.amount.by_currency).join(" / ") || "—"}
                  tone={facet.status === "rejected" ? "danger" : facet.status === "pending" ? "warn" : "normal"}
                />
              </div>
            ))}
          </KpiGrid>

          <Card
            size="small"
            title={
              <Space size={10} wrap>
                <Segmented
                  size="small"
                  value={status}
                  onChange={(value) => setStatus(String(value))}
                  options={[
                    { label: `全部 ${data.totals.matched}`, value: "" },
                    ...data.facets.status.map((facet) => ({ label: `${facet.label} ${facet.count}`, value: facet.status || "" })),
                  ]}
                />
                <Input.Search
                  size="small"
                  allowClear
                  placeholder="单号 / 事由 / 关联单号 / 往来单位"
                  style={{ width: 260 }}
                  onSearch={(value) => setKeyword(value)}
                />
              </Space>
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
              rowKey="req_no"
              dataSource={data.items}
              pagination={{ pageSize: 15, size: "small", showTotal: (total) => `共 ${total} 张` }}
              scroll={{ x: 1200 }}
              columns={[
                {
                  title: "单号",
                  dataIndex: "req_no",
                  width: 150,
                  fixed: "left",
                  render: (value: string, row) => (
                    <div>
                      <div className="mono">{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.apply_date}
                      </Text>
                    </div>
                  ),
                },
                {
                  title: "事由",
                  dataIndex: "title",
                  render: (value: string, row) => (
                    <div>
                      <div>{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.category_label}
                        {row.linked_no ? ` · 关联 ${row.linked_no}` : ""}
                      </Text>
                      {row.reject_reason ? (
                        <div>
                          <Text type="danger" style={{ fontSize: 11 }}>
                            驳回原因：{row.reject_reason}
                          </Text>
                        </div>
                      ) : null}
                    </div>
                  ),
                },
                { title: "往来单位", dataIndex: "partner", width: 190, render: (value: { name: string }) => value.name },
                { title: "申请人", dataIndex: "applicant", width: 90 },
                { title: "金额", dataIndex: "amount", width: 140, align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "到期日",
                  dataIndex: "due_date",
                  width: 120,
                  render: (value: string, row) => (
                    <div>
                      <div className="mono">{value}</div>
                      {row.overdue_days > 0 ? (
                        <Tag bordered={false} color="red">
                          逾期 {row.overdue_days} 天
                        </Tag>
                      ) : null}
                    </div>
                  ),
                },
                { title: "状态", dataIndex: "status", width: 130, render: (value: string) => <StatusTag value={value} map={STATUS_MAP} /> },
                {
                  title: "发票",
                  dataIndex: "invoice_status",
                  width: 100,
                  render: (value: string) => <StatusTag value={value} map={INVOICE_MAP} />,
                },
                {
                  title: "付款凭证",
                  dataIndex: "voucher_no",
                  width: 130,
                  render: (value: string | null, row) =>
                    value ? (
                      <div>
                        <div className="mono">{value}</div>
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          {row.paid_at?.slice(0, 10)}
                        </Text>
                      </div>
                    ) : (
                      <Text type="secondary">—</Text>
                    ),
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
