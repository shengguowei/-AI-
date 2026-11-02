import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  Modal,
  Progress,
  Row,
  Segmented,
  Space,
  Table,
  Tag,
  Timeline,
  Tooltip,
  Typography,
  message,
} from "antd";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertItem,
  HealthReport,
  ObservabilitySummary,
  RunTimeline,
  TraceTree,
  api,
} from "../api/client";
import { ErrorState } from "../components/StateViews";
import { EChart, KpiCard } from "../components/ui";

const { Text } = Typography;

const SEVERITY_COLOR: Record<string, string> = { critical: "red", warning: "orange", info: "blue" };
const KIND_COLOR: Record<string, string> = { server: "geekblue", agent: "purple", tool: "cyan", internal: "default" };

type CircuitRow = {
  key: string;
  state: string;
  consecutive_failures: number;
  threshold: number;
  cooldown_seconds: number;
  opened_at: string | null;
  probe_inflight: boolean;
  last_error: string | null;
  tripped_count: number;
  updated_at: string | null;
};

type RunRow = {
  run_id: string;
  agent: string;
  status: string;
  degraded: boolean;
  trigger: string;
  started_at: string;
  duration_ms: number | null;
  conclusion: string;
};

export function P8Observability() {
  const [summary, setSummary] = useState<ObservabilitySummary | null>(null);
  const [alerts, setAlerts] = useState<AlertItem[]>([]);
  const [health, setHealth] = useState<HealthReport | null>(null);
  const [runs, setRuns] = useState<RunRow[]>([]);
  const [window_, setWindow] = useState(60);
  const [timeline, setTimeline] = useState<RunTimeline | null>(null);
  const [trace, setTrace] = useState<TraceTree | null>(null);
  const [series, setSeries] = useState<{ name: string; points: { ts: string; avg: number; max: number; count: number }[] }[]>([]);
  const [circuits, setCircuits] = useState<{ items: CircuitRow[]; summary: { total: number; open: number; half_open: number; tripped_total: number } } | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<unknown | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [summaryRes, alertRes, healthRes, runsRes, seriesRes, circuitRes] = await Promise.all([
        api.get<ObservabilitySummary>(`/observability/summary?window_minutes=${window_}`),
        api.get<{ items: AlertItem[]; open_count: number }>("/observability/alerts?limit=50"),
        api.get<HealthReport>("/observability/health/ready"),
        api.get<RunRow[]>("/runs?limit=30"),
        api.get<{ series: { name: string; points: { ts: string; avg: number; max: number; count: number }[] }[] }>(
          `/observability/timeseries?window_minutes=${window_}&step_minutes=5`,
        ),
        api.get<{ items: CircuitRow[]; summary: { total: number; open: number; half_open: number; tripped_total: number } }>("/observability/circuits"),
      ]);
      setSummary(summaryRes.data);
      setAlerts(alertRes.data.items);
      setHealth(healthRes.data);
      setRuns(runsRes.data);
      setSeries(seriesRes.data.series);
      setCircuits(circuitRes.data);
    } catch (error) {
      // 监控页挂了代表「看不见系统」，必须显式告诉用户：现在这些数字一个都不可信
      setLoadError(error);
      message.error("监控数据加载失败");
    } finally {
      setLoading(false);
    }
  }, [window_]);

  useEffect(() => {
    load();
  }, [load]);

  const ack = async (alertNo: string) => {
    let note = "";
    Modal.confirm({
      title: "确认告警",
      content: (
        <Space direction="vertical" style={{ width: "100%" }}>
          <Text type="secondary">确认说明至少 5 个字，会写进审计。</Text>
          <input
            className="ant-input"
            placeholder="例如：已通知采购复核，等待供应商回复"
            onChange={(event) => {
              note = event.target.value;
            }}
          />
        </Space>
      ),
      onOk: async () => {
        if (note.trim().length < 5) {
          message.warning("确认说明至少 5 个字");
          throw new Error("note too short");
        }
        await api.post(`/observability/alerts/${alertNo}/ack`, { note });
        message.success("已确认");
        load();
      },
    });
  };

  const resetCircuit = async (key: string) => {
    Modal.confirm({
      title: "手动合闸",
      content: (
        <Text type="secondary">
          合闸后 {key} 会立刻恢复调用。只有在确认依赖已经恢复时才该这么做——
          没恢复就合闸，等于让它继续每请求一次就等满超时。
        </Text>
      ),
      onOk: async () => {
        await api.post(`/observability/circuits/${key}/reset`, {});
        message.success("已合闸");
        load();
      },
    });
  };

  const scan = async () => {
    const res = await api.post<{ overdue_approvals: number; broken_invariants: number; queued_runs: number }>(
      "/observability/alerts/scan",
    );
    message.success(
      `巡检完成：超期审批 ${res.data.overdue_approvals}，不变量异常 ${res.data.broken_invariants}，积压运行 ${res.data.queued_runs}`,
    );
    load();
  };

  const openRun = async (runId: string) => {
    const [timelineRes, traceRes] = await Promise.all([
      api.get<RunTimeline>(`/observability/runs/${runId}/timeline`),
      api.get<TraceTree>(`/observability/trace/${runId}`).catch(() => null),
    ]);
    setTimeline(timelineRes.data);
    setTrace(traceRes?.data ?? null);
  };

  const latencyOption = useMemo(() => {
    const target = series.find((item) => item.name === "run.duration_ms");
    const points = target?.points || [];
    return {
      grid: { left: 48, right: 16, top: 28, bottom: 28 },
      tooltip: { trigger: "axis" as const },
      legend: { data: ["平均耗时", "最大耗时"], top: 0, right: 0, textStyle: { fontSize: 11 } },
      xAxis: {
        type: "category" as const,
        data: points.map((item) => new Date(item.ts).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })),
        axisLabel: { fontSize: 10 },
      },
      yAxis: { type: "value" as const, name: "ms", nameTextStyle: { fontSize: 11 }, splitLine: { lineStyle: { type: "dashed" as const } } },
      series: [
        { name: "平均耗时", type: "line" as const, smooth: true, data: points.map((item) => item.avg), areaStyle: { opacity: 0.12 } },
        { name: "最大耗时", type: "line" as const, smooth: true, data: points.map((item) => item.max), lineStyle: { type: "dashed" as const } },
      ],
    };
  }, [series]);

  const alertColumns = [
    {
      title: "级别",
      dataIndex: "severity",
      width: 84,
      render: (value: string) => <Tag color={SEVERITY_COLOR[value] || "default"}>{value}</Tag>,
    },
    { title: "告警码", dataIndex: "code", width: 160 },
    { title: "标题", dataIndex: "title", width: 200 },
    { title: "详情", dataIndex: "detail", ellipsis: true },
    {
      title: "状态",
      dataIndex: "status",
      width: 90,
      render: (value: string) => <Badge status={value === "open" ? "error" : value === "ack" ? "warning" : "success"} text={value} />,
    },
    {
      title: "时间",
      dataIndex: "created_at",
      width: 150,
      render: (value: string) => <Text style={{ fontSize: 12 }}>{new Date(value).toLocaleString("zh-CN")}</Text>,
    },
    {
      title: "操作",
      width: 110,
      render: (_: unknown, row: AlertItem) =>
        row.status === "open" ? (
          <Button size="small" onClick={() => ack(row.alert_no)}>
            确认
          </Button>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {row.acked_by || "—"}
          </Text>
        ),
    },
  ];

  const openAlerts = alerts.filter((item) => item.status === "open").length;

  return (
    <div className="stack">
      {loadError ? (
        <ErrorState error={loadError} onRetry={load} />
      ) : null}
      <Card
        size="small"
        title={
          <Space>
            <span>运行监控</span>
            {health ? (
              <Tag color={health.ready ? "green" : "red"}>{health.ready ? "就绪" : "未就绪"}</Tag>
            ) : null}
            {summary ? <Tag>饱和度 {summary.saturation.level}</Tag> : null}
          </Space>
        }
        extra={
          <Space>
            <Segmented
              size="small"
              value={window_}
              onChange={(value) => setWindow(Number(value))}
              options={[
                { label: "近 1 小时", value: 60 },
                { label: "近 6 小时", value: 360 },
                { label: "近 24 小时", value: 1440 },
              ]}
            />
            <Button size="small" onClick={scan}>
              立即巡检
            </Button>
            <Button size="small" type="primary" loading={loading} onClick={load}>
              刷新
            </Button>
          </Space>
        }
      >
        <Row gutter={[12, 12]}>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="运行成功率"
              value={summary?.runs.success_rate === null || summary?.runs.success_rate === undefined ? "—" : `${Math.round(summary.runs.success_rate * 100)}`}
              suffix="%"
              hint={`共 ${summary?.runs.total ?? 0} 次 · 降级 ${summary?.runs.degraded ?? 0}`}
              tone={(summary?.runs.success_rate ?? 1) < 0.95 ? "danger" : "normal"}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="运行 P95"
              value={summary?.runs.p95_ms ?? 0}
              suffix="ms"
              hint={`P99 ${summary?.runs.p99_ms ?? 0}ms · 阈值 ${summary?.thresholds.slow_run_ms ?? 0}ms`}
              tone={(summary?.runs.p95_ms ?? 0) > (summary?.thresholds.slow_run_ms ?? 5000) ? "warn" : "normal"}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="工具失败率"
              value={
                summary?.tools.fail_rate === null || summary?.tools.fail_rate === undefined
                  ? "—"
                  : `${(summary.tools.fail_rate * 100).toFixed(1)}`
              }
              suffix="%"
              hint={`共 ${summary?.tools.total ?? 0} 次调用`}
              tone={(summary?.tools.fail_rate ?? 0) > 0.05 ? "danger" : "normal"}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="待审批"
              value={summary?.approvals.pending ?? 0}
              hint={`超期 ${summary?.approvals.overdue ?? 0} 单`}
              tone={(summary?.approvals.overdue ?? 0) > 0 ? "danger" : "normal"}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="未确认告警"
              value={openAlerts}
              hint={`关键 ${summary?.alerts.by_severity.critical ?? 0} 条`}
              tone={openAlerts > 0 ? "warn" : "normal"}
            />
          </Col>
          <Col xs={12} md={8} lg={4}>
            <KpiCard
              title="人工修订"
              value={summary?.revisions ?? 0}
              hint={`span ${summary?.spans.total ?? 0} 条`}
            />
          </Col>
        </Row>
      </Card>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={14}>
          <Card size="small" title="运行耗时趋势（5 分钟粒度）" styles={{ body: { paddingTop: 8 } }}>
            {series.some((item) => item.name === "run.duration_ms") ? (
              <EChart option={latencyOption} height={240} />
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="窗口内还没有运行数据" />
            )}
          </Card>
        </Col>
        <Col xs={24} lg={10}>
          <Card
            size="small"
            title={
              <Space>
                <span>依赖健康检查</span>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {health ? new Date(health.checked_at).toLocaleTimeString("zh-CN") : "—"}
                </Text>
              </Space>
            }
          >
            <Space direction="vertical" style={{ width: "100%" }} size={6}>
              {(health?.checks || []).map((check) => (
                <Space key={check.name} style={{ width: "100%", justifyContent: "space-between" }}>
                  <Space>
                    <Badge status={check.ok ? "success" : check.critical ? "error" : "warning"} />
                    <Text>{check.name}</Text>
                    {!check.critical ? <Tag>非致命</Tag> : null}
                  </Space>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {check.detail}
                  </Text>
                </Space>
              ))}
              {!health ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="加载中" /> : null}
            </Space>
          </Card>
        </Col>
      </Row>

      <Card
        size="small"
        title={
          <Space>
            <span>外部依赖熔断</span>
            {circuits?.summary.open ? <Tag color="red">{circuits.summary.open} 个已跳闸</Tag> : <Tag color="green">全部可用</Tag>}
          </Space>
        }
        style={{ marginTop: 12 }}
      >
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginBottom: 8 }}>
          同一个依赖连续失败到阈值就跳闸，跳闸期间不再打它（快速失败），冷却结束后只放一个探测请求——
          否则一个慢下来的数据源会把整条取数链路一起拖垮。
        </Text>
        <Table
          size="small"
          rowKey="key"
          pagination={false}
          dataSource={circuits?.items || []}
          locale={{ emptyText: "没有依赖出现过连续失败，无需熔断" }}
          columns={[
            { title: "依赖", dataIndex: "key", width: 200 },
            {
              title: "状态",
              dataIndex: "state",
              width: 100,
              render: (value: string) => (
                <Tag color={value === "open" ? "red" : value === "half_open" ? "orange" : "green"}>
                  {value === "open" ? "已跳闸" : value === "half_open" ? "探测中" : "正常"}
                </Tag>
              ),
            },
            {
              title: "连续失败",
              width: 100,
              render: (_: unknown, row: CircuitRow) => `${row.consecutive_failures}/${row.threshold}`,
            },
            { title: "累计跳闸", dataIndex: "tripped_count", width: 90 },
            {
              title: "最后错误",
              dataIndex: "last_error",
              ellipsis: true,
              render: (value: string | null) => (value ? <Text style={{ fontSize: 12 }}>{value}</Text> : "—"),
            },
            {
              title: "操作",
              width: 90,
              render: (_: unknown, row: CircuitRow) =>
                row.state === "closed" ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    —
                  </Text>
                ) : (
                  <Button size="small" onClick={() => void resetCircuit(row.key)}>
                    手动合闸
                  </Button>
                ),
            },
          ]}
        />
      </Card>

      <Card
        size="small"
        title={
          <Space>
            <span>告警</span>
            <Tag color={openAlerts > 0 ? "red" : "green"}>{openAlerts} 条未确认</Tag>
          </Space>
        }
        styles={{ body: { padding: 0 } }}
      >
        <Table
          size="small"
          rowKey="alert_no"
          pagination={{ pageSize: 8, size: "small" }}
          dataSource={alerts}
          columns={alertColumns as never}
          locale={{ emptyText: "没有告警，系统运行正常" }}
        />
      </Card>

      <Card size="small" title="最近运行 · 点一行看完整链路" styles={{ body: { padding: 0 } }}>
        <Table
          size="small"
          rowKey="run_id"
          pagination={{ pageSize: 8, size: "small" }}
          dataSource={runs}
          onRow={(record) => ({ onClick: () => openRun(record.run_id), style: { cursor: "pointer" } })}
          columns={[
            { title: "Agent", dataIndex: "agent", width: 150 },
            {
              title: "状态",
              dataIndex: "status",
              width: 110,
              render: (value: string, row: RunRow) => (
                <Space size={4}>
                  <Tag color={value === "succeeded" ? "green" : value === "failed" ? "red" : "gold"}>{value}</Tag>
                  {row.degraded ? <Tag color="gold">降级</Tag> : null}
                </Space>
              ),
            },
            { title: "触发", dataIndex: "trigger", width: 90 },
            {
              title: "耗时",
              dataIndex: "duration_ms",
              width: 90,
              render: (value: number | null) => `${value ?? 0} ms`,
            },
            {
              title: "开始时间",
              dataIndex: "started_at",
              width: 160,
              render: (value: string) => <Text style={{ fontSize: 12 }}>{new Date(value).toLocaleString("zh-CN")}</Text>,
            },
            { title: "结论摘录", dataIndex: "conclusion", ellipsis: true },
          ]}
        />
      </Card>

      <Modal
        open={timeline !== null}
        title={timeline ? `${timeline.agent} · ${timeline.run_id.slice(-8)}` : ""}
        width={980}
        footer={null}
        onCancel={() => {
          setTimeline(null);
          setTrace(null);
        }}
      >
        {timeline ? (
          <Space direction="vertical" style={{ width: "100%" }} size="middle">
            <Descriptions size="small" column={4} bordered>
              <Descriptions.Item label="状态">{timeline.status}</Descriptions.Item>
              <Descriptions.Item label="耗时">{timeline.duration_ms ?? 0} ms</Descriptions.Item>
              <Descriptions.Item label="span 数">{trace?.summary.span_count ?? 0}</Descriptions.Item>
              <Descriptions.Item label="修订版本">r{timeline.revision_no}</Descriptions.Item>
            </Descriptions>

            {trace ? (
              <Card size="small" title="调用链瀑布（按耗时降序）" styles={{ body: { padding: 12 } }}>
                <Space direction="vertical" style={{ width: "100%" }} size={4}>
                  {trace.spans
                    .slice()
                    .sort((a, b) => b.duration_ms - a.duration_ms)
                    .slice(0, 14)
                    .map((span) => (
                      <Space key={span.span_id} style={{ width: "100%" }}>
                        <Tag color={KIND_COLOR[span.kind] || "default"} style={{ width: 60, textAlign: "center" }}>
                          {span.kind}
                        </Tag>
                        <Text style={{ width: 300, fontSize: 12 }} ellipsis={{ tooltip: span.name }}>
                          {span.name}
                        </Text>
                        <Progress
                          percent={Math.min(
                            100,
                            Math.round((span.duration_ms / Math.max(trace.summary.total_duration_ms, 1)) * 100),
                          )}
                          size="small"
                          style={{ width: 260 }}
                          status={span.status === "ok" ? "normal" : "exception"}
                          format={() => `${span.duration_ms}ms`}
                        />
                        {span.error_code ? <Tag color="red">{span.error_code}</Tag> : null}
                      </Space>
                    ))}
                </Space>
              </Card>
            ) : null}

            <Card size="small" title={`事件时间线（${timeline.events.length}）`} styles={{ body: { maxHeight: 340, overflow: "auto" } }}>
              <Timeline
                items={timeline.events.map((event) => ({
                  color:
                    event.status === "ok" || event.status === "approved"
                      ? "green"
                      : event.status === "error" || event.status === "failed"
                        ? "red"
                        : "blue",
                  children: (
                    <Space direction="vertical" size={0} style={{ width: "100%" }}>
                      <Space>
                        <Tag color={KIND_COLOR[event.kind] || "default"}>{event.kind}</Tag>
                        <Text strong style={{ fontSize: 12 }}>
                          {event.name}
                        </Text>
                        {event.duration_ms ? (
                          <Tooltip title="耗时">
                            <Tag>{event.duration_ms}ms</Tag>
                          </Tooltip>
                        ) : null}
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          {new Date(event.at).toLocaleTimeString("zh-CN")}
                        </Text>
                      </Space>
                      <Text type="secondary" style={{ fontSize: 11 }} ellipsis>
                        {JSON.stringify(event.detail).slice(0, 160)}
                      </Text>
                    </Space>
                  ),
                }))}
              />
            </Card>
          </Space>
        ) : null}
      </Modal>
    </div>
  );
}

export default P8Observability;
