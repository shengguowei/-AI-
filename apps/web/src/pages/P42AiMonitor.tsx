/**
 * P42 · AI 中台监测
 *
 * 三件事想清楚再动手的：
 *
 * 1. **形态跟着系统走，不另开一套视觉**。第一版做成了深色"监测大屏"，
 *    看起来挺唬人，但和运行监控、AI 治理并排打开时像是从另一个产品嵌进来的：
 *    左侧导航是浅色的、页签是浅色的、弹窗是浅色的，中间突然一块黑。
 *    现在统一回系统的卡片语言（白卡 + 8px 圆角 + 12px 栅格），
 *    监测页的可信度来自数字和刷新节奏，不来自配色。
 *
 * 2. **数据源是页面状态，不是全局开关**。演示与实时各自独立，
 *    两个人同时看不会互相抢。
 *
 * 3. **添加模型后立刻能看见**。模型矩阵会把"已注册但零流量"的模型
 *    也列出来并标"待流量"——否则用户刚加完看不到，会以为没加成功。
 */
import {
  Alert,
  App as AntApp,
  Button,
  Card,
  Col,
  Drawer,
  Empty,
  Form,
  Input,
  InputNumber,
  Popconfirm,
  Progress,
  Row,
  Segmented,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import dayjs from "dayjs";
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, fetchData, postData } from "../api/client";
import { useAppearance } from "../theme";
import { PageTitle } from "../components/AgentOutput";
import { EChart, KpiCard } from "../components/ui";
import type { ChartOption } from "../components/ui";

const { Text } = Typography;

type Metrics = {
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  ok: number;
  failed: number;
  rejected: number;
  switched: number;
  p50_ms: number;
  p95_ms: number;
  p99_ms: number;
  success_rate: number;
  switch_rate: number;
};

type Overview = {
  window_hours: number;
  current: Metrics;
  previous: Metrics;
  delta: Record<string, number | null>;
  source: string;
};

type ModelRow = {
  model: string;
  provider: string | null;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  success_rate: number;
  error_rate: number;
  switched: number;
  p95_ms: number;
  last_seen: string | null;
  registered: boolean;
  traffic: boolean;
};

type Upstream = { name: string; models: string[] };

type ModelsPayload = { items: ModelRow[]; upstreams: Upstream[]; can_write: boolean; source: string };

type Trend = {
  buckets: string[];
  totals: Record<string, { calls: number; tokens: number; cost: number }>;
  series: Record<string, Record<string, { calls: number; tokens: number; cost: number }>>;
};

type CostAttr = { agents: string[]; models: string[]; cost: number[][]; calls: number[][] };

type Attempt = {
  seq: number;
  model: string | null;
  provider: string | null;
  status: string;
  http_status: number | null;
  error_code: string | null;
  latency_ms: number;
};

type Trace = {
  request_id: string;
  trace_id: string;
  agent: string;
  model_requested: string;
  model_used: string | null;
  provider: string | null;
  status: string;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  latency_ms: number;
  attempts: Attempt[];
  created_at: string;
};

type Quota = {
  app_code: string;
  period: string;
  tokens_used: number;
  token_limit: number | null;
  token_ratio: number | null;
  cost_used_usd: number;
  cost_limit_usd: number | null;
  cost_ratio: number | null;
  rpm_limit: number | null;
  tpm_limit: number | null;
  overage_policy: string | null;
  downgrade_model: string | null;
};

const SOURCES = [
  { label: "实时库", value: "live" },
  { label: "演示数据", value: "demo" },
];

const RANGES = [
  { label: "6 小时", value: 6 },
  { label: "24 小时", value: 24 },
  { label: "3 天", value: 72 },
];

const POLL_MS = 5000;

/** 延迟阈值：这里没有后端给的 SLO，用经验值——超过 8s 基本等于用户已经在看了个空屏。 */
const SLOW_MS = 8000;
const WARN_MS = 4000;

function fmtInt(value: number): string {
  return value.toLocaleString("zh-CN");
}

function fmtCompact(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(2)}M`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)}k`;
  return String(value);
}

