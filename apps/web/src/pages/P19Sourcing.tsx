import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Input,
  InputNumber,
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
import { PlusOutlined } from "@ant-design/icons";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, MoneyText } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text } = Typography;

/**
 * 选品与建档：新品从「想不想做」到「能不能下单」。
 *
 * 三个动作在这页上连成一条线，因为它们本来就是一条链：
 * ① 选品候选（research / sampling）——要不要做这个品；
 * ② 立项（approved）——决定做，但必须挂到一个**已建档**的 SKU 上；
 * ③ 建档——SKU + 首笔报价一起落，从这一刻起采购才下得了单。
 *
 * 为什么把「建档」做成一个必须填供应商与单价的表单，而不是只填 SKU 与标题：
 * 采购下单时要回答「向谁买、多少钱、多久到」。档案里没有这三样，下单那一步
 * 就只能拿到 0 元单价和第一个供应商——那是最坏的结果，因为单子看起来是成功的。
 */

type Candidate = {
  candidate_no: string;
  title_cn: string;
  category: string;
  target_price: string;
  est_cost: string;
  est_margin: string | null;
  moq: number | null;
  supplier: { code: string | null; name: string | null };
  competition: string;
  competition_label: string;
  est_monthly_qty: number | null;
  sample_status: string;
  sample_status_label: string;
  status: string;
  status_label: string;
  decision_reason: string | null;
  decided_by: string | null;
  decided_at: string | null;
  sku: string | null;
  sku_ready: boolean;
};

type SourcingPayload = {
  items: Candidate[];
  summary: { count: number; by_status: Record<string, number>; awaiting_build: number };
};

type Product = {
  sku: string;
  title_cn: string | null;
  marketplace: string;
  marketplace_label: string;
  warehouse_code: string;
  asin: string | null;
  msku: string | null;
  supplier: { code: string | null; name: string | null };
  unit_price: string | null;
  currency: string | null;
  moq: number | null;
  leadtime_days: number | null;
  quote_no: string | null;
  quote_valid_to: string | null;
  cost_basis: string | null;
  batch_cost: string | null;
  has_quote: boolean;
  purchasable: boolean;
  po_count: number;
  created_at: string | null;
};

type Supplier = { code: string; name: string; country: string | null; moq: number | null };

const STATUS_META: Record<string, { color: string; label: string }> = {
  research: { color: "default", label: "调研中" },
  sampling: { color: "processing", label: "打样中" },
  approved: { color: "green", label: "已立项" },
  dropped: { color: "red", label: "已放弃" },
};

const COMPETITION_COLOR: Record<string, string> = { low: "green", mid: "orange", high: "red" };

