import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  InputNumber,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { api, runAgent, type AgentOutput, type Envelope, type Evidence } from "../api/client";
import { AgentOutputView, PageTitle } from "../components/AgentOutput";
import { useRevision } from "../components/useRevision";
import { ErrorState } from "../components/StateViews";
import { JsonBlock, KpiCard } from "../components/ui";

const { Text } = Typography;

const CASE_STATUS: Record<string, { color: string; text: string }> = {
  open: { color: "red", text: "待复核" },
  reviewing: { color: "orange", text: "复核中" },
  closed: { color: "green", text: "已闭环" },
};

/** 差异单行。列表常驻，所以字段按"读一张单"的顺序排：谁、在哪、差多少、差多久。 */
type CaseRow = {
  case_id: string;
  case_no: string;
  sku: string;
  warehouse_code: string;
  book_qty: number;
  actual_qty: number;
  diff_qty: number;
  /** 接口把金额包成 {amount, currency}，不是裸字符串 */
  diff_amount: { amount: string; currency: string };
  duration_days: number;
  status: string;
  detected_at: string;
  source: string;
};

export default function P3Discrepancy() {
  const [cases, setCases] = useState<CaseRow[]>([]);
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [skus, setSkus] = useState<string[]>([]);
  const [sku, setSku] = useState("SKU-A");
  const [warehouse, setWarehouse] = useState("WH-A");
  const [windowDays, setWindowDays] = useState(7);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<Envelope<AgentOutput> | null>(null);
  const revision = useRevision(result, setResult);
  const [timeline, setTimeline] = useState<any[] | null>(null);

  const loadCases = () => {
    api
      .get<CaseRow[]>("/discrepancies")
      .then((res) => setCases(res.data))
      .catch(() => undefined);
    // SKU 下拉从实时库存扫描结果里取，不再硬编码 SKU-A/SKU-B：
    // 数据集扩到 8 个 SKU 后，硬编码会让新增 SKU 在差异页选不到。
    api
      .get<{ items: { sku: string }[] }>("/replenishment/risks")
      .then((res) => setSkus([...new Set(res.data.items.map((item) => item.sku))].sort()))
      .catch(() => undefined);
  };

  useEffect(loadCases, []);

  const [runError, setRunError] = useState<unknown | null>(null);

  const run = async () => {
    setLoading(true);
    setRunError(null);
    try {
      const res = await runAgent("discrepancy", { sku, warehouse_code: warehouse, window_days: windowDays });
      setResult(res);
      loadCases();
      message.success("差异诊断完成：只给差异与假设，不给结论性定性");
    } catch (error: any) {
      setRunError(error);
      message.error(`${error.code || ""} ${error.message}`);
    } finally {
      setLoading(false);
    }
  };

  const extra = result?.data.extra || {};

  // 汇总只算未闭环的单：已闭环的差异已经不是"待处理的钱"，
  // 混进合计会让人以为账面还有缺口。
  const stats = useMemo(() => {
    const open = cases.filter((row) => row.status !== "closed");
    return {
      openCount: open.length,
      closedCount: cases.length - open.length,
      diffQty: open.reduce((sum, row) => sum + Math.abs(row.diff_qty || 0), 0),
      diffAmount: open.reduce((sum, row) => sum + Number(row.diff_amount?.amount || 0), 0),
      longest: open.reduce((max, row) => Math.max(max, row.duration_days || 0), 0),
    };
  }, [cases]);

  const rows = useMemo(
    () => (statusFilter === "all" ? cases : cases.filter((row) => row.status === statusFilter)),
    [cases, statusFilter],
  );

  return (
    <div>
      <PageTitle
        title="P3 账实差异排查（A2）"
        desc="差异未复核前只能称差异。系统只给出归因假设与反证条件，调账走审批，任何情况下不由 Agent 直接改账。"
      />

      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap size={10}>
          <span>SKU</span>
          <Select
            style={{ width: 120 }}
            value={sku}
            onChange={setSku}
            options={(skus.length ? skus : ["SKU-A", "SKU-B"]).map((item) => ({ value: item, label: item }))}
          />
          <span>仓库</span>
          <Select
            style={{ width: 100 }}
            value={warehouse}
            onChange={setWarehouse}
            options={[
              { value: "WH-A", label: "WH-A" },
              { value: "WH-B", label: "WH-B" },
            ]}
          />
          <span>排查窗口</span>
          <InputNumber min={1} max={30} value={windowDays} onChange={(value) => setWindowDays(Number(value || 7))} />
          <Button type="primary" loading={loading} onClick={run}>
            运行 A2
          </Button>
          <Button onClick={loadCases}>刷新差异单</Button>
        </Space>
      </Card>

      {runError ? <ErrorState error={runError} onRetry={run} /> : null}

      {/* 汇总与差异单列表常驻：一进页面先知道「现在有几张单、差多少钱、最久压了多久」。
          原先这两块都包在 `result ? …` 里——没点过「运行 A2」就看不到任何差异单，
          首屏只剩一条提示，等于这页没有内容。排查是动作，列表是现状，两者不该互相绑定。 */}
      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard
            title="未闭环差异单"
            value={stats.openCount}
            suffix="张"
            tone={stats.openCount ? "warn" : "normal"}
            hint={`另有 ${stats.closedCount} 张已闭环`}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="未闭环差异件数"
            value={stats.diffQty}
            suffix="件"
            tone={stats.diffQty ? "danger" : "normal"}
            hint="盘盈盘亏都算，取绝对值"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="涉及金额"
            value={stats.diffAmount.toLocaleString("en-US", { maximumFractionDigits: 0 })}
            suffix="USD"
            tone={stats.diffAmount ? "warn" : "normal"}
            hint="按批次单位成本折算"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="最久未闭环"
            value={stats.longest}
            suffix="天"
            tone={stats.longest > 7 ? "danger" : "normal"}
            hint="超过 7 天应当升级处理"
          />
        </Col>
      </Row>

      <Card
        size="small"
        title="差异单"
        extra={
          <Space size={8}>
            <Select
              size="small"
              style={{ width: 132 }}
              value={statusFilter}
              onChange={setStatusFilter}
              options={[
                { value: "all", label: `全部（${cases.length}）` },
                { value: "open", label: "待复核" },
                { value: "reviewing", label: "复核中" },
                { value: "closed", label: "已闭环" },
              ]}
            />
            <Button size="small" onClick={loadCases}>
              刷新
            </Button>
          </Space>
        }
        styles={{ body: { padding: 0 } }}
      >
        <Table<CaseRow>
          size="small"
          rowKey={(row) => row.case_id}
          dataSource={rows}
          pagination={false}
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={
                  <span>
                    当前快照下没有差异单：账实一致，或还没有跑过排查。
                    <br />
                    点上方「运行 A2」可以按 SKU + 仓库主动核对一次。
                  </span>
                }
              />
            ),
          }}
          columns={[
            { title: "差异单", dataIndex: "case_no", width: 150, className: "mono" },
            { title: "SKU", dataIndex: "sku", width: 84, className: "mono" },
            { title: "仓", dataIndex: "warehouse_code", width: 64 },
            {
              title: "账面",
              dataIndex: "book_qty",
              width: 72,
              align: "right",
              className: "money-cell",
              render: (value: number) => value?.toLocaleString("en-US"),
            },
            {
              title: "实盘",
              dataIndex: "actual_qty",
              width: 72,
              align: "right",
              className: "money-cell",
              render: (value: number) => value?.toLocaleString("en-US"),
            },
            {
              title: "差异",
              dataIndex: "diff_qty",
              width: 76,
              align: "right",
              className: "money-cell",
              sorter: (a, b) => Math.abs(b.diff_qty) - Math.abs(a.diff_qty),
              render: (value: number) =>
                value === 0 ? (
                  <Text type="secondary">0</Text>
                ) : (
                  // 短缺用红、盘盈用蓝：差异不是涨跌，红绿二元会让人误读成行情
                  <Text style={{ color: value < 0 ? "#cf1322" : "#1f5fbf" }}>
                    {value > 0 ? `+${value}` : value}
                  </Text>
                ),
            },
            {
              title: "金额",
              dataIndex: "diff_amount",
              width: 96,
              align: "right",
              className: "money-cell",
              render: (value: CaseRow["diff_amount"]) =>
                `${Number(value?.amount || 0).toLocaleString("en-US", { maximumFractionDigits: 0 })} ${
                  value?.currency || ""
                }`,
            },
            {
              title: "已持续",
              dataIndex: "duration_days",
              width: 82,
              align: "right",
              sorter: (a, b) => b.duration_days - a.duration_days,
              render: (value: number) =>
                value > 7 ? <Text type="danger">{value} 天</Text> : <span>{value} 天</span>,
            },
            {
              title: "状态",
              dataIndex: "status",
              width: 88,
              render: (value: string) => {
                const item = CASE_STATUS[value] || { color: "default", text: value };
                return (
                  <Tag bordered={false} color={item.color}>
                    {item.text}
                  </Tag>
                );
              },
            },
            {
              title: "检测时间",
              dataIndex: "detected_at",
              width: 108,
              render: (value: string) => (value ? value.slice(0, 10) : "—"),
            },
            {
              title: "时间线",
              width: 70,
              render: (_: unknown, row: CaseRow) => (
                <a
                  onClick={() =>
                    api
                      .get<any[]>(`/discrepancies/${row.case_id}/timeline`)
                      .then((res) => setTimeline(res.data))
                      .catch((error) => message.error(error.message))
                  }
                >
                  查看
                </a>
              ),
            },
          ]}
        />
        {timeline ? (
          <div style={{ padding: 12 }}>
            <Descriptions size="small" column={1} title="处理时间线">
              {timeline.map((item: any, index: number) => (
                <Descriptions.Item key={index} label={item.at || item.time || `#${index + 1}`}>
                  {item.event || item.note || JSON.stringify(item)}
                </Descriptions.Item>
              ))}
            </Descriptions>
          </div>
        ) : null}
      </Card>

      {result ? (
        <>
          <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
            <Col xs={12} md={5}>
              <KpiCard title="本次账面" value={extra.book_qty} suffix="件" />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard title="本次实盘" value={extra.actual_qty} suffix="件" />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard
                title="本次差异"
                value={extra.diff_qty}
                suffix="件"
                tone={extra.diff_qty ? "danger" : "normal"}
                hint="未复核，不定性"
              />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard title="差异金额" value={extra.diff_amount} suffix="USD" tone="warn" />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard title="账实可信度" value={extra.trust_score} tone={extra.trust_score < 0.8 ? "danger" : "normal"} />
            </Col>
          </Row>

          <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
            <Col xs={24} lg={10}>
              <Card size="small" title="口径说明（为什么账面 120 与快照可售 100 不同）">
                <JsonBlock value={extra.calibers} maxHeight={200} />
              </Card>
            </Col>
            <Col xs={24} lg={14}>
              <Card size="small" title="归因假设（只给假设与反证条件，不给结论）">
                <AgentOutputView
                  output={result.data}
                  runId={revision.canRevise ? result.meta.run_id : null}
                  onRevise={revision.canRevise ? revision.openRevision : undefined}
                  onEvidence={(row: Evidence) => {
                    api
                      .get<any>(`/evidence/${encodeURIComponent(row.id || row.source_pk)}`)
                      .then((res) => message.info(`${res.data.source.table} 行已反查到，见控制台`))
                      .catch((error) => message.error(error.message));
                  }}
                />
              </Card>
            </Col>
          </Row>
        </>
      ) : (
        <Alert
          style={{ marginTop: 12 }}
          type="info"
          showIcon
          message="点「运行 A2」：会用盘点事件 + 6 类候选假设（预留未释放 / 收货少记 / 扫码缺失 / 跨系统回执缺失 / 重复扣减 / 移库未同步）打分排序"
          description="运行只产生差异与假设，不会改账；调账要走审批。"
        />
      )}

      {revision.revisionPanel}
    </div>
  );
}
