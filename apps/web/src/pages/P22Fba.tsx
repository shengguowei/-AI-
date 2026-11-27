import { useMemo, useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  DatePicker,
  Descriptions,
  Drawer,
  Empty,
  Input,
  InputNumber,
  Modal,
  Progress,
  Row,
  Segmented,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Timeline,
  Tooltip,
  Typography,
  message,
} from "antd";
import { PlusOutlined, ReloadOutlined, SyncOutlined } from "@ant-design/icons";
import dayjs, { type Dayjs } from "dayjs";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text } = Typography;

/**
 * FBA 板块：货发到海外亚马逊运营中心，但整套管理留在国内平台。
 *
 * 这一页要回答的是国内团队每天真正会问的四个问题：
 * ① 发出去的那些货现在到哪了、平台认了多少（不是"我发了多少"）；
 * ② 少的那些件，索赔还来得及吗（亚马逊不会提醒，只有我们自己的倒计时会说）；
 * ③ FBA 仓里还有多少能卖、有多少已经压了 300 天开始收长期仓储费；
 * ④ 页面上的数字，是哪天从卖家后台看回来的（数据不可信时，结论再好也没用）。
 *
 * 因此四个页签不是"四个功能"，而是同一条链的四段：货件 → 差异 → 库存 → 数据来源。
 */

const STATUS_COLOR: Record<string, string> = {
  draft: "default",
  packed: "blue",
  booked: "geekblue",
  in_transit: "orange",
  customs: "purple",
  received: "cyan",
  closed: "green",
  cancelled: "default",
};

const CLAIM_COLOR: Record<string, string> = {
  open: "orange",
  submitted: "blue",
  accepted: "green",
  rejected: "red",
  expired: "default",
};

type Shipment = {
  shipment_id: string;
  shipment_no: string;
  platform_shipment_id: string | null;
  store_name: string;
  marketplace: string;
  fulfillment_center: string;
  destination_country: string;
  status: string;
  status_label: string;
  mode: string;
  mode_label: string;
  transport: {
    forwarder: string | null;
    tracking_no: string | null;
    container_no: string | null;
    etd: string | null;
    eta: string | null;
    atd: string | null;
    ata: string | null;
    weight_kg: number;
    volume_cbm: number;
  };
  sku_count: number;
  box_count: number;
  qty_shipped: number;
  qty_received: number;
  qty_diff: number;
  qty_damaged: number;
  claim_count: number;
  claim_qty: number;
  etd: string | null;
  eta: string | null;
  ata: string | null;
  overdue_days: number;
  cost: {
    first_leg_usd: number;
    duty_usd: number;
    inbound_config_fee_usd: number;
    total_usd: number;
  };
  handlers: {
    created_by: string | null;
    shipped_by: string | null;
    received_by: string | null;
    closed_by: string | null;
  };
  source: string;
  source_label: string;
  last_synced_at: string | null;
  sync_age_days: number | null;
  sync_stale: boolean;
  note: string | null;
};

type ShipmentLine = {
  line_id: string;
  sku: string;
  asin: string | null;
  msku: string | null;
  product_title: string | null;
  qty_planned: number;
  qty_shipped: number;
  qty_received: number;
  qty_diff: number;
  box_count: number;
  note: string | null;
};

type Claim = {
  claim_id: string;
  claim_no: string;
  shipment_id: string;
  shipment_no: string;
  platform_shipment_id: string | null;
  sku: string;
  claim_type: string;
  claim_type_label: string;
  qty_short: number;
  qty_damaged: number;
  qty_total: number;
  status: string;
  status_label: string;
  window_days: number;
  window_end: string;
  days_left: number;
  urgent: boolean;
  overdue: boolean;
  submitted_at: string | null;
  resolved_at: string | null;
  amount_usd: number;
  evidence: string[];
  note: string | null;
};

type NextAction = { target: string; label: string; allowed: boolean; blockers: string[] };

type ShipmentDetail = Shipment & {
  lines: ShipmentLine[];
  claims: Claim[];
  next_actions: NextAction[];
  timeline: { key: string; at: string; actor: string; label: string; note: string }[];
  cancel_reason: string | null;
};

type InventoryRow = {
  sku: string;
  title: string | null;
  marketplace: string;
  fulfillment_center: string;
  snapshot_date: string;
  snapshot_age_days: number;
  snapshot_stale: boolean;
  available_qty: number;
  reserved_qty: number;
  inbound_qty: number;
  unfulfillable_qty: number;
  total_qty: number;
  age: { d0_90: number; d91_180: number; d181_270: number; d271_365: number; d365_plus: number };
  aged_qty: number;
  aged_ratio: number;
  slow_mover: boolean;
  storage_fee_usd: number;
  long_term_storage_fee_usd: number;
  source: string;
  source_label: string;
  synced_at: string;
};

type Overview = {
  shipments: {
    total: number;
    in_transit: number;
    in_transit_qty: number;
    overdue: number;
    received_pending_close: number;
    stale_sync: number;
  };
  claims: { open: number; open_qty: number; urgent: number; expired: number; accepted_amount_usd: number };
  inventory: {
    available_qty: number;
    inbound_qty: number;
    aged_qty: number;
    aged_ratio: number;
    slow_mover_skus: number;
    storage_fee_usd: number;
    long_term_storage_fee_usd: number;
  };
  freshness: {
    stale_shipments: number;
    inventory_snapshot_date: string | null;
    expired_claims_marked: number;
    stale_days_threshold: number;
  };
};

type SyncStatus = {
  items: {
    key: string;
    label: string;
    source: string;
    source_code: string;
    last_synced_at: string | null;
    age_days: number | null;
    threshold_days: number;
    stale: boolean;
    stale_count: number;
    note: string;
  }[];
  stale_shipments: {
    shipment_no: string;
    status: string;
    status_label: string;
    last_synced_at: string | null;
    age_days: number | null;
  }[];
  rules: string[];
};

type ProductOption = { sku: string; title_cn: string | null };

