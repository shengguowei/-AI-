import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  InputNumber,
  Modal,
  Row,
  Segmented,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { api, idempotencyKey, runAgent, type AgentOutput, type Evidence, type Envelope, type RiskRow } from "../api/client";
import { AgentOutputView, PageTitle } from "../components/AgentOutput";
import { ErrorState } from "../components/StateViews";
import { useRevision } from "../components/useRevision";
import { EChart, JsonBlock, KpiCard, LevelTag } from "../components/ui";

const { Text } = Typography;

export default function P2Replenishment() {
  const [skus, setSkus] = useState<string[]>([]);
  const [sku, setSku] = useState("SKU-A");
  const [warehouse, setWarehouse] = useState("WH-A");
  const [horizon, setHorizon] = useState(60);
  const [mode, setMode] = useState<"auto" | "off">("auto");
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<Envelope<AgentOutput> | null>(null);
  const [runError, setRunError] = useState<unknown | null>(null);
  const revision = useRevision(result, setResult);
  const [evidence, setEvidence] = useState<{ claim: string; payload: any } | null>(null);
  // 风险清单是这页的"现状"，运行 A1 是"动作"。两者互不依赖：
  // 原先清单只在运行结果里出现，没跑过就只剩一条提示，页面看着是空的。
  const [risks, setRisks] = useState<RiskRow[]>([]);

  const loadRisks = () => {
    api
      .get<{ items: RiskRow[] }>("/replenishment/risks")
      .then((res) => {
        setRisks(res.data.items);
        setSkus(Array.from(new Set(res.data.items.map((item) => item.sku))));
      })
      .catch(() => undefined);
  };

  useEffect(loadRisks, []);

  const run = async () => {
    setLoading(true);
    setRunError(null);
    try {
      const res = await runAgent("inventory_risk", { sku, warehouse_code: warehouse }, { horizon_days: horizon, llm_mode: mode });
      setResult(res);
      message.success(`已生成补货方案，快照 ${res.meta.snapshot_version}`);
    } catch (error: any) {
      // 只弹 toast 的话，失败后下方区域是空的，用户分不清「没生成过」和「生成失败」
      setRunError(error);
      message.error(`${error.code || ""} ${error.message}`);
    } finally {
      setLoading(false);
    }
  };

  const extra = result?.data.extra || {};
  const series = extra.series || [];
  const chartOption = useMemo(() => {
    const dates = series.map((item: any) => item.date);
    const balances = series.map((item: any) => item.balance);
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 48, right: 18, top: 24, bottom: 30 },
      xAxis: { type: "category", data: dates, axisLabel: { fontSize: 10 } },
      yAxis: { type: "value", name: "可用件数" },
      series: [
        {
          name: "B(t) 可用量",
          type: "line",
          smooth: false,
          showSymbol: false,
          data: balances,
          lineStyle: { width: 2, color: "#1f5fbf" },
          areaStyle: { opacity: 0.12, color: "#1f5fbf" },
          markLine: {
            silent: true,
            symbol: "none",
            data: [{ yAxis: 0, lineStyle: { color: "#cf1322", type: "dashed" }, label: { formatter: "缺货线" } }],
          },
        },
      ],
    };
  }, [series]);

  const optionRows = [...(extra.options?.feasible || []), ...(extra.options?.infeasible || [])];

  // 汇总按"现在就需要注意的"算：红灯是已进入缺口窗口，黄灯是覆盖不足 30 天
  const riskStats = useMemo(() => {
    const reds = risks.filter((row) => row.level === "red");
    const yellows = risks.filter((row) => row.level === "yellow");
    const covers = risks.map((row) => row.coverage_days).filter((value): value is number => value !== null);
    const soonest = risks
      .map((row) => row.gap_date)
      .filter((value): value is string => Boolean(value))
      .sort()[0];
    return {
      red: reds.length,
      yellow: yellows.length,
      minCoverage: covers.length ? Math.min(...covers) : null,
      soonest: soonest || "—",
      // 件数是整数，但 gap_qty 由日均 × 天数算出来带小数；直接累加会得到
      // 203.14000000000001 这种数字。舍入只在这一处做，展示层不再二次处理。
      gapQty: Math.round(reds.reduce((sum, row) => sum + (row.gap_qty || 0), 0)),
    };
  }, [risks]);

  return (
    <div>
      <PageTitle
        title="P2 补货与断货风险（A1）"
        desc="先算能撑几天、哪一天断、断多少，再比方案。净需求不抵扣晚于缺口日的在途——这是本模块最容易演示翻车的地方。"
      />

      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap size={10}>
          <span>SKU</span>
          <Select
            style={{ width: 130 }}
            value={sku}
            onChange={setSku}
            options={(skus.length ? skus : ["SKU-A", "SKU-B"]).map((item) => ({ value: item, label: item }))}
          />
          <span>仓库</span>
          <Select
            style={{ width: 110 }}
            value={warehouse}
            onChange={setWarehouse}
            options={[
              { value: "WH-A", label: "WH-A" },
              { value: "WH-B", label: "WH-B" },
            ]}
          />
          <span>推演天数</span>
          <InputNumber min={14} max={120} value={horizon} onChange={(value) => setHorizon(Number(value || 60))} />
          <span>模型</span>
          <Segmented
            value={mode}
            onChange={(value) => setMode(value as "auto" | "off")}
            options={[
              { label: "自动", value: "auto" },
              { label: "强制降级", value: "off" },
            ]}
          />
          <Button type="primary" loading={loading} onClick={run}>
            运行 A1
          </Button>
        </Space>
      </Card>

      {runError ? <ErrorState error={runError} onRetry={run} /> : null}

      {/* 现状先于动作：没跑推演也应该知道"哪几个 SKU 快断了"。
          原先清单只存在于运行结果里，首屏就只剩一条提示 —— 用户进来不知道系统里有什么。 */}
      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard
            title="断货风险（红）"
            value={riskStats.red}
            suffix="个 SKU"
            tone={riskStats.red ? "danger" : "normal"}
            hint="覆盖 ≤ 14 天，已进入缺口窗口"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="需要关注（黄）"
            value={riskStats.yellow}
            suffix="个 SKU"
            tone={riskStats.yellow ? "warn" : "normal"}
            hint="覆盖 15–30 天，还来得及补"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="最短覆盖"
            value={
              riskStats.minCoverage === null
                ? "—"
                : riskStats.minCoverage <= 0
                  ? "已断货"
                  : riskStats.minCoverage.toFixed(1)
            }
            suffix={riskStats.minCoverage === null || riskStats.minCoverage <= 0 ? "" : "天"}
            tone={riskStats.minCoverage !== null && riskStats.minCoverage <= 14 ? "danger" : "normal"}
            hint="按有货日口径剔除缺货日"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="最早缺口日"
            value={riskStats.soonest}
            tone={riskStats.red ? "danger" : "normal"}
            hint={`红灯合计缺口 ${riskStats.gapQty} 件`}
          />
        </Col>
      </Row>

      <Card
        size="small"
        title="断货风险清单"
        style={{ marginBottom: 12 }}
        styles={{ body: { padding: 0 } }}
        extra={
          <Space size={8}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              按覆盖天数升序
            </Text>
            <Button size="small" onClick={loadRisks}>
              刷新
            </Button>
          </Space>
        }
      >
        <Table<RiskRow>
          size="small"
          rowKey={(row) => `${row.sku}-${row.warehouse_code}`}
          dataSource={risks}
          pagination={false}
          locale={{
            emptyText:
              "当前没有 SKU 进入缺口窗口：所有 SKU 的覆盖天数都在安全线以上。可以跑一次 A1 看未来 60 天的推演。",
          }}
          columns={[
            { title: "等级", dataIndex: "level", width: 96, render: (value: string) => <LevelTag level={value} /> },
            { title: "SKU", dataIndex: "sku", width: 90, className: "mono" },
            { title: "仓", dataIndex: "warehouse_code", width: 66 },
            {
              title: "可用",
              dataIndex: "available_qty",
              width: 80,
              align: "right",
              className: "money-cell",
              render: (value: number) => (value ?? 0).toLocaleString("en-US"),
            },
            {
              title: "在途",
              dataIndex: "in_transit_qty",
              width: 76,
              align: "right",
              className: "money-cell",
              render: (value: number) => (value ?? 0).toLocaleString("en-US"),
            },
            {
              title: "日均",
              dataIndex: "daily_qty",
              width: 72,
              align: "right",
              className: "money-cell",
              render: (value: number) => (value ? `${Number(value).toFixed(2)}` : "0"),
            },
            {
              title: "覆盖天数",
              dataIndex: "coverage_days",
              width: 96,
              align: "right",
              className: "money-cell",
              sorter: (a, b) => (a.coverage_days ?? 9999) - (b.coverage_days ?? 9999),
              render: (value: number | null, row) =>
                value === null ? (
                  <Text type="secondary">无销量</Text>
                ) : value <= 0 ? (
                  <Text type="danger">已断货</Text>
                ) : (
                  // 颜色跟着等级走，不按绝对天数：14 天对快消是红线，对慢销未必
                  <Text style={{ color: row.level === "red" ? "#cf1322" : row.level === "yellow" ? "#d46b08" : "#1f1f1f" }}>
                    {value.toFixed(1)} 天
                  </Text>
                ),
            },
            {
              title: "缺口日",
              dataIndex: "gap_date",
              width: 104,
              render: (value: string | null) => value || "—",
            },
            {
              title: "首日缺口",
              dataIndex: "gap_qty",
              width: 90,
              align: "right",
              className: "money-cell",
              render: (value: number) => (value ? `${Math.round(value)} 件` : "—"),
            },
            {
              title: "操作",
              width: 74,
              render: (_: unknown, row: RiskRow) => (
                <a
                  onClick={() => {
                    setSku(row.sku);
                    setWarehouse(row.warehouse_code);
                    message.info(`已填入 ${row.sku} @ ${row.warehouse_code}，点「运行 A1」开始推演`);
                  }}
                >
                  分析
                </a>
              ),
            },
          ]}
        />
      </Card>

      {result ? (
        <>
          <Row gutter={[12, 12]}>
            <Col xs={12} md={4}>
              <KpiCard title="可售" value={extra.available_qty} suffix="件" hint={`在途 ${extra.in_transit_qty ?? 0} 件`} />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard title="日均销量" value={extra.daily_qty} suffix="件/天" hint="按有货日口径剔除缺货日" />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard
                title="覆盖天数"
                value={extra.coverage_days}
                suffix="天"
                tone={(extra.coverage_days ?? 99) <= 14 ? "danger" : "normal"}
              />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard
                title="首次缺口"
                value={extra.first_gap_day ? `第 ${extra.first_gap_day} 天` : "无"}
                hint={extra.first_gap_date || "推演期内不断货"}
                tone={extra.first_gap_day ? "danger" : "normal"}
              />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard title="到货前缺口" value={extra.gap_qty_pre_arrival ?? 0} suffix="件" hint={extra.next_arrival_date ? `${extra.next_arrival_date} 到货` : "无后续到货"} />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard
                title="净需求"
                value={extra.rounded_qty}
                suffix="件"
                hint={`净算 ${extra.net_requirement}，箱规 ${extra.box_qty}`}
                tone="warn"
              />
            </Col>
          </Row>

          <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
            <Col xs={24} lg={14}>
              <Card size="small" title="逐日余额推演 B(t)（零线以下即断货）">
                <EChart option={chartOption as any} height={280} />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  新采购最早 {extra.new_po_sellable_date}（第 {extra.new_po_sellable_day} 天）可售；保护期内可抵扣在途 {extra.protect_window_inbound} 件。
                </Text>
              </Card>
            </Col>
            <Col xs={24} lg={10}>
              <Card size="small" title="方案对比（冲突不删除，只降级）" styles={{ body: { padding: 0 } }}>
                <Table
                  size="small"
                  rowKey="code"
                  dataSource={optionRows}
                  pagination={false}
                  columns={[
                    {
                      title: "方案",
                      dataIndex: "label",
                      render: (value: string, row: any) => (
                        <Space size={4} wrap>
                          <span>{value}</span>
                          {row.covers_gap ? <Tag color="green">可覆盖首缺</Tag> : <Tag color="orange">晚于缺口</Tag>}
                        </Space>
                      ),
                    },
                    { title: "可售日", dataIndex: "arrival_date", width: 110 },
                    {
                      title: "占用现金",
                      dataIndex: "cash_occupancy",
                      width: 120,
                      render: (value: string) => (value ? Number(value).toLocaleString() : "—"),
                    },
                    {
                      title: "结论",
                      width: 90,
                      render: (_: unknown, row: any) => (row.feasible ? <Tag color="green">可行</Tag> : <Tag color="red">不可行</Tag>),
                    },
                  ]}
                />
                {extra.options?.conflicts?.length ? (
                  <div style={{ padding: "8px 12px" }}>
                    {extra.options.conflicts.map((item: any, index: number) => (
                      <div key={index} style={{ marginBottom: 6 }}>
                        <Tag color="red">{item.code}</Tag>
                        <Text style={{ fontSize: 12 }}>{item.detail}</Text>
                        <div>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            建议：{item.suggestion}
                          </Text>
                        </div>
                      </div>
                    ))}
                  </div>
                ) : null}
              </Card>
            </Col>
          </Row>

          <div style={{ marginTop: 12 }}>
            <AgentOutputView
              output={result.data}
              runId={revision.canRevise ? result.meta.run_id : null}
              onRevise={revision.canRevise ? revision.openRevision : undefined}
              loading={loading}
              onEvidence={(row: Evidence) => {
                api
                  .get<any>(`/evidence/${encodeURIComponent(row.id || row.source_pk)}`)
                  .then((res) => setEvidence({ claim: row.claim, payload: res.data }))
                  .catch((error) => message.error(error.message));
              }}
            />
          </div>
        </>
      ) : (
        <Alert type="info" showIcon message="点「运行 A1」：会依次调 11 个工具，产出七段式结论、证据链与采购草稿（待审批）" />
      )}

      <Modal
        open={!!evidence}
        width={680}
        title="证据溯源"
        footer={null}
        onCancel={() => setEvidence(null)}
      >
        <Descriptions size="small" column={1} bordered style={{ marginBottom: 12 }}>
          <Descriptions.Item label="结论引用">{evidence?.claim}</Descriptions.Item>
          <Descriptions.Item label="来源">{`${evidence?.payload?.source?.table} # ${evidence?.payload?.source?.pk}`}</Descriptions.Item>
          <Descriptions.Item label="快照">{evidence?.payload?.snapshot?.version}</Descriptions.Item>
        </Descriptions>
        <JsonBlock value={evidence?.payload?.source?.row} maxHeight={320} />
      </Modal>
      {revision.revisionPanel}
    </div>
  );
}
