import { useState } from "react";
import { Card, Col, Row, Segmented, Table, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyText, fmt, fmtInt, pct, useFin } from "./shared";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type StoreRow = { store_name: string; channel: string; orders: number; revenue: Money; gross_profit: Money; margin: number };
type Item = {
  period: string;
  channel: string;
  store_name: string;
  orders: number;
  qty: number;
  gross: Money;
  refund: Money;
  refund_rate: number;
  revenue: Money;
  aov: Money;
  gross_profit: Money;
  margin: number;
  net_profit: Money;
};
type Payload = { months: number; items: Item[]; by_store: StoreRow[]; note: string };

export default function F9Performance() {
  const [months, setMonths] = useState(3);
  const { data, error, loading, reload } = useFin<Payload>(`/finance/reports/performance?months=${months}`, [months]);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在汇总店铺业绩…">
      {data ? (
        <div>
          <PageTitle
            title="业绩报表"
            desc="按店铺看订单量、销量、客单价、退款率与毛利率。先看哪家店最赚钱，再按月份下钻看波动是被退款带的还是被投放带的。"
          />

          <KpiGrid cols={4}>
            <KpiCard
              title="店铺数"
              value={data.by_store.length}
              suffix="家"
              hint={`合计订单 ${fmtInt(data.by_store.reduce((sum, row) => sum + row.orders, 0))} 单`}
            />
            <KpiCard
              title="合计收入"
              value={fmt(data.by_store.reduce((sum, row) => sum + Number(row.revenue.amount), 0))}
              suffix="USD"
              hint={`近 ${months} 个月`}
            />
            <KpiCard
              title="合计毛利"
              value={fmt(data.by_store.reduce((sum, row) => sum + Number(row.gross_profit.amount), 0))}
              suffix="USD"
              hint="成交额 - 退款 - 成本"
            />
            <KpiCard
              title="最赚钱的店"
              value={data.by_store[0]?.store_name || "—"}
              hint={data.by_store[0] ? `毛利率 ${pct(data.by_store[0].margin)}` : undefined}
            />
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} xl={10}>
              <Card size="small" title="店铺合计（跨月）">
                <Table<StoreRow>
                  size="small"
                  rowKey="store_name"
                  dataSource={data.by_store}
                  pagination={false}
                  columns={[
                    {
                      title: "店铺",
                      dataIndex: "store_name",
                      render: (value: string, row) => (
                        <div>
                          <div>{value}</div>
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            {row.channel}
                          </Text>
                        </div>
                      ),
                    },
                    { title: "订单", dataIndex: "orders", width: 70, align: "right", render: (value: number) => fmtInt(value) },
                    { title: "收入", dataIndex: "revenue", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                    { title: "毛利率", dataIndex: "margin", width: 80, align: "right", render: (value: number) => pct(value) },
                  ]}
                />
              </Card>
            </Col>
            <Col xs={24} xl={14}>
              <Card
                size="small"
                title="按月 × 店铺"
                extra={
                  <Segmented
                    size="small"
                    value={months}
                    onChange={(value) => setMonths(Number(value))}
                    options={[
                      { label: "3 个月", value: 3 },
                      { label: "6 个月", value: 6 },
                    ]}
                  />
                }
              >
                <Table<Item>
                  size="small"
                  rowKey={(row) => `${row.period}-${row.store_name}`}
                  dataSource={data.items}
                  pagination={{ pageSize: 10, size: "small" }}
                  scroll={{ x: 900 }}
                  columns={[
                    { title: "月份", dataIndex: "period", width: 90, render: (value: string) => <span className="mono">{value}</span> },
                    { title: "店铺", dataIndex: "store_name", width: 150 },
                    { title: "订单", dataIndex: "orders", width: 70, align: "right", render: (value: number) => fmtInt(value) },
                    { title: "销量", dataIndex: "qty", width: 70, align: "right", render: (value: number) => fmtInt(value) },
                    { title: "客单价", dataIndex: "aov", width: 110, align: "right", render: (value) => <MoneyText value={value} /> },
                    { title: "收入", dataIndex: "revenue", width: 120, align: "right", render: (value) => <MoneyText value={value} /> },
                    {
                      title: "退款率",
                      dataIndex: "refund_rate",
                      width: 80,
                      align: "right",
                      render: (value: number) => <Text type={value > 0.06 ? "warning" : undefined}>{pct(value)}</Text>,
                    },
                    { title: "毛利", dataIndex: "gross_profit", width: 120, align: "right", render: (value) => <MoneyText value={value} /> },
                    { title: "毛利率", dataIndex: "margin", width: 80, align: "right", render: (value: number) => pct(value) },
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