const money = (value: number) => `$${value.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;

export default function P22Fba() {
  const { has } = useAuth();
  const canManage = has("fba:manage");

  const { data, error, loading, reload } = useAsync(async () => {
    const [overviewRes, shipmentsRes, inventoryRes, claimsRes, syncRes, productRes] = await Promise.all([
      api.get<Overview>("/fba/overview"),
      api.get<{ items: Shipment[]; summary: Record<string, number> }>("/fba/shipments"),
      api.get<{ items: InventoryRow[]; summary: Record<string, number> }>("/fba/inventory"),
      api.get<{ items: Claim[]; summary: Record<string, number | string> }>("/fba/claims"),
      api.get<SyncStatus>("/fba/sync-status"),
      api.get<{ items: ProductOption[] }>("/catalog/products"),
    ]);
    return {
      overview: overviewRes.data,
      shipments: shipmentsRes.data,
      inventory: inventoryRes.data,
      claims: claimsRes.data,
      sync: syncRes.data,
      products: productRes.data.items.filter((item) => item.sku),
    };
  }, []);

  const [statusFilter, setStatusFilter] = useState<string | undefined>();
  const [keyword, setKeyword] = useState("");
  const [busy, setBusy] = useState(false);
  const [detail, setDetail] = useState<ShipmentDetail | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);

  // 推进状态
  const [transitionTarget, setTransitionTarget] = useState<ShipmentDetail | null>(null);
  const [transitionTo, setTransitionTo] = useState<string | undefined>();
  const [transitionExtra, setTransitionExtra] = useState<Record<string, string>>({});
  const [transitionReason, setTransitionReason] = useState("");

  // 登记平台回执
  const [receiptTarget, setReceiptTarget] = useState<ShipmentDetail | null>(null);
  const [receiptRows, setReceiptRows] = useState<Record<string, { received: number; damaged: number }>>({});
  const [receiptPlatformId, setReceiptPlatformId] = useState("");
  const [receiptAta, setReceiptAta] = useState<Dayjs | null>(null);
  const [receiptEvidence, setReceiptEvidence] = useState("");
  const [receiptNote, setReceiptNote] = useState("");

  // 索赔
  const [claimTarget, setClaimTarget] = useState<Claim | null>(null);
  const [claimEvidence, setClaimEvidence] = useState("");
  const [claimNote, setClaimNote] = useState("");
  const [resolveTarget, setResolveTarget] = useState<Claim | null>(null);
  const [resolveResult, setResolveResult] = useState<"accepted" | "rejected">("accepted");
  const [resolveAmount, setResolveAmount] = useState<number>(0);
  const [resolveNote, setResolveNote] = useState("");

  // 新建货件
  const [createOpen, setCreateOpen] = useState(false);
  const [form, setForm] = useState({
    store_name: "US-Flagship",
    marketplace: "US",
    fulfillment_center: "ONT8",
    mode: "sea",
    forwarder: "",
    platform_shipment_id: "",
  });
  const [formEtd, setFormEtd] = useState<Dayjs | null>(null);
  const [formEta, setFormEta] = useState<Dayjs | null>(null);
  const [formLines, setFormLines] = useState<{ sku?: string; qty_planned: number; qty_shipped: number; box_count: number }[]>([
    { qty_planned: 500, qty_shipped: 500, box_count: 10 },
  ]);

  const shipments = data?.shipments.items ?? [];
  const filtered = useMemo(() => {
    const kw = keyword.trim().toUpperCase();
    return shipments.filter((item) => {
      if (statusFilter && item.status !== statusFilter) return false;
      if (!kw) return true;
      return (
        item.shipment_no.toUpperCase().includes(kw) ||
        (item.platform_shipment_id || "").toUpperCase().includes(kw) ||
        item.store_name.toUpperCase().includes(kw)
      );
    });
  }, [shipments, statusFilter, keyword]);

  const openDetail = async (shipmentId: string) => {
    setDetailOpen(true);
    setDetail(null);
    try {
      const res = await api.get<ShipmentDetail>(`/fba/shipments/${shipmentId}`);
      setDetail(res.data);
    } catch (caught: any) {
      message.error(caught.message || "读取货件详情失败");
    }
  };

  const doTransition = async () => {
    if (!transitionTarget || !transitionTo) return;
    setBusy(true);
    try {
      const payload: Record<string, unknown> = { target: transitionTo };
      if (transitionReason.trim()) payload.reason = transitionReason.trim();
      if (transitionExtra.forwarder) payload.forwarder = transitionExtra.forwarder;
      if (transitionExtra.tracking_no) payload.tracking_no = transitionExtra.tracking_no;
      if (transitionExtra.platform_shipment_id) payload.platform_shipment_id = transitionExtra.platform_shipment_id;
      if (transitionExtra.etd) payload.etd = transitionExtra.etd;
      if (transitionExtra.eta) payload.eta = transitionExtra.eta;
      const res = await api.post<{ status_label: string }>(
        `/fba/shipments/${transitionTarget.shipment_id}/transition`,
        payload,
      );
      message.success(`已推进为「${res.data.status_label}」`);
      setTransitionTarget(null);
      setTransitionTo(undefined);
      setTransitionExtra({});
      setTransitionReason("");
      reload();
      if (detailOpen) openDetail(transitionTarget.shipment_id);
      else setDetail(null);
    } catch (caught: any) {
      message.error(caught.message || "推进失败");
    } finally {
      setBusy(false);
    }
  };

  const openReceipt = (shipment: ShipmentDetail) => {
    setReceiptTarget(shipment);
    const rows: Record<string, { received: number; damaged: number }> = {};
    shipment.lines.forEach((line) => {
      rows[line.sku] = { received: line.qty_shipped, damaged: 0 };
    });
    setReceiptRows(rows);
    setReceiptPlatformId(shipment.platform_shipment_id || "");
    setReceiptAta(dayjs());
    setReceiptEvidence("");
    setReceiptNote("");
  };

  const submitReceipt = async () => {
    if (!receiptTarget) return;
    setBusy(true);
    try {
      const res = await api.post<{
        qty_diff: number;
        claims: { claim_no: string; sku: string; qty: number }[];
      }>(`/fba/shipments/${receiptTarget.shipment_id}/sync`, {
        platform_shipment_id: receiptPlatformId || undefined,
        ata: receiptAta ? receiptAta.format("YYYY-MM-DD") : undefined,
        lines: Object.entries(receiptRows).map(([sku, value]) => ({
          sku,
          qty_received: value.received,
          qty_damaged: value.damaged,
        })),
        evidence: receiptEvidence
          .split(/[,，\s]+/)
          .map((item) => item.trim())
          .filter(Boolean),
        note: receiptNote || undefined,
      });
      message.success(
        res.data.claims.length
          ? `已登记回执，差异 ${res.data.qty_diff} 件，开了 ${res.data.claims.length} 张索赔单`
          : "已登记回执，接收数与实发一致",
      );
      setReceiptTarget(null);
      reload();
      if (detailOpen) openDetail(receiptTarget.shipment_id);
    } catch (caught: any) {
      message.error(caught.message || "登记回执失败");
    } finally {
      setBusy(false);
    }
  };

  const submitClaim = async () => {
    if (!claimTarget) return;
    const evidence = claimEvidence
      .split(/[,，\s]+/)
      .map((item) => item.trim())
      .filter(Boolean);
    if (!evidence.length) {
      message.warning("至少要附一项证据：装箱单 / 签收单 / 开箱照片");
      return;
    }
    setBusy(true);
    try {
      await api.post(`/fba/claims/${claimTarget.claim_id}/submit`, { evidence, note: claimNote || undefined });
      message.success(`索赔 ${claimTarget.claim_no} 已提交`);
      setClaimTarget(null);
      setClaimEvidence("");
      setClaimNote("");
      reload();
      if (detail?.shipment_id === claimTarget.shipment_id) openDetail(claimTarget.shipment_id);
    } catch (caught: any) {
      message.error(caught.message || "提交失败");
    } finally {
      setBusy(false);
    }
  };

  const resolveClaim = async () => {
    if (!resolveTarget) return;
    setBusy(true);
    try {
      await api.post(`/fba/claims/${resolveTarget.claim_id}/resolve`, {
        result: resolveResult,
        amount_usd: resolveResult === "accepted" ? resolveAmount : 0,
        note: resolveNote || undefined,
      });
      message.success(`已登记结果：${resolveResult === "accepted" ? "已赔付" : "被驳回"}`);
      setResolveTarget(null);
      setResolveNote("");
      setResolveAmount(0);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "登记结果失败");
    } finally {
      setBusy(false);
    }
  };

  const createShipment = async () => {
    const lines = formLines.filter((line) => line.sku);
    if (!form.store_name.trim() || !form.fulfillment_center.trim()) {
      message.warning("店铺与目的 FC 必填");
      return;
    }
    if (!lines.length) {
      message.warning("至少添加一个 SKU");
      return;
    }
    setBusy(true);
    try {
      const res = await api.post<{ shipment_no: string }>("/fba/shipments", {
        ...form,
        forwarder: form.forwarder || undefined,
        platform_shipment_id: form.platform_shipment_id || undefined,
        etd: formEtd ? formEtd.format("YYYY-MM-DD") : undefined,
        eta: formEta ? formEta.format("YYYY-MM-DD") : undefined,
        lines,
      });
      message.success(`已建货件 ${res.data.shipment_no}（草稿）`);
      setCreateOpen(false);
      setFormLines([{ qty_planned: 500, qty_shipped: 500, box_count: 10 }]);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "新建失败");
    } finally {
      setBusy(false);
    }
  };

  if (loading && !data) return <LoadingState tip="正在读取 FBA 货件与库存…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { overview, inventory, claims, sync, products } = data;
  const productOptions = products.map((item) => ({
    value: item.sku,
    label: `${item.sku} · ${item.title_cn || ""}`,
  }));

  const tabShipments = (
    <>
      <Card
        size="small"
        styles={{ body: { padding: 12 } }}
        style={{ marginBottom: 12 }}
      >
        <Space wrap>
          <Segmented
            value={statusFilter ?? "all"}
            onChange={(value) => setStatusFilter(value === "all" ? undefined : String(value))}
            options={[
              { label: "全部", value: "all" },
              { label: "草稿", value: "draft" },
              { label: "已装箱", value: "packed" },
              { label: "已订舱", value: "booked" },
              { label: "在途", value: "in_transit" },
              { label: "清关中", value: "customs" },
              { label: "已入仓", value: "received" },
              { label: "已完结", value: "closed" },
            ]}
          />
          <Input.Search
            allowClear
            placeholder="货件号 / 平台货件号 / 店铺"
            style={{ width: 260 }}
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
          />
          <Button icon={<ReloadOutlined />} onClick={reload}>
            刷新
          </Button>
          {canManage ? (
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
              新建货件
            </Button>
          ) : null}
        </Space>
      </Card>

      <Table<Shipment>
        size="small"
        rowKey="shipment_id"
        dataSource={filtered}
        pagination={{ pageSize: 15, size: "small", showSizeChanger: false }}
        scroll={{ x: 1760 }}
        locale={{ emptyText: "还没有 FBA 货件：点「新建货件」先把要发的货立起来" }}
        expandable={{
          expandedRowRender: (row) => <ShipmentLines shipmentId={row.shipment_id} />,
          rowExpandable: (row) => row.sku_count > 0,
        }}
        columns={[
          {
            title: "货件",
            width: 190,
            fixed: "left",
            render: (_: unknown, row) => (
              <div>
                <a onClick={() => openDetail(row.shipment_id)} className="mono" style={{ fontSize: 12 }}>
                  {row.shipment_no}
                </a>
                <div>
                  <Text type="secondary" style={{ fontSize: 11 }} className="mono">
                    {row.platform_shipment_id || "平台货件号待回填"}
                  </Text>
                </div>
              </div>
            ),
          },
          {
            title: "状态",
            width: 96,
            fixed: "left",
            render: (_: unknown, row) => (
              <Space direction="vertical" size={2}>
                <Tag color={STATUS_COLOR[row.status] || "default"} bordered={false}>
                  {row.status_label}
                </Tag>
                {row.overdue_days > 0 ? (
                  <Tag color="red" bordered={false}>
                    超期 {row.overdue_days} 天
                  </Tag>
                ) : null}
              </Space>
            ),
          },
          {
            title: "店铺 / 站点",
            width: 132,
            render: (_: unknown, row) => (
              <div>
                <div>{row.store_name}</div>
                <Text type="secondary" style={{ fontSize: 11 }}>
                  {row.marketplace} · {row.destination_country}
                </Text>
              </div>
            ),
          },
          {
            title: "目的仓",
            width: 92,
            render: (_: unknown, row) => <Tag bordered={false} color="blue">{row.fulfillment_center}</Tag>,
          },
          {
            title: "运输",
            width: 76,
            render: (_: unknown, row) => row.mode_label,
          },
          { title: "SKU", dataIndex: "sku_count", width: 56, align: "right" },
          { title: "箱数", dataIndex: "box_count", width: 62, align: "right" },
          { title: "实发", dataIndex: "qty_shipped", width: 72, align: "right" },
          {
            title: "平台接收",
            dataIndex: "qty_received",
            width: 88,
            align: "right",
            render: (value: number, row) => (
              <span style={{ color: row.qty_diff > 0 ? "#cf1322" : value > 0 ? "#389e0d" : undefined }}>
                {value || "—"}
              </span>
            ),
          },
          {
            title: "差异",
            dataIndex: "qty_diff",
            width: 76,
            align: "right",
            render: (value: number, row) => (
              <Tooltip title={row.claim_count ? `已开 ${row.claim_count} 张索赔单，共 ${row.claim_qty} 件` : "差异会自动转索赔工单"}>
                <span style={{ color: value > 0 ? "#cf1322" : undefined, fontWeight: value > 0 ? 600 : 400 }}>
                  {value || "—"}
                </span>
              </Tooltip>
            ),
          },
          {
            title: "ETD / ETA / 到仓",
            width: 148,
            render: (_: unknown, row) => (
              <div style={{ fontSize: 12 }}>
                <div>{row.etd || "—"} → {row.eta || "—"}</div>
                <Text type="secondary" style={{ fontSize: 11 }}>
                  {row.ata ? `实际到仓 ${row.ata}` : "尚未到仓"}
                </Text>
              </div>
            ),
          },
          {
            title: "头程费用",
            width: 116,
            align: "right",
            render: (_: unknown, row) => (
              <Tooltip
                title={`头程 ${money(row.cost.first_leg_usd)} · 关税 ${money(row.cost.duty_usd)} · 入库配置费 ${money(
                  row.cost.inbound_config_fee_usd,
                )}`}
              >
                <span>{money(row.cost.total_usd)}</span>
              </Tooltip>
            ),
          },
          {
            title: "经手人",
            width: 128,
            render: (_: unknown, row) => (
              <div style={{ fontSize: 12 }}>
                <div>建单 {row.handlers.created_by}</div>
                <Text type="secondary" style={{ fontSize: 11 }}>
                  {row.handlers.received_by
                    ? `接收 ${row.handlers.received_by}`
                    : row.handlers.shipped_by
                      ? `发运 ${row.handlers.shipped_by}`
                      : "未发运"}
                </Text>
              </div>
            ),
          },
          {
            title: "数据来源",
            width: 132,
            render: (_: unknown, row) => (
              <div style={{ fontSize: 12 }}>
                <Tag bordered={false}>{row.source_label}</Tag>
                <div>
                  <Text type={row.sync_stale ? "danger" : "secondary"} style={{ fontSize: 11 }}>
                    {row.last_synced_at
                      ? `${row.sync_age_days === 0 ? "今天" : `${row.sync_age_days} 天前`}回看过`
                      : "从未回看过"}
                  </Text>
                </div>
              </div>
            ),
          },
          {
            title: "操作",
            width: 168,
            fixed: "right",
            render: (_: unknown, row) => (
              <Space size={4}>
                <Button size="small" type="link" onClick={() => openDetail(row.shipment_id)}>
                  详情
                </Button>
                {canManage ? (
                  <Button
                    size="small"
                    type="link"
                    icon={<SyncOutlined />}
                    onClick={async () => {
                      const res = await api.get<ShipmentDetail>(`/fba/shipments/${row.shipment_id}`);
                      setDetail(res.data);
                      openReceipt(res.data);
                    }}
                    disabled={!["booked", "in_transit", "customs"].includes(row.status)}
                  >
                    登记回执
                  </Button>
                ) : null}
              </Space>
            ),
          },
        ]}
      />
    </>
  );

  const tabInventory = (
    <>
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={6}>
          <KpiCard title="FBA 可售" value={inventory.summary.available_qty} suffix="件" hint={`预留 ${inventory.summary.reserved_qty} 件`} />
        </Col>
        <Col span={6}>
          <KpiCard title="在途 / 在接收" value={inventory.summary.inbound_qty} suffix="件" hint="已发出、平台还没上架" />
        </Col>
        <Col span={6}>
          <KpiCard
            title="181 天以上长库龄"
            value={inventory.summary.aged_qty}
            suffix="件"
            tone={inventory.summary.aged_qty > 0 ? "warn" : "normal"}
            hint={`滞销 ${inventory.summary.slow_mover_skus} 个 SKU`}
          />
        </Col>
        <Col span={6}>
          <KpiCard
            title="本月仓储费"
            value={money(inventory.summary.storage_fee_usd)}
            tone="normal"
            hint={`其中长期仓储 ${money(inventory.summary.long_term_storage_fee_usd)}`}
          />
        </Col>
      </Row>
      <Table<InventoryRow>
        size="small"
        rowKey={(row) => `${row.sku}-${row.fulfillment_center}`}
        dataSource={inventory.items}
        pagination={false}
        scroll={{ x: 1320 }}
        locale={{ emptyText: "还没有 FBA 库存快照：从卖家后台导出库存报表后导入" }}
        columns={[
          {
            title: "商品",
            width: 200,
            fixed: "left",
            render: (_: unknown, row) => (
              <div>
                <div className="mono" style={{ fontSize: 12 }}>{row.sku}</div>
                <Text type="secondary" style={{ fontSize: 11 }}>{row.title || "—"}</Text>
              </div>
            ),
          },
          { title: "FC", width: 76, render: (_: unknown, row) => <Tag bordered={false} color="blue">{row.fulfillment_center}</Tag> },
          { title: "可售", dataIndex: "available_qty", width: 76, align: "right" },
          { title: "预留", dataIndex: "reserved_qty", width: 68, align: "right" },
          { title: "在途", dataIndex: "inbound_qty", width: 68, align: "right" },
          {
            title: "不可售",
            dataIndex: "unfulfillable_qty",
            width: 76,
            align: "right",
            render: (value: number) => <span style={{ color: value > 0 ? "#cf1322" : undefined }}>{value}</span>,
          },
          {
            title: "库龄结构",
            width: 210,
            render: (_: unknown, row) => {
              const total = row.age.d0_90 + row.age.d91_180 + row.age.d181_270 + row.age.d271_365 + row.age.d365_plus || 1;
              const segment = (qty: number, color: string) => (
                <Tooltip title={`${qty} 件`}>
                  <div style={{ width: `${(qty / total) * 100}%`, background: color, height: 8 }} />
                </Tooltip>
              );
              return (
                <Tooltip title={`0-90 天 ${row.age.d0_90} · 91-180 ${row.age.d91_180} · 181-270 ${row.age.d181_270} · 271-365 ${row.age.d271_365} · 365+ ${row.age.d365_plus}`}>
                  <div style={{ display: "flex", height: 8, borderRadius: 4, overflow: "hidden", background: "var(--wb-border)" }}>
                    {segment(row.age.d0_90, "#52c41a")}
                    {segment(row.age.d91_180, "#95de64")}
                    {segment(row.age.d181_270, "#faad14")}
                    {segment(row.age.d271_365, "#fa8c16")}
                    {segment(row.age.d365_plus, "#cf1322")}
                  </div>
                  <Text type="secondary" style={{ fontSize: 11 }}>
                    长库龄 {row.aged_qty} 件（{Math.round(row.aged_ratio * 100)}%）
                  </Text>
                </Tooltip>
              );
            },
          },
          {
            title: "滞销",
            width: 76,
            render: (_: unknown, row) =>
              row.slow_mover ? <Tag color="red" bordered={false}>需清货</Tag> : <Tag bordered={false}>正常</Tag>,
          },
          {
            title: "仓储费",
            width: 108,
            align: "right",
            render: (_: unknown, row) => (
              <Tooltip title={`长期仓储费 ${money(row.long_term_storage_fee_usd)}`}>
                <span>{money(row.storage_fee_usd)}</span>
              </Tooltip>
            ),
          },
          {
            title: "快照日期",
            width: 132,
            render: (_: unknown, row) => (
              <div style={{ fontSize: 12 }}>
                <div>{row.snapshot_date}</div>
                <Text type={row.snapshot_stale ? "danger" : "secondary"} style={{ fontSize: 11 }}>
                  {row.snapshot_stale ? `${row.snapshot_age_days} 天未更新` : "今日数据"}
                </Text>
              </div>
            ),
          },
          { title: "来源", width: 92, render: (_: unknown, row) => <Tag bordered={false}>{row.source_label}</Tag> },
        ]}
      />
    </>
  );

  const tabClaims = (
    <>
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 12 }}
        message="索赔窗口不会有人提醒你"
        description={`入库差异默认按 ${claims.items[0]?.window_days ?? 270} 天计（自到仓日起算）。过了窗口的差异就是纯损失，所以这里给每一张工单都算了剩余天数——剩余不足 30 天的会标红。`}
      />
      <Table<Claim>
        size="small"
        rowKey="claim_id"
        dataSource={claims.items}
        pagination={{ pageSize: 15, size: "small", showSizeChanger: false }}
        scroll={{ x: 1400 }}
        locale={{ emptyText: "没有接收差异：货件接收数与实发一致" }}
        columns={[
          { title: "工单号", dataIndex: "claim_no", width: 136, className: "mono", fixed: "left" },
          {
            title: "货件",
            width: 168,
            render: (_: unknown, row) => (
              <div>
                <a className="mono" style={{ fontSize: 12 }} onClick={() => openDetail(row.shipment_id)}>
                  {row.shipment_no}
                </a>
                <div>
                  <Text type="secondary" style={{ fontSize: 11 }} className="mono">
                    {row.platform_shipment_id || "—"}
                  </Text>
                </div>
              </div>
            ),
          },
          { title: "SKU", dataIndex: "sku", width: 108, className: "mono" },
          { title: "类型", dataIndex: "claim_type_label", width: 66 },
          {
            title: "数量",
            width: 80,
            align: "right",
            render: (_: unknown, row) => (
              <span>
                {row.qty_short > 0 ? `短 ${row.qty_short}` : ""}
                {row.qty_short > 0 && row.qty_damaged > 0 ? " / " : ""}
                {row.qty_damaged > 0 ? `损 ${row.qty_damaged}` : ""}
              </span>
            ),
          },
          {
            title: "剩余窗口",
            width: 132,
            render: (_: unknown, row) => {
              if (row.status === "expired" || row.days_left < 0) {
                return <Tag color="default" bordered={false}>已过期 {Math.abs(row.days_left)} 天</Tag>;
              }
              if (row.status === "accepted" || row.status === "rejected") {
                return <Text type="secondary">{row.window_end}</Text>;
              }
              return (
                <Space direction="vertical" size={2} style={{ width: "100%" }}>
                  <Tag color={row.days_left <= 30 ? "red" : row.days_left <= 90 ? "orange" : "default"} bordered={false}>
                    {row.days_left} 天
                  </Tag>
                  <Progress
                    percent={Math.max(0, Math.min(100, Math.round((row.days_left / row.window_days) * 100)))}
                    size="small"
                    showInfo={false}
                    strokeColor={row.days_left <= 30 ? "#cf1322" : "#1677ff"}
                  />
                </Space>
              );
            },
          },
          {
            title: "状态",
            width: 108,
            render: (_: unknown, row) => (
              <Tag color={CLAIM_COLOR[row.status] || "default"} bordered={false}>{row.status_label}</Tag>
            ),
          },
          {
            title: "证据",
            width: 168,
            render: (_: unknown, row) =>
              row.evidence.length ? (
                <Tooltip title={row.evidence.join(" / ")}>
                  <Text style={{ fontSize: 12 }}>{row.evidence.length} 项</Text>
                </Tooltip>
              ) : (
                <Text type="danger" style={{ fontSize: 12 }}>缺证据</Text>
              ),
          },
          { title: "赔付", dataIndex: "amount_usd", width: 92, align: "right", render: (value: number) => (value ? money(value) : "—") },
          {
            title: "操作",
            width: 148,
            fixed: "right",
            render: (_: unknown, row) => (
              <Space size={4}>
                {canManage && row.status === "open" ? (
                  <Button size="small" type="link" onClick={() => setClaimTarget(row)}>
                    提交索赔
                  </Button>
                ) : null}
                {canManage && row.status === "submitted" ? (
                  <Button size="small" type="link" onClick={() => setResolveTarget(row)}>
                    登记结果
                  </Button>
                ) : null}
                {row.status === "expired" ? <Text type="secondary" style={{ fontSize: 12 }}>已计入损耗</Text> : null}
              </Space>
            ),
          },
        ]}
      />
    </>
  );

  const tabSync = (
    <>
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="这些数字是「什么时候看回来的」"
        description="本平台不直连亚马逊卖家后台。货件状态、接收数量、库存快照都由人工去后台查或导表回填，所以每条记录都带采集时间；超期未回看的数据会在货件台账与这里同时标红，并且不参与索赔与补货判断。"
      />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        {sync.items.map((item) => (
          <Col span={8} key={item.key}>
            <Card size="small" style={{ height: "100%" }}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Space>
                  <Text strong>{item.label}</Text>
                  <Badge status={item.stale ? "error" : "success"} text={item.stale ? "数据过期" : "数据新鲜"} />
                </Space>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  采集方式：{item.source}
                </Text>
                <Text style={{ fontSize: 12 }}>
                  最近采集：
                  {item.last_synced_at
                    ? `${dayjs(item.last_synced_at).format("YYYY-MM-DD HH:mm")}（${item.age_days} 天前）`
                    : "从未"}
                </Text>
                <Text type={item.stale ? "danger" : "secondary"} style={{ fontSize: 12 }}>
                  {item.stale ? `超期 ${item.stale_count} 条 / 阈值 ${item.threshold_days} 天` : `阈值 ${item.threshold_days} 天`}
                </Text>
                <Text type="secondary" style={{ fontSize: 11 }}>{item.note}</Text>
              </Space>
            </Card>
          </Col>
        ))}
      </Row>
      <Card size="small" title={`超期未回看的货件（${sync.stale_shipments.length}）`} styles={{ body: { padding: 0 } }}>
        <Table
          size="small"
          rowKey="shipment_no"
          dataSource={sync.stale_shipments}
          pagination={false}
          locale={{ emptyText: "所有在途货件都在 7 天内回看过" }}
          columns={[
            { title: "货件号", dataIndex: "shipment_no", className: "mono", width: 160 },
            { title: "状态", dataIndex: "status_label", width: 100 },
            {
              title: "最近回看",
              dataIndex: "last_synced_at",
              render: (value: string | null, row: any) =>
                value ? `${dayjs(value).format("YYYY-MM-DD")}（${row.age_days} 天前）` : <Text type="danger">从未回看</Text>,
            },
          ]}
        />
      </Card>
      <Card size="small" title="口径规则" style={{ marginTop: 12 }}>
        <ul style={{ margin: 0, paddingLeft: 18 }}>
          {sync.rules.map((rule) => (
            <li key={rule}>
              <Text style={{ fontSize: 12 }}>{rule}</Text>
            </li>
          ))}
        </ul>
      </Card>
    </>
  );

  const selectedAction = detail?.next_actions.find((action) => action.target === transitionTo);

  return (
    <div>
      <PageTitle
        title="FBA 货件与库存"
        desc="货发到海外亚马逊运营中心，国内平台管到底：货件状态、平台回执、接收差异、索赔窗口"
      />

      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard
            title="在途货件"
            value={overview.shipments.in_transit}
            suffix="票"
            hint={`${overview.shipments.in_transit_qty} 件在海上/空中`}
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title="超期未入仓"
            value={overview.shipments.overdue}
            suffix="票"
            tone={overview.shipments.overdue > 0 ? "danger" : "normal"}
            hint="ETA 已过、平台还没回传"
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title="待提交索赔"
            value={overview.claims.open}
            suffix="张"
            tone={overview.claims.open > 0 ? "warn" : "normal"}
            hint={`涉及 ${overview.claims.open_qty} 件`}
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title="索赔临期"
            value={overview.claims.urgent}
            suffix="张"
            tone={overview.claims.urgent > 0 ? "danger" : "normal"}
            hint="剩余不足 30 天"
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title="FBA 可售"
            value={overview.inventory.available_qty}
            suffix="件"
            hint={`在途 ${overview.inventory.inbound_qty} 件`}
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title="长库龄占比"
            value={`${Math.round(overview.inventory.aged_ratio * 100)}%`}
            tone={overview.inventory.aged_ratio > 0.25 ? "danger" : "normal"}
            hint={`${overview.inventory.aged_qty} 件 / 滞销 ${overview.inventory.slow_mover_skus} SKU`}
          />
        </Col>
      </Row>

      {overview.freshness.stale_shipments > 0 ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={`有 ${overview.freshness.stale_shipments} 票货件超过 ${overview.freshness.stale_days_threshold} 天没从平台回看`}
          description="这些货件的接收数不能用来判断是否要索赔——先去卖家后台核对，再回到「登记回执」录入。"
          action={
            <Button size="small" onClick={() => setKeyword("")}>
              去货件台账
            </Button>
          }
        />
      ) : null}

      <Tabs
        defaultActiveKey="shipments"
        items={[
          { key: "shipments", label: `货件台账（${shipments.length}）`, children: tabShipments },
          { key: "inventory", label: "FBA 库存", children: tabInventory },
          {
            key: "claims",
            label: (
              <span>
                接收差异与索赔
                {overview.claims.urgent > 0 ? <Badge count={overview.claims.urgent} size="small" style={{ marginLeft: 6 }} /> : null}
              </span>
            ),
            children: tabClaims,
          },
          { key: "sync", label: "数据来源与新鲜度", children: tabSync },
        ]}
      />

      {/* ---------------- 货件详情 ---------------- */}
      <Drawer
        width={920}
        open={detailOpen}
        onClose={() => {
          setDetailOpen(false);
          setDetail(null);
        }}
        title={
          detail ? (
            <Space wrap size={8}>
              <Text strong>{detail.shipment_no}</Text>
              <Tag color={STATUS_COLOR[detail.status]} bordered={false}>{detail.status_label}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {detail.store_name} · {detail.fulfillment_center} · {detail.mode_label}
              </Text>
            </Space>
          ) : (
            "货件详情"
          )
        }
        extra={
          detail ? (
            <Space>
              {canManage && ["booked", "in_transit", "customs"].includes(detail.status) ? (
                <Button size="small" icon={<SyncOutlined />} onClick={() => openReceipt(detail)}>
                  登记平台回执
                </Button>
              ) : null}
              {canManage && detail.next_actions.length ? (
                <Button
                  size="small"
                  type="primary"
                  onClick={() => {
                    setTransitionTarget(detail);
                    setTransitionTo(detail.next_actions[0]?.target);
                    setTransitionExtra({});
                    setTransitionReason("");
                  }}
                >
                  推进状态
                </Button>
              ) : null}
            </Space>
          ) : null
        }
      >
        {detail ? (
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Descriptions size="small" column={3} bordered>
              <Descriptions.Item label="平台货件号">
                <span className="mono">{detail.platform_shipment_id || "未回填"}</span>
              </Descriptions.Item>
              <Descriptions.Item label="店铺 / 站点">
                {detail.store_name} · {detail.marketplace}
              </Descriptions.Item>
              <Descriptions.Item label="目的仓">{detail.fulfillment_center}</Descriptions.Item>
              <Descriptions.Item label="货代 / 提单号">
                <div>{detail.transport.forwarder || "未填货代"}</div>
                <Text type="secondary" style={{ fontSize: 11 }} className="mono">
                  {detail.transport.tracking_no || "未填提单号"}
                </Text>
              </Descriptions.Item>
              <Descriptions.Item label="实发 / 接收">
                {detail.qty_shipped} / {detail.qty_received}
                {detail.qty_diff > 0 ? (
                  <Text type="danger" style={{ marginLeft: 8 }}>短少 {detail.qty_diff}</Text>
                ) : null}
              </Descriptions.Item>
              <Descriptions.Item label="箱数 / 件数">{detail.box_count} 箱 / {detail.sku_count} 个 SKU</Descriptions.Item>
              <Descriptions.Item label="费用">
                {money(detail.cost.total_usd)}
                <Text type="secondary" style={{ fontSize: 11, marginLeft: 6 }}>
                  头程 {money(detail.cost.first_leg_usd)} · 关税 {money(detail.cost.duty_usd)} · 入库配置{" "}
                  {money(detail.cost.inbound_config_fee_usd)}
                </Text>
              </Descriptions.Item>
              <Descriptions.Item label="数据来源">
                {detail.source_label}
                {detail.last_synced_at ? ` · ${dayjs(detail.last_synced_at).format("MM-DD HH:mm")} 回看` : " · 从未回看"}
              </Descriptions.Item>
              <Descriptions.Item label="经手人">
                建单 {detail.handlers.created_by}
                {detail.handlers.received_by ? ` · 接收 ${detail.handlers.received_by}` : ""}
              </Descriptions.Item>
            </Descriptions>

            {detail.note ? <Alert type="info" showIcon message={detail.note} /> : null}
            {detail.cancel_reason ? <Alert type="warning" showIcon message={`取消原因：${detail.cancel_reason}`} /> : null}

            <div>
              <Text strong style={{ marginRight: 8 }}>装箱明细</Text>
              <Table<ShipmentLine>
                size="small"
                rowKey="line_id"
                dataSource={detail.lines}
                pagination={false}
                columns={[
                  { title: "SKU", dataIndex: "sku", className: "mono", width: 110 },
                  { title: "品名", dataIndex: "product_title", ellipsis: true },
                  { title: "计划", dataIndex: "qty_planned", width: 72, align: "right" },
                  { title: "实发", dataIndex: "qty_shipped", width: 72, align: "right" },
                  { title: "接收", dataIndex: "qty_received", width: 72, align: "right" },
                  {
                    title: "差异",
                    dataIndex: "qty_diff",
                    width: 72,
                    align: "right",
                    render: (value: number) => <span style={{ color: value > 0 ? "#cf1322" : undefined }}>{value || "—"}</span>,
                  },
                  { title: "箱数", dataIndex: "box_count", width: 68, align: "right" },
                ]}
              />
            </div>

            {detail.claims.length ? (
              <div>
                <Text strong style={{ marginRight: 8 }}>索赔工单</Text>
                <Table<Claim>
                  size="small"
                  rowKey="claim_id"
                  dataSource={detail.claims}
                  pagination={false}
                  columns={[
                    { title: "工单号", dataIndex: "claim_no", className: "mono", width: 136 },
                    { title: "类型", dataIndex: "claim_type_label", width: 64 },
                    { title: "数量", dataIndex: "qty_total", width: 64, align: "right" },
                    {
                      title: "剩余窗口",
                      width: 100,
                      render: (_: unknown, row) =>
                        row.days_left < 0 ? (
                          <Tag color="default">已过期</Tag>
                        ) : (
                          <Tag color={row.days_left <= 30 ? "red" : "default"}>{row.days_left} 天</Tag>
                        ),
                    },
                    {
                      title: "状态",
                      width: 96,
                      render: (_: unknown, row) => (
                        <Tag color={CLAIM_COLOR[row.status]} bordered={false}>{row.status_label}</Tag>
                      ),
                    },
                    { title: "赔付", dataIndex: "amount_usd", width: 88, align: "right", render: (value: number) => (value ? money(value) : "—") },
                  ]}
                />
              </div>
            ) : null}

            <div>
              <Text strong>时间轴</Text>
              <Timeline
                style={{ marginTop: 12 }}
                items={detail.timeline.map((node) => ({
                  color: node.key === "created" ? "gray" : node.key === "received" ? "blue" : "green",
                  children: (
                    <div>
                      <Text strong style={{ fontSize: 13 }}>{node.label}</Text>
                      <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
                        {dayjs(node.at).format("YYYY-MM-DD")} · {node.actor || "—"}
                      </Text>
                      {node.note ? (
                        <div>
                          <Text type="secondary" style={{ fontSize: 12 }}>{node.note}</Text>
                        </div>
                      ) : null}
                    </div>
                  ),
                }))}
              />
            </div>

            {detail.next_actions.length ? (
              <Alert
                type="info"
                showIcon
                message="下一步能做什么"
                description={
                  <Space direction="vertical" size={2}>
                    {detail.next_actions.map((action) => (
                      <span key={action.target}>
                        <Tag bordered={false} color={action.allowed ? "green" : "default"}>
                          {action.label}
                        </Tag>
                        {action.allowed ? "可以推进" : action.blockers.join("；")}
                      </span>
                    ))}
                  </Space>
                }
              />
            ) : null}
          </Space>
        ) : (
          <LoadingState tip="正在读取货件详情…" />
        )}
      </Drawer>

      {/* ---------------- 推进状态 ---------------- */}
      <Modal
        open={transitionTarget !== null}
        title="推进货件状态"
        onCancel={() => setTransitionTarget(null)}
        onOk={doTransition}
        okText="确认推进"
        confirmLoading={busy}
        okButtonProps={{ disabled: !transitionTo || (selectedAction ? !selectedAction.allowed : false) }}
      >
        {transitionTarget ? (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <div>
              <Text type="secondary">当前状态</Text>
              <div>
                <Tag color={STATUS_COLOR[transitionTarget.status]}>{transitionTarget.status_label}</Tag>
                <span className="mono">{transitionTarget.shipment_no}</span>
              </div>
            </div>
            <Select
              style={{ width: "100%" }}
              placeholder="选择要推进到的状态"
              value={transitionTo}
              onChange={(value) => setTransitionTo(value)}
              options={transitionTarget.next_actions.map((action) => ({
                value: action.target,
                label: `${action.label}${action.allowed ? "" : "（还缺信息）"}`,
                disabled: !action.allowed,
              }))}
            />
            {selectedAction && !selectedAction.allowed ? (
              <Alert type="warning" showIcon message="还不能推进" description={selectedAction.blockers.join("；")} />
            ) : null}
            {transitionTo === "booked" ? (
              <Space direction="vertical" style={{ width: "100%" }}>
                <Input
                  placeholder="货代（如 深圳顺捷国际货运）"
                  value={transitionExtra.forwarder ?? transitionTarget.handlers.shipped_by ?? ""}
                  onChange={(event) => setTransitionExtra((prev) => ({ ...prev, forwarder: event.target.value }))}
                />
                <DatePicker
                  style={{ width: "100%" }}
                  placeholder="ETD 预计开船/起飞日"
                  onChange={(value) =>
                    setTransitionExtra((prev) => ({ ...prev, etd: value ? value.format("YYYY-MM-DD") : "" }))
                  }
                />
              </Space>
            ) : null}
            {transitionTo === "in_transit" ? (
              <Input
                placeholder="提单号 / 运单号（没有它就不能算已发出）"
                value={transitionExtra.tracking_no ?? ""}
                onChange={(event) => setTransitionExtra((prev) => ({ ...prev, tracking_no: event.target.value }))}
              />
            ) : null}
            {transitionTo === "cancelled" ? (
              <Input.TextArea
                rows={3}
                placeholder="取消原因（必填：不写原因的取消等于没取消）"
                value={transitionReason}
                onChange={(event) => setTransitionReason(event.target.value)}
              />
            ) : null}
            {transitionTo === "closed" ? (
              <Alert type="info" showIcon message="关单前会校验：不能有未结案的索赔工单" />
            ) : null}
          </Space>
        ) : null}
      </Modal>

      {/* ---------------- 登记平台回执 ---------------- */}
      <Modal
        open={receiptTarget !== null}
        title="登记平台回执（把后台看到的接收结果录回来）"
        width={760}
        onCancel={() => setReceiptTarget(null)}
        onOk={submitReceipt}
        okText="保存并生成索赔"
        confirmLoading={busy}
      >
        {receiptTarget ? (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Alert
              type="info"
              showIcon
              message="接收数一经登记不可修改"
              description="亚马逊可能二次回传，但改历史接收数会让已经提交的索赔失去依据。二次回传请写在备注里。"
            />
            <Space>
              <Input
                style={{ width: 260 }}
                placeholder="平台货件号 FBA15XXXX"
                value={receiptPlatformId}
                onChange={(event) => setReceiptPlatformId(event.target.value)}
              />
              <DatePicker
                placeholder="实际到仓日 ATA"
                value={receiptAta}
                onChange={(value) => setReceiptAta(value)}
              />
            </Space>
            <Table<ShipmentLine>
              size="small"
              rowKey="line_id"
              dataSource={receiptTarget.lines}
              pagination={false}
              columns={[
                { title: "SKU", dataIndex: "sku", className: "mono", width: 120 },
                { title: "实发", dataIndex: "qty_shipped", width: 80, align: "right" },
                {
                  title: "平台接收",
                  width: 140,
                  render: (_: unknown, row) => (
                    <InputNumber
                      min={0}
                      max={row.qty_shipped}
                      size="small"
                      style={{ width: 110 }}
                      value={receiptRows[row.sku]?.received ?? 0}
                      onChange={(value) =>
                        setReceiptRows((prev) => ({
                          ...prev,
                          [row.sku]: { received: Number(value ?? 0), damaged: prev[row.sku]?.damaged ?? 0 },
                        }))
                      }
                    />
                  ),
                },
                {
                  title: "其中破损",
                  width: 120,
                  render: (_: unknown, row) => (
                    <InputNumber
                      min={0}
                      max={row.qty_shipped}
                      size="small"
                      style={{ width: 96 }}
                      value={receiptRows[row.sku]?.damaged ?? 0}
                      onChange={(value) =>
                        setReceiptRows((prev) => ({
                          ...prev,
                          [row.sku]: { received: prev[row.sku]?.received ?? 0, damaged: Number(value ?? 0) },
                        }))
                      }
                    />
                  ),
                },
                {
                  title: "差异",
                  width: 90,
                  align: "right",
                  render: (_: unknown, row) => {
                    const received = receiptRows[row.sku]?.received ?? 0;
                    const diff = Math.max(0, row.qty_shipped - received);
                    return <span style={{ color: diff > 0 ? "#cf1322" : undefined, fontWeight: diff > 0 ? 600 : 400 }}>{diff || "—"}</span>;
                  },
                },
              ]}
            />
            <Input
              placeholder="证据（逗号分隔）：装箱单 PL-0003.pdf, POD-ONT8.jpg"
              value={receiptEvidence}
              onChange={(event) => setReceiptEvidence(event.target.value)}
            />
            <Input.TextArea
              rows={2}
              placeholder="备注（可写二次回传、货代反馈等）"
              value={receiptNote}
              onChange={(event) => setReceiptNote(event.target.value)}
            />
          </Space>
        ) : null}
      </Modal>

      {/* ---------------- 提交索赔 ---------------- */}
      <Modal
        open={claimTarget !== null}
        title={claimTarget ? `提交索赔 ${claimTarget.claim_no}` : "提交索赔"}
        onCancel={() => setClaimTarget(null)}
        onOk={submitClaim}
        okText="提交"
        confirmLoading={busy}
      >
        {claimTarget ? (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Descriptions size="small" column={2}>
              <Descriptions.Item label="货件">{claimTarget.shipment_no}</Descriptions.Item>
              <Descriptions.Item label="SKU">{claimTarget.sku}</Descriptions.Item>
              <Descriptions.Item label="类型">{claimTarget.claim_type_label}</Descriptions.Item>
              <Descriptions.Item label="数量">{claimTarget.qty_total}</Descriptions.Item>
              <Descriptions.Item label="剩余窗口">
                <Tag color={claimTarget.days_left <= 30 ? "red" : "default"}>{claimTarget.days_left} 天</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="截止日">{claimTarget.window_end}</Descriptions.Item>
            </Descriptions>
            <Input
              placeholder="证据（逗号分隔）：装箱单, 签收单, 开箱照片"
              value={claimEvidence}
              onChange={(event) => setClaimEvidence(event.target.value)}
            />
            <Input.TextArea
              rows={2}
              placeholder="说明（可写平台回复、差异原因）"
              value={claimNote}
              onChange={(event) => setClaimNote(event.target.value)}
            />
          </Space>
        ) : null}
      </Modal>

      {/* ---------------- 登记索赔结果 ---------------- */}
      <Modal
        open={resolveTarget !== null}
        title={resolveTarget ? `登记索赔结果 ${resolveTarget.claim_no}` : "登记索赔结果"}
        onCancel={() => setResolveTarget(null)}
        onOk={resolveClaim}
        okText="保存"
        confirmLoading={busy}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Segmented
            value={resolveResult}
            onChange={(value) => setResolveResult(value as "accepted" | "rejected")}
            options={[
              { label: "平台赔付", value: "accepted" },
              { label: "被驳回", value: "rejected" },
            ]}
          />
          {resolveResult === "accepted" ? (
            <InputNumber
              style={{ width: "100%" }}
              min={0}
              addonBefore="赔付金额 USD"
              value={resolveAmount}
              onChange={(value) => setResolveAmount(Number(value ?? 0))}
            />
          ) : (
            <Input.TextArea
              rows={3}
              placeholder="驳回原因（必填：不写原因，下个月还会犯同样的错）"
              value={resolveNote}
              onChange={(event) => setResolveNote(event.target.value)}
            />
          )}
        </Space>
      </Modal>

      {/* ---------------- 新建货件 ---------------- */}
      <Modal
        open={createOpen}
        title="新建 FBA 货件（草稿）"
        width={820}
        onCancel={() => setCreateOpen(false)}
        onOk={createShipment}
        okText="建单"
        confirmLoading={busy}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Alert
            type="info"
            showIcon
            message="本地先有单号，平台后给货件号"
            description="先在自家系统把货件立起来、装箱、订舱，等亚马逊后台建好计划再回来补 FBA15xxxx。"
          />
          <Space wrap>
            <Input
              style={{ width: 180 }}
              addonBefore="店铺"
              value={form.store_name}
              onChange={(event) => setForm((prev) => ({ ...prev, store_name: event.target.value }))}
            />
            <Select
              style={{ width: 110 }}
              value={form.marketplace}
              onChange={(value) => setForm((prev) => ({ ...prev, marketplace: value }))}
              options={[
                { value: "US", label: "US" },
                { value: "UK", label: "UK" },
                { value: "DE", label: "DE" },
                { value: "JP", label: "JP" },
                { value: "CA", label: "CA" },
              ]}
            />
            <Input
              style={{ width: 150 }}
              addonBefore="目的 FC"
              value={form.fulfillment_center}
              onChange={(event) => setForm((prev) => ({ ...prev, fulfillment_center: event.target.value }))}
            />
            <Select
              style={{ width: 110 }}
              value={form.mode}
              onChange={(value) => setForm((prev) => ({ ...prev, mode: value }))}
              options={[
                { value: "sea", label: "海运" },
                { value: "air", label: "空运" },
                { value: "express", label: "快递" },
              ]}
            />
          </Space>
          <Space wrap>
            <Input
              style={{ width: 220 }}
              placeholder="货代（可后补）"
              value={form.forwarder}
              onChange={(event) => setForm((prev) => ({ ...prev, forwarder: event.target.value }))}
            />
            <DatePicker placeholder="ETD" value={formEtd} onChange={(value) => setFormEtd(value)} />
            <DatePicker placeholder="ETA" value={formEta} onChange={(value) => setFormEta(value)} />
            <Input
              style={{ width: 200 }}
              placeholder="平台货件号（有就填）"
              value={form.platform_shipment_id}
              onChange={(event) => setForm((prev) => ({ ...prev, platform_shipment_id: event.target.value }))}
            />
          </Space>
          <div>
            <Space style={{ marginBottom: 8 }}>
              <Text strong>装箱明细</Text>
              <Button
                size="small"
                icon={<PlusOutlined />}
                onClick={() =>
                  setFormLines((prev) => [...prev, { qty_planned: 100, qty_shipped: 100, box_count: 2 }])
                }
              >
                加一行
              </Button>
            </Space>
            {formLines.map((line, index) => (
              <Row gutter={8} key={index} style={{ marginBottom: 8 }}>
                <Col span={10}>
                  <Select
                    style={{ width: "100%" }}
                    showSearch
                    placeholder="选择 SKU（来自商品档案）"
                    value={line.sku}
                    optionFilterProp="label"
                    options={productOptions}
                    onChange={(value) =>
                      setFormLines((prev) => prev.map((item, i) => (i === index ? { ...item, sku: value } : item)))
                    }
                  />
                </Col>
                <Col span={4}>
                  <InputNumber
                    style={{ width: "100%" }}
                    min={1}
                    addonBefore="计划"
                    value={line.qty_planned}
                    onChange={(value) =>
                      setFormLines((prev) =>
                        prev.map((item, i) => (i === index ? { ...item, qty_planned: Number(value ?? 0) } : item)),
                      )
                    }
                  />
                </Col>
                <Col span={4}>
                  <InputNumber
                    style={{ width: "100%" }}
                    min={0}
                    addonBefore="实发"
                    value={line.qty_shipped}
                    onChange={(value) =>
                      setFormLines((prev) =>
                        prev.map((item, i) => (i === index ? { ...item, qty_shipped: Number(value ?? 0) } : item)),
                      )
                    }
                  />
                </Col>
                <Col span={4}>
                  <InputNumber
                    style={{ width: "100%" }}
                    min={0}
                    addonBefore="箱"
                    value={line.box_count}
                    onChange={(value) =>
                      setFormLines((prev) =>
                        prev.map((item, i) => (i === index ? { ...item, box_count: Number(value ?? 0) } : item)),
                      )
                    }
                  />
                </Col>
                <Col span={2}>
                  <Button
                    danger
                    type="text"
                    onClick={() => setFormLines((prev) => prev.filter((_, i) => i !== index))}
                    disabled={formLines.length === 1}
                  >
                    删
                  </Button>
                </Col>
              </Row>
            ))}
          </div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            没有可用 SKU？先到「选品与建档」把商品建好——货件行必须挂在真实商品档案上，否则发出去的货在系统里没有身份。
          </Text>
        </Space>
      </Modal>
    </div>
  );
}

/** 台账行展开：只取行明细，避免为每一行都拉一次完整详情。 */
function ShipmentLines({ shipmentId }: { shipmentId: string }) {
  const { data, loading } = useAsync(
    async () => (await api.get<ShipmentDetail>(`/fba/shipments/${shipmentId}`)).data,
    [shipmentId],
  );
  if (loading) return <Text type="secondary">正在读取装箱明细…</Text>;
  if (!data) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有明细" />;
  return (
    <Table<ShipmentLine>
      size="small"
      rowKey="line_id"
      dataSource={data.lines}
      pagination={false}
      columns={[
        { title: "SKU", dataIndex: "sku", className: "mono", width: 120 },
        { title: "品名", dataIndex: "product_title", ellipsis: true },
        { title: "计划", dataIndex: "qty_planned", width: 80, align: "right" },
        { title: "实发", dataIndex: "qty_shipped", width: 80, align: "right" },
        { title: "接收", dataIndex: "qty_received", width: 80, align: "right" },
        {
          title: "差异",
          dataIndex: "qty_diff",
          width: 80,
          align: "right",
          render: (value: number) => <span style={{ color: value > 0 ? "#cf1322" : undefined }}>{value || "—"}</span>,
        },
        { title: "箱数", dataIndex: "box_count", width: 72, align: "right" },
      ]}
    />
  );
}
