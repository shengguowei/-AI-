import { Alert, Card, Col, Descriptions, Row, Table, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyText, fmt, pct, useFin } from "./shared";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type Payload = {
  period: string;
  business_date: string;
  summary: {
    net_sales: Money;
    est_sales_tax_withheld: Money;
    sales_tax_rate: number;
    purchase_input_tax: Money;
    expense_input_tax: Money;
    creditable_input_tax: Money;
    missing_invoice_tax: Money;
    net_tax_position: Money;
  };
  by_store: { store_name: string; channel: string; sales: Money; est_sales_tax: Money }[];
  invoices: { purchase: Money; expense: Money; missing_count: number };
  fx: { date: string | null; skipped_currency: string[] };
  note: string;
};

export default function F14Tax() {
  const { data, error, loading, reload } = useFin<Payload>("/finance/reports/tax");

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在汇总涉税口径…">
      {data ? (
        <div>
          <PageTitle
            title="涉税报表"
            desc={`期间 ${data.period} · 业务日期 ${data.business_date}（演示时钟）。跨境零售的销售税由平台代收代缴，我方做的是申报核对；真正影响现金流的是「已付款没拿到票」的进项税。`}
          />

          <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 12 }}
            message="这张表的重点不是「应缴多少」，而是「有多少票没回来、少抵多少税」"
            description={
              <Text type="secondary" style={{ fontSize: 12 }}>
                销项按 {pct(data.summary.sales_tax_rate, 1)} 加权税率估算（美国各州 0~10.25%），实际以平台结算单 tax 行为准；
                进项只统计已收票/已认证的发票，已付未收票不计入可抵扣。
              </Text>
            }
          />

          <KpiGrid cols={4}>
            <KpiCard title="本期净销售额" value={fmt(data.summary.net_sales.amount)} suffix="USD" hint="成交额 - 退款" />
            <KpiCard
              title="平台代扣销售税（估算）"
              value={fmt(data.summary.est_sales_tax_withheld.amount)}
              suffix="USD"
              hint={`按 ${pct(data.summary.sales_tax_rate, 1)} 加权`}
            />
            <KpiCard
              title="可抵扣进项税"
              value={fmt(data.summary.creditable_input_tax.amount)}
              suffix="USD"
              hint={`采购 ${fmt(data.summary.purchase_input_tax.amount)} + 费用 ${fmt(data.summary.expense_input_tax.amount)}`}
            />
            <KpiCard
              title="缺票税额（抵不了）"
              value={fmt(data.summary.missing_invoice_tax.amount)}
              suffix="USD"
              tone={Number(data.summary.missing_invoice_tax.amount) > 0 ? "danger" : "normal"}
              hint={`${data.invoices.missing_count} 张已付未收票`}
            />
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={12}>
              <Card size="small" title="税务口径汇总">
                <Descriptions size="small" column={1} bordered styles={{ label: { width: 190 } }}>
                  <Descriptions.Item label="净销售额（销项基数）">
                    <MoneyText value={data.summary.net_sales} />
                  </Descriptions.Item>
                  <Descriptions.Item label="平台代扣销售税（估算）">
                    <MoneyText value={data.summary.est_sales_tax_withheld} />
                  </Descriptions.Item>
                  <Descriptions.Item label="采购进项税（已收票）">
                    <MoneyText value={data.summary.purchase_input_tax} />
                  </Descriptions.Item>
                  <Descriptions.Item label="费用进项税（已收票）">
                    <MoneyText value={data.summary.expense_input_tax} />
                  </Descriptions.Item>
                  <Descriptions.Item label="缺票税额">
                    <Text type="danger">
                      <MoneyText value={data.summary.missing_invoice_tax} />
                    </Text>
                  </Descriptions.Item>
                  <Descriptions.Item label="净税务头寸">
                    <Text strong>
                      <MoneyText value={data.summary.net_tax_position} />
                    </Text>
                  </Descriptions.Item>
                  <Descriptions.Item label="汇率口径">
                    {data.fx.date || "—"}
                    {data.fx.skipped_currency.length ? ` · 缺汇率 ${data.fx.skipped_currency.join("、")}` : ""}
                  </Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>
            <Col xs={24} lg={12}>
              <Card size="small" title="按店铺的销售与代扣税">
                <Table
                  size="small"
                  rowKey="store_name"
                  pagination={false}
                  dataSource={data.by_store}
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
                    { title: "净销售额", dataIndex: "sales", width: 140, align: "right", render: (value) => <MoneyText value={value} /> },
                    {
                      title: "代扣税额（估算）",
                      dataIndex: "est_sales_tax",
                      width: 150,
                      align: "right",
                      render: (value) => <MoneyText value={value} />,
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
