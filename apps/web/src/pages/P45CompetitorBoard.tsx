import { useMemo } from "react";
import { Alert, Card, Col, Empty, Row, Space, Table, Tag, Typography } from "antd";

import { fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { EChart, KpiCard } from "../components/ui";
import { alignPoints, fillAxis, groupByCurrency, numberOrNull } from "../calc/competitorBoard";
import type { BoardSeries } from "../calc/competitorBoard";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;
const PALETTE = ["#1f5fbf", "#d4823a", "#389e0d", "#9254de", "#08979c"];

/**
 * 竞品看板四块（§9.1）：优先跟进 / 价格走势 / 评论评分 / 覆盖新鲜度。
 *
 * 一次请求拿全四块，页面不再发第二个接口。最要紧的是价格曲线：库里缺观测的那天
 * 没有行，横轴仍要连续刻度，所以补齐的是**日期**——缺口处填 null 并关掉
 * connectNulls，连线断开。把 null 换成前一天的价格，曲线会更完整，但它描述的是
 * 不存在的观测，而"看起来完整"恰恰是最难被发现的错误。
 */

type Part = {
  key: string;
  label: string;
  status: string;
  score: number;
  weight: number;
  contribution: number;
  anchor: string;
  value: Record<string, unknown> | null;
  reason: string | null;
  evidence_ids: string[];
};

type RankItem = {
  target_id: string;
  target_code: string;
  marketplace: string;
  title: string;
  own_sku: string | null;
  score: number;
  confidence: number;
  coverage: number;
  last_day: string | null;
  stale_days: number | null;
  currency: string | null;
  flags: string[];
  parts: Part[];
  missing_signals: string[];
  rank?: number;
  unranked_reason?: string;
};

type CoverageEntry = {
  target_id: string;
  target_code: string;
  currency: string | null;
  coverage: { days: number; present: number; missing: number; ratio: number };
  last_day: string | null;
  stale_days: number | null;
  flags: string[];
};

type LastRun = {
  run_no: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  snapshots_new: number;
  targets_failed: number;
};

type BoardPayload = {
  window: { start: string | null; end: string | null; days: number; latest_day: string | null };
  ranking: {
    items: RankItem[];
    unranked: RankItem[];
    counts: { targets: number; ranked: number; unranked: number };
    hint?: string;
  };
  series: BoardSeries[];
  freshness: {
    as_of_day: string | null;
    coverage: CoverageEntry[];
    stale_count: number;
    no_daily_count: number;
    last_run: LastRun | null;
    last_rebuild_at: string | null;
  };
  generated_at: string;
  hint?: string;
};

const FLAG_LABEL: Record<string, string> = {
  stale: "停更",
  "no-daily": "无日表",
  "partial-signals": "部分信号",
};

function flagTag(flag: string) {
  return (
    <Tag key={flag} color={flag === "no-daily" ? "red" : flag === "stale" ? "orange" : "blue"}>
      {FLAG_LABEL[flag] || flag}
    </Tag>
  );
}

export default function P45CompetitorBoard() {
  const { data, error, loading, reload } = useAsync<BoardPayload>(
    () => fetchData<BoardPayload>("/competitors/board"),
    [],
  );

  const axis = useMemo(() => fillAxis(data?.window.start ?? null, data?.window.end ?? null), [data]);
  // 标签只显示月-日，30 天也放得下；完整日期留在 tooltip 里。
  const axisLabels = useMemo(() => axis.map((day) => day.slice(5)), [axis]);

  const priceCharts = useMemo(() => {
    if (!data) return [];
    return Object.entries(groupByCurrency(data.series)).map(([currency, items]) => ({
      currency,
      option: {
        tooltip: { trigger: "axis" },
        legend: { data: items.map((item) => item.target_code), top: 0, textStyle: { fontSize: 11 } },
        grid: { left: 56, right: 16, top: 30, bottom: 26 },
        xAxis: { type: "category", data: axisLabels, axisLabel: { fontSize: 10 } },
        yAxis: { type: "value", scale: true, axisLabel: { fontSize: 10 } },
        series: items.map((item, index) => ({
          name: item.target_code,
          type: "line",
          // 缺口处断线：null 是"没抓到"，不是"价格没变"
          connectNulls: false,
          showSymbol: false,
          smooth: false,
          data: alignPoints(axis, item.points, (point) => point.day, (point) => numberOrNull(point.price_p50)),
          lineStyle: { width: 2 },
          itemStyle: { color: PALETTE[index % PALETTE.length] },
        })),
      },
    }));
  }, [data, axis, axisLabels]);

  const reviewChart = useMemo(() => {
    const first = data?.series[0];
    if (!first) return null;
    return {
      target_code: first.target_code,
      option: {
        tooltip: { trigger: "axis" },
        legend: { data: ["评论增量", "日终评分"], top: 0, textStyle: { fontSize: 11 } },
        grid: { left: 56, right: 52, top: 30, bottom: 26 },
        xAxis: { type: "category", data: axisLabels, axisLabel: { fontSize: 10 } },
        yAxis: [
          { type: "value", name: "条", axisLabel: { fontSize: 10 } },
          { type: "value", name: "星", min: 0, max: 5, axisLabel: { fontSize: 10 } },
        ],
        series: [
          {
            name: "评论增量",
            type: "bar",
            data: alignPoints(axis, first.points, (point) => point.day, (point) => point.review_delta),
            itemStyle: { color: "#5b8ff9" },
          },
          {
            name: "日终评分",
            type: "line",
            yAxisIndex: 1,
            connectNulls: false,
            showSymbol: false,
            data: alignPoints(axis, first.points, (point) => point.day, (point) => point.rating_eod),
            lineStyle: { width: 2 },
            itemStyle: { color: "#d4823a" },
          },
        ],
      },
    };
  }, [data, axis, axisLabels]);

  if (loading && !data) return <LoadingState tip="正在汇总竞品看板…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return <LoadingState tip="正在汇总竞品看板…" />;

  const freshness = data.freshness;
  const ranking = data.ranking;

  return (
    <div>
      <PageTitle
        title="竞品看板"
        desc="优先跟进 / 价格走势 / 评论评分 / 覆盖新鲜度四块；窗口与榜单同源（30 天），缺口断线不插值"
      />
      {data.hint ? <Alert type="info" showIcon message={data.hint} style={{ marginBottom: 12 }} /> : null}

      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={6}>
          <KpiCard
            title="最新数据日"
            value={freshness.as_of_day || "—"}
            hint="取全库最新一天，不是浏览器今天"
          />
        </Col>
        <Col span={6}>
          <KpiCard title="可排序竞品" value={ranking.counts.ranked} suffix="只" hint={`共 ${ranking.counts.targets} 只已确认`} />
        </Col>
        <Col span={6}>
          <KpiCard
            title="停更 / 无日表"
            value={`${freshness.stale_count} / ${freshness.no_daily_count}`}
            hint="只标注，不扣分（采集断了是运维问题）"
            tone={freshness.no_daily_count ? "warn" : "normal"}
          />
        </Col>
        <Col span={6}>
          <KpiCard
            title="最近采集"
            value={freshness.last_run?.status ?? "从未运行"}
            hint={
              freshness.last_run
                ? `${freshness.last_run.run_no} · 新增 ${freshness.last_run.snapshots_new} 条快照`
                : "先跑一次采集作业"
            }
          />
        </Col>
      </Row>

      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col xs={24} lg={12}>
          <Card size="small" title="① 优先跟进" extra={<Text type="secondary">分数来源可点开</Text>}>
            <Table<RankItem>
              rowKey="target_id"
              size="small"
              pagination={false}
              dataSource={ranking.items}
              locale={{ emptyText: "窗口内没有可排序的竞品" }}
              expandable={{
                expandedRowRender: (record: RankItem) => (
                  <Table<Part>
                    rowKey="key"
                    size="small"
                    pagination={false}
                    dataSource={record.parts}
                    columns={[
                      { title: "信号", dataIndex: "label", width: 110 },
                      {
                        title: "状态",
                        dataIndex: "status",
                        width: 110,
                        render: (value: string) => <Tag>{value}</Tag>,
                      },
                      {
                        title: "得分",
                        dataIndex: "score",
                        width: 72,
                        render: (value: number) => value.toFixed(2),
                      },
                      { title: "权重", dataIndex: "weight", width: 68 },
                      {
                        title: "贡献",
                        dataIndex: "contribution",
                        width: 72,
                        render: (value: number) => value.toFixed(2),
                      },
                      { title: "满分锚点", dataIndex: "anchor", width: 90 },
                      {
                        title: "原始量 / 理由",
                        render: (_: unknown, row: Part) => (
                          <span style={{ fontSize: 12 }}>
                            {JSON.stringify(row.value)}
                            {row.reason ? <Text type="secondary"> · {row.reason}</Text> : null}
                          </span>
                        ),
                      },
                    ]}
                  />
                ),
              }}
              columns={[
                { title: "#", dataIndex: "rank", width: 44, render: (value: number | undefined) => value ?? "—" },
                { title: "竞品", dataIndex: "target_code", width: 120 },
                {
                  title: "分数",
                  dataIndex: "score",
                  width: 72,
                  render: (value: number) => <strong>{value.toFixed(2)}</strong>,
                },
                {
                  title: "置信",
                  dataIndex: "confidence",
                  width: 68,
                  render: (value: number) => value.toFixed(2),
                },
                {
                  title: "标记",
                  dataIndex: "flags",
                  render: (_: unknown, row: RankItem) => <Space size={2}>{row.flags.map(flagTag)}</Space>,
                },
              ]}
            />
            {ranking.unranked.length ? (
              <div style={{ marginTop: 10 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  数据不足、未排名（不等于没威胁）：
                </Text>
                <div style={{ marginTop: 4 }}>
                  {ranking.unranked.map((item) => (
                    <Tag key={item.target_id} color="default">
                      {item.target_code} · {item.unranked_reason}
                    </Tag>
                  ))}
                </div>
              </div>
            ) : null}
          </Card>
        </Col>

        <Col xs={24} lg={12}>
          <Card size="small" title="② 价格走势" extra={<Text type="secondary">缺口断线，按币种分组</Text>}>
            {priceCharts.length ? (
              priceCharts.map((chart) => (
                <div key={chart.currency}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {chart.currency} · 榜首 {data.series.length} 只
                  </Text>
                  <EChart
                    option={chart.option as never}
                    height={230}
                    ariaLabel={`${chart.currency} 竞品价格走势`}
                  />
                </div>
              ))
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有可画的价格序列" />
            )}
          </Card>
        </Col>
      </Row>

      <Row gutter={12}>
        <Col xs={24} lg={12}>
          <Card
            size="small"
            title="③ 评论与评分动向"
            extra={<Text type="secondary">榜首目标 · 负增量保留</Text>}
          >
            {reviewChart ? (
              <>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {reviewChart.target_code} · 跨缺口不给增量，评分取当天日终值
                </Text>
                <EChart option={reviewChart.option as never} height={230} ariaLabel="评论增量与日终评分" />
              </>
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有可画的评论序列" />
            )}
          </Card>
        </Col>

        <Col xs={24} lg={12}>
          <Card size="small" title="④ 覆盖与新鲜度" extra={<Text type="secondary">这张图能不能信</Text>}>
            <Table<CoverageEntry>
              rowKey="target_id"
              size="small"
              pagination={false}
              dataSource={freshness.coverage}
              locale={{ emptyText: "还没有日表数据" }}
              columns={[
                { title: "竞品", dataIndex: "target_code", width: 120 },
                {
                  title: "有数据 / 窗口",
                  width: 120,
                  render: (_: unknown, row: CoverageEntry) =>
                    `${row.coverage.present} / ${row.coverage.days}`,
                },
                {
                  title: "缺口",
                  width: 68,
                  render: (_: unknown, row: CoverageEntry) => row.coverage.missing,
                },
                {
                  title: "覆盖率",
                  width: 82,
                  render: (_: unknown, row: CoverageEntry) => `${(row.coverage.ratio * 100).toFixed(1)}%`,
                },
                { title: "最后一天", dataIndex: "last_day", width: 110 },
                {
                  title: "标记",
                  dataIndex: "flags",
                  render: (_: unknown, row: CoverageEntry) => <Space size={2}>{row.flags.map(flagTag)}</Space>,
                },
              ]}
            />
            <div style={{ marginTop: 10, fontSize: 12 }}>
              <Text type="secondary">
                最近重算：{freshness.last_rebuild_at || "尚未重算"} · 最近采集：
                {freshness.last_run
                  ? `${freshness.last_run.run_no}（${freshness.last_run.status}，新增 ${freshness.last_run.snapshots_new} 条）`
                  : "无记录"}
              </Text>
            </div>
          </Card>
        </Col>
      </Row>
    </div>
  );
}
