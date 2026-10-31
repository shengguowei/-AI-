import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Input,
  Modal,
  Row,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, LevelTag } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text } = Typography;

/**
 * 物流部工作台：在途批次、ETA 风险、入仓及时率。
 *
 * 在途没有独立的表：它就是"采购单里已发未到的那部分"，载体是
 * `inbound_order_line`。另建一张 shipment 表会立刻出现两张表谁是真值的问题。
 *
 * 这里唯一能写的是 ETA。改它必须填原因，因为它同时是补货推演的输入——
 * 被人随手改掉而没人知道，补货建议会连续几天给出错误结论。
 */

type Shipment = {
  line_id: string;
  po_no: string;
  sku: string;
  warehouse_code: string;
  supplier: { code: string | null; name: string | null };
  mode: string;
  mode_label: string;
  status: string;
  order_status: string;
  qty_ordered: number;
  qty_shipped: number;
  qty_received: number;
  qty_open: number;
  etd: string;
  eta: string | null;
  expected_sellable_date: string | null;
  transit_days: number;
  delay_days: number;
  long_transit: boolean;
  covers_gap: boolean;
  gap_date: string | null;
  coverage_days: number | null;
  level: string | null;
};

type EtaRisk = {
  sku: string;
  warehouse_code: string;
  level: string;
  available_qty: number;
  daily_qty: number;
  coverage_days: number | null;
  gap_date: string | null;
  gap_qty: number;
  first_eta: string | null;
  inbound_qty: number;
  arrivals: { po_no: string; eta: string | null; qty_open: number }[];
  verdict: string;
};

type Performance = {
  supplier_code: string;
  supplier_name: string;
  total: number;
  delayed: number;
  received: number;
  qty_open: number;
  on_time_rate: number;
};

const VERDICT: Record<string, { label: string; color: string; hint: string }> = {
  covers: { label: "能接上", color: "green", hint: "首班到货早于缺口日" },
  too_late: { label: "赶不上", color: "red", hint: "到货晚于缺口日，需要调拨或空运" },
  no_inbound: { label: "无在途", color: "orange", hint: "没有任何采购在途，必须立刻下单" },
  no_gap: { label: "无缺口", color: "default", hint: "推演期内不断货" },
};

