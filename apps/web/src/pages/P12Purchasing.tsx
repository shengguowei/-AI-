import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Col,
  DatePicker,
  Input,
  InputNumber,
  Modal,
  Radio,
  Row,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { PlusOutlined, ShoppingCartOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, LevelTag, MoneyText } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text } = Typography;

/**
 * 采购部工作台。
 *
 * 三块内容对应采购员一天的三个动作：看净需求 → 下单 → 追在途。
 * 建议是**每次现算**的：净需求随销量与在途每天在变，存下来第二天就是错的。
 * 只有"下单"落库，落的是 `inbound_order`——采购单在真实系统里就是入库单的
 * 前置状态，另建一张表会立刻出现两张表谁是真值的问题。
 */

/** 报价候选（PO-09）。同一张报价单可能带阶梯起订量，min_qty 是该价格的门槛。 */
type QuoteCandidate = {
  quote_no: string;
  supplier_code: string;
  supplier_name: string;
  currency: string;
  unit_price: string;
  min_qty: number;
  tier_note: string | null;
  leadtime_days: number | null;
  leadtime_source: string | null;
  on_time_rate: number | null;
  valid_from: string;
  valid_to: string | null;
  source: string;
  reason?: string;
};

type QuoteBlock = {
  sku: string;
  basis: { as_of: string; qty: number; currency: string; rule: string };
  candidates: QuoteCandidate[];
  expired: QuoteCandidate[];
  excluded: QuoteCandidate[];
  below_min: QuoteCandidate[];
  best_price: QuoteCandidate | null;
  best_leadtime: QuoteCandidate | null;
  comparable: boolean;
  tradeoff: string | null;
};

type Suggestion = {
  sku: string;
  warehouse_code: string;
  level: string;
  available_qty: number;
  in_transit_qty: number;
  daily_qty: number;
  coverage_days: number | null;
  gap_date: string | null;
  gap_qty: number;
  target_days: number;
  target_qty: number;
  net_need: number;
  moq: number;
  order_qty: number;
  supplier: { code: string | null; name: string | null; leadtime_days: number | null; on_time_rate: number | null };
  expected_arrival: string | null;
  unit_cost: string;
  amount: { amount: string; currency: string };
  feasible: boolean;
  conflicts: string[];
  /** 净需求为 0 时后端不给比价：不需要买的行列出候选只会误导人换供应商 */
  quotes?: QuoteBlock | null;
};

type SuggestionPayload = {
  items: Suggestion[];
  summary: { sku_count: number; need_order: number; conflict_count: number; amount: { amount: string; currency: string } };
  target_coverage_days: number;
};

type OrderLine = {
  line_id: string;
  sku: string;
  qty_ordered: number;
  qty_shipped: number;
  qty_received: number;
  qty_open: number;
  unit_cost: string;
  expected_arrival_date: string | null;
  mode: string;
  status: string;
};

type OrderRow = {
  po_no: string;
  order_id: string;
  status: string;
  warehouse_code: string;
  supplier: { code: string | null; name: string | null };
  currency: string;
  line_count: number;
  qty_ordered: number;
  qty_open: number;
  amount: string;
  eta: string | null;
  delay_days: number;
  modes: string[];
  lines: OrderLine[];
  /** 审批进度：分级审批后采购员最关心"卡在谁那里"，而不是"待审批"三个字 */
  approval?: {
    approval_no: string;
    status: string;
    level_total: number;
    current_level: number | null;
    current_label: string | null;
    expires_at: string;
  } | null;
  approval_no?: string | null;
};

type SupplierRow = {
  code: string;
  name: string;
  country: string | null;
  currency: string;
  leadtime_mean: number;
  leadtime_p90: number;
  on_time_rate: number;
  moq: number;
  po_count: number;
  open_qty: number;
  stability: number;
};

/** SKU 档案（/catalog/products）：新建采购单只能从已建档的 SKU 里选。 */
type SkuOption = {
  sku: string;
  title_cn: string | null;
  warehouse_code: string;
  supplier: { code: string | null; name: string | null };
  unit_price: string | null;
  moq: number | null;
  leadtime_days: number | null;
  purchasable: boolean;
};

