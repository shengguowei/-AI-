import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Drawer,
  Empty,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { LineChartOutlined } from "@ant-design/icons";
import { fetchData, postData } from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { useAsync } from "../hooks/useAsync";

const { Text, Link } = Typography;

/**
 * 竞品对标面板（CA-08）。
 *
 * 挂在商品与刊登页的 Listing 表下面，不单开一页：竞品对比回答的是"这一行的价格
 * 该不该动"，离开 Listing 列表就没有锚点——这与销量诊断面板的判断一致。
 *
 * 三件刻意的事：
 * 1. **窗口终点取最新一次采样日期，不取浏览器今天**。演示与 staging 的数据常常
 *    停在两周前，按"今天"算窗口会让五项指标全是样本不足，看起来像功能坏了。
 * 2. **`insufficient` 显示原因，不显示 0**。"算不出来"和"真实值为零"是两件事，
 *    把前者渲染成 0 会让人以为竞品真的没变化。
 * 3. **只读**。跟价必须走 `price_change_task` 申请单，这里不给任何改价入口。
 */

type TargetItem = {
  id: string;
  target_code: string;
  marketplace: string;
  store_name: string | null;
  title: string | null;
  own_sku: string | null;
  match_status: string;
  snapshot_days: number;
  latest_capture: string | null;
};

type MetricItem = {
  key: string;
  status: "ok" | "insufficient";
  value: Record<string, any>;
  reason: string | null;
  evidence_ids: string[];
  computed_at: string | null;
};

type MetricsData = {
  target_id: string;
  period: { start: string; end: string };
  own: { sku: string; store_name: string | null; price: string } | null;
  coverage: { ok: number; insufficient: number; total: number };
  data_quality: "clean" | "suspect";
  data_warnings: { code: string; severity: string; message: string; evidence_ids: string[] }[];
  metrics: MetricItem[];
};

type Claim = {
  text: string;
  metric_keys: string[];
  evidence_ids: string[];
  confidence: "verified" | "hypothesis";
  blocked_reason: string | null;
};

type ReportSummary = {
  report_id: string;
  version: number;
  period: { start: string; end: string };
  generated_at: string;
  degraded: boolean;
  wording: string | null;
  coverage: { ok?: number; insufficient?: number; total?: number };
  data_quality: string | null;
  claims: number | null;
  verified_ratio: number | null;
};

type ReportPayload = {
  report_id: string;
  period: { start: string; end: string; sample_days?: number };
  coverage: Record<string, any>;
  data_quality: string;
  data_warnings: MetricsData["data_warnings"];
  claims: Claim[];
  actions: { text: string; basis: Record<string, any> }[];
  stats: Record<string, any>;
  generated_at: string;
  metrics: MetricItem[];
};

type SnapshotItem = {
  id: string;
  capture_date: string;
  price: string;
  currency: string;
  review_count: number | null;
  rating: number | null;
  bsr: number | null;
  superseded_at: string | null;
  superseded_reason: string | null;
};

const METRIC_LABEL: Record<string, string> = {
  price_band: "竞品价格带",
  price_change_rate: "变价频率",
  review_velocity: "评论增速",
  price_gap: "价差",
  listing_quality: "Listing 质量",
};

const REASON_TEXT: Record<string, string> = {
  "review-count-decreased": "评论数下降（多为平台清理或变体合并，不是需求下降）",
  "no-listing-fields": "这行 CSV 没填 Listing 字段，质量分按满分算",
};

const PERIOD_OPTIONS = [
  { value: 30, label: "近 30 天" },
  { value: 60, label: "近 60 天" },
  { value: 90, label: "近 90 天" },
];

/** 在 ISO 日期上减天数。用 UTC 手工算，避免本地时区把日期推前一天。 */
function shiftDays(iso: string, days: number): string {
  const [year, month, day] = iso.split("-").map(Number);
  const base = new Date(Date.UTC(year, month - 1, day));
  base.setUTCDate(base.getUTCDate() - days);
  return base.toISOString().slice(0, 10);
}

/** 证据 id 形如 `snapshot:01H...`，取数接口要的是后半段。 */
function rawEvidence(ev: string): string {
  return ev.includes(":") ? ev.split(":", 2)[1] : ev;
}

const text = (value: unknown, fallback = "—") =>
  value === null || value === undefined || value === "" ? fallback : String(value);