export default function P16Logistics() {
  const { has } = useAuth();
  const canTrack = has("logistics:track");
  const { data, error, loading, reload } = useAsync(async () => {
    const [shipments, risk, perf] = await Promise.all([
      api.get<{
        items: Shipment[];
        summary: { line_count: number; in_transit_qty: number; delayed_count: number; max_delay_days: number; cannot_cover_gap: number };
      }>("/logistics/shipments"),
      api.get<{ items: EtaRisk[]; summary: { too_late: number; no_inbound: number; covers: number } }>("/logistics/eta-risk"),
      api.get<{ items: Performance[]; by_mode: Record<string, { lines: number; qty_open: number }> }>(
        "/logistics/inbound-performance",
      ),
    ]);
    return { shipments: shipments.data, risk: risk.data, perf: perf.data };
  }, []);

  const [target, setTarget] = useState<Shipment | null>(null);
  const [eta, setEta] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  const openEta = (row: Shipment) => {
    setTarget(row);
    setEta(row.eta);
    setReason("");
  };

  const saveEta = async () => {
    if (!target || !eta) return;
    if (reason.trim().length < 3) {
      message.warning("请填写变更原因（至少 3 个字）");
      return;
    }
    setBusy(true);
    try {
      await api.post(`/logistics/shipments/${target.line_id}/eta`, {
        expected_arrival_date: eta,
        reason: reason.trim(),
      });
      message.success("ETA 已更新并记入审计");
      setTarget(null);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "更新失败");
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <LoadingState tip="正在汇总在途…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { shipments, risk, perf } = data;

  return (
    <div>
      <PageTitle
        title="在途与入仓时效"
        desc="在途 = 采购单里已发未到的那部分，不另建表。每一批都回答一个问题：它到得了缺口日之前吗？答不上来的，标红。"
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="在途批次" value={shipments.summary.line_count} suffix="批" hint={`合计 ${shipments.summary.in_transit_qty} 件`} />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="已延误"
            value={shipments.summary.delayed_count}
            suffix="批"
            tone={shipments.summary.delayed_count ? "danger" : "normal"}
            hint={`最长延误 ${shipments.summary.max_delay_days} 天`}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="赶不上缺口"
            value={risk.summary.too_late}
            suffix="项"
            tone={risk.summary.too_late ? "danger" : "normal"}
            hint="到货晚于首次缺口日"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="无在途且将断货"
            value={risk.summary.no_inbound}
            suffix="项"
            tone={risk.summary.no_inbound ? "danger" : "normal"}
            hint="必须立刻下单或调拨"
          />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          defaultActiveKey="shipments"
          items={[
            {
              key: "shipments",
              label: `在途批次（${shipments.items.length}）`,
              children: (
                <Table<Shipment>
                  size="small"
                  rowKey="line_id"
                  dataSource={shipments.items}
                  pagination={{ pageSize: 12, size: "small" }}
                  scroll={{ x: 1180 }}
                  locale={{ emptyText: "当前没有在途批次" }}
                  columns={[
                    { title: "等级", dataIndex: "level", width: 74, render: (value: string | null) => (value ? <LevelTag level={value} /> : "—") },
                    { title: "采购单", dataIndex: "po_no", width: 138, className: "mono" },
                    { title: "SKU", dataIndex: "sku", width: 92, className: "mono" },
                    { title: "仓", dataIndex: "warehouse_code", width: 64 },
                    {
                      title: "运输",
                      dataIndex: "mode_label",
                      width: 96,
                      render: (value: string) => <Tag bordered={false}>{value}</Tag>,
                    },
                    { title: "已发", dataIndex: "qty_shipped", width: 78, align: "right" },
                    { title: "未到", dataIndex: "qty_open", width: 78, align: "right" },
                    { title: "ETD", dataIndex: "etd", width: 104 },
                    {
                      title: "ETA",
                      dataIndex: "eta",
                      width: 150,
                      render: (value: string | null, row) => (
                        <Space size={4}>
                          <span>{value || "—"}</span>
                          {row.delay_days > 0 ? <Tag color="red">延 {row.delay_days} 天</Tag> : null}
                          {row.long_transit ? <Tag color="orange">长尾</Tag> : null}
                        </Space>
                      ),
                    },
                    {
                      title: "缺口日",
                      dataIndex: "gap_date",
                      width: 104,
                      render: (value: string | null) => value || "—",
                    },
                    {
                      title: "能否接上",
                      width: 100,
                      render: (_: unknown, row) =>
                        row.covers_gap ? <Tag color="green">能</Tag> : <Tag color="red">赶不上</Tag>,
                    },
                    {
                      title: "操作",
                      width: 96,
                      fixed: "right",
                      render: (_: unknown, row) =>
                        canTrack && row.status !== "received" ? (
                          <Button size="small" type="link" onClick={() => openEta(row)}>
                            改 ETA
                          </Button>
                        ) : (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            —
                          </Text>
                        ),
                    },
                  ]}
                />
              ),
            },
            {
              key: "risk",
              label: "ETA 风险",
              children: (
                <Table<EtaRisk>
                  size="small"
                  rowKey={(row) => `${row.sku}-${row.warehouse_code}`}
                  dataSource={risk.items}
                  pagination={{ pageSize: 12, size: "small" }}
                  scroll={{ x: 980 }}
                  expandable={{
                    expandedRowRender: (row) =>
                      row.arrivals.length ? (
                        <Table
                          size="small"
                          rowKey="po_no"
                          dataSource={row.arrivals}
                          pagination={false}
                          columns={[
                            { title: "采购单", dataIndex: "po_no", width: 160, className: "mono" },
                            { title: "可售日", dataIndex: "eta", width: 120 },
                            { title: "未到件数", dataIndex: "qty_open", width: 110, align: "right" },
                            {
                              title: "对缺口",
                              render: (_: unknown, item) =>
                                row.gap_date && item.eta ? (
                                  item.eta <= row.gap_date ? (
                                    <Tag color="green">赶得上</Tag>
                                  ) : (
                                    <Tag color="red">晚于缺口</Tag>
                                  )
                                ) : (
                                  "—"
                                ),
                            },
                          ]}
                        />
                      ) : (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          没有任何在途，只能靠调拨或立刻下单
                        </Text>
                      ),
                  }}
                  columns={[
                    { title: "等级", dataIndex: "level", width: 74, render: (value: string) => <LevelTag level={value} /> },
                    { title: "SKU", dataIndex: "sku", width: 96, className: "mono" },
                    { title: "仓", dataIndex: "warehouse_code", width: 66 },
                    { title: "可用", dataIndex: "available_qty", width: 82, align: "right" },
                    {
                      title: "覆盖",
                      dataIndex: "coverage_days",
                      width: 84,
                      align: "right",
                      render: (value: number | null) => (value === null ? "—" : `${value.toFixed(1)} 天`),
                    },
                    { title: "缺口日", dataIndex: "gap_date", width: 104, render: (value: string | null) => value || "—" },
                    { title: "首班到货", dataIndex: "first_eta", width: 110, render: (value: string | null) => value || "—" },
                    { title: "在途件数", dataIndex: "inbound_qty", width: 96, align: "right" },
                    {
                      title: "结论",
                      dataIndex: "verdict",
                      width: 116,
                      render: (value: string) => {
                        const meta = VERDICT[value] || VERDICT.no_gap;
                        return (
                          <Tag color={meta.color}>
                            {meta.label}
                          </Tag>
                        );
                      },
                    },
                  ]}
                />
              ),
            },
            {
              key: "perf",
              label: "入仓及时率",
              children: (
                <Row gutter={[12, 12]}>
                  <Col xs={24} lg={15}>
                    <Table<Performance>
                      size="small"
                      rowKey="supplier_code"
                      dataSource={perf.items}
                      pagination={false}
                      locale={{ emptyText: "没有入仓记录" }}
                      columns={[
                        { title: "供应商", dataIndex: "supplier_name" },
                        { title: "编码", dataIndex: "supplier_code", width: 100, className: "mono" },
                        { title: "总批数", dataIndex: "total", width: 84, align: "right" },
                        { title: "已收货", dataIndex: "received", width: 84, align: "right" },
                        {
                          title: "延误",
                          dataIndex: "delayed",
                          width: 80,
                          align: "right",
                          render: (value: number) => <Tag color={value ? "red" : "default"} bordered={false}>{value}</Tag>,
                        },
                        {
                          title: "及时率",
                          dataIndex: "on_time_rate",
                          width: 96,
                          align: "right",
                          render: (value: number) => (
                            <Tag color={value < 0.8 ? "red" : value < 0.95 ? "orange" : "green"} bordered={false}>
                              {(value * 100).toFixed(0)}%
                            </Tag>
                          ),
                        },
                        { title: "在途未到", dataIndex: "qty_open", width: 100, align: "right" },
                      ]}
                    />
                  </Col>
                  <Col xs={24} lg={9}>
                    <Card size="small" title="按运输方式" type="inner">
                      <Table
                        size="small"
                        rowKey="mode"
                        dataSource={Object.entries(perf.by_mode).map(([mode, value]) => ({ mode, ...value }))}
                        pagination={false}
                        columns={[
                          { title: "方式", dataIndex: "mode" },
                          { title: "批数", dataIndex: "lines", width: 70, align: "right" },
                          { title: "未到件数", dataIndex: "qty_open", width: 100, align: "right" },
                        ]}
                      />
                    </Card>
                  </Col>
                </Row>
              ),
            },
          ]}
        />
      </Card>

      <Alert
        type="info"
        showIcon
        style={{ marginTop: 12 }}
        message="「在途 500 件」不等于「这次断货有救」"
        description="采购单显示在途，但到货日晚于缺口日时，这批货救不了这一次断货。所以每一批都单独判断能否接上，而不是把所有在途加总成一句「已在补货」。"
      />

      <Modal
        open={!!target}
        title={target ? `变更预计到货 · ${target.po_no} / ${target.sku}` : ""}
        onCancel={() => setTarget(null)}
        onOk={saveEta}
        confirmLoading={busy}
        okText="保存并留痕"
        width={520}
      >
        {target ? (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                当前 ETA
              </Text>
              <div>
                {target.eta || "—"} · 缺口日 {target.gap_date || "—"} · {target.covers_gap ? "当前能接上" : "当前赶不上"}
              </div>
            </div>
            <div>
              <div style={{ marginBottom: 4 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  新的预计到货日
                </Text>
              </div>
              <DatePicker value={eta ? dayjs(eta) : null} onChange={(value) => setEta(value ? value.format("YYYY-MM-DD") : null)} />
            </div>
            <div>
              <div style={{ marginBottom: 4 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  变更原因（写入审计，必填）
                </Text>
              </div>
              <Input.TextArea
                rows={2}
                value={reason}
                onChange={(event) => setReason(event.target.value)}
                placeholder="例：船公司甩柜，改配下周一班次"
              />
            </div>
            <Alert
              type="warning"
              showIcon
              message="ETA 是补货推演的输入"
              description="改完后，下一次补货建议会用新日期重算覆盖天数。所以这次变更必须能被追溯。"
            />
          </Space>
        ) : null}
      </Modal>
    </div>
  );
}
