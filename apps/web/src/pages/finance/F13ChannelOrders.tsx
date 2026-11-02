import { useMemo, useState } from "react";
import { Card, Col, Row, Segmented, Table, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { EChart, KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyText, fmt, fmtInt, pct, useFin } from "./shared";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type Item = {
  channel: string;
  store_name: string;
  orders: number;
  qty: number;
  gross: Money;
  refund: Money;
  fee: Money;
  ad: Money;
  cost: Money;
  net_profit: Money;
  margin: number;
  share: number;
};
type Payload = {
  window_days: number;
  from: string;
  to: string;
  items: Item[];
  trend: { date: string; gross: string; orders: number }[];
  totals: { stores: number; orders: number; gross: Money };
  note: string;
};

export default function F13ChannelOrders() {
  const [days, setDays] = useState(30);
  const { data, error, loading, reload } = useFin<Payload>(`/finance/reports/channel-orders?days=${days}`, [days]);

  const option = useMemo(() => {
    const trend = data?.trend || [];
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 60, right: 18, top: 20, bottom: 30 },
      xAxis: { type: "category", data: trend.map((row) => row.date), axisLabel: { fontSize: 10 } },
      yAxis: { type: "value", axisLabel: { fontSize: 10 } },
      series: [
        {
          name: "成交额",
          type: "line",
          smooth: true,
          showSymbol: false,
          data: trend.map((row) => Number(row.gross)),
          lineStyle: { width: 2, color: "#1f5fbf" },
          areaStyle: { opacity: 0.1, color: "#1f5fbf" },
        },
      ],
    };
  }, [data]);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在汇总多渠道订单…">
      {data ? (
        <div>
          <PageTitle
            title="多渠道订单管理"
            desc={`${data.from} ~ ${data.to} 共 ${data.window_days} 天，按渠道 × 店铺汇总。粒度是日汇总，不含单笔订单明细——要查单笔请到运营域。`}
          />

          <KpiGrid cols={4}>
            <KpiCard title="店铺数" value={data.totals.stores} suffix="家" hint="Amazon / Walmart / TikTok / 独立站" />
            <KpiCard title="订单数" value={fmtInt(data.totals.orders)} suffix="单" hint={`${data.window_days} 天`} />
            <KpiCard title="成交额" value={fmt(data.totals.gross.amount)} suffix="USD" hint="含退款，未扣费用" />
            <KpiCard
              title="平均客单价"
              value={fmt(data.totals.orders ? Number(data.totals.gross.amount) / data.totals.orders : 0)}
              suffix="USD"
              hint="成交额 ÷ 订单数"
            />
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={14}>
              <Card
                size="small"
                title="成交额趋势"
                extra={
                  <Segmented
                    size="small"
                    value={days}
                    onChange={(value) => setDays(Number(value))}
                    options={[
                      { label: "7 天", value: 7 },
                      { label: "30 天", value: 30 },
                      { label: "60 天", value: 60 },
                      { label: "90 天", value: 90 },
                    ]}
                  />
                }
              >
                <EChart option={option as never} height={250} ariaLabel="成交额趋势" />
              </Card>
            </Col>
            <Col xs={24} lg={10}>
              <Card size="small" title="渠道占比">
                <Table
                  size="small"
                  rowKey="store_name"
                  pagination={false}
                  dataSource={data.items}
                  columns={[
                    { title: "店铺", dataIndex: "store_name", render: (value: string) => value },
                    {
                      title: "占比",
                      dataIndex: "share",
                      width: 90,
                      align: "right",
                      render: (value: number) => pct(value),
                    },
                    { title: "成交额", dataIndex: "gross", align: "right", render: (value) => <MoneyText value={value} /> },
                  ]}
                />
              </Card>
            </Col>
          </Row>

          <Card size="small" title="按店铺的成本费用与利润" style={{ marginTop: 12 }}>
            <Table<Item>
              size="small"
              rowKey="store_name"
              dataSource={data.items}
              pagination={false}
              scroll={{ x: 1180 }}
              columns={[
                {
                  title: "店铺",
                  dataIndex: "store_name",
                  width: 160,
                  fixed: "left",
                  render: (value: string, row) => (
                    <div>
                      <div>{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.channel}
                      </Text>
                    </div>
                  ),
                },
                { title: "订单", dataIndex: "orders", width: 80, align: "right", render: (value: number) => fmtInt(value) },
                { title: "销量", dataIndex: "qty", width: 80, align: "right", render: (value: number) => fmtInt(value) },
                { title: "成交额", dataIndex: "gross", width: 120, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "退款", dataIndex: "refund", width: 110, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "平台佣金", dataIndex: "fee", width: 120, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "广告费", dataIndex: "ad", width: 110, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "成本", dataIndex: "cost", width: 120, align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "净利 / 利润率",
                  dataIndex: "net_profit",
                  width: 150,
                  align: "right",
                  render: (value: Money, row) => (
                    <div>
                      <Text type={Number(value.amount) < 0 ? "danger" : undefined}>
                        <MoneyText value={value} />
                      </Text>
                      <div>
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          {pct(row.margin)}
                        </Text>
                      </div>
                    </div>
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
