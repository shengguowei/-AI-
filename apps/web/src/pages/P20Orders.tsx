import { useState } from "react";
import {
  Alert,
  Button,
  DatePicker,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { PlusOutlined } from "@ant-design/icons";
import dayjs, { type Dayjs } from "dayjs";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text } = Typography;

/**
 * 订单信息：采购这条线的「一张表读完」。
 *
 * 三个页签对应三件不同的事（对齐领星类 ERP 的「订单列表 / 采购计划」菜单）：
 * ① 订单明细——已经下了的单，行级展开：什么商品、多少数量、啥时候计划的、
 *    目前什么状态、发货方（供应商）、发到哪（目的仓）、各阶段费用、经手人；
 * ② 采购计划——还没下单的意向，转采购单或取消；
 * ③ 到货预定——还没到的货按预定到仓日排期。
 *
 * 为什么订单明细和「采购管理」分开：采购管理页回答"我该下什么单"（净需求驱动），
 * 这页回答"每一行货现在怎么样了"（单据驱动）。读者不同：前者是采购专员在干活，
 * 后者是采购主管/财务/物流在查。
 */

type OrderLine = {
  po_no: string;
  line_id: string;
  sku: string;
  product_title: string;
  qty_ordered: number;
  qty_shipped: number;
  qty_received: number;
  qty_open: number;
  ordered_at: string;
  expected_arrival_date: string | null;
  expected_sellable_date: string | null;
  arrival_delayed: boolean;
  line_status: string;
  line_status_label: string;
  order_status: string;
  order_status_label: string;
  supplier: { code: string | null; name: string | null };
  warehouse: { code: string; name: string };
  mode: string;
  mode_label: string;
  fees: {
    goods: { amount: string; currency: string };
    requested: FeeBlock | null;
    freight: FeeBlock | null;
    other: FeeBlock | null;
    paid_any: boolean;
  };
  handlers: {
    ordered_by: string | null;
    approved_by: string[];
    received_by: string[];
  };
};

type FeeBlock = {
  by_currency: Record<string, string>;
  usd_total: string;
  unconverted: Record<string, string>;
  fx_date: string | null;
  unconverted_note: string | null;
};

type Plan = {
  plan_no: string;
  sku: string;
  product_title: string;
  warehouse: { code: string; name: string };
  qty: number;
  planned_arrival_date: string | null;
  mode: string;
  mode_label: string;
  status: string;
  status_label: string;
  supplier: { code: string | null; name: string | null };
  source: string;
  note: string | null;
  created_by: string;
  created_at: string;
  converted_po_no: string | null;
  cancel_reason: string | null;
  est_amount: { amount: string; currency: string };
};

type Arrival = {
  source: string;
  ref_no: string;
  sku: string;
  product_title: string;
  qty: number;
  warehouse: { code: string; name: string };
  supplier: { code: string | null; name: string | null };
  mode_label: string;
  expected_date: string | null;
  delay_days: number;
  covers_gap: boolean;
  gap_date: string | null;
  kind: string;
};

type BuiltProduct = { sku: string; title_cn: string | null };
type SupplierOption = { code: string; name: string };

const LINE_STATUS_COLOR: Record<string, string> = {
  open: "default",
  in_transit: "processing",
  received: "green",
  closed: "default",
  cancelled: "red",
};
const ORDER_STATUS_COLOR: Record<string, string> = {
  draft: "default",
  pending_approval: "gold",
  open: "processing",
  in_transit: "blue",
  received: "green",
  closed: "default",
  cancelled: "red",
};
const PLAN_STATUS_COLOR: Record<string, string> = {
  planned: "processing",
  converted: "green",
  cancelled: "red",
};