const STATUS_LABELS: Record<string, { label: string; color: string }> = {
  draft: { label: "草稿", color: "default" },
  pending_approval: { label: "待审批", color: "orange" },
  approved: { label: "已批准", color: "green" },
  rejected: { label: "已驳回", color: "red" },
  shipped: { label: "已发运", color: "blue" },
  in_transit: { label: "在途", color: "blue" },
  arrived: { label: "已到仓", color: "cyan" },
  received: { label: "已收货", color: "green" },
  open: { label: "开放", color: "default" },
};

export default function P12Purchasing() {
  const { has } = useAuth();
  const canDraft = has("purchase:draft");
  const canSubmit = has("purchase:submit");

  const { data, error, loading, reload } = useAsync(async () => {
    const [suggestions, orders, suppliers, products] = await Promise.all([
      api.get<SuggestionPayload>("/purchasing/suggestions"),
      api.get<{ items: OrderRow[] }>("/purchasing/orders"),
      api.get<{ items: SupplierRow[] }>("/purchasing/suppliers"),
      api.get<{ items: SkuOption[] }>("/catalog/products"),
    ]);
    return {
      suggestions: suggestions.data,
      orders: orders.data.items,
      suppliers: suppliers.data.items,
      products: products.data.items,
    };
  }, []);

  const [target, setTarget] = useState<Suggestion | null>(null);
  const [qty, setQty] = useState<number>(0);
  const [force, setForce] = useState(false);
  const [eta, setEta] = useState<string | null>(null);
  // 选中的报价单号。默认不填 = 沿用批次成本口径；一旦选中，金额与供应商都跟着这张报价走，
  // 因为"按 A 家的价却向 B 家下单"在结算时没法解释。
  const [quoteNo, setQuoteNo] = useState<string | undefined>(undefined);
  const [busy, setBusy] = useState(false);

  // 手工建单：不从建议行点进来的单（主动备货、给新品打首批）。
  // 它必须能存在，否则"建议里没有但确实要买"的货只能在线下 Excel 里下单——
  // 那正是这套系统要消灭的东西。区别只在于：这类单会被标记 manual 并进审计。
  const [manualOpen, setManualOpen] = useState(false);
  const [mSku, setMSku] = useState<string | undefined>();
  const [mQty, setMQty] = useState<number>(1);
  const [mWarehouse, setMWarehouse] = useState("WH-A");
  const [mEta, setMEta] = useState<string | null>(null);
  const [mNote, setMNote] = useState("");

  const openDraft = (row: Suggestion) => {
    setTarget(row);
    setQty(row.order_qty || 1);
    setForce(false);
    setEta(row.expected_arrival);
    setQuoteNo(undefined);
  };

  const submitDraft = async () => {
    if (!target) return;
    setBusy(true);
    try {
      const res = await api.post<{ po_no: string; conflicts: string[]; unit_cost: string; cost_source: string; supplier: { name: string } }>(
        "/purchasing/orders",
        {
          sku: target.sku,
          warehouse_code: target.warehouse_code,
          qty,
          expected_arrival_date: eta,
          force,
          quote_no: quoteNo,
        },
      );
      const byQuote = quoteNo ? "（按报价计价）" : "（按历史批次成本计价）";
      message.success(
        `已生成采购单 ${res.data.po_no}，状态为草稿，需再提交审批${byQuote} · 向 ${res.data.supplier.name} 采购`,
      );
      setTarget(null);
      reload();
    } catch (caught: any) {
      // 422 带冲突清单时，把后端给的原因原样显示——它比"下单失败"有用一百倍
      message.error(caught.message || "下单失败");
      if (caught.details?.conflicts) setForce(false);
    } finally {
      setBusy(false);
    }
  };

  const submitManual = async () => {
    if (!mSku) {
      message.warning("先选一个已建档的 SKU：没有档案的品没有单价与供应商，下不了单");
      return;
    }
    setBusy(true);
    try {
      const res = await api.post<{ po_no: string; supplier: { name: string }; unit_cost: string; manual: boolean }>(
        "/purchasing/orders",
        {
          sku: mSku,
          warehouse_code: mWarehouse,
          qty: mQty,
          expected_arrival_date: mEta,
          note: mNote,
          manual: true,
        },
      );
      message.success(
        `已生成采购单 ${res.data.po_no}（手工建单，已进审计）· 向 ${res.data.supplier.name} 采购 · 单价 ${Number(res.data.unit_cost).toFixed(2)}`,
      );
      setManualOpen(false);
      setMSku(undefined);
      setMNote("");
      reload();
    } catch (caught: any) {
      message.error(caught.message || "建单失败");
    } finally {
      setBusy(false);
    }
  };

  const submitApproval = async (poNo: string) => {
    setBusy(true);
    try {
      const res = await api.post<{ approval_no: string; next: string; steps: { label: string }[] }>(
        `/purchasing/orders/${poNo}/submit`,
      );
      // 提交后必须告诉采购员"要几级、现在等谁"：分级审批下，"已提交"三个字
      // 不足以让人判断这单多久能批下来。
      message.success(`已提交 ${res.data.steps.length} 级审批：${res.data.approval_no} · ${res.data.next}`);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "提交失败");
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <LoadingState tip="正在计算净需求…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { suggestions, orders, suppliers, products } = data;

  const suggestionTable = (
    <Table<Suggestion>
      size="small"
      rowKey={(row) => `${row.sku}-${row.warehouse_code}`}
      dataSource={suggestions.items}
      pagination={{ pageSize: 12, size: "small" }}
      scroll={{ x: 1400 }}
      locale={{ emptyText: "当前没有需要补货的 SKU" }}
      columns={[
        {
          title: "等级",
          dataIndex: "level",
          width: 76,
          fixed: "left",
          render: (value: string) => <LevelTag level={value} />,
        },
        { title: "SKU", dataIndex: "sku", width: 92, fixed: "left", className: "mono" },
        { title: "仓", dataIndex: "warehouse_code", width: 66 },
        { title: "可用", dataIndex: "available_qty", width: 78, align: "right" },
        { title: "在途", dataIndex: "in_transit_qty", width: 78, align: "right" },
        {
          title: "覆盖",
          dataIndex: "coverage_days",
          width: 84,
          align: "right",
          render: (value: number | null) => (value === null ? "—" : `${value.toFixed(1)} 天`),
        },
        { title: "缺口日", dataIndex: "gap_date", width: 104, render: (value: string | null) => value || "—" },
        {
          title: "净需求",
          dataIndex: "net_need",
          width: 88,
          align: "right",
          render: (value: number) => <Text strong>{value}</Text>,
        },
        { title: "MOQ", dataIndex: "moq", width: 76, align: "right" },
        {
          title: "建议下单",
          dataIndex: "order_qty",
          width: 96,
          align: "right",
          render: (value: number) => <Text strong>{value || "—"}</Text>,
        },
        {
          title: "供应商 / 交期",
          width: 168,
          render: (_: unknown, row) => (
            <div>
              <div style={{ fontSize: 12 }}>{row.supplier.name || "—"}</div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.supplier.leadtime_days ? `均值 ${row.supplier.leadtime_days} 天` : "交期缺失"}
                {row.supplier.on_time_rate ? ` · 准时 ${(row.supplier.on_time_rate * 100).toFixed(0)}%` : ""}
              </Text>
            </div>
          ),
        },
        { title: "预计到货", dataIndex: "expected_arrival", width: 104, render: (value: string | null) => value || "—" },
        {
          title: "金额",
          dataIndex: "amount",
          width: 116,
          align: "right",
          render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
        },
        {
          // 比价列（PO-09）：一眼看到"最便宜的是谁、最快的是谁、二者差多少"。
          // 只写一个最低价是不够的——采购真正要权衡的是"省下的钱 vs 晚到的天数"，
          // 而这个取舍必须在不点开任何东西的情况下就能看见。
          title: "供应商比价",
          width: 210,
          render: (_: unknown, row: Suggestion) => {
            const block = row.quotes;
            if (!block || !block.best_price) {
              return (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  无有效报价
                </Text>
              );
            }
            const cheap = block.best_price;
            const fast = block.best_leadtime;
            const onlyOne = !fast || fast.quote_no === cheap.quote_no;
            return (
              <div>
                <Space size={4} wrap>
                  <Tooltip title={`${cheap.supplier_name} · ${cheap.quote_no} · 有效期至 ${cheap.valid_to || "长期"}`}>
                    <Tag color="green" bordered={false} style={{ fontSize: 11 }}>
                      最低 {Number(cheap.unit_price).toFixed(2)}
                    </Tag>
                  </Tooltip>
                  {fast && fast.quote_no !== cheap.quote_no ? (
                    <Tooltip title={`${fast.supplier_name} · ${fast.leadtime_days} 天到货`}>
                      <Tag color="blue" bordered={false} style={{ fontSize: 11 }}>
                        最快 {fast.leadtime_days} 天
                      </Tag>
                    </Tooltip>
                  ) : null}
                  {onlyOne ? (
                    <Tag bordered={false} style={{ fontSize: 11 }}>
                      单一候选
                    </Tag>
                  ) : null}
                </Space>
                {block.tradeoff ? (
                  <div style={{ fontSize: 11, color: "#8c8c8c", marginTop: 2 }}>{block.tradeoff}</div>
                ) : null}
              </div>
            );
          },
        },
        {
          title: "可行性",
          width: 108,
          render: (_: unknown, row) =>
            row.conflicts.length ? (
              <Tooltip
                title={
                  <div>
                    {row.conflicts.map((item) => (
                      <div key={item}>· {item}</div>
                    ))}
                  </div>
                }
              >
                <Tag color="orange" style={{ cursor: "help" }}>
                  {row.conflicts.length} 项冲突
                </Tag>
              </Tooltip>
            ) : (
              <Tag color="green">可行</Tag>
            ),
        },
        {
          title: "操作",
          width: 104,
          fixed: "right",
          render: (_: unknown, row) =>
            canDraft ? (
              <Button size="small" type="link" icon={<ShoppingCartOutlined />} onClick={() => openDraft(row)}>
                下单
              </Button>
            ) : (
              <Text type="secondary" style={{ fontSize: 12 }}>
                只读
              </Text>
            ),
        },
      ]}
      // 展开行列出全部报价候选，包括被排除的三类。
      // 被排除的必须看得见：看到"某家 24.10 却没进候选"而不知道它已过期，
      // 用户只会认为界面漏了它，然后去线下打电话询价——系统就白做了。
      expandable={{
        rowExpandable: (row) => Boolean(row.quotes?.candidates?.length || row.quotes?.expired?.length),
        expandedRowRender: (row) => {
          const block = row.quotes;
          if (!block) return null;
          const rows: { label: string; row: QuoteCandidate }[] = [
            ...block.candidates.map((item) => ({ label: "候选", row: item })),
            ...block.expired.map((item) => ({ label: "已排除", row: item })),
            ...block.below_min.map((item) => ({ label: "已排除", row: item })),
            ...block.excluded.map((item) => ({ label: "已排除", row: item })),
          ];
          return (
            <div style={{ padding: "4px 8px 8px", maxWidth: 880 }}>
              <div style={{ fontSize: 11.5, color: "#8c8c8c", marginBottom: 6 }}>
                报价口径：{block.basis.rule}
                <span style={{ marginLeft: 8 }}>
                  基准 {block.basis.as_of} · {block.basis.qty} 件 · {block.basis.currency}
                </span>
              </div>
              <Table<{ label: string; row: QuoteCandidate }>
                size="small"
                pagination={false}
                rowKey={(item) => item.row.quote_no}
                dataSource={rows}
                columns={[
                  {
                    title: "状态",
                    dataIndex: "label",
                    width: 84,
                    render: (value: string, item) =>
                      value === "候选" ? (
                        <Tag color="green" bordered={false}>
                          候选
                        </Tag>
                      ) : (
                        <Tooltip title={item.row.reason}>
                          <Tag color="default" bordered={false} style={{ cursor: "help" }}>
                            已排除
                          </Tag>
                        </Tooltip>
                      ),
                  },
                  {
                    title: "供应商",
                    width: 190,
                    render: (_: unknown, item) => (
                      <div>
                        <div style={{ fontSize: 12 }}>{item.row.supplier_name}</div>
                        <Text type="secondary" style={{ fontSize: 11 }} className="mono">
                          {item.row.supplier_code} · {item.row.quote_no}
                        </Text>
                      </div>
                    ),
                  },
                  {
                    title: "单价",
                    dataIndex: ["row", "unit_price"],
                    width: 96,
                    align: "right",
                    render: (_: unknown, item) => (
                      <Text delete={item.label !== "候选"} style={{ fontSize: 12 }}>
                        {Number(item.row.unit_price).toFixed(2)} {item.row.currency}
                      </Text>
                    ),
                  },
                  {
                    title: "起订量",
                    dataIndex: ["row", "min_qty"],
                    width: 82,
                    align: "right",
                    render: (_: unknown, item) => (item.row.min_qty ? `${item.row.min_qty}` : "不限"),
                  },
                  {
                    title: "交期",
                    width: 92,
                    align: "right",
                    render: (_: unknown, item) =>
                      item.row.leadtime_days === null ? (
                        "—"
                      ) : (
                        <Tooltip
                          title={
                            item.row.leadtime_source === "quote" ? "报价单承诺交期" : "取自供应商档案历史均值"
                          }
                        >
                          <span style={{ fontSize: 12 }}>{item.row.leadtime_days} 天</span>
                        </Tooltip>
                      ),
                  },
                  {
                    title: "准点率",
                    width: 82,
                    align: "right",
                    render: (_: unknown, item) =>
                      item.row.on_time_rate === null ? "—" : `${(item.row.on_time_rate * 100).toFixed(0)}%`,
                  },
                  {
                    title: "有效期",
                    width: 150,
                    render: (_: unknown, item) => (
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {item.row.valid_from} ~ {item.row.valid_to || "长期"}
                      </Text>
                    ),
                  },
                ]}
              />
            </div>
          );
        },
      }}
    />
  );

  const orderTable = (
    <Table<OrderRow>
      size="small"
      rowKey="po_no"
      dataSource={orders}
      pagination={{ pageSize: 10, size: "small" }}
      scroll={{ x: 1230 }}
      locale={{ emptyText: "还没有采购单" }}
      expandable={{
        expandedRowRender: (row) => (
          <Table<OrderLine>
            size="small"
            rowKey="line_id"
            dataSource={row.lines}
            pagination={false}
            columns={[
              { title: "SKU", dataIndex: "sku", width: 100, className: "mono" },
              { title: "订", dataIndex: "qty_ordered", width: 80, align: "right" },
              { title: "已发", dataIndex: "qty_shipped", width: 80, align: "right" },
              { title: "已收", dataIndex: "qty_received", width: 80, align: "right" },
              { title: "未到", dataIndex: "qty_open", width: 80, align: "right" },
              { title: "单价", dataIndex: "unit_cost", width: 90, align: "right" },
              { title: "预计到货", dataIndex: "expected_arrival_date", width: 110 },
              { title: "运输", dataIndex: "mode", width: 70 },
              { title: "行状态", dataIndex: "status", width: 90 },
            ]}
          />
        ),
      }}
      columns={[
        { title: "采购单号", dataIndex: "po_no", width: 150, className: "mono", fixed: "left" },
        { title: "供应商", width: 190, render: (_: unknown, row) => row.supplier.name || "—" },
        { title: "仓", dataIndex: "warehouse_code", width: 66 },
        {
          title: "状态",
          dataIndex: "status",
          width: 96,
          render: (value: string) => {
            const meta = STATUS_LABELS[value] || { label: value, color: "default" };
            return <Tag color={meta.color}>{meta.label}</Tag>;
          },
        },
        { title: "行数", dataIndex: "line_count", width: 68, align: "right" },
        { title: "订购", dataIndex: "qty_ordered", width: 82, align: "right" },
        { title: "未到", dataIndex: "qty_open", width: 82, align: "right" },
        {
          title: "金额",
          dataIndex: "amount",
          width: 120,
          align: "right",
          render: (value: string) => <MoneyText value={value} />,
        },
        {
          title: "ETA",
          dataIndex: "eta",
          width: 106,
          render: (value: string | null, row) =>
            value ? (
              <Space size={4}>
                <span>{value}</span>
                {row.delay_days > 0 ? <Tag color="red">延 {row.delay_days} 天</Tag> : null}
              </Space>
            ) : (
              "—"
            ),
        },
        {
          title: "审批进度",
          width: 150,
          render: (_: unknown, row) => {
            const approval = row.approval;
            // 没有审批单 = 还没提交；提交了但停在半路 = 卡在某级。两种都写清楚，
            // 只写"待审批"会让人以为单子还在等人，其实可能是没人有权批。
            if (!approval) {
              return (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  未发起
                </Text>
              );
            }
            if (approval.current_level) {
              const done = approval.current_level - 1;
              return (
                <Space size={4}>
                  <Tag bordered={false} color="processing" style={{ fontSize: 11 }}>
                    {done}/{approval.level_total}
                  </Tag>
                  <Text style={{ fontSize: 12 }}>{approval.current_label}</Text>
                </Space>
              );
            }
            return (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {approval.level_total ? `已终结 · ${approval.level_total} 级` : "单级审批"}
              </Text>
            );
          },
        },
        {
          title: "操作",
          width: 116,
          fixed: "right",
          render: (_: unknown, row) =>
            row.status === "draft" && canSubmit ? (
              <Button size="small" type="primary" ghost loading={busy} onClick={() => submitApproval(row.po_no)}>
                提交审批
              </Button>
            ) : row.status === "draft" ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                无提交权
              </Text>
            ) : (
              <Text type="secondary" style={{ fontSize: 12 }}>
                —
              </Text>
            ),
        },
      ]}
    />
  );

  const supplierTable = (
    <Table<SupplierRow>
      size="small"
      rowKey="code"
      dataSource={suppliers}
      pagination={false}
      scroll={{ x: 900 }}
      columns={[
        { title: "编码", dataIndex: "code", width: 96, className: "mono" },
        { title: "供应商", dataIndex: "name" },
        { title: "国家", dataIndex: "country", width: 72 },
        {
          title: "均值交期",
          dataIndex: "leadtime_mean",
          width: 100,
          align: "right",
          render: (value: number) => `${value} 天`,
        },
        {
          title: "P90 交期",
          dataIndex: "leadtime_p90",
          width: 100,
          align: "right",
          render: (value: number) => `${value} 天`,
        },
        {
          title: "波动",
          dataIndex: "stability",
          width: 88,
          align: "right",
          render: (value: number) => (
            <Tag color={value > 1.3 ? "orange" : "green"} bordered={false}>
              {value.toFixed(2)}
            </Tag>
          ),
        },
        {
          title: "准时率",
          dataIndex: "on_time_rate",
          width: 96,
          align: "right",
          render: (value: number) => (
            <Tag color={value < 0.85 ? "red" : value < 0.95 ? "orange" : "green"} bordered={false}>
              {(value * 100).toFixed(0)}%
            </Tag>
          ),
        },
        { title: "MOQ", dataIndex: "moq", width: 80, align: "right" },
        { title: "采购单", dataIndex: "po_count", width: 84, align: "right" },
        { title: "在途未到", dataIndex: "open_qty", width: 96, align: "right" },
      ]}
    />
  );

  return (
    <div>
      <PageTitle
        title="采购管理"
        desc="净需求按覆盖 45 天现算，扣在途、按 MOQ 取整；下单落草稿，提交后才进审批闸门。冲突项不阻断，但要人明确点「强制」。"
      />

      <div style={{ display: "flex", justifyContent: "flex-end", marginTop: -8, marginBottom: 10 }}>
        <Space>
          <Text type="secondary" style={{ fontSize: 12 }}>
            建议里没有、但确实要买的货（主动备货 / 新品首批）走这里
          </Text>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            disabled={!canDraft}
            onClick={() => {
              setMSku(undefined);
              setMQty(1);
              setMEta(null);
              setMNote("");
              setManualOpen(true);
            }}
          >
            新建采购单
          </Button>
        </Space>
      </div>

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="需下单 SKU" value={suggestions.summary.need_order} suffix="个" hint={`共 ${suggestions.summary.sku_count} 个 SKU×仓`} />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="建议下单金额"
            value={Number(suggestions.summary.amount.amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
            suffix={suggestions.summary.amount.currency}
            hint="按建议量 × 最近批次单位成本"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="带冲突的建议"
            value={suggestions.summary.conflict_count}
            suffix="项"
            tone={suggestions.summary.conflict_count ? "warn" : "normal"}
            hint="MOQ 不足 / 到货晚于缺口日"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard title="我的采购单" value={orders.length} suffix="张" hint="含草稿与在途" />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          defaultActiveKey="suggestions"
          items={[
            { key: "suggestions", label: `采购建议（${suggestions.items.length}）`, children: suggestionTable },
            { key: "orders", label: `采购单（${orders.length}）`, children: orderTable },
            { key: "suppliers", label: `供应商（${suppliers.length}）`, children: supplierTable },
          ]}
        />
      </Card>

      <Alert
        type="info"
        showIcon
        style={{ marginTop: 12 }}
        message="净需求 = 覆盖 45 天所需 − 可用 − 在途，再按 MOQ 向上取整"
        description="在途必须扣掉：已经买过的货再买一遍就是重复采购。交期晚于缺口日的建议不会隐藏，只标冲突——它说明「这批货救不了这次断货」，需要另找动作（调拨、空运加急）。"
      />

      <Modal
        open={!!target}
        title={target ? `生成采购单 · ${target.sku} @ ${target.warehouse_code}` : ""}
        onCancel={() => setTarget(null)}
        onOk={submitDraft}
        confirmLoading={busy}
        okText="生成草稿"
        width={560}
      >
        {target ? (
          <div>
            <Row gutter={12} style={{ marginBottom: 12 }}>
              <Col span={12}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  供应商
                </Text>
                <div>{target.supplier.name || "—"}</div>
              </Col>
              <Col span={12}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  MOQ / 均值交期
                </Text>
                <div>
                  {target.moq || "—"} 件 / {target.supplier.leadtime_days ?? "—"} 天
                </div>
              </Col>
            </Row>
            <Space direction="vertical" size={10} style={{ width: "100%" }}>
              <div>
                <div style={{ marginBottom: 4 }}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    下单数量（建议 {target.order_qty}，净需求 {target.net_need}）
                  </Text>
                </div>
                <InputNumber
                  min={1}
                  style={{ width: 200 }}
                  value={qty}
                  onChange={(value) => setQty(Number(value || 1))}
                />
              </div>
              <div>
                <div style={{ marginBottom: 4 }}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    预计到货日
                  </Text>
                </div>
                <DatePicker
                  value={eta ? dayjs(eta) : null}
                  onChange={(value) => setEta(value ? value.format("YYYY-MM-DD") : null)}
                />
              </div>
              {target.conflicts.length ? (
                <Alert
                  type="warning"
                  showIcon
                  message="这笔单存在冲突"
                  description={
                    <div>
                      {target.conflicts.map((item) => (
                        <div key={item}>· {item}</div>
                      ))}
                      <Checkbox checked={force} onChange={(event) => setForce(event.target.checked)} style={{ marginTop: 6 }}>
                        我知道冲突，仍要下单（会记入审计）
                      </Checkbox>
                    </div>
                  }
                />
              ) : null}
              {target.moq && qty < target.moq ? (
                <Alert type="warning" showIcon message={`数量低于 MOQ ${target.moq}，提交会被拒绝`} />
              ) : null}
              {target.quotes?.candidates?.length ? (
                <div>
                  <div style={{ marginBottom: 6 }}>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      按哪张报价计价（不选则沿用历史批次成本 {Number(target.unit_cost).toFixed(2)}）
                    </Text>
                  </div>
                  <Space direction="vertical" size={4} style={{ width: "100%" }}>
                    {target.quotes.candidates.map((item) => {
                      // 起订量高于当前数量时不禁用但仍显示：让用户看见"加到 3000 件就能拿到
                      // 25.40"，比悄悄隐藏这个档位有用——这正是阶梯价存在的意义。
                      const reachable = item.min_qty <= qty;
                      return (
                        <Radio
                          key={item.quote_no}
                          checked={quoteNo === item.quote_no}
                          onClick={() => setQuoteNo(quoteNo === item.quote_no ? undefined : item.quote_no)}
                          disabled={!reachable}
                        >
                          <span style={{ fontSize: 12 }}>
                            {item.supplier_name} · {Number(item.unit_price).toFixed(2)} {item.currency}
                            {item.min_qty ? ` · ${item.min_qty} 件起` : " · 不限量"}
                            {item.leadtime_days !== null ? ` · ${item.leadtime_days} 天` : ""}
                          </span>
                          {!reachable ? (
                            <Tag bordered={false} style={{ fontSize: 10.5, marginLeft: 6 }}>
                              需加量至 {item.min_qty} 件
                            </Tag>
                          ) : null}
                        </Radio>
                      );
                    })}
                  </Space>
                  {target.quotes.expired.length ? (
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginTop: 6 }}
                      message={`${target.quotes.expired.length} 张报价已过期，不能用于计价`}
                      description={target.quotes.expired
                        .map(
                          (item) =>
                            `${item.supplier_name} ${Number(item.unit_price).toFixed(2)} —— ${item.reason || "已过期"}`,
                        )
                        .join("；")}
                    />
                  ) : null}
                </div>
              ) : null}
            </Space>
          </div>
        ) : null}
      </Modal>

      {/* 手工建单：给「建议里没有但确实要买」的货一条正路 */}
      <Modal
        open={manualOpen}
        title="新建采购单"
        onCancel={() => setManualOpen(false)}
        onOk={submitManual}
        confirmLoading={busy}
        okText="生成草稿"
        okButtonProps={{ disabled: !mSku }}
        width={580}
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <div>
            <div style={{ marginBottom: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                采购哪个 SKU（只能选已建档的；新品的档案在「选品与建档」里建）
              </Text>
            </div>
            <Select
              showSearch
              style={{ width: "100%" }}
              value={mSku}
              placeholder="输入 SKU 或品名搜索"
              onChange={(value) => {
                setMSku(value);
                const picked = products.find((item) => item.sku === value);
                if (picked) {
                  setMWarehouse(picked.warehouse_code || "WH-A");
                  setMQty(picked.moq && picked.moq > 0 ? picked.moq : 1);
                }
              }}
              options={products.map((item) => ({
                value: item.sku,
                label: `${item.sku} · ${item.title_cn || ""}${item.purchasable ? "" : "（缺报价，先补报价）"}`,
                disabled: !item.purchasable,
              }))}
            />
          </div>
          {(() => {
            const picked = products.find((item) => item.sku === mSku);
            if (!picked) return null;
            // 净需求取自与建议同一份数据：为 0 不是错误，但必须让人看见
            // "这一单不是系统建议的"，否则月底复盘会被当成建议失准。
            const need = suggestions.items.find(
              (item) => item.sku === picked.sku && item.warehouse_code === mWarehouse,
            );
            const netNeed = need ? need.net_need : 0;
            return (
              <Alert
                type={netNeed > 0 ? "info" : "warning"}
                showIcon
                message={
                  netNeed > 0
                    ? `该 SKU 当前净需求 ${netNeed} 件（系统建议下单 ${need?.order_qty ?? netNeed}）`
                    : "该 SKU 当前净需求为 0：这属于主动备货，单据会标记为「手工建单」并进审计"
                }
                description={
                  <Text style={{ fontSize: 12 }}>
                    供应商 {picked.supplier.name || "—"} · 单价{" "}
                    {picked.unit_price ? Number(picked.unit_price).toFixed(2) : "—"} · MOQ {picked.moq ?? "—"} ·
                    交期 {picked.leadtime_days ?? "—"} 天
                  </Text>
                }
              />
            );
          })()}
          <Row gutter={10}>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  数量
                </Text>
              </div>
              <InputNumber min={1} style={{ width: "100%" }} value={mQty} onChange={(value) => setMQty(Number(value || 1))} />
            </Col>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  目的仓
                </Text>
              </div>
              <Select
                style={{ width: "100%" }}
                value={mWarehouse}
                onChange={setMWarehouse}
                options={[
                  { value: "WH-A", label: "WH-A 美西主仓" },
                  { value: "WH-B", label: "WH-B 美东备仓" },
                ]}
              />
            </Col>
          </Row>
          <div>
            <div style={{ marginBottom: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                预计到货日（不填按报价交期推）
              </Text>
            </div>
            <DatePicker
              value={mEta ? dayjs(mEta) : null}
              onChange={(value) => setMEta(value ? value.format("YYYY-MM-DD") : null)}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                备注（进审计：为什么手工建这一单）
              </Text>
            </div>
            <Input value={mNote} onChange={(event) => setMNote(event.target.value)} placeholder="例：黑五备货，按运营预估额外补 500 件" maxLength={200} />
          </div>
        </Space>
      </Modal>
    </div>
  );
}
