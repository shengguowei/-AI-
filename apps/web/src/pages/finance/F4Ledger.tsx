import { useState } from "react";
import { Card, Col, Row, Segmented, Select, Space, Table, Tag, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyBlockView, MoneyText, fmt, useFin } from "./shared";

const { Text } = Typography;

type Block = { by_currency: Record<string, string>; usd_total: string; unconverted: Record<string, string>; fx_date: string | null; unconverted_note: string | null };
type Item = {
  entry_no: string;
  partner: { id: string; name: string };
  direction: string;
  direction_label: string;
  amount: { amount: string; currency: string };
  occurred_at: string;
  biz_type: string;
  ref_no: string | null;
  balance_after: { amount: string; currency: string };
  remark: string | null;
};
type Payload = {
  window_days: number;
  items: Item[];
  totals: { count: number; in: Block; out: Block; in_local: string; out_local: string };
  by_partner: { partner: { id: string; name: string; type: string }; entries: number; net: { amount: string; currency: string }; position: string }[];
  note: string;
};

export default function F4Ledger() {
  const [days, setDays] = useState(90);
  const [partnerId, setPartnerId] = useState<string>("");
  const query = new URLSearchParams({ days: String(days) });
  if (partnerId) query.set("partner_id", partnerId);
  const { data, error, loading, reload } = useFin<Payload>(`/finance/ledger?${query.toString()}`, [days, partnerId]);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在取往来流水…">
      {data ? (
        <div>
          <PageTitle
            title="往来流水"
            desc={`近 ${data.window_days} 天每一笔收付款，带按往来单位滚动的余额。正数余额表示我方欠对方，负数表示对方欠我方（预付多了）。`}
          />

          <KpiGrid cols={3}>
            <KpiCard
              title="收款"
              value={fmt(data.totals.in.usd_total)}
              suffix="USD 合计"
              hint={`流水币种 ${Object.keys(data.totals.in.by_currency).join(" / ") || "—"}`}
            />
            <KpiCard
              title="付款"
              value={fmt(data.totals.out.usd_total)}
              suffix="USD 合计"
              tone="warn"
              hint={`流水币种 ${Object.keys(data.totals.out.by_currency).join(" / ") || "—"}`}
            />
            <KpiCard
              title="净流入"
              value={fmt(Number(data.totals.in.usd_total) - Number(data.totals.out.usd_total))}
              suffix="USD"
              tone={Number(data.totals.in.usd_total) - Number(data.totals.out.usd_total) >= 0 ? "normal" : "danger"}
              hint="收款 - 付款，按同一汇率折算"
            />
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} xl={9}>
              <Card size="small" title="按往来单位看净额" extra={<Text type="secondary" style={{ fontSize: 12 }}>点一行看它的流水</Text>}>
                <Table
                  size="small"
                  rowKey={(row) => row.partner.id || row.partner.name}
                  dataSource={data.by_partner}
                  pagination={false}
                  onRow={(row) => ({ onClick: () => setPartnerId(row.partner.id || ""), style: { cursor: "pointer" } })}
                  columns={[
                    {
                      title: "往来单位",
                      dataIndex: "partner",
                      render: (value: { name: string; type: string }) => (
                        <div>
                          <div>{value.name}</div>
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            {value.type}
                          </Text>
                        </div>
                      ),
                    },
                    { title: "笔数", dataIndex: "entries", width: 60, align: "right" },
                    {
                      title: "净额",
                      dataIndex: "net",
                      width: 130,
                      align: "right",
                      render: (value: { amount: string; currency: string }, row) => (
                        <div>
                          <MoneyText value={value} />
                          <div>
                            <Text type="secondary" style={{ fontSize: 11 }}>
                              {row.position}
                            </Text>
                          </div>
                        </div>
                      ),
                    },
                  ]}
                />
              </Card>
            </Col>
            <Col xs={24} xl={15}>
              <Card
                size="small"
                title={
                  <Space size={10} wrap>
                    <span>流水明细</span>
                    <Segmented
                      size="small"
                      value={days}
                      onChange={(value) => setDays(Number(value))}
                      options={[
                        { label: "30 天", value: 30 },
                        { label: "90 天", value: 90 },
                        { label: "180 天", value: 180 },
                      ]}
                    />
                    <Select
                      size="small"
                      allowClear
                      placeholder="全部往来单位"
                      style={{ width: 200 }}
                      value={partnerId || undefined}
                      onChange={(value) => setPartnerId(value || "")}
                      options={data.by_partner.map((row) => ({ label: row.partner.name, value: row.partner.id }))}
                    />
                  </Space>
                }
                extra={
                  <Space size={8}>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      收 / 付
                    </Text>
                    <MoneyBlockView block={data.totals.in} size={13} />
                    <MoneyBlockView block={data.totals.out} size={13} />
                  </Space>
                }
              >
                <Table<Item>
                  size="small"
                  rowKey="entry_no"
                  dataSource={data.items}
                  pagination={{ pageSize: 12, size: "small" }}
                  scroll={{ x: 860 }}
                  columns={[
                    {
                      title: "时间",
                      dataIndex: "occurred_at",
                      width: 120,
                      render: (value: string) => <span className="mono">{value.slice(0, 16).replace("T", " ")}</span>,
                    },
                    {
                      title: "往来单位",
                      dataIndex: "partner",
                      width: 170,
                      render: (value: { name: string }) => value.name,
                    },
                    {
                      title: "方向",
                      dataIndex: "direction",
                      width: 70,
                      render: (value: string) => (
                        <Tag bordered={false} color={value === "in" ? "green" : "red"}>
                          {value === "in" ? "收款" : "付款"}
                        </Tag>
                      ),
                    },
                    { title: "金额", dataIndex: "amount", width: 140, align: "right", render: (value) => <MoneyText value={value} /> },
                    {
                      title: "余额",
                      dataIndex: "balance_after",
                      width: 140,
                      align: "right",
                      render: (value) => <MoneyText value={value} />,
                    },
                    {
                      title: "关联单据",
                      dataIndex: "ref_no",
                      width: 150,
                      render: (value: string | null, row) => (
                        <div>
                          <div className="mono">{value || "—"}</div>
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            {row.remark}
                          </Text>
                        </div>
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