function FeeCell({ block }: { block: FeeBlock | null }) {
  if (!block) return <Text type="secondary">—</Text>;
  const usd = Number(block.usd_total);
  const currencies = Object.entries(block.by_currency)
    .map(([ccy, amount]) => `${Number(amount).toLocaleString("en-US", { maximumFractionDigits: 2 })} ${ccy}`)
    .join("；");
  const title = (
    <div style={{ maxWidth: 280 }}>
      <div>分币种：{currencies || "无"}</div>
      <div>折美元口径：{block.fx_date ? `${block.fx_date} 汇率` : "缺汇率"}</div>
      {block.unconverted_note ? <div style={{ color: "#faad14" }}>{block.unconverted_note}</div> : null}
    </div>
  );
  return (
    <Tooltip title={title}>
      <span style={{ cursor: "default" }}>
        {usd.toLocaleString("en-US", { maximumFractionDigits: 2 })}
        <Text type="secondary" style={{ fontSize: 11, marginLeft: 3 }}>
          USD
        </Text>
      </span>
    </Tooltip>
  );
}

export default function P20Orders() {
  const { has } = useAuth();
  const canDraft = has("purchase:draft");

  const { data, error, loading, reload } = useAsync(async () => {
    const [lines, plans, arrivals, products, suppliers] = await Promise.all([
      api.get<{ items: OrderLine[]; total: number }>("/purchasing/order-lines"),
      api.get<{ items: Plan[]; summary: { total: number; by_status: Record<string, number> } }>("/purchasing/plans"),
      api.get<{ items: Arrival[]; as_of: string; summary: { total_rows: number; total_qty: number; delayed_rows: number; missing_eta_rows: number } }>(
        "/purchasing/arrivals",
      ),
      api.get<{ items: BuiltProduct[] }>("/catalog/products"),
      api.get<{ items: SupplierOption[] }>("/purchasing/suppliers"),
    ]);
    return {
      lines: lines.data,
      plans: plans.data,
      arrivals: arrivals.data,
      products: products.data.items.filter((item) => item.sku),
      suppliers: suppliers.data.items,
    };
  }, []);

  const [busy, setBusy] = useState(false);
  // —— 新建采购计划 ——
  const [planOpen, setPlanOpen] = useState(false);
  const [planSku, setPlanSku] = useState<string | undefined>();
  const [planWarehouse, setPlanWarehouse] = useState("WH-A");
  const [planQty, setPlanQty] = useState<number>(500);
  const [planArrival, setPlanArrival] = useState<Dayjs | null>(null);
  const [planMode, setPlanMode] = useState("sea");
  const [planSupplier, setPlanSupplier] = useState<string | undefined>();
  const [planNote, setPlanNote] = useState("");
  // —— 取消计划 ——
  const [cancelTarget, setCancelTarget] = useState<Plan | null>(null);
  const [cancelReason, setCancelReason] = useState("");

  const createPlan = async () => {
    if (!planSku || planQty <= 0) {
      message.warning("SKU 与数量必填");
      return;
    }
    setBusy(true);
    try {
      const res = await api.post<Plan>("/purchasing/plans", {
        sku: planSku,
        warehouse_code: planWarehouse,
        qty: planQty,
        planned_arrival_date: planArrival ? planArrival.format("YYYY-MM-DD") : undefined,
        mode: planMode,
        supplier_code: planSupplier,
        note: planNote || undefined,
      });
      message.success(`已建计划 ${res.data.plan_no}`);
      setPlanOpen(false);
      setPlanSku(undefined);
      setPlanQty(500);
      setPlanArrival(null);
      setPlanNote("");
      reload();
    } catch (caught: any) {
      message.error(caught.message || "新建计划失败");
    } finally {
      setBusy(false);
    }
  };

  const convertPlan = async (plan: Plan) => {
    setBusy(true);
    try {
      const res = await api.post<{ po_no: string; next: string }>(`/purchasing/plans/${plan.plan_no}/convert`, {});
      message.success(`已转采购单 ${res.data.po_no}（草稿，还需提交审批）`);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "转单失败");
    } finally {
      setBusy(false);
    }
  };

  const cancelPlan = async () => {
    if (!cancelTarget || cancelReason.trim().length < 4) {
      message.warning("取消原因至少 4 个字——不写原因的取消就是一条死数据");
      return;
    }
    setBusy(true);
    try {
      await api.post(`/purchasing/plans/${cancelTarget.plan_no}/cancel`, { reason: cancelReason.trim() });
      message.success(`计划 ${cancelTarget.plan_no} 已取消`);
      setCancelTarget(null);
      setCancelReason("");
      reload();
    } catch (caught: any) {
      message.error(caught.message || "取消失败");
    } finally {
      setBusy(false);
    }
  };

  if (loading && !data) return <LoadingState tip="正在读取订单信息…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { lines, plans, arrivals, products, suppliers } = data;
  const builtOptions = products.map((item) => ({
    value: item.sku,
    label: `${item.sku} · ${item.title_cn || ""}`,
  }));
  const supplierOptions = suppliers.map((item) => ({ value: item.code, label: `${item.name}（${item.code}）` }));

  const lineTable = (
    <Table<OrderLine>
      size="small"
      rowKey="line_id"
      dataSource={lines.items}
      pagination={{ pageSize: 15, size: "small", showSizeChanger: false }}
      scroll={{ x: 1680 }}
      locale={{ emptyText: "还没有采购单：先在「采购管理」从净需求下单，或在「采购计划」转单" }}
      columns={[
        { title: "订单号", dataIndex: "po_no", width: 128, className: "mono", fixed: "left" },
        {
          title: "商品",
          width: 190,
          fixed: "left",
          render: (_: unknown, row) => (
            <div>
              <div className="mono" style={{ fontSize: 12 }}>
                {row.sku}
              </div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.product_title}
              </Text>
            </div>
          ),
        },
        { title: "订购", dataIndex: "qty_ordered", width: 72, align: "right" },
        { title: "已发", dataIndex: "qty_shipped", width: 68, align: "right" },
        {
          title: "已收",
          dataIndex: "qty_received",
          width: 68,
          align: "right",
          render: (v: number, row) => <span style={{ color: v >= row.qty_ordered && v > 0 ? "#389e0d" : undefined }}>{v}</span>,
        },
        {
          title: "未到",
          dataIndex: "qty_open",
          width: 68,
          align: "right",
          render: (v: number) => <span style={{ color: v > 0 ? "#d46b08" : "#8c8c8c" }}>{v}</span>,
        },
        {
          title: "计划（下单 → 预定到仓 → 预定可售）",
          width: 240,
          render: (_: unknown, row) => (
            <div style={{ fontSize: 12 }}>
              <div>下单 {row.ordered_at}</div>
              <div>
                <Text type={row.arrival_delayed ? "danger" : "secondary"}>
                  到仓 {row.expected_arrival_date || "未排期"}
                  {row.arrival_delayed ? "（延误）" : ""}
                </Text>
              </div>
              <Text type="secondary">可售 {row.expected_sellable_date || "—"}</Text>
            </div>
          ),
        },
        {
          title: "目前状态",
          width: 150,
          render: (_: unknown, row) => (
            <Space size={4} wrap>
              <Tag color={LINE_STATUS_COLOR[row.line_status] || "default"}>{row.line_status_label}</Tag>
              <Tag color={ORDER_STATUS_COLOR[row.order_status] || "default"}>{row.order_status_label}</Tag>
            </Space>
          ),
        },
        {
          title: "发货方",
          width: 150,
          render: (_: unknown, row) => (
            <div>
              <div>{row.supplier.name || "—"}</div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.supplier.code || ""}
              </Text>
            </div>
          ),
        },
        {
          title: "发到哪",
          width: 140,
          render: (_: unknown, row) => (
            <div>
              <div>{row.warehouse.name}</div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.warehouse.code} · {row.mode_label}
              </Text>
            </div>
          ),
        },
        {
          title: "货款",
          width: 110,
          align: "right",
          render: (_: unknown, row) => (
            <div>
              <span>{Number(row.fees.goods.amount).toLocaleString("en-US", { maximumFractionDigits: 2 })}</span>
              <Text type="secondary" style={{ fontSize: 11, marginLeft: 3 }}>
                {row.fees.goods.currency}
              </Text>
            </div>
          ),
        },
        {
          title: "实际请款",
          width: 110,
          align: "right",
          render: (_: unknown, row) => <FeeCell block={row.fees.requested} />,
        },
        {
          title: "头程运费",
          width: 110,
          align: "right",
          render: (_: unknown, row) => <FeeCell block={row.fees.freight} />,
        },
        {
          title: "关税杂费",
          width: 110,
          align: "right",
          render: (_: unknown, row) => <FeeCell block={row.fees.other} />,
        },
        {
          title: "经手人",
          width: 210,
          render: (_: unknown, row) => (
            <div style={{ fontSize: 12 }}>
              <div>
                下单：<Text strong>{row.handlers.ordered_by || "—"}</Text>
              </div>
              <Text type="secondary">
                审批：{row.handlers.approved_by.length ? row.handlers.approved_by.join("、") : "未审批"}
              </Text>
              {row.handlers.received_by.length ? (
                <div>
                  <Text type="secondary">收货：{row.handlers.received_by.join("、")}</Text>
                </div>
              ) : null}
            </div>
          ),
        },
      ]}
    />
  );

  const planTable = (
    <Table<Plan>
      size="small"
      rowKey="plan_no"
      dataSource={plans.items}
      pagination={{ pageSize: 10, size: "small" }}
      scroll={{ x: 1280 }}
      locale={{ emptyText: "还没有采购计划：计划是下单前的意向，确认后转采购单" }}
      columns={[
        { title: "计划号", dataIndex: "plan_no", width: 130, className: "mono" },
        {
          title: "商品",
          width: 190,
          render: (_: unknown, row) => (
            <div>
              <div className="mono" style={{ fontSize: 12 }}>
                {row.sku}
              </div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.product_title}
              </Text>
            </div>
          ),
        },
        { title: "数量", dataIndex: "qty", width: 80, align: "right" },
        {
          title: "计划到仓",
          dataIndex: "planned_arrival_date",
          width: 110,
          render: (v: string | null) => v || <Text type="secondary">未排期</Text>,
        },
        { title: "运输", dataIndex: "mode_label", width: 80 },
        {
          title: "意向供应商",
          width: 150,
          render: (_: unknown, row) => row.supplier.name || <Text type="secondary">转单时按报价解析</Text>,
        },
        {
          title: "预估货款",
          width: 120,
          align: "right",
          render: (_: unknown, row) => (
            <span>
              {Number(row.est_amount.amount).toLocaleString("en-US", { maximumFractionDigits: 2 })}
              <Text type="secondary" style={{ fontSize: 11, marginLeft: 3 }}>
                {row.est_amount.currency}
              </Text>
            </span>
          ),
        },
        {
          title: "状态",
          width: 120,
          render: (_: unknown, row) => (
            <Space size={4} direction="vertical">
              <Tag color={PLAN_STATUS_COLOR[row.status] || "default"}>{row.status_label}</Tag>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.source === "suggestion" ? "来自采购建议" : "手工新建"} · {row.created_by}
              </Text>
            </Space>
          ),
        },
        {
          title: "去向 / 原因",
          width: 200,
          render: (_: unknown, row) =>
            row.converted_po_no ? (
              <Tag color="green" className="mono">
                {row.converted_po_no}
              </Tag>
            ) : row.cancel_reason ? (
              <Tooltip title={row.cancel_reason}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {row.cancel_reason}
                </Text>
              </Tooltip>
            ) : (
              <Text type="secondary">—</Text>
            ),
        },
        {
          title: "操作",
          width: 170,
          render: (_: unknown, row) =>
            row.status === "planned" && canDraft ? (
              <Space size={6}>
                <Button size="small" type="primary" disabled={busy} onClick={() => convertPlan(row)}>
                  转采购单
                </Button>
                <Button size="small" disabled={busy} onClick={() => setCancelTarget(row)}>
                  取消
                </Button>
              </Space>
            ) : (
              <Text type="secondary" style={{ fontSize: 12 }}>
                —
              </Text>
            ),
        },
      ]}
    />
  );

  const arrivalTable = (
    <Table<Arrival>
      size="small"
      rowKey={(row) => `${row.source}-${row.ref_no}-${row.sku}`}
      dataSource={arrivals.items}
      pagination={{ pageSize: 15, size: "small", showSizeChanger: false }}
      scroll={{ x: 1180 }}
      locale={{ emptyText: "没有待到的货：在途与计划的预定都清空了" }}
      columns={[
        {
          title: "预定到仓日",
          dataIndex: "expected_date",
          width: 130,
          render: (v: string | null, row) =>
            v ? (
              <span style={{ color: row.delay_days > 0 ? "#cf1322" : undefined }}>
                {v}
                {row.delay_days > 0 ? `（延误 ${row.delay_days} 天）` : ""}
              </span>
            ) : (
              <Text type="secondary">未排期</Text>
            ),
        },
        {
          title: "来源",
          width: 130,
          render: (_: unknown, row) => (
            <Tag color={row.source === "po" ? "blue" : "default"}>{row.kind}</Tag>
          ),
        },
        { title: "单号", dataIndex: "ref_no", width: 130, className: "mono" },
        {
          title: "商品",
          width: 190,
          render: (_: unknown, row) => (
            <div>
              <div className="mono" style={{ fontSize: 12 }}>
                {row.sku}
              </div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.product_title}
              </Text>
            </div>
          ),
        },
        { title: "预定数量", dataIndex: "qty", width: 90, align: "right" },
        {
          title: "到哪个仓",
          width: 130,
          render: (_: unknown, row) => row.warehouse.name,
        },
        { title: "发货方", width: 150, render: (_: unknown, row) => row.supplier.name || "—" },
        { title: "运输", dataIndex: "mode_label", width: 80 },
        {
          title: "赶缺口",
          width: 130,
          render: (_: unknown, row) =>
            row.gap_date ? (
              <Tooltip title={`该 SKU 断货推演缺口日为 ${row.gap_date}`}>
                <Tag color={row.covers_gap ? "green" : "red"}>{row.covers_gap ? "赶得上" : "赶不上"}</Tag>
              </Tooltip>
            ) : (
              <Text type="secondary">无缺口</Text>
            ),
        },
      ]}
    />
  );

  const plannedCount = plans.summary.by_status.planned || 0;
  const convertedCount = plans.summary.by_status.converted || 0;
  const cancelledCount = plans.summary.by_status.cancelled || 0;

  return (
    <div>
      <PageTitle
        title="订单信息"
        desc="采购单逐行明细：商品、数量、计划时间、状态、发货方、目的仓、各阶段费用与经手人；采购计划与到货预定同页可查"
      />
      <Tabs
        defaultActiveKey="lines"
        items={[
          {
            key: "lines",
            label: `订单明细（${lines.total}）`,
            children: (
              <>
                <Alert
                  type="info"
                  showIcon
                  style={{ marginBottom: 12 }}
                  message="一行 = 一张采购单的一个 SKU。货款按下单口径（单价×订购量）；实际请款来自挂单请款单，头程运费与关税杂费按最新汇率折美元——悬停看分币种明细。经手人来自审批发起、审批签字与入库卡点检查，基线历史单未记录时显示 —。"
                />
                {lineTable}
              </>
            ),
          },
          {
            key: "plans",
            label: `采购计划（${plannedCount}）`,
            children: (
              <>
                <div style={{ display: "flex", gap: 12, marginBottom: 12, flexWrap: "wrap" }}>
                  <KpiCard title="计划中" value={plannedCount} suffix="单" hint="转采购单后进入审批" />
                  <KpiCard title="已转采购单" value={convertedCount} suffix="单" hint="计划 → 草稿 → 审批 → 在途" />
                  <KpiCard title="已取消" value={cancelledCount} suffix="单" hint="取消必留原因" />
                  <div style={{ flex: 1, display: "flex", justifyContent: "flex-end", alignItems: "flex-start" }}>
                    {canDraft ? (
                      <Button type="primary" icon={<PlusOutlined />} onClick={() => setPlanOpen(true)}>
                        新建采购计划
                      </Button>
                    ) : (
                      <Text type="secondary">只读：采购计划归采购（purchase:draft）</Text>
                    )}
                  </div>
                </div>
                {planTable}
              </>
            ),
          },
          {
            key: "arrivals",
            label: `到货预定（${arrivals.summary.total_rows}）`,
            children: (
              <>
                <div style={{ display: "flex", gap: 12, marginBottom: 12, flexWrap: "wrap" }}>
                  <KpiCard title="预定总件数" value={arrivals.summary.total_qty.toLocaleString()} suffix="件" />
                  <KpiCard
                    title="已延误"
                    value={arrivals.summary.delayed_rows}
                    suffix="行"
                    tone={arrivals.summary.delayed_rows > 0 ? "danger" : "normal"}
                    hint="预定到仓日已过仍未收齐"
                  />
                  <KpiCard
                    title="未排期"
                    value={arrivals.summary.missing_eta_rows}
                    suffix="行"
                    tone={arrivals.summary.missing_eta_rows > 0 ? "warn" : "normal"}
                    hint="连预定日期都没有的货最危险"
                  />
                  <div style={{ flex: 1 }} />
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    基准日 {arrivals.as_of} · 蓝色=已下单的确定预定，灰色=计划意向
                  </Text>
                </div>
                {arrivalTable}
              </>
            ),
          },
        ]}
      />

      <Modal
        title="新建采购计划"
        open={planOpen}
        onCancel={() => setPlanOpen(false)}
        onOk={createPlan}
        confirmLoading={busy}
        okText="创建"
        destroyOnClose
      >
        <Space direction="vertical" style={{ width: "100%" }} size={10}>
          <div>
            <Text type="secondary">商品（仅已建档 SKU）</Text>
            <Select
              showSearch
              optionFilterProp="label"
              style={{ width: "100%" }}
              placeholder="选择已建档的 SKU"
              value={planSku}
              onChange={setPlanSku}
              options={builtOptions}
            />
          </div>
          <Space size={10} style={{ width: "100%" }}>
            <div style={{ flex: 1 }}>
              <Text type="secondary">数量</Text>
              <InputNumber min={1} style={{ width: "100%" }} value={planQty} onChange={(v) => setPlanQty(v || 1)} />
            </div>
            <div style={{ flex: 1 }}>
              <Text type="secondary">目的仓</Text>
              <Select
                style={{ width: "100%" }}
                value={planWarehouse}
                onChange={setPlanWarehouse}
                options={[
                  { value: "WH-A", label: "WH-A 美西仓" },
                  { value: "WH-B", label: "WH-B 美东仓" },
                ]}
              />
            </div>
          </Space>
          <Space size={10} style={{ width: "100%" }}>
            <div style={{ flex: 1 }}>
              <Text type="secondary">计划到仓日（留空按交期推算）</Text>
              <DatePicker
                style={{ width: "100%" }}
                value={planArrival}
                onChange={(v) => setPlanArrival(v)}
                disabledDate={(current) => current && current < dayjs().startOf("day")}
              />
            </div>
            <div style={{ flex: 1 }}>
              <Text type="secondary">运输方式</Text>
              <Select
                style={{ width: "100%" }}
                value={planMode}
                onChange={setPlanMode}
                options={[
                  { value: "sea", label: "海运" },
                  { value: "air", label: "空运" },
                  { value: "rail", label: "铁运" },
                  { value: "express", label: "快递" },
                ]}
              />
            </div>
          </Space>
          <div>
            <Text type="secondary">意向供应商（可空，转单时按报价解析）</Text>
            <Select
              allowClear
              showSearch
              optionFilterProp="label"
              style={{ width: "100%" }}
              placeholder="不选则按比价规则确定"
              value={planSupplier}
              onChange={setPlanSupplier}
              options={supplierOptions}
            />
          </div>
          <div>
            <Text type="secondary">备注</Text>
            <Input value={planNote} onChange={(e) => setPlanNote(e.target.value)} placeholder="例如：为黑五备货" />
          </div>
        </Space>
      </Modal>

      <Modal
        title={`取消计划 ${cancelTarget?.plan_no || ""}`}
        open={!!cancelTarget}
        onCancel={() => setCancelTarget(null)}
        onOk={cancelPlan}
        confirmLoading={busy}
        okText="确认取消"
        okButtonProps={{ danger: true, disabled: cancelReason.trim().length < 4 }}
        destroyOnClose
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 10 }}
          message="取消是终态，不可恢复；原因会随计划留痕，半年后复盘时靠它回答“这个品为什么没补”。"
        />
        <Input.TextArea
          rows={3}
          value={cancelReason}
          onChange={(e) => setCancelReason(e.target.value)}
          placeholder="取消原因（至少 4 个字），例如：竞品降价，暂缓补货"
        />
      </Modal>
    </div>
  );
}
