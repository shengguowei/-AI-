import { useMemo } from "react";
import { Card, Col, Row, Segmented, Space, Table, Typography } from "antd";
import { useState } from "react";
import { PageTitle } from "../../components/AgentOutput";
import { EChart, KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyText, fmt, pct, useFin } from "./shared";
import ProfitAttributionPanel from "./ProfitAttributionPanel";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type Row = {
  period: string;
  gross_sales: Money;
  refund: Money;
  revenue: Money;
  cost: Money;
  gross_profit: Money;
  gross_margin: number;
  platform_fee: Money;
  ad_fee: Money;
  expense: Money;
  net_profit: Money;
  net_margin: number;
};
type ChannelRow = { period: string; channel: string; revenue: Money; gross_profit: Money; net_profit: Money; margin: number };
type Payload = {
  months: number;
  items: Row[];
  by_channel: ChannelRow[];
  skipped_months: string[];
  totals: { revenue: Money; net_profit: Money; net_margin: number };
  note: string;
};

export default function F8Profit() {
  const [months, setMonths] = useState(3);
  const { data, error, loading, reload } = useFin<Payload>(`/finance/reports/profit?months=${months}`, [months]);

  const chartOption = useMemo(() => {
    const items = data?.items || [];
    return {
      tooltip: { trigger: "axis" },
      legend: { data: ["收入", "毛利", "净利"], right: 10, top: 0, textStyle: { fontSize: 11 } },
      grid: { left: 60, right: 20, top: 32, bottom: 28 },
      xAxis: { type: "category", data: items.map((row) => row.period) },
      yAxis: { type: "value", axisLabel: { fontSize: 10 } },
      series: [
        { name: "收入", type: "bar", data: items.map((row) => Number(row.revenue.amount)), itemStyle: { color: "#1f5fbf" } },
        { name: "毛利", type: "bar", data: items.map((row) => Number(row.gross_profit.amount)), itemStyle: { color: "#5b8ff9" } },
        { name: "净利", type: "bar", data: items.map((row) => Number(row.net_profit.amount)), itemStyle: { color: "#389e0d" } },
      ],
    };
  }, [data]);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在汇总月度利润…">
      {data ? (
        <div>
          <PageTitle
            title="利润报表"
            desc="收入 - 成本 = 毛利，再减平台佣金、广告费、物流仓储人力等费用 = 净利。广告费只有一个来源（渠道明细里的平台广告额），费用单里的广告账单不重复计入。"
          />

          <KpiGrid cols={4}>
            <KpiCard title={`近 ${data.months} 个月收入`} value={fmt(data.totals.revenue.amount)} suffix="USD" hint="成交额 - 退款" />
            <KpiCard
              title="净利"
              value={fmt(data.totals.net_profit.amount)}
              suffix="USD"
              tone={Number(data.totals.net_profit.amount) < 0 ? "danger" : "normal"}
              hint={`净利率 ${pct(data.totals.net_margin)}`}
            />
            <KpiCard
              title="最近一个月毛利率"
              value={pct(data.items[data.items.length - 1]?.gross_margin)}
              hint="跨境家居类目常见 30%~45%"
            />
            <KpiCard
              title="缺数据的月份"
              value={data.skipped_months.length}
              suffix="个月"
              hint={data.skipped_months.length ? `${data.skipped_months.join("、")} 既无销售也无费用` : "所有月份都有数据"}
            />
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={14}>
              <Card
                size="small"
                title="收入 / 毛利 / 净利"
                extra={
                  <Segmented
                    size="small"
                    value={months}
                    onChange={(value) => setMonths(Number(value))}
                    options={[
                      { label: "3 个月", value: 3 },
                      { label: "6 个月", value: 6 },
                      { label: "12 个月", value: 12 },
                    ]}
                  />
                }
              >
                <EChart option={chartOption as never} height={260} ariaLabel="月度收入与利润" />
              </Card>
            </Col>
            <Col xs={24} lg={10}>
              <Card size="small" title="按月明细">
                <Table<Row>
                  size="small"
                  rowKey="period"
                  dataSource={data.items}
                  pagination={false}
                  scroll={{ x: 420 }}
                  columns={[
                    { title: "月份", dataIndex: "period", width: 90, render: (value: string) => <span className="mono">{value}</span> },
                    { title: "收入", dataIndex: "revenue", align: "right", render: (value) => <MoneyText value={value} /> },
                    { title: "毛利", dataIndex: "gross_profit", align: "right", render: (value) => <MoneyText value={value} /> },
                    {
                      title: "净利",
                      dataIndex: "net_profit",
                      align: "right",
                      render: (value: Money, row) => (
                        <div>
                          <MoneyText value={value} />
                          <div>
                            <Text type="secondary" style={{ fontSize: 11 }}>
                              {pct(row.net_margin)}
                            </Text>
                          </div>
                        </div>
                      ),
                    },
                  ]}
                />
              </Card>
            </Col>
          </Row>

          <Card size="small" title="月度成本费用结构" style={{ marginTop: 12 }}>
            <Table<Row>
              size="small"
              rowKey="period"
              dataSource={data.items}
              pagination={false}
              scroll={{ x: 1080 }}
              columns={[
                { title: "月份", dataIndex: "period", width: 90, fixed: "left", render: (value: string) => <span className="mono">{value}</span> },
                { title: "成交额", dataIndex: "gross_sales", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "退款", dataIndex: "refund", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "收入", dataIndex: "revenue", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "成本", dataIndex: "cost", align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "毛利 / 毛利率",
                  dataIndex: "gross_profit",
                  align: "right",
                  render: (value: Money, row) => (
                    <div>
                      <MoneyText value={value} />
                      <div>
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          {pct(row.gross_margin)}
                        </Text>
                      </div>
                    </div>
                  ),
                },
                { title: "平台佣金", dataIndex: "platform_fee", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "广告费", dataIndex: "ad_fee", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "其他费用", dataIndex: "expense", align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "净利",
                  dataIndex: "net_profit",
                  align: "right",
                  render: (value: Money) => (
                    <Text strong type={Number(value.amount) < 0 ? "danger" : undefined}>
                      <MoneyText value={value} />
                    </Text>
                  ),
                },
              ]}
            />
          </Card>

          <Card size="small" title="按渠道（月度）" style={{ marginTop: 12 }}>
            <Table<ChannelRow>
              size="small"
              rowKey={(row) => `${row.period}-${row.channel}`}
              dataSource={data.by_channel}
              pagination={{ pageSize: 10, size: "small" }}
              columns={[
                { title: "月份", dataIndex: "period", width: 100, render: (value: string) => <span className="mono">{value}</span> },
                { title: "渠道", dataIndex: "channel", width: 120 },
                { title: "收入", dataIndex: "revenue", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "毛利", dataIndex: "gross_profit", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "净利", dataIndex: "net_profit", align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "毛利率", dataIndex: "margin", width: 90, align: "right", render: (value: number) => pct(value) },
              ]}
            />
          </Card>

          <BasisNote>{data.note}</BasisNote>

          <ProfitAttributionPanel />
        </div>
      ) : null}
    </FinPage>
  );
}