function fmtUsd(value: number, digits = 4): string {
  if (!value) return "0";
  if (value < 0.0001) return "<0.0001";
  return value.toFixed(digits);
}

function fmtPct(value: number, digits = 1): string {
  return `${(value * 100).toFixed(digits)}%`;
}

function fmtClock(value: string | null): string {
  if (!value) return "—";
  return dayjs(value).format("MM-DD HH:mm:ss");
}

/** 环比。上期为 0 时后端给 null，这里显示 "—" 而不是 0% 或 +100%。
 *
 *  `inverse`：成本、延迟这类"涨了不是好事"的指标，涨用红、跌用绿；
 *  调用量则相反——量涨了说明系统在工作，不该报警色。
 */
function Delta(props: { value: number | null | undefined; inverse?: boolean }) {
  const { value, inverse } = props;
  const base = { fontSize: 12 } as const;
  if (value === null || value === undefined) {
    return (
      <Text type="secondary" style={base}>
        较上期 —
      </Text>
    );
  }
  const up = value > 0.0005;
  const down = value < -0.0005;
  if (!up && !down) {
    return (
      <Text type="secondary" style={base}>
        较上期持平
      </Text>
    );
  }
  const good = inverse ? !up : up;
  return (
    <Text type="secondary" style={base}>
      较上期{" "}
      <span style={{ color: good ? "#237804" : "#cf1322", fontWeight: 500 }}>
        {up ? "↑" : "↓"} {Math.abs(value * 100).toFixed(1)}%
      </span>
    </Text>
  );
}

/** 成本热力的浅色色阶：白 → 浅蓝 → 蓝 → 深蓝。
 *
 *  之前深色版走过 hsl 线性插值（必然穿过绿色区）和蓝→琥珀两色插值（中段浑浊），
 *  白底上这两个毛病更明显：一片淡绿会被读成"正常/健康"，而它其实只表示"便宜"。
 *  单色相顺序色阶没有这个歧义，深浅只表达大小。
 */
const HEAT_STOPS_LIGHT: [number, number, number][] = [
  [243, 247, 252],
  [206, 223, 243],
  [141, 177, 223],
  [68, 122, 189],
  [24, 72, 138],
];

// 深色主题不能沿用浅色色阶：白→蓝在深底上是一片刺眼的亮片，
// 而且"最浅"恰好最亮，读起来像高亮了一堆小格子。深色走"近背景→冷光"。
const HEAT_STOPS_DARK: [number, number, number][] = [
  [17, 27, 45],
  [24, 52, 92],
  [34, 86, 150],
  [66, 130, 220],
  [125, 199, 255],
];

function heatStyle(value: number, max: number, dark: boolean): { background: string; color: string } {
  if (!max || value <= 0) return { background: "var(--wb-surface-2)", color: "var(--wb-text-3)" };
  const stops = dark ? HEAT_STOPS_DARK : HEAT_STOPS_LIGHT;
  const t = Math.min(value / max, 1);
  const span = stops.length - 1;
  const pos = t * span;
  const index = Math.min(Math.floor(pos), span - 1);
  const frac = pos - index;
  const low = stops[index];
  const high = stops[index + 1];
  const rgb = low.map((channel, i) => Math.round(channel + (high[i] - channel) * frac));
  // 文字颜色按亮度算，而不是按"深浅档位"估：色阶换了以后档位阈值就失效了
  const luminance = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2];
  return {
    background: `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})`,
    color: luminance > 150 ? "#0b1220" : "#ffffff",
  };
}

function quotaStroke(ratio: number): string {
  if (ratio >= 0.9) return "#cf1322";
  if (ratio >= 0.75) return "#d46b08";
  return "#1f5fbf";
}

