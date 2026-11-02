import { Card, Col, Row, Table, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyText, fmt, useFin } from "./shared";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type Item = {
  store_name: string;
  channel: string;
  settled_unpaid: Money;
  unsettled: Money;
  total: Money;
  oldest_days: number;
  age_bucket: string;
  last_period_end: string;
};
type Payload = {
  business_date: string;
  items: Item[];
  totals: { settled_unpaid: Money; unsettled: Money; total: Money; pending_receipt: Money };
  age_buckets: { bucket: string; count: number; amount: Money }[];
  note: string;
};

export default function F11Receivable() {
  const { data, error, loading, reload } = useFin<Payload>("/finance/reports/receivable");

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在算平台应收…">
      {data ? (
        <div>
          <PageTitle
            title="应收报告"
            desc={`业务日期 ${data.business_date}（演示时钟）。应收由两块组成：已结算未回款（平台确认了但钱没到）+ 未结算（账期未走完）。只算其中一块都会低估。`}
          />

          <KpiGrid cols={4}>
            <KpiCard title="应收合计" value={fmt(data.totals.total.amount)} suffix="USD" hint="平台还欠我多少" />
            <KpiCard title="已结算未回款" value={fmt(data.totals.settled_unpaid.amount)} suffix="USD" tone="warn" hint="结算单已确认，差额未到账" />
            <KpiCard title="未结算" value={fmt(data.totals.unsettled.amount)} suffix="USD" hint="账期未走完，平台尚未出账" />
            <KpiCard
              title="待到账收款单"
              value={fmt(data.totals.pending_receipt.amount)}
              suffix="USD"
              hint="单列参考，不计入应收，避免与结算单重复"
            />
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={8}>
              <Card size="small" title="账龄分布">
                <Table
                  size="small"
                  rowKey="bucket"
                  pagination={false}
                  dataSource={data.age_buckets}
                  columns={[
                    { title: "账龄", dataIndex: "bucket", width: 100 },
                    { title: "店铺数", dataIndex: "count", width: 80, align: "right" },
                    { title: "金额", dataIndex: "amount", align: "right", render: (value) => <MoneyText value={value} /> },
                  ]}
                />
              </Card>
            </Col>
            <Col xs={24} lg={16}>
              <Card size="small" title="按店铺" extra={<Text type="secondary" style={{ fontSize: 12 }}>账龄从最近账期结束日算起</Text>}>
                <Table<Item>
                  size="small"
                  rowKey="store_name"
                  dataSource={data.items}
                  pagination={false}
                  scroll={{ x: 820 }}
                  columns={[
                    {
                      title: "店铺",
                      dataIndex: "store_name",
                      render: (value: string, row) => (
                        <div>
                          <div>{value}</div>
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            {row.channel} · 最近账期 {row.last_period_end}
                          </Text>
                        </div>
                      ),
                    },
                    { title: "已结算未回款", dataIndex: "settled_unpaid", width: 140, align: "right", render: (value) => <MoneyText value={value} /> },
                    { title: "未结算", dataIndex: "unsettled", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                    {
                      title: "应收合计",
                      dataIndex: "total",
                      width: 140,
                      align: "right",
                      render: (value: Money) => (
                        <Text strong>
                          <MoneyText value={value} />
                        </Text>
                      ),
                    },
                    {
                      title: "账龄",
                      dataIndex: "oldest_days",
                      width: 110,
                      align: "right",
                      render: (value: number, row) => (
                        <Text type={value > 30 ? "danger" : value > 15 ? "warning" : undefined}>
                          {value} 天（{row.age_bucket}）
                        </Text>
                      ),
                    },
                  ]}
                />
              </Card>
            </Col>
          </Row>

          <BasisNote>{data.note}</BasisNote>
        </div>
      ) : null}
    </FinPage>
  );
}
