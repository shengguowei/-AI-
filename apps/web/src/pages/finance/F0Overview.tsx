import { Card, Col, Row, Space, Table, Tag, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyBlockView, MoneyText, fmt, fmtInt, pct, useFin } from "./shared";

const { Text } = Typography;

type Block = {
  by_currency: Record<string, string>;
  usd_total: string;
  unconverted: Record<string, string>;
  fx_date: string | null;
  unconverted_note: string | null;
};

type Overview = {
  business_date: string;
  kpi: {
    month_revenue: { amount: string; currency: string };
    month_gross_profit: { amount: string; currency: string };
    gross_margin: number;
    month_net_profit: { amount: string; currency: string };
    net_margin: number;
    payable_pending: Block;
    payable_approved: Block;
    payable_overdue: Block;
    receivable_pending: Block;
    invoice_missing: Block;
  };
  counts: Record<string, number>;
  todos: { kind: string; title: string; reason: string; no: string; page: string; action: string }[];
  month_channel: { channel: string; qty: number; revenue: { amount: string; currency: string }; gross_profit: { amount: string; currency: string }; net_profit: { amount: string; currency: string }; margin: number }[];
  top_partners: { partner: { name: string; type: string }; open_count: number; amount: Block }[];
  note: string;
};

const TODO_TONE: Record<string, { color: string; label: string }> = {
  overdue_pay: { color: "#cf1322", label: "逾期应付" },
  pending_pay: { color: "#d46b08", label: "待审批" },
  settle: { color: "#1f5fbf", label: "待核对结算" },
  invoice: { color: "#722ed1", label: "缺进项票" },
};

export default function F0Overview({ onNavigate }: { onNavigate: (key: string) => void }) {
  const { data, error, loading, reload } = useFin<Overview>("/finance/overview");
  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在汇总本月资金与应收应付…">
      {data ? <Body data={data} onNavigate={onNavigate} /> : null}
    </FinPage>
  );
}