export function P42AiMonitor() {
  const { message } = AntApp.useApp();
  const { theme: skin } = useAppearance();
  const darkSkin = skin === "tech-dark";
  const [source, setSource] = useState<string>("live");
  const [hours, setHours] = useState<number>(24);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [models, setModels] = useState<ModelsPayload | null>(null);
  const [trend, setTrend] = useState<Trend | null>(null);
  const [cost, setCost] = useState<CostAttr | null>(null);
  const [traces, setTraces] = useState<Trace[]>([]);
  const [quotas, setQuotas] = useState<Quota[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<string>("");
  const [focusModel, setFocusModel] = useState<string | null>(null);
  const [openAdd, setOpenAdd] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [form] = Form.useForm();

  const load = useCallback(
    async (silent = false) => {
      try {
        const q = `hours=${hours}&source=${source}`;
        const traceQuery = `/ai/monitor/traces?limit=24&source=${source}${
          focusModel ? `&model=${encodeURIComponent(focusModel)}` : ""
        }`;
        const [ov, md, tr, ct, tc, qt] = await Promise.all([
          fetchData<Overview>(`/ai/monitor/overview?${q}`),
          fetchData<ModelsPayload>(`/ai/monitor/models?${q}`),
          fetchData<Trend>(`/ai/monitor/trend?${q}`),
          fetchData<CostAttr>(`/ai/monitor/cost?${q}`),
          fetchData<{ items: Trace[] }>(traceQuery),
          fetchData<{ items: Quota[] }>(`/ai/monitor/quota?source=${source}`),
        ]);
        setOverview(ov);
        setModels(md);
        setTrend(tr);
        setCost(ct);
        setTraces(tc.items || []);
        setQuotas(qt.items || []);
        setErr(null);
        setUpdatedAt(dayjs().format("HH:mm:ss"));
      } catch (exc) {
        // 静默轮询失败不弹 toast：每 5 秒弹一次会盖住真正要看的错误。
        // 只在顶部停留一条状态，恢复后自动消失。
        if (!silent) {
          setErr(exc instanceof Error ? exc.message : String(exc));
        }
      }
    },
    [hours, source, focusModel],
  );

  useEffect(() => {
    load();
    const timer = setInterval(() => load(true), POLL_MS);
    return () => clearInterval(timer);
  }, [load]);

  const trendOption = useMemo<ChartOption | null>(() => {
    if (!trend || trend.buckets.length === 0) return null;
    const labels = trend.buckets.map((bucket) => dayjs(`${bucket}:00:00Z`).format("HH:mm"));
    const calls = trend.buckets.map((bucket) => trend.totals[bucket]?.calls ?? 0);
    const costs = trend.buckets.map((bucket) => Number((trend.totals[bucket]?.cost ?? 0).toFixed(4)));
    return {
      grid: { left: 8, right: 8, top: 34, bottom: 0, containLabel: true },
      tooltip: { trigger: "axis" },
      legend: {
        right: 0,
        top: 0,
        icon: "roundRect",
        itemWidth: 8,
        itemHeight: 8,
        textStyle: { color: "#8c8c8c", fontSize: 11 },
      },
      xAxis: {
        type: "category",
        data: labels,
        boundaryGap: false,
        axisLine: { lineStyle: { color: "#e8e8e8" } },
        axisTick: { show: false },
        axisLabel: { color: "#8c8c8c", fontSize: 10.5, interval: Math.max(Math.floor(labels.length / 8), 0) },
      },
      yAxis: [
        {
          type: "value",
          name: "调用",
          nameTextStyle: { color: "#8c8c8c", fontSize: 10.5 },
          splitLine: { lineStyle: { color: "#f0f0f0" } },
          axisLabel: { color: "#8c8c8c", fontSize: 10.5 },
        },
        {
          type: "value",
          name: "USD",
          nameTextStyle: { color: "#8c8c8c", fontSize: 10.5 },
          splitLine: { show: false },
          axisLabel: { color: "#8c8c8c", fontSize: 10.5, formatter: (v: number) => v.toFixed(2) },
        },
      ],
      series: [
        {
          name: "调用量",
          type: "line",
          smooth: true,
          symbol: "none",
          data: calls,
          lineStyle: { width: 2, color: "#1f5fbf" },
          areaStyle: {
            color: {
              type: "linear",
              x: 0,
              y: 0,
              x2: 0,
              y2: 1,
              colorStops: [
                { offset: 0, color: "rgba(31,95,191,0.18)" },
                { offset: 1, color: "rgba(31,95,191,0.01)" },
              ],
            },
          },
        },
        {
          name: "成本 USD",
          type: "line",
          yAxisIndex: 1,
          smooth: true,
          symbol: "none",
          data: costs,
          lineStyle: { width: 1.6, color: "#fa8c16", type: "dashed" },
        },
      ],
    };
  }, [trend]);

  const heatMax = useMemo(() => {
    if (!cost) return 0;
    return Math.max(...cost.cost.flat(), 0);
  }, [cost]);

  const submitModel = async () => {
    try {
      const values = await form.validateFields();
      setSubmitting(true);
      await postData("/ai/monitor/models", values);
      message.success(`模型 ${values.model_id} 已添加，已同步到中台并生效`);
      setOpenAdd(false);
      form.resetFields();
      await load();
    } catch (exc) {
      if (exc instanceof Error) message.error(exc.message);
    } finally {
      setSubmitting(false);
    }
  };

  const removeModel = async (model: string) => {
    try {
      await api.delete(`/ai/monitor/models/${encodeURIComponent(model)}`);
      message.success(`已删除 ${model}`);
      if (focusModel === model) setFocusModel(null);
      await load();
    } catch (exc) {
      if (exc instanceof Error) message.error(exc.message);
    }
  };

  const current = overview?.current;
  const canWrite = models?.can_write ?? false;
  const upstreams = models?.upstreams ?? [];

  const dayQuota = quotas.find((item) => item.period === "day");
  const monthQuota = quotas.find((item) => item.period === "month");

  // 三条水位：日 token / 日成本 / 月成本。拼成数组再渲染，
  // 省得三个 if 块各写一遍同样的进度条——它们是同一个形状。
  const quotaRows = [
    dayQuota?.token_limit
      ? {
          key: "day-token",
          label: "今日 Token",
          used: `${fmtCompact(dayQuota.tokens_used)} / ${fmtCompact(dayQuota.token_limit)}`,
          ratio: dayQuota.token_ratio ?? 0,
        }
      : null,
    dayQuota?.cost_limit_usd
      ? {
          key: "day-cost",
          label: "今日成本",
          used: `$${fmtUsd(dayQuota.cost_used_usd, 3)} / $${dayQuota.cost_limit_usd}`,
          ratio: dayQuota.cost_ratio ?? 0,
        }
      : null,
    monthQuota?.cost_limit_usd
      ? {
          key: "month-cost",
          label: "本月成本",
          used: `$${fmtUsd(monthQuota.cost_used_usd, 2)} / $${monthQuota.cost_limit_usd}`,
          ratio: monthQuota.cost_ratio ?? 0,
        }
      : null,
  ].filter((item): item is { key: string; label: string; used: string; ratio: number } => item !== null);

  return (
    <div>
      <PageTitle
        title="中台监测"
        desc="按模型看调用量、token、成本、延迟与配额水位；可直接添加模型，添加后即时生效并出现在矩阵里"
      />

      {err ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message="中台流水读取失败"
          description={`${err} —— 下面的数字可能是上一次成功拉取的，不要按它下判断。`}
        />
      ) : null}

      {source === "demo" ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="当前看的是演示数据：合成流水，不写真实库，也不能用来对账"
        />
      ) : null}

      <Card
        size="small"
        title={
          <Space size={8}>
            <span>监测概览</span>
            <Tag color={source === "demo" ? "orange" : "green"}>{source === "demo" ? "演示数据" : "实时流水"}</Tag>
            <Tag>近 {hours} 小时</Tag>
            <Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
              {updatedAt ? `更新于 ${updatedAt} · 每 ${POLL_MS / 1000}s 自动刷新` : "正在加载…"}
            </Text>
          </Space>
        }
        extra={
          <Space>
            <Segmented
              size="small"
              value={hours}
              onChange={(value) => setHours(Number(value))}
              options={RANGES}
            />
            <Segmented
              size="small"
              value={source}
              onChange={(value) => {
                setSource(String(value));
                setFocusModel(null);
              }}
              options={SOURCES}
            />
            <Tooltip title={canWrite ? "写库即生效，无需重启中台" : "未配置 HUB_ADMIN_TOKEN，暂不能从面板增删模型"}>
              <Button size="small" disabled={!canWrite} onClick={() => setOpenAdd(true)}>
                添加模型
              </Button>
            </Tooltip>
            <Button size="small" type="primary" loading={!updatedAt && !err} onClick={() => load()}>
              刷新
            </Button>
          </Space>
        }
      >
        <Row gutter={[12, 12]}>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="调用量"
              value={fmtInt(current?.calls ?? 0)}
              suffix="次"
              hint={<Delta value={overview?.delta.calls} />}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="Token 吞吐"
              value={fmtCompact((current?.tokens_in ?? 0) + (current?.tokens_out ?? 0))}
              suffix="tok"
              hint={`入 ${fmtCompact(current?.tokens_in ?? 0)} · 出 ${fmtCompact(current?.tokens_out ?? 0)}`}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="成本"
              value={`$${fmtUsd(current?.cost_usd ?? 0, 3)}`}
              hint={<Delta value={overview?.delta.cost_usd} inverse />}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="P95 延迟"
              value={fmtInt(current?.p95_ms ?? 0)}
              suffix="ms"
              hint={<Delta value={overview?.delta.p95_ms} inverse />}
              tone={(current?.p95_ms ?? 0) > SLOW_MS ? "danger" : (current?.p95_ms ?? 0) > WARN_MS ? "warn" : "normal"}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="成功率"
              value={fmtPct(current?.success_rate ?? 0)}
              hint={`失败 ${current?.failed ?? 0} · 拦截 ${current?.rejected ?? 0}`}
              tone={
                (current?.success_rate ?? 1) < 0.95 ? "danger" : (current?.success_rate ?? 1) < 0.99 ? "warn" : "normal"
              }
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="模型替换率"
              value={fmtPct(current?.switch_rate ?? 0)}
              hint={`${current?.switched ?? 0} 次走了备用模型`}
              tone={(current?.switch_rate ?? 0) > 0.15 ? "danger" : (current?.switch_rate ?? 0) > 0.05 ? "warn" : "normal"}
            />
          </Col>
        </Row>
      </Card>

      <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
        <Col xs={24} lg={14}>
          <Card size="small" title="调用与成本趋势（按小时）" styles={{ body: { paddingTop: 8 } }}>
            {trendOption ? (
              <EChart option={trendOption} height={236} ariaLabel="调用量与成本趋势" />
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该窗口内没有流水" />
            )}
          </Card>
        </Col>
        <Col xs={24} lg={10}>
          <Card
            size="small"
            title={
              <Space size={8}>
                <span>配额水位</span>
                {dayQuota?.overage_policy ? <Tag>超限策略 {dayQuota.overage_policy}</Tag> : null}
              </Space>
            }
          >
            {quotaRows.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="未配置配额，花多少都不拦截" />
            ) : (
              <Space direction="vertical" size={14} style={{ width: "100%" }}>
                {quotaRows.map((row) => (
                  <div key={row.key}>
                    <Space style={{ width: "100%", justifyContent: "space-between" }} size={8}>
                      <Text style={{ fontSize: 12 }}>{row.label}</Text>
                      <Space size={6}>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {row.used}
                        </Text>
                        <Text style={{ fontSize: 12, color: quotaStroke(row.ratio) }}>{fmtPct(row.ratio)}</Text>
                      </Space>
                    </Space>
                    <Progress
                      percent={Math.min(Math.round(row.ratio * 100), 100)}
                      showInfo={false}
                      size="small"
                      strokeColor={quotaStroke(row.ratio)}
                      trailColor="var(--wb-border)"
                    />
                  </div>
                ))}
                <Text type="secondary" style={{ fontSize: 12 }}>
                  RPM {dayQuota?.rpm_limit ?? "—"} · TPM {dayQuota?.tpm_limit ? fmtCompact(dayQuota.tpm_limit) : "—"} ·
                  超限降档至 {dayQuota?.downgrade_model ?? "—"}
                </Text>
              </Space>
            )}
          </Card>
        </Col>
      </Row>

      <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
        <Col xs={24} lg={14}>
          <Card
            size="small"
            title={
              <Space size={8}>
                <span>模型矩阵</span>
                <Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
                  {focusModel ? `已筛选 ${focusModel}，点「取消」看全部` : "点击某一行，下方调用瀑布只看这个模型"}
                </Text>
                {focusModel ? (
                  <a style={{ fontSize: 12 }} onClick={() => setFocusModel(null)}>
                    取消
                  </a>
                ) : null}
              </Space>
            }
            styles={{ body: { padding: 0 } }}
          >
            <Table<ModelRow>
              size="small"
              rowKey="model"
              pagination={false}
              scroll={{ x: 660, y: 320 }}
              dataSource={models?.items ?? []}
              locale={{ emptyText: "还没有任何模型调用记录，也没有注册模型" }}
              rowClassName={(row) => (focusModel === row.model ? "aimon-row-active" : "")}
              onRow={(row) => ({
                onClick: () => setFocusModel(focusModel === row.model ? null : row.model),
                style: { cursor: "pointer" },
              })}
              columns={[
                {
                  title: "模型",
                  dataIndex: "model",
                  render: (value: string, row) => (
                    <Space size={6}>
                      <Text style={{ fontSize: 12 }} strong={row.traffic}>
                        {value}
                      </Text>
                      {row.traffic ? null : <Tag>待流量</Tag>}
                    </Space>
                  ),
                },
                {
                  title: "调用",
                  dataIndex: "calls",
                  width: 62,
                  align: "right",
                  render: (value: number) => fmtInt(value),
                },
                {
                  title: "Token",
                  width: 76,
                  align: "right",
                  render: (_: unknown, row) => fmtCompact(row.tokens_in + row.tokens_out),
                },
                {
                  title: "成本",
                  dataIndex: "cost_usd",
                  width: 86,
                  align: "right",
                  render: (value: number) => `$${fmtUsd(value, 3)}`,
                },
                {
                  title: "P95",
                  dataIndex: "p95_ms",
                  width: 72,
                  align: "right",
                  render: (value: number) => (value ? `${fmtInt(value)}ms` : "—"),
                },
                {
                  title: "成功率",
                  dataIndex: "success_rate",
                  width: 78,
                  align: "right",
                  render: (value: number, row) =>
                    row.calls ? (
                      <Text style={{ fontSize: 12, color: value < 0.95 ? "#cf1322" : "#1f1f1f" }}>{fmtPct(value)}</Text>
                    ) : (
                      "—"
                    ),
                },
                {
                  title: "状态",
                  width: 96,
                  render: (_: unknown, row) =>
                    row.traffic ? (
                      <Tag color={row.error_rate > 0.1 ? "red" : "green"}>
                        {row.error_rate > 0.1 ? `错误 ${fmtPct(row.error_rate)}` : "正常"}
                      </Tag>
                    ) : (
                      <Tag>已注册</Tag>
                    ),
                },
                {
                  title: "",
                  width: 58,
                  fixed: "right" as const,
                  align: "right",
                  render: (_: unknown, row) =>
                    !canWrite ? null : row.traffic ? (
                      <Tooltip title="env 声明或已经跑过流量的模型，要从部署配置下线">
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          —
                        </Text>
                      </Tooltip>
                    ) : (
                      <Popconfirm
                        title={`删除模型 ${row.model}？`}
                        description="删除后中台立刻不再路由到它，历史流水保留。"
                        okText="删除"
                        cancelText="取消"
                        onConfirm={() => removeModel(row.model)}
                      >
                        <Button size="small" type="link" danger style={{ padding: 0 }}>
                          删除
                        </Button>
                      </Popconfirm>
                    ),
                },
              ]}
            />
          </Card>
        </Col>
        <Col xs={24} lg={10}>
          <Card size="small" title="成本归因（Agent × 模型）" extra={<Text type="secondary" style={{ fontSize: 12 }}>USD</Text>}>
            {cost && cost.agents.length > 0 && cost.models.length > 0 ? (
              <div style={{ overflowX: "auto" }}>
                <div
                  className="aimon-heat"
                  style={{
                    gridTemplateColumns: `104px repeat(${cost.models.length}, minmax(${
                      cost.models.length <= 2 ? "132px" : "74px"
                    }, 1fr))`,
                  }}
                >
                  <div />
                  {cost.models.map((model) => (
                    <div key={`h-${model}`} className="aimon-heat-col" title={model}>
                      {model}
                    </div>
                  ))}
                  {cost.agents.map((agent, rowIndex) => (
                    <HeatRow
                      key={agent}
                      agent={agent}
                      models={cost.models}
                      values={cost.cost[rowIndex]}
                      max={heatMax}
                      dark={darkSkin}
                    />
                  ))}
                </div>
                <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 10 }}>
                  颜色越深越花钱。跨行比较看同一行（同一个 Agent 换了哪些模型），跨列比较看同一列（哪个模型在多个 Agent 上烧钱）。
                </Text>
              </div>
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该窗口内没有成本数据" />
            )}
          </Card>
        </Col>
      </Row>

      <Card
        size="small"
        style={{ marginTop: 12 }}
        title={
          <Space size={8}>
            <span>调用瀑布</span>
            <Tag>最近 {traces.length} 条</Tag>
            <Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
              点行首箭头展开 attempt 链：第几次尝试、换成了谁、错在哪个状态码
            </Text>
          </Space>
        }
        styles={{ body: { padding: 0 } }}
      >
        <Table<Trace>
          size="small"
          rowKey="request_id"
          pagination={{ pageSize: 8, size: "small" }}
          dataSource={traces}
          locale={{ emptyText: "没有调用记录" }}
          expandable={{
            expandedRowRender: (row) => (
              <Space direction="vertical" size={6} style={{ width: "100%" }}>
                {row.attempts.length === 0 ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    没有上游尝试——请求在配额或鉴权层就被拦下了，没打到模型。
                  </Text>
                ) : (
                  row.attempts.map((attempt) => (
                    <Space key={attempt.seq} size={10} wrap>
                      <Tag>{attempt.seq}</Tag>
                      <Text style={{ fontSize: 12 }}>{attempt.model ?? "—"}</Text>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {attempt.provider ?? "—"}
                      </Text>
                      <Tag color={attempt.status === "ok" ? "green" : "red"}>
                        {attempt.status}
                        {attempt.http_status ? ` ${attempt.http_status}` : ""}
                      </Tag>
                      {attempt.error_code ? (
                        <Text style={{ fontSize: 12, color: "#cf1322" }}>{attempt.error_code}</Text>
                      ) : null}
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {fmtInt(attempt.latency_ms)}ms
                      </Text>
                    </Space>
                  ))
                )}
                <Text type="secondary" style={{ fontSize: 12 }}>
                  trace {row.trace_id} · token 入 {fmtInt(row.tokens_in)} / 出 {fmtInt(row.tokens_out)}
                </Text>
              </Space>
            ),
          }}
          columns={[
            {
              title: "时间",
              dataIndex: "created_at",
              width: 132,
              render: (value: string) => <Text style={{ fontSize: 12 }}>{fmtClock(value)}</Text>,
            },
            { title: "Agent", dataIndex: "agent", width: 130 },
            {
              title: "模型链路",
              width: 260,
              render: (_: unknown, row) => {
                const switched = Boolean(row.model_used && row.model_used !== row.model_requested);
                return (
                  <Space size={6} wrap>
                    <Text style={{ fontSize: 12 }}>{row.model_requested}</Text>
                    {row.model_used ? (
                      <>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          →
                        </Text>
                        <Text style={{ fontSize: 12, color: switched ? "#d46b08" : undefined }}>{row.model_used}</Text>
                        {switched ? <Tag color="orange">已切换</Tag> : null}
                      </>
                    ) : (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        → 未执行
                      </Text>
                    )}
                  </Space>
                );
              },
            },
            {
              title: "延迟",
              dataIndex: "latency_ms",
              width: 92,
              align: "right",
              render: (value: number) => (
                <Text style={{ fontSize: 12, color: value > SLOW_MS ? "#cf1322" : undefined }}>{fmtInt(value)}ms</Text>
              ),
            },
            {
              title: "成本",
              dataIndex: "cost_usd",
              width: 92,
              align: "right",
              render: (value: number) => <Text style={{ fontSize: 12 }}>${fmtUsd(value, 4)}</Text>,
            },
            {
              title: "状态",
              dataIndex: "status",
              width: 88,
              render: (value: string) => (
                <Tag color={value === "ok" ? "green" : value === "failed" ? "red" : "default"}>
                  {value === "ok" ? "成功" : value === "failed" ? "失败" : value}
                </Tag>
              ),
            },
          ]}
        />
      </Card>

      <Drawer
        title="添加模型"
        width={420}
        open={openAdd}
        onClose={() => setOpenAdd(false)}
        destroyOnClose
        extra={
          <Button type="primary" loading={submitting} onClick={submitModel}>
            添加
          </Button>
        }
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 14 }}
          message="写库即生效，无需重启中台"
          description="填写单价后，新模型的成本才会按真实价格计入看板；不填会落到内置价目表，账目口径会偏。"
        />
        <Form form={form} layout="vertical" size="middle">
          <Form.Item
            name="model_id"
            label="模型名（调用时使用的名字）"
            rules={[{ required: true, message: "请填写模型名" }]}
          >
            <Input placeholder="例如 qwen-max" />
          </Form.Item>
          <Form.Item name="provider" label="上游供应商" rules={[{ required: true, message: "请选择上游" }]}>
            <Select
              placeholder="选择已配置的上游"
              options={upstreams.map((item) => ({
                label: `${item.name}（${item.models.join(", ") || "任意"}）`,
                value: item.name,
              }))}
            />
          </Form.Item>
          <Form.Item name="upstream_model" label="上游实际模型名" tooltip="留空则与模型名相同">
            <Input placeholder="例如 qwen-max-2025-01-25" />
          </Form.Item>
          <Form.Item name="display_name" label="显示名">
            <Input placeholder="例如 通义千问 Max" />
          </Form.Item>
          <Form.Item name="context_window" label="上下文窗口（tokens）">
            <InputNumber min={0} max={10_000_000} style={{ width: "100%" }} placeholder="131072" />
          </Form.Item>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
            <Form.Item name="input_usd_per_m" label="输入价 USD / 1M">
              <InputNumber min={0} step={0.01} style={{ width: "100%" }} placeholder="1.60" />
            </Form.Item>
            <Form.Item name="output_usd_per_m" label="输出价 USD / 1M">
              <InputNumber min={0} step={0.01} style={{ width: "100%" }} placeholder="6.40" />
            </Form.Item>
          </div>
          <Form.Item name="note" label="备注">
            <Input.TextArea rows={2} maxLength={200} placeholder="为什么加这个模型 / 用在哪类任务" />
          </Form.Item>
        </Form>
        {models?.items?.length ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            已注册：
            {models.items
              .filter((item) => item.registered)
              .map((item) => item.model)
              .slice(0, 12)
              .join("、")}
          </Text>
        ) : null}
        {models?.items?.some((item) => item.traffic) ? (
          <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 6 }}>
            提示：env 声明的模型（有流量的那些）由部署配置管理，不能在面板删除。
          </Text>
        ) : null}
      </Drawer>
    </div>
  );
}

/** 热力图的一行。单独抽出来是因为网格布局里必须有"标签 + N 个格子"平铺，
 *  直接用 Fragment 包 map 也能写，但可读性差很多。 */
function HeatRow(props: { agent: string; models: string[]; values: number[]; max: number; dark: boolean }) {
  const { agent, models, values, max, dark } = props;
  return (
    <>
      <div className="aimon-heat-row" title={agent}>
        {agent}
      </div>
      {models.map((model, index) => {
        const value = values[index] ?? 0;
        const style = heatStyle(value, max, dark);
        return (
          <div
            key={`${agent}-${model}`}
            className="aimon-heat-cell"
            style={style}
            title={`${agent} × ${model}\n$${value.toFixed(4)}`}
          >
            {value > 0 ? `$${value < 0.01 ? value.toFixed(3) : value.toFixed(2)}` : ""}
          </div>
        );
      })}
    </>
  );
}

export default P42AiMonitor;
