import { Card, Progress, Table, Tag, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyText, fmt, fmtInt, pct, useFin } from "./shared";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type Item = {
  po_no: string;
  status: string;
  status_label: string;
  warehouse_code: string;
  eta: string | null;
  overdue_days: number;
  qty_ordered: number;
  qty_received: number;
  receive_rate: number;
  cost: Money;
  est_revenue: Money;
  est_gross_profit: Money;
  lines: number;
};
type Payload = {
  items: Item[];
  totals: { shipments: number; in_transit_cost: Money; est_revenue: Money; est_gross_profit: Money };
  note: string;
};

const STATUS_COLOR: Record<string, string> = {
  draft: "default",
  submitted: "blue",
  shipped: "geekblue",
  in_transit: "blue",
  received: "green",
  closed: "default",
  cancelled: "red",
};

export default function F12Shipment() {
  const { data, error, loading, reload } = useFin<Payload>("/finance/reports/shipment");

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在按货件结算…">
      {data ? (
        <div>
          <PageTitle
            title="发货结算报告"
            desc="按货件（采购单）看：发了多少、到仓多少、花了多少、预计能卖多少。预计收入按整单订货量 ×（批次加权成本 × 加价倍数）估算，属估算而非实际销售。"
          />

          <KpiGrid cols={4}>
            <KpiCard title="货件数" value={data.totals.shipments} suffix="单" hint="含在途与已到仓" />
            <KpiCard
              title="在途资金"
              value={fmt(data.totals.in_transit_cost.amount)}
              suffix="USD"
              tone="warn"
              hint="已发运/在途货件的采购成本，压在路上"
            />
            <KpiCard title="预计收入（整单）" value={fmt(data.totals.est_revenue.amount)} suffix="USD" hint="到仓量 × 加价后售价" />
            <KpiCard
              title="预计毛利"
              value={fmt(data.totals.est_gross_profit.amount)}
              suffix="USD"
              hint="预计收入 - 整单采购成本"
            />
          </KpiGrid>

          <Card size="small" title="按货件">
            <Table<Item>
              size="small"
              rowKey="po_no"
              dataSource={data.items}
              pagination={{ pageSize: 12, size: "small" }}
              scroll={{ x: 1180 }}
              columns={[
                {
                  title: "采购单 / 货件",
                  dataIndex: "po_no",
                  width: 160,
                  render: (value: string, row) => (
                    <div>
                      <div className="mono">{value}</div>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.warehouse_code} · {row.lines} 行
                      </Text>
                    </div>
                  ),
                },
                {
                  title: "状态",
                  dataIndex: "status",
                  width: 110,
                  render: (value: string, row) => (
                    <div>
                      <Tag bordered={false} color={STATUS_COLOR[value] || "default"}>
                        {row.status_label}
                      </Tag>
                      {row.overdue_days > 0 ? (
                        <div>
                          <Text type="danger" style={{ fontSize: 11 }}>
                            超预计到仓 {row.overdue_days} 天
                          </Text>
                        </div>
                      ) : null}
                    </div>
                  ),
                },
                {
                  title: "ETA",
                  dataIndex: "eta",
                  width: 110,
                  render: (value: string | null) => <span className="mono">{value || "—"}</span>,
                },
                {
                  title: "订货 / 到仓",
                  key: "qty",
                  width: 190,
                  render: (_value, row) => (
                    <div>
                      <div className="mono">
                        {fmtInt(row.qty_ordered)} / {fmtInt(row.qty_received)}
                      </div>
                      <Progress
                        percent={Math.round(row.receive_rate * 100)}
                        size="small"
                        showInfo={false}
                        strokeColor={row.receive_rate >= 0.99 ? "#389e0d" : "#1f5fbf"}
                      />
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        到仓率 {pct(row.receive_rate)}
                      </Text>
                    </div>
                  ),
                },
                { title: "采购成本", dataIndex: "cost", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                { title: "预计收入", dataIndex: "est_revenue", width: 130, align: "right", render: (value) => <MoneyText value={value} /> },
                {
                  title: "预计毛利",
                  dataIndex: "est_gross_profit",
                  width: 140,
                  align: "right",
                  render: (value: Money) => (
                    <Text type={Number(value.amount) < 0 ? "danger" : undefined}>
                      <MoneyText value={value} />
                    </Text>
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