function Body({ data, onNavigate }: { data: Overview; onNavigate: (key: string) => void }) {
  const { kpi, counts } = data;
  return (
    <div>
      <PageTitle
        title="财务概览"
        desc={`业务日期 ${data.business_date}（演示时钟）。先看这四项：这个月赚了多少、欠别人多少、别人欠我多少、有多少票没回来。`}
      />

      <KpiGrid cols={4}>
        <KpiCard
          title="本月收入（净）"
          value={fmt(kpi.month_revenue.amount)}
          suffix={kpi.month_revenue.currency}
          hint="成交额 - 退款，与利润报表同口径"
        />
        <KpiCard
          title="本月毛利"
          value={fmt(kpi.month_gross_profit.amount)}
          suffix={kpi.month_revenue.currency}
          hint={`毛利率 ${pct(kpi.gross_margin)} · 净利 ${fmt(kpi.month_net_profit.amount)}（${pct(kpi.net_margin)}）`}
        />
        <KpiCard
          title="应付未付"
          value={
            Number(kpi.payable_pending.usd_total) + Number(kpi.payable_approved.usd_total) > 0
              ? fmt(Number(kpi.payable_pending.usd_total) + Number(kpi.payable_approved.usd_total), 2)
              : "0.00"
          }
          suffix="USD 合计"
          tone={counts.overdue > 0 ? "danger" : "normal"}
          hint={`待审批 ${counts.pending_approval} 张 · 待付款 ${counts.approved_waiting_pay} 张 · 逾期 ${counts.overdue} 张（${fmt(kpi.payable_overdue.usd_total)} USD）`}
        />
        <KpiCard
          title="应收未到账"
          value={fmt(kpi.receivable_pending.usd_total)}
          suffix="USD 合计"
          tone={counts.receipt_unmatched > 0 ? "warn" : "normal"}
          hint={`待到账 ${counts.receipt_pending} 笔 · 已到账未匹配 ${counts.receipt_unmatched} 笔`}
        />
      </KpiGrid>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={15}>
          <Card
            size="small"
            title={
              <Space size={8}>
                <span>需要我今天处理的</span>
                <Tag bordered={false} color={data.todos.length ? "red" : "green"}>
                  {data.todos.length} 项
                </Tag>
              </Space>
            }
            extra={
              <Text type="secondary" style={{ fontSize: 12 }}>
                按紧急度排序，不按模块
              </Text>
            }
          >
            {data.todos.length === 0 ? (
              <Text type="secondary">今天没有需要处理的单据。可以去看利润报表或核对结算。</Text>
            ) : (
              <div className="todo-list">
                {data.todos.map((todo) => {
                  const tone = TODO_TONE[todo.kind] || { color: "#595959", label: todo.kind };
                  return (
                    <div className="todo-line" key={`${todo.kind}-${todo.no}`}>
                      <span className="todo-dot" style={{ background: tone.color }} />
                      <div className="todo-main">
                        <div className="todo-title">
                          <Tag bordered={false} style={{ color: tone.color, background: `${tone.color}14` }}>
                            {tone.label}
                          </Tag>
                          <span>{todo.title}</span>
                          <Text type="secondary" className="mono" style={{ fontSize: 12 }}>
                            {todo.no}
                          </Text>
                        </div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {todo.reason}
                        </Text>
                      </div>
                      <button type="button" className="todo-action" onClick={() => onNavigate(todo.page)}>
                        {todo.action}
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </Card>
        </Col>

        <Col xs={24} lg={9}>
          <Card
            size="small"
            title="本月渠道贡献"
            extra={
              <button type="button" className="todo-action" onClick={() => onNavigate("f8")}>
                看利润报表
              </button>
            }
          >
            <Table
              size="small"
              rowKey="channel"
              pagination={false}
              dataSource={data.month_channel}
              columns={[
                { title: "渠道", dataIndex: "channel", width: 90 },
                {
                  title: "收入",
                  dataIndex: "revenue",
                  align: "right",
                  render: (value) => <MoneyText value={value} />,
                },
                {
                  title: "净利率",
                  dataIndex: "margin",
                  width: 80,
                  align: "right",
                  render: (value: number) => (
                    <Text type={value < 0 ? "danger" : value < 0.08 ? "warning" : undefined}>{pct(value)}</Text>
                  ),
                },
              ]}
            />
          </Card>
        </Col>
      </Row>

      <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
        <Col xs={24} lg={14}>
          <Card size="small" title="未付清金额 TOP 往来单位" extra={<Text type="secondary" style={{ fontSize: 12 }}>钱主要欠谁</Text>}>
            <Table
              size="small"
              rowKey={(row) => row.partner.name}
              pagination={false}
              dataSource={data.top_partners}
              columns={[
                {
                  title: "往来单位",
                  dataIndex: "partner",
                  render: (value: { name: string; type: string }) => (
                    <Space size={6}>
                      <span>{value.name}</span>
                      <Tag bordered={false}>{value.type}</Tag>
                    </Space>
                  ),
                },
                { title: "未结单数", dataIndex: "open_count", width: 90, align: "right", render: (value: number) => fmtInt(value) },
                { title: "未付金额", dataIndex: "amount", width: 260, render: (value: Block) => <MoneyBlockView block={value} size={14} /> },
              ]}
            />
          </Card>
        </Col>
        <Col xs={24} lg={10}>
          <Card size="small" title="缺票与结算待办">
            <Space direction="vertical" size={10} style={{ width: "100%" }}>
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  已付款未收票（进项税抵不了）
                </Text>
                <div>
                  <MoneyBlockView block={kpi.invoice_missing} size={18} />
                  <button type="button" className="todo-action" style={{ marginLeft: 10 }} onClick={() => onNavigate("f7")}>
                    去催票
                  </button>
                </div>
              </div>
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  结算待确认
                </Text>
                <div>
                  <Text strong style={{ fontSize: 18, marginRight: 8 }}>
                    {counts.settle_pending} 张
                  </Text>
                  <button type="button" className="todo-action" onClick={() => onNavigate("f5")}>
                    去核对
                  </button>
                </div>
              </div>
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  逾期待付
                </Text>
                <div>
                  <Text strong style={{ fontSize: 18, color: counts.overdue ? "#cf1322" : undefined, marginRight: 8 }}>
                    {counts.overdue} 张
                  </Text>
                  <button type="button" className="todo-action" onClick={() => onNavigate("f2")}>
                    去付款
                  </button>
                </div>
              </div>
            </Space>
          </Card>
        </Col>
      </Row>

      <BasisNote>{data.note}</BasisNote>
    </div>
  );
}