export default function P19Sourcing() {
  const { has } = useAuth();
  const canWrite = has("catalog:write");

  const { data, error, loading, reload } = useAsync(async () => {
    const [sourcing, products, suppliers] = await Promise.all([
      api.get<SourcingPayload>("/catalog/sourcing"),
      api.get<{ items: Product[]; summary: { count: number; without_quote: number } }>("/catalog/products"),
      api.get<{ items: Supplier[] }>("/purchasing/suppliers"),
    ]);
    return { sourcing: sourcing.data, products: products.data, suppliers: suppliers.data.items };
  }, []);

  const [busy, setBusy] = useState(false);
  // —— 新建候选 ——
  const [candidateOpen, setCandidateOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [category, setCategory] = useState("");
  const [targetPrice, setTargetPrice] = useState<number>(0);
  const [estCost, setEstCost] = useState<number>(0);
  const [moq, setMoq] = useState<number | null>(null);
  const [competition, setCompetition] = useState("mid");
  const [monthlyQty, setMonthlyQty] = useState<number | null>(null);
  const [candidateSupplier, setCandidateSupplier] = useState<string | undefined>();
  // —— 新品建档 ——
  const [productOpen, setProductOpen] = useState(false);
  const [sku, setSku] = useState("");
  const [productTitle, setProductTitle] = useState("");
  const [marketplace, setMarketplace] = useState("US");
  const [warehouse, setWarehouse] = useState("WH-A");
  const [boxQty, setBoxQty] = useState<number>(50);
  const [productSupplier, setProductSupplier] = useState<string | undefined>("SUP-01");
  const [unitPrice, setUnitPrice] = useState<number>(0);
  const [leadtime, setLeadtime] = useState<number>(35);
  // —— 立项 / 放弃 ——
  const [approveTarget, setApproveTarget] = useState<Candidate | null>(null);
  const [approveSku, setApproveSku] = useState<string | undefined>();
  const [dropTarget, setDropTarget] = useState<Candidate | null>(null);
  const [dropReason, setDropReason] = useState("");

  const resetCandidate = () => {
    setTitle("");
    setCategory("");
    setTargetPrice(0);
    setEstCost(0);
    setMoq(null);
    setCompetition("mid");
    setMonthlyQty(null);
    setCandidateSupplier(undefined);
  };

  const createCandidate = async () => {
    if (!title.trim() || !category.trim()) {
      message.warning("品名与类目必填：这两项决定半年后还能不能认出这是哪个品");
      return;
    }
    setBusy(true);
    try {
      const res = await api.post<Candidate>("/catalog/sourcing", {
        title_cn: title,
        category,
        target_price: targetPrice,
        est_cost: estCost,
        moq: moq ?? undefined,
        competition,
        est_monthly_qty: monthlyQty ?? undefined,
        supplier_code: candidateSupplier,
      });
      message.success(`已建候选 ${res.data.candidate_no}（调研中）`);
      setCandidateOpen(false);
      resetCandidate();
      reload();
    } catch (caught: any) {
      message.error(caught.message || "新建失败");
    } finally {
      setBusy(false);
    }
  };

  const createProduct = async () => {
    if (!sku.trim() || !productTitle.trim() || !productSupplier || unitPrice <= 0) {
      message.warning("SKU、品名、供应商、单价都必填——少了任何一项，这个品就下不了单");
      return;
    }
    setBusy(true);
    try {
      const res = await api.post<Product>("/catalog/products", {
        sku,
        title_cn: productTitle,
        marketplace,
        warehouse_code: warehouse,
        box_qty: boxQty,
        supplier_code: productSupplier,
        unit_price: unitPrice,
        leadtime_days: leadtime,
      });
      message.success(`${res.data.sku} 已建档，并写入首笔报价 ${res.data.quote_no}`);
      setProductOpen(false);
      setSku("");
      setProductTitle("");
      setUnitPrice(0);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "建档失败");
    } finally {
      setBusy(false);
    }
  };

  const moveStatus = async (target: Candidate, next: string, extra: Record<string, unknown> = {}) => {
    setBusy(true);
    try {
      const res = await api.patch<Candidate & { next: string }>(
        `/catalog/sourcing/${target.candidate_no}`,
        { status: next, ...extra },
      );
      message.success(res.data.next || "状态已更新");
      setApproveTarget(null);
      setDropTarget(null);
      setDropReason("");
      reload();
    } catch (caught: any) {
      message.error(caught.message || "状态变更失败");
    } finally {
      setBusy(false);
    }
  };

  // 只在"还没有数据"时占位整页加载。刷新时若也整页替换，tabs 会被卸载重建，
  // 用户刚建完档就被弹回第一个页签——看起来像"创建完之后页面跳走了"。
  if (loading && !data) return <LoadingState tip="正在读取选品与档案…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { sourcing, products, suppliers } = data;
  const supplierOptions = suppliers.map((item) => ({
    value: item.code,
    label: `${item.name}（${item.code}${item.country ? ` · ${item.country}` : ""}）`,
  }));
  const builtOptions = products.items
    .filter((item) => item.purchasable)
    .map((item) => ({ value: item.sku, label: `${item.sku} · ${item.title_cn || ""}` }));

  const candidateTable = (
    <Table<Candidate>
      size="small"
      rowKey="candidate_no"
      dataSource={sourcing.items}
      pagination={{ pageSize: 10, size: "small" }}
      scroll={{ x: 1280 }}
      locale={{ emptyText: "还没有选品候选：新品先在这里立项，再建档，再下单" }}
      columns={[
        { title: "候选号", dataIndex: "candidate_no", width: 104, className: "mono" },
        {
          title: "品名 / 类目",
          width: 200,
          render: (_: unknown, row) => (
            <div>
              <div>{row.title_cn}</div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.category}
                {row.est_monthly_qty ? ` · 预估月销 ${row.est_monthly_qty}` : ""}
              </Text>
            </div>
          ),
        },
        { title: "目标价", dataIndex: "target_price", width: 96, align: "right", render: (v: string) => <MoneyText value={v} /> },
        { title: "预估成本", dataIndex: "est_cost", width: 100, align: "right", render: (v: string) => <MoneyText value={v} /> },
        {
          title: "预估毛利",
          dataIndex: "est_margin",
          width: 96,
          align: "right",
          render: (value: string | null) =>
            value ? <Tag color={Number(value.replace("%", "")) < 25 ? "orange" : "green"}>{value}</Tag> : "—",
        },
        {
          title: "竞争",
          dataIndex: "competition",
          width: 76,
          render: (value: string, row) => <Tag color={COMPETITION_COLOR[value]}>{row.competition_label}</Tag>,
        },
        { title: "MOQ", dataIndex: "moq", width: 76, align: "right", render: (v: number | null) => v ?? "—" },
        { title: "供应商", width: 150, render: (_: unknown, row) => row.supplier.name || "—" },
        {
          title: "打样",
          dataIndex: "sample_status_label",
          width: 92,
          render: (value: string) => <Text type="secondary" style={{ fontSize: 12 }}>{value}</Text>,
        },
        {
          title: "状态",
          dataIndex: "status",
          width: 96,
          render: (value: string, row) => (
            <Space size={4}>
              <Tag color={STATUS_META[value]?.color || "default"}>{row.status_label}</Tag>
              {value === "approved" && !row.sku_ready ? <Tag color="red">待建档</Tag> : null}
            </Space>
          ),
        },
        {
          title: "SKU / 决策",
          width: 170,
          render: (_: unknown, row) => (
            <div>
              <div className="mono" style={{ fontSize: 12 }}>
                {row.sku || "—"}
              </div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.decided_by ? `${row.decided_by} · ${(row.decided_at || "").slice(0, 10)}` : "未决策"}
              </Text>
            </div>
          ),
        },
        {
          title: "操作",
          width: 210,
          fixed: "right",
          render: (_: unknown, row) => {
            if (!canWrite) {
              return (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  无建档权限
                </Text>
              );
            }
            if (row.status === "research") {
              return (
                <Space size={4}>
                  <Button size="small" onClick={() => moveStatus(row, "sampling", { sample_status: "requested" })}>
                    去索样
                  </Button>
                  <Button size="small" type="primary" ghost onClick={() => { setApproveTarget(row); setApproveSku(row.sku || undefined); }}>
                    立项
                  </Button>
                  <Button size="small" danger onClick={() => setDropTarget(row)}>
                    放弃
                  </Button>
                </Space>
              );
            }
            if (row.status === "sampling") {
              return (
                <Space size={4}>
                  <Button size="small" type="primary" ghost onClick={() => { setApproveTarget(row); setApproveSku(row.sku || undefined); }}>
                    立项
                  </Button>
                  <Button size="small" danger onClick={() => setDropTarget(row)}>
                    放弃
                  </Button>
                </Space>
              );
            }
            return (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {row.decision_reason || "已终结"}
              </Text>
            );
          },
        },
      ]}
    />
  );

  const productTable = (
    <Table<Product>
      size="small"
      rowKey={(row) => `${row.sku}-${row.marketplace}-${row.warehouse_code}`}
      dataSource={products.items}
      pagination={{ pageSize: 12, size: "small" }}
      scroll={{ x: 1160 }}
      locale={{ emptyText: "还没有商品档案" }}
      columns={[
        { title: "SKU", dataIndex: "sku", width: 104, className: "mono", fixed: "left" },
        { title: "品名", width: 210, render: (_: unknown, row) => row.title_cn || "—" },
        {
          title: "站点 / 仓",
          width: 116,
          render: (_: unknown, row) => `${row.marketplace_label} · ${row.warehouse_code}`,
        },
        { title: "ASIN", dataIndex: "asin", width: 118, className: "mono", render: (v: string | null) => v || "—" },
        { title: "供应商", width: 168, render: (_: unknown, row) => row.supplier.name || "—" },
        {
          title: "单价",
          dataIndex: "unit_price",
          width: 96,
          align: "right",
          render: (value: string | null) => (value ? <MoneyText value={value} /> : "—"),
        },
        { title: "MOQ", dataIndex: "moq", width: 78, align: "right", render: (v: number | null) => v ?? "—" },
        {
          title: "交期",
          dataIndex: "leadtime_days",
          width: 78,
          align: "right",
          render: (v: number | null) => (v === null ? "—" : `${v} 天`),
        },
        {
          title: "报价有效期",
          width: 156,
          render: (_: unknown, row) => (
            <div>
              <div className="mono" style={{ fontSize: 12 }}>{row.quote_no || "无报价"}</div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {row.quote_valid_to
                  ? `至 ${row.quote_valid_to}`
                  : row.cost_basis === "batch_cost"
                    ? "按历史批次成本计价"
                    : "—"}
              </Text>
            </div>
          ),
        },
        { title: "采购单", dataIndex: "po_count", width: 84, align: "right" },
        {
          title: "能否下单",
          width: 96,
          render: (_: unknown, row) =>
            row.purchasable ? (
              <Tag color={row.has_quote ? "green" : "blue"}>{row.has_quote ? "可下单" : "按批次成本"}</Tag>
            ) : (
              <Tag color="red">缺成本</Tag>
            ),
        },
      ]}
    />
  );

  return (
    <div>
      <PageTitle
        title="选品与建档"
        desc="新品先在这里立项，再建档（SKU + 首笔报价），之后才能去采购管理新建采购单。立项必须挂到已建档的 SKU 上，放弃必须写原因。"
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="调研中" value={sourcing.summary.by_status.research || 0} suffix="个" hint="有市场判断，还没有报价" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard title="打样中" value={sourcing.summary.by_status.sampling || 0} suffix="个" hint="有供应商与样品，等 MOQ 与价格" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard title="已立项" value={sourcing.summary.by_status.approved || 0} suffix="个" hint="已挂 SKU，可下单" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="待建档"
            value={sourcing.summary.awaiting_build}
            suffix="个"
            tone={sourcing.summary.awaiting_build ? "warn" : "normal"}
            hint="立项了但 SKU 还没建档，采购下不了单"
          />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          defaultActiveKey="sourcing"
          tabBarExtraContent={
            canWrite ? (
              <Space>
                <Button icon={<PlusOutlined />} onClick={() => setCandidateOpen(true)}>
                  新建候选
                </Button>
                <Button type="primary" icon={<PlusOutlined />} onClick={() => setProductOpen(true)}>
                  新品建档
                </Button>
              </Space>
            ) : (
              <Text type="secondary" style={{ fontSize: 12 }}>
                需要 catalog:write（采购专员及以上）
              </Text>
            )
          }
          items={[
            { key: "sourcing", label: `选品候选（${sourcing.items.length}）`, children: candidateTable },
            { key: "products", label: `商品档案（${products.summary.count}）`, children: productTable },
          ]}
        />
      </Card>

      <Alert
        type="info"
        showIcon
        style={{ marginTop: 12 }}
        message="为什么建档必须同时录首笔报价"
        description="采购下单时要回答「向谁买、多少钱、多久到」。档案里没有报价，下单只会拿到 0 元单价与第一个供应商——单子看起来成功了，到货时却对不上任何一张报价。所以建档 = SKU + 首笔报价，缺一不成。"
      />

      {/* 新建选品候选 */}
      <Modal
        open={candidateOpen}
        title="新建选品候选"
        onCancel={() => setCandidateOpen(false)}
        onOk={createCandidate}
        confirmLoading={busy}
        okText="建立候选"
        width={620}
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <div>
            <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>品名（中文）</Text></div>
            <Input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="例：折叠宠物窝（可拆洗）" maxLength={120} />
          </div>
          <Row gutter={10}>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>类目</Text></div>
              <Input value={category} onChange={(e) => setCategory(e.target.value)} placeholder="例：宠物" maxLength={32} />
            </Col>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>竞争度</Text></div>
              <Select
                value={competition}
                style={{ width: "100%" }}
                onChange={setCompetition}
                options={[
                  { value: "low", label: "低（少人做）" },
                  { value: "mid", label: "中" },
                  { value: "high", label: "高（价格战）" },
                ]}
              />
            </Col>
          </Row>
          <Row gutter={10}>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>目标售价 USD</Text></div>
              <InputNumber min={0} style={{ width: "100%" }} value={targetPrice} onChange={(v) => setTargetPrice(Number(v || 0))} />
            </Col>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>预估拿货成本 USD</Text></div>
              <InputNumber min={0} style={{ width: "100%" }} value={estCost} onChange={(v) => setEstCost(Number(v || 0))} />
            </Col>
          </Row>
          <Row gutter={10}>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>MOQ（可后补）</Text></div>
              <InputNumber min={1} style={{ width: "100%" }} value={moq ?? undefined} onChange={(v) => setMoq(v === null ? null : Number(v))} />
            </Col>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>预估月销</Text></div>
              <InputNumber min={0} style={{ width: "100%" }} value={monthlyQty ?? undefined} onChange={(v) => setMonthlyQty(v === null ? null : Number(v))} />
            </Col>
          </Row>
          <div>
            <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>意向供应商（可后补）</Text></div>
            <Select
              allowClear
              style={{ width: "100%" }}
              value={candidateSupplier}
              onChange={setCandidateSupplier}
              options={supplierOptions}
              placeholder="调研阶段可以还没有"
            />
          </div>
          {targetPrice > 0 ? (
            <Alert
              type="info"
              showIcon
              message={`预估毛利率 ${(((targetPrice - estCost) / targetPrice) * 100).toFixed(1)}%（后端会再算一遍并以它为准）`}
            />
          ) : null}
        </Space>
      </Modal>

      {/* 新品建档 */}
      <Modal
        open={productOpen}
        title="新品建档（SKU + 首笔报价）"
        onCancel={() => setProductOpen(false)}
        onOk={createProduct}
        confirmLoading={busy}
        okText="建档"
        width={620}
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <Row gutter={10}>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>SKU（大写字母/数字/-）</Text></div>
              <Input value={sku} onChange={(e) => setSku(e.target.value)} placeholder="例：SKU-PET01" maxLength={64} />
            </Col>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>品名（中文）</Text></div>
              <Input value={productTitle} onChange={(e) => setProductTitle(e.target.value)} maxLength={200} />
            </Col>
          </Row>
          <Row gutter={10}>
            <Col span={8}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>站点</Text></div>
              <Select
                value={marketplace}
                style={{ width: "100%" }}
                onChange={setMarketplace}
                options={[
                  { value: "US", label: "美国" },
                  { value: "EU", label: "欧洲" },
                  { value: "JP", label: "日本" },
                ]}
              />
            </Col>
            <Col span={8}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>目的仓</Text></div>
              <Select
                value={warehouse}
                style={{ width: "100%" }}
                onChange={setWarehouse}
                options={[
                  { value: "WH-A", label: "WH-A 美西主仓" },
                  { value: "WH-B", label: "WH-B 美东备仓" },
                ]}
              />
            </Col>
            <Col span={8}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>装箱数</Text></div>
              <InputNumber min={1} style={{ width: "100%" }} value={boxQty} onChange={(v) => setBoxQty(Number(v || 1))} />
            </Col>
          </Row>
          <div>
            <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>首选供应商（必填）</Text></div>
            <Select value={productSupplier} style={{ width: "100%" }} onChange={setProductSupplier} options={supplierOptions} />
          </div>
          <Row gutter={10}>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>首笔单价 USD（必填）</Text></div>
              <InputNumber min={0.01} step={0.1} style={{ width: "100%" }} value={unitPrice} onChange={(v) => setUnitPrice(Number(v || 0))} />
            </Col>
            <Col span={12}>
              <div style={{ marginBottom: 4 }}><Text type="secondary" style={{ fontSize: 12 }}>交期（天）</Text></div>
              <InputNumber min={1} max={365} style={{ width: "100%" }} value={leadtime} onChange={(v) => setLeadtime(Number(v || 1))} />
            </Col>
          </Row>
          <Alert
            type="info"
            showIcon
            message="建档即生效：这张报价一年有效，采购当天就能据此下第一批货"
            description="报价到期后不再参与比价，需要重新录一张——这是刻意的：永远有效的报价等于没人对价格负责。"
          />
        </Space>
      </Modal>

      {/* 立项 */}
      <Modal
        open={!!approveTarget}
        title={approveTarget ? `立项 · ${approveTarget.title_cn}` : ""}
        onCancel={() => setApproveTarget(null)}
        onOk={() => approveTarget && moveStatus(approveTarget, "approved", { sku: approveSku })}
        confirmLoading={busy}
        okText="立项"
        okButtonProps={{ disabled: !approveSku }}
        width={560}
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <Text type="secondary" style={{ fontSize: 12 }}>
            立项 = 决定做这个品，并把它挂到一个**已建档**的 SKU 上。没有 SKU 的立项，采购无法下单。
          </Text>
          <Select
            showSearch
            style={{ width: "100%" }}
            placeholder={builtOptions.length ? "选择要绑定的 SKU" : "还没有可下单的 SKU，先去「新品建档」"}
            value={approveSku}
            onChange={setApproveSku}
            options={builtOptions}
          />
          {!builtOptions.length ? (
            <Alert
              type="warning"
              showIcon
              message="先去建档"
              description="这页右上角「新品建档」会一次写入 SKU 与首笔报价，完成后回到这里就能选到它。"
            />
          ) : null}
        </Space>
      </Modal>

      {/* 放弃 */}
      <Modal
        open={!!dropTarget}
        title={dropTarget ? `放弃 · ${dropTarget.title_cn}` : ""}
        onCancel={() => setDropTarget(null)}
        onOk={() => dropTarget && moveStatus(dropTarget, "dropped", { decision_reason: dropReason })}
        confirmLoading={busy}
        okText="确认放弃"
        okButtonProps={{ danger: true, disabled: dropReason.trim().length < 8 }}
        width={560}
      >
        <Space direction="vertical" size={8} style={{ width: "100%" }}>
          <Text type="secondary" style={{ fontSize: 12 }}>
            放弃必须写清原因（至少 8 个字）。半年后被问「这个品为什么没做」，只有这段字能回答。
          </Text>
          <Input.TextArea
            rows={3}
            value={dropReason}
            onChange={(e) => setDropReason(e.target.value)}
            placeholder="例：竞品已有 2000+ 评论，同价位打不动；供应商 MOQ 2000 起，试错成本过高"
            maxLength={300}
            showCount
          />
          <Text type="secondary" style={{ fontSize: 12 }}>
            放弃的候选会留在清单里（不会被删），状态与原因都可回查。
          </Text>
        </Space>
      </Modal>
    </div>
  );
}
