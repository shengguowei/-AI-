import { useState } from "react";
import { Card, Col, Progress, Row, Segmented, Space, Table, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyBlockView, MoneyText, StatusTag, fmt, pct, useFin } from "./shared";
import { share } from "../../calc";

const { Text } = Typography;

type Block = { by_currency: Record<string, string>; usd_total: string; unconverted: Record<string, string>; fx_date: string | null; unconverted_note: string | null };
type Item = {
  expense_no: string;
  title: string;
  category: string;
  category_label: string;
  dept_code: string;
  partner: { name: string };
  amount: { amount: string; currency: string };
  period: string;
  status: string;
  status_label: string;
  applicant: string;
  approved_at: string | null;
};
type Payload = {
  items: Item[];
  by_category: { category: string; label: string; count: number; amount: Block }[];
  by_period: { period: string; count: number; amount: Block }[];
  totals: { count: number; amount: Block; pending_count: number };
  note: string;
};

const STATUS_MAP = {
  pending: { label: "待审批", color: "orange" },
  approved: { label: "已批准", color: "blue" },
  booked: { label: "已入账", color: "green" },
};

export default function F10Expenses() {
  const [period, setPeriod] = useState("");
  const { data, error, loading, reload } = useFin<Payload>(`/finance/expenses${period ? `?period=${period}` : ""}`, [period]);
  const total = Number(data?.totals.amount.usd_total || 0);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在汇总费用结构…">
      {data ? (
        <div>
          <PageTitle
            title="费用管理"
            desc="按归属期归集，不看发生日：10 月发生、11 月出账单的广告费归 10 月，否则月度利润会被账单节奏带偏。"
          />

          <KpiGrid cols={4}>
            <KpiCard title="费用合计" value={fmt(data.totals.amount.usd_total)} suffix="USD 合计" hint={`${data.totals.count} 张`} />
            <KpiCard
              title="待审批"
              value={data.totals.pending_count}
              suffix="张"
              tone={data.totals.pending_count ? "warn" : "normal"}
              hint="待审批费用不计入利润表"
            />
            <KpiCard title="费用类目" value={data.by_category.length} suffix="类" hint="广告 / 物流 / 仓储 / 人力 / 工具 / 税费" />
            <KpiCard title="覆盖期间" value={data.by_period.length} suffix="个月" hint={data.by_period.map((row) => row.period).join(" / ") || "—"} />
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={9}>
              <Card size="small" title="费用结构">
                <Space direction="vertical" size={10} style={{ width: "100%" }}>
                  {data.by_category.map((row) => {
                    const value = Number(row.amount.usd_total);
                    return (
                      <div key={row.category}>
                        <div style={{ display: "flex", justifyContent: "space-between" }}>
                          <Text>{row.label}</Text>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {fmt(value)} · {pct(share(value, total))}
                          </Text>
                        </div>
                        <Progress
                          percent={total ? Math.round((value / total) * 100) : 0}
                          showInfo={false}
                          size="small"
                          strokeColor="#1f5fbf"
                        />
                      </div>
                    );
                  })}
                </Space>
              </Card>
            </Col>
            <Col xs={24} lg={15}>
              <Card
                size="small"
                title="费用单明细"
                extra={
                  <Segmented
                    size="small"
                    value={period}
                    onChange={(value) => setPeriod(String(value))}
                    options={[{ label: "全部期间", value: "" }, ...data.by_period.map((row) => ({ label: row.period, value: row.period }))]}
                  />
                }
              >
                <Table<Item>
                  size="small"
                  rowKey="expense_no"
                  dataSource={data.items}
                  pagination={{ pageSize: 12, size: "small" }}
                  scroll={{ x: 880 }}
                  columns={[
                    {
                      title: "费用单",
                      dataIndex: "expense_no",
                      width: 140,
                      render: (value: string, row) => (
                        <div>
                          <div className="mono">{value}</div>
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            归属 {row.period}
                          </Text>
                        </div>
                      ),
                    },
                    { title: "摘要", dataIndex: "title" },
                    { title: "类目", dataIndex: "category_label", width: 90 },
                    { title: "承担部门", dataIndex: "dept_code", width: 90 },
                    { title: "供应商", dataIndex: "partner", width: 150, render: (value: { name: string }) => value.name },
                    { title: "金额", dataIndex: "amount", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                    { title: "状态", dataIndex: "status", width: 100, render: (value: string) => <StatusTag value={value} map={STATUS_MAP} /> },
                  ]}
                />
              </Card>
            </Col>
          </Row>

          <div style={{ marginTop: 10 }}>
            <Space size={12} wrap>
              <Text type="secondary" style={{ fontSize: 12 }}>
                按月合计
              </Text>
              {data.by_period.map((row) => (
                <span key={row.period}>
                  <Text className="mono">{row.period}</Text>
                  <Text type="secondary" style={{ fontSize: 12, marginLeft: 6 }}>
                    <MoneyBlockView block={row.amount} size={12} />
                  </Text>
                </span>
              ))}
            </Space>
          </div>

          <BasisNote>{data.note}</BasisNote>
        </div>
      ) : null}
    </FinPage>
  );
}
