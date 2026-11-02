import { useMemo, useState } from "react";
import { Card, Col, Row, Segmented, Table, Typography } from "antd";
import { PageTitle } from "../../components/AgentOutput";
import { EChart, KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, fmt, useFin } from "./shared";

const { Text } = Typography;

type Pair = {
  base: string;
  quote: string;
  rate: number;
  rate_date: string;
  source: string;
  series: { date: string; rate: number }[];
  inverse: number | null;
};
type Payload = { pairs: Pair[]; note: string };

export default function F15Fx() {
  const [days, setDays] = useState(30);
  const [active, setActive] = useState("");
  const { data, error, loading, reload } = useFin<Payload>(`/finance/fx-rates?days=${days}`, [days]);

  const current = data?.pairs.find((pair) => `${pair.base}/${pair.quote}` === active) || data?.pairs[0];

  const option = useMemo(() => {
    const series = current?.series || [];
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 70, right: 20, top: 24, bottom: 30 },
      xAxis: { type: "category", data: series.map((row) => row.date), axisLabel: { fontSize: 10 } },
      yAxis: { type: "value", scale: true, axisLabel: { fontSize: 10, formatter: (value: number) => value.toFixed(4) } },
      series: [
        {
          name: `${current?.base}/${current?.quote}`,
          type: "line",
          showSymbol: false,
          data: series.map((row) => row.rate),
          lineStyle: { width: 2, color: "#1f5fbf" },
          areaStyle: { opacity: 0.08, color: "#1f5fbf" },
        },
      ],
    };
  }, [current]);

  const change = useMemo(() => {
    const series = current?.series || [];
    if (series.length < 2) return null;
    const first = series[0].rate;
    const last = series[series.length - 1].rate;
    return first ? (last - first) / first : null;
  }, [current]);

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在取汇率…">
      {data ? (
        <div>
          <PageTitle
            title="汇率折算"
            desc="一行 = 一个币种对在某一天的一个汇率。按日存而不是只存「当前汇率」，是为了让折算过的金额能被复核——上个月的报表不能因为今天汇率变了就复现不出来。"
          />

          <KpiGrid cols={3}>
            {data.pairs.map((pair) => {
              const key = `${pair.base}/${pair.quote}`;
              return (
                <div key={key} onClick={() => setActive(key)} style={{ cursor: "pointer" }}>
                  <KpiCard
                    title={`${key}${key === `${current?.base}/${current?.quote}` ? "（当前查看）" : ""}`}
                    value={fmt(pair.rate, 4)}
                    suffix={pair.quote}
                    hint={`${pair.rate_date} · ${pair.source === "pboc" ? "央行中间价" : pair.source}`}
                  />
                </div>
              );
            })}
          </KpiGrid>

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={15}>
              <Card
                size="small"
                title={`${current?.base}/${current?.quote} 走势`}
                extra={
                  <Segmented
                    size="small"
                    value={days}
                    onChange={(value) => setDays(Number(value))}
                    options={[
                      { label: "30 天", value: 30 },
                      { label: "90 天", value: 90 },
                    ]}
                  />
                }
              >
                <EChart option={option as never} height={250} ariaLabel="汇率走势" />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  近 {days} 天变动 {change === null ? "—" : `${(change * 100).toFixed(2)}%`} · 反向汇率{" "}
                  {current?.inverse ? fmt(current.inverse, 6) : "—"}
                </Text>
              </Card>
            </Col>
            <Col xs={24} lg={9}>
              <Card size="small" title="当前汇率">
                <Table
                  size="small"
                  rowKey={(row) => `${row.base}/${row.quote}`}
                  pagination={false}
                  dataSource={data.pairs}
                  columns={[
                    { title: "币种对", dataIndex: "base", render: (_value, row) => `${row.base}/${row.quote}` },
                    { title: "汇率", dataIndex: "rate", align: "right", render: (value: number) => <span className="mono">{fmt(value, 4)}</span> },
                    { title: "日期", dataIndex: "rate_date", width: 110, render: (value: string) => <span className="mono">{value}</span> },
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