const ratio = (value: unknown) =>
  typeof value === "number" ? `${(value * 100).toFixed(1)}%` : "—";

export default function CompetitorPanel({ sku }: { sku: string }) {
  const { has } = useAuth();
  const canRead = has("competitor:read");
  const canDraft = has("competitor:draft");

  const [targetId, setTargetId] = useState<string>("");
  const [days, setDays] = useState(30);
  const [metrics, setMetrics] = useState<MetricsData | null>(null);
  const [metricsLoading, setMetricsLoading] = useState(false);
  const [reportId, setReportId] = useState<string>("");
  const [payload, setPayload] = useState<ReportPayload | null>(null);
  const [busy, setBusy] = useState(false);
  const [evidence, setEvidence] = useState<{ title: string; ids: string[] } | null>(null);
  const [snapshots, setSnapshots] = useState<SnapshotItem[]>([]);
  // 同一个 target + 周期只拉一次：切换目标再切回来时不该重新请求
  const cache = useRef(new Map<string, MetricsData>());

  const targets = useAsync<{ items: TargetItem[] }>(
    () =>
      canRead
        ? fetchData<{ items: TargetItem[] }>(
            `/competitors/targets?status=confirmed&own_sku=${encodeURIComponent(sku)}`,
          )
        : Promise.resolve({ items: [] }),
    [sku, canRead],
  );

  const target = useMemo(() => {
    const items = targets.data?.items || [];
    return items.find((item) => item.id === targetId) || items[0] || null;
  }, [targets.data, targetId]);

  const end = target?.latest_capture || "";
  const start = end ? shiftDays(end, days - 1) : "";

  useEffect(() => {
    if (!target || !end) {
      setMetrics(null);
      return;
    }
    const key = `${target.id}|${start}|${end}`;
    const hit = cache.current.get(key);
    if (hit) {
      setMetrics(hit);
      return;
    }
    let alive = true;
    // 先清空：不清的话切到竞品 B 时，标题已经是 B、指标还是 A 的，
    // 而两家的价格带长得都很像，看不出错位。
    setMetrics(null);
    setMetricsLoading(true);
    fetchData<MetricsData>(
      `/competitors/targets/${target.id}/metrics?period_start=${start}&period_end=${end}`,
    )
      .then((data) => {
        cache.current.set(key, data);
        if (alive) setMetrics(data);
      })
      .catch((error) => {
        if (alive) message.error((error as Error).message || "指标加载失败");
      })
      .finally(() => {
        if (alive) setMetricsLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [target?.id, start, end]);

  const reports = useAsync<{ items: ReportSummary[]; total: number }>(
    () =>
      target
        ? fetchData<{ items: ReportSummary[]; total: number }>(
            `/competitors/reports?target_id=${target.id}&limit=100`,
          )
        : Promise.resolve({ items: [], total: 0 }),
    [target?.id],
  );

  // 默认选最新一版；历史里还没有报告时不选
  useEffect(() => {
    const items = reports.data?.items || [];
    if (!items.length) {
      setReportId("");
      setPayload(null);
      return;
    }
    if (!items.some((item) => item.report_id === reportId)) {
      setReportId(items[0].report_id);
    }
  }, [reports.data]);

  useEffect(() => {
    if (!reportId) {
      setPayload(null);
      return;
    }
    let alive = true;
    fetchData<ReportPayload>(`/competitors/reports/${reportId}`)
      .then((data) => {
        if (alive) setPayload(data);
      })
      .catch((error) => {
        if (alive) message.error((error as Error).message || "报告读取失败");
      });
    return () => {
      alive = false;
    };
  }, [reportId]);

  useEffect(() => {
    if (!evidence || !target) return;
    let alive = true;
    fetchData<{ items: SnapshotItem[] }>(
      `/competitors/snapshots?target_id=${target.id}&ids=${evidence.ids
        .map((item) => encodeURIComponent(rawEvidence(item)))
        .join(",")}`,
    )
      .then((data) => {
        if (alive) setSnapshots(data.items);
      })
      .catch((error) => {
        if (alive) message.error((error as Error).message || "证据加载失败");
      });
    return () => {
      alive = false;
    };
  }, [evidence, target?.id]);

  if (!canRead) return null;

  const refreshMetrics = async () => {
    if (!target || !start || !end) return;
    setBusy(true);
    try {
      const data = await postData<MetricsData>(`/competitors/targets/${target.id}/metrics`, {
        period_start: start,
        period_end: end,
      });
      cache.current.set(`${target.id}|${start}|${end}`, data);
      setMetrics(data);
      message.success("指标已重算（同周期覆盖）");
    } catch (error) {
      message.error((error as Error).message || "重算失败");
    } finally {
      setBusy(false);
    }
  };

  const generate = async () => {
    if (!target || !start || !end) return;
    setBusy(true);
    try {
      const data = await postData<ReportPayload>("/competitors/reports", {
        target_id: target.id,
        period_start: start,
        period_end: end,
      });
      setPayload(data);
      setReportId(data.report_id);
      reports.reload();
      message.success("已生成新版本（旧版本保留）");
    } catch (error) {
      // 门禁拒绝是 422，消息里已经写明是哪个数字没有依据
      message.error((error as Error).message || "生成失败");
    } finally {
      setBusy(false);
    }
  };

  const openEvidence = (title: string, ids: string[]) => {
    if (!ids.length) {
      message.info("这条结论没有挂证据 id");
      return;
    }
    setSnapshots([]);
    setEvidence({ title, ids });
  };

  const targetSelect = (
    <Select
      size="small"
      style={{ minWidth: 200 }}
      value={target?.id}
      onChange={setTargetId}
      options={(targets.data?.items || []).map((item) => ({
        value: item.id,
        label: `${item.target_code} @ ${item.marketplace}`,
      }))}
    />
  );

  // 没绑定竞品时给引导，而不是渲染一个空面板——空面板会被当成"加载失败"
  if (!targets.loading && !(targets.data?.items || []).length) {
    return (
      <Card size="small" style={{ marginTop: 12 }} title={<Space><LineChartOutlined /><span>竞品对标</span></Space>}>
        <Alert
          type="info"
          showIcon
          message={`${sku || "这个 SKU"} 还没有已确认的竞品`}
          description={
            <span>
              先去 <Link href="#p38">数据导入</Link> 上传 <Text code>competitor_snapshots</Text> 类型的
              CSV（竞品每日价格 / 评论数 / 评分），再回到竞品清单把每个目标确认到具体自家 SKU。
              未确认的目标算不出指标——机器不猜"这个 ASIN 对应我们哪个 SKU"。
            </span>
          }
        />
      </Card>
    );
  }

  const allVacant = Boolean(metrics) && metrics!.metrics.every((item) => item.reason === "not-computed");

  const metricCard = (item: MetricItem) => {
    const value = item.value || {};
    let body: ReactNode = null;
    if (item.status !== "ok") {
      // 不渲染 0：算不出来和真实值为零在业务上是两件事
      const sample = Number(value.sample_days ?? 0);
      const required = Number(value.required_days ?? 7);
      body = (
        <Text type="warning" style={{ fontSize: 12 }}>
          {item.reason === "not-computed"
            ? "尚未计算：点上方「计算指标」"
            : `样本不足：需 ≥${required} 天，当前 ${sample} 天`}
          {value.reason && item.reason !== "not-computed" ? `（${text(value.reason)}）` : ""}
        </Text>
      );
    } else if (item.key === "price_band") {
      body = (
        <Descriptions column={1} size="small" colon={false}>
          <Descriptions.Item label="P50">{text(value.p50)}</Descriptions.Item>
          <Descriptions.Item label="P25–P75">
            {text(value.p25)} – {text(value.p75)}
          </Descriptions.Item>
          <Descriptions.Item label="样本">{text(value.sample_days)} 天</Descriptions.Item>
        </Descriptions>
      );
    } else if (item.key === "price_change_rate") {
      body = (
        <Descriptions column={1} size="small" colon={false}>
          <Descriptions.Item label="变价次数">{text(value.changes)}</Descriptions.Item>
          <Descriptions.Item label="占间隔">{ratio(value.rate)}</Descriptions.Item>
          <Descriptions.Item label="可观测间隔">{text(value.intervals)} 段</Descriptions.Item>
        </Descriptions>
      );
    } else if (item.key === "review_velocity") {
      body = (
        <Descriptions column={1} size="small" colon={false}>
          <Descriptions.Item label="日均">{text(value.per_day)} 条</Descriptions.Item>
          <Descriptions.Item label="累计">{text(value.delta)} 条 / {text(value.days)} 天</Descriptions.Item>
        </Descriptions>
      );
    } else if (item.key === "price_gap") {
      const gap = typeof value.gap === "number" ? value.gap : null;
      body = (
        <Descriptions column={1} size="small" colon={false}>
          <Descriptions.Item label="价差">
            <Text strong type={gap !== null && gap > 0 ? "danger" : undefined}>
              {ratio(gap)}
            </Text>
            {gap !== null ? (
              <Tag color={gap > 0 ? "red" : "green"} style={{ marginLeft: 6 }}>
                {gap > 0 ? "自家更高" : "自家更低"}
              </Tag>
            ) : null}
          </Descriptions.Item>
          <Descriptions.Item label="自家 / 竞品">
            {text(value.own_price)} / {text(value.competitor_p50)}
          </Descriptions.Item>
        </Descriptions>
      );
    } else {
      const deductions: { item: string; deduct: number; detail: string }[] = value.deductions || [];
      body = (
        <>
          <Text strong style={{ fontSize: 20 }}>
            {text(value.score)}
          </Text>
          <Text type="secondary"> / 100</Text>
          {deductions.length ? (
            <ul style={{ margin: "6px 0 0", paddingLeft: 16 }}>
              {deductions.map((row) => (
                <li key={row.item}>
                  <Text style={{ fontSize: 12 }}>
                    {row.detail}（−{row.deduct}）
                  </Text>
                </li>
              ))}
            </ul>
          ) : (
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                无扣分项
              </Text>
            </div>
          )}
        </>
      );
    }

    return (
      <Card
        key={item.key}
        size="small"
        style={{ height: "100%" }}
        title={<Space size={4}><span>{METRIC_LABEL[item.key] || item.key}</span></Space>}
        extra={
          item.status === "ok" ? (
            <Button type="link" size="small" style={{ padding: 0 }} onClick={() => openEvidence(METRIC_LABEL[item.key], item.evidence_ids)}>
              证据
            </Button>
          ) : null
        }
      >
        {body}
        {item.status === "ok" && item.reason ? (
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {REASON_TEXT[item.reason] || item.reason}
            </Text>
          </div>
        ) : null}
      </Card>
    );
  };

  return (
    <Card
      size="small"
      style={{ marginTop: 12 }}
      title={
        <Space wrap>
          <LineChartOutlined />
          <span>竞品对标</span>
          <Tag color="blue">只读</Tag>
          {metrics?.data_quality === "suspect" ? <Tag color="orange">数据可疑</Tag> : null}
          {payload?.stats?.verified_ratio !== undefined ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {`有据结论 ${Math.round(Number(payload.stats.verified_ratio) * 100)}%`}
            </Text>
          ) : null}
        </Space>
      }
      extra={
        <Space wrap>
          {targetSelect}
          <Select size="small" style={{ width: 110 }} value={days} onChange={setDays} options={PERIOD_OPTIONS} />
          {canDraft ? (
            <>
              <Button size="small" loading={busy} onClick={refreshMetrics}>
                计算指标
              </Button>
              <Button size="small" type="primary" loading={busy} onClick={generate}>
                生成报告
              </Button>
            </>
          ) : null}
        </Space>
      }
      loading={targets.loading || metricsLoading}
    >
      {end ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          窗口 {start} ~ {end}（终点取最新采样日，不按浏览器当天算）· 竞品 {target?.target_code} ·
          快照 {target?.snapshot_days} 天
        </Text>
      ) : null}

      {target && !end ? (
        <Alert
          style={{ marginTop: 12 }}
          type="warning"
          showIcon
          message="这个竞品还没有任何快照"
          description="去数据导入上传 competitor_snapshots，或用 CSV 补录后再回来。没有采样就没有指标，这里不会显示 0。"
        />
      ) : null}

      {metrics?.data_quality === "suspect" ? (
        <Alert
          style={{ marginTop: 12 }}
          type="warning"
          showIcon
          message="录入数据有疑点，结论请先核对原始页面"
          description={
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {metrics.data_warnings.map((warn) => (
                <li key={warn.code + warn.evidence_ids.join("")}>
                  <Text style={{ fontSize: 12 }}>{warn.message}</Text>
                  <Button
                    type="link"
                    size="small"
                    onClick={() => openEvidence(warn.code, warn.evidence_ids)}
                  >
                    看这两天
                  </Button>
                </li>
              ))}
            </ul>
          }
        />
      ) : null}

      {allVacant ? (
        <Alert
          style={{ marginTop: 12 }}
          type="info"
          showIcon
          message="这个周期还没算过指标"
          description={canDraft ? "点右上「计算指标」：同周期重算会原地覆盖，不产生新版本。" : "需要 competitor:draft（运营专员）才能计算。"}
        />
      ) : null}

      {metrics ? (
        <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
          {metrics.metrics.map((item) => (
            <Col key={item.key} xs={24} sm={12} lg={8} xl={8}>
              {metricCard(item)}
            </Col>
          ))}
        </Row>
      ) : null}

      {payload ? (
        <Card
          size="small"
          style={{ marginTop: 12 }}
          title={<Space size={6}><span>结论</span><Tag>{payload.claims.length} 条</Tag></Space>}
          extra={
            reports.data?.items.length ? (
              <Space>
                <Select
                  size="small"
                  style={{ minWidth: 260 }}
                  value={reportId}
                  onChange={setReportId}
                  options={(reports.data?.items || []).map((item) => ({
                    value: item.report_id,
                    label: `v${item.version} · ${item.generated_at.slice(0, 16).replace("T", " ")} · ${item.period.start}~${item.period.end} · 有据 ${item.claims ?? 0} 条`,
                  }))}
                />
                {reports.data && reports.data.total > reports.data.items.length ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    共 {reports.data.total} 版，显示最近 {reports.data.items.length} 版
                  </Text>
                ) : null}
              </Space>
            ) : null
          }
        >
          {payload.claims.length ? (
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              {payload.claims.map((claim) => (
                <div key={claim.text} style={{ display: "flex", gap: 8, alignItems: "flex-start" }}>
                  <Tag color={claim.confidence === "verified" ? "green" : "orange"} style={{ marginTop: 2 }}>
                    {claim.confidence === "verified" ? "有据" : "推断"}
                  </Tag>
                  <div style={{ flex: 1 }}>
                    <Text>{claim.text}</Text>
                    {claim.blocked_reason ? (
                      <div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          降级原因：{claim.blocked_reason}
                        </Text>
                      </div>
                    ) : null}
                  </div>
                  <Button type="link" size="small" onClick={() => openEvidence(claim.text, claim.evidence_ids)}>
                    证据
                  </Button>
                </div>
              ))}
            </Space>
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这一版没有产出结论（指标都不足）" />
          )}

          {payload.actions.length ? (
            <>
              <Text type="secondary" style={{ fontSize: 12 }}>
                建议（只是文案，改价仍走调价申请单）
              </Text>
              <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                {payload.actions.map((action) => (
                  <li key={action.text}>
                    <Text style={{ fontSize: 12 }}>{action.text}</Text>
                  </li>
                ))}
              </ul>
            </>
          ) : null}
        </Card>
      ) : null}

      <Drawer
        title={evidence ? `证据：${evidence.title}` : "证据"}
        placement="right"
        width={640}
        open={Boolean(evidence)}
        onClose={() => setEvidence(null)}
      >
        <Table<SnapshotItem>
          rowKey="id"
          size="small"
          pagination={false}
          dataSource={snapshots}
          columns={[
            { title: "采样日", dataIndex: "capture_date", width: 110 },
            {
              title: "价格",
              dataIndex: "price",
              width: 100,
              align: "right" as const,
              // 后端金额是 Numeric(18,4)，直接渲染会得到 "41.8400"；
              // 证据抽屉是给人核对的，按分显示就够，多出来的零只会让人怀疑精度。
              render: (value: string, row) => `${Number(value).toFixed(2)} ${row.currency}`,
            },
            { title: "评论数", dataIndex: "review_count", width: 90, align: "right" as const },
            { title: "评分", dataIndex: "rating", width: 70, align: "right" as const },
            { title: "BSR", dataIndex: "bsr", width: 80, align: "right" as const },
            {
              title: "状态",
              width: 90,
              render: (_: unknown, row) => (row.superseded_at ? <Tag color="default">已作废</Tag> : <Tag color="green">有效</Tag>),
            },
          ]}
        />
        <Text type="secondary" style={{ fontSize: 12 }}>
          作废的快照仍会出现在这里（带作废标记）：它确实被观测过，只是不再参与指标计算。
        </Text>
      </Drawer>
    </Card>
  );
}
