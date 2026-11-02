import { Alert, Card, Col, Descriptions, Row, Space, Table, Tag, Timeline, Typography } from "antd";
import { useState } from "react";
import { api } from "../../api/client";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { useAsync } from "../../hooks/useAsync";
import {
  BasisNote,
  FinPage,
  KpiGrid,
  MoneyBlockView,
  MoneyText,
  StatusTag,
  TableCard,
  fmt,
  fmtInt,
  pct,
  useFin,
} from "./shared";

const { Text } = Typography;

/**
 * 货源与资金链路：「这钱是从哪定的货，货到了哪，卖完回来多少」。
 *
 * 这一页不是又一个报表，而是把六个域的数据按**一件货的一生**重排一遍：
 * 选品（运营）→ 采购（采购）→ 头程（物流）→ 上架（运营）→ 海外仓（仓储）→ 销售 → 回款（财务）。
 * 每个域都只知道自己那一段，财务的价值就是把它们串成一条能对账的线。
 *
 * 页面上刻意保留两处"估算"标记（收入、回款分摊）和一处"缺口"提示（销量与批次不联动），
 * 因为溯源页最容易犯的错，是把估算当实际、把断链当完整。
 */

type Money = { amount: string; currency: string };
type MoneyBlock = {
  by_currency: Record<string, string>;
  usd_total: string;
  unconverted: Record<string, string>;
  fx_date: string | null;
  unconverted_note: string | null;
};

type IndexItem = {
  sku: string;
  title: string;
  category: string;
  store_name: string | null;
  marketplace: string;
  listing_status: string | null;
  listing_status_label: string;
  price: Money | null;
  sourcing_no: string | null;
  sourcing_status: string | null;
  sourcing_status_label: string;
  suppliers: string[];
  po_count: number;
  qty_ordered: number;
  purchase_usd: string;
  in_transit_usd: string;
  on_hand_qty: number;
  on_hand_usd: string;
  sold_qty: number;
  revenue_est_usd: string;
  cogs_usd: string;
  gross_profit_est_usd: string;
  gross_margin_est: number;
  paid_supplier_usd: string;
  unpaid_supplier_usd: string;
  received_platform_usd: string;
  batch_count: number;
  batches_linked: number;
};

type IndexPayload = {
  business_date: string;
  items: IndexItem[];
  totals: {
    sku_count: number;
    purchase_usd: string;
    in_transit_usd: string;
    on_hand_usd: string;
    revenue_est_usd: string;
    paid_supplier_usd: string;
    unpaid_supplier_usd: string;
    unrequested_usd: string;
    received_platform_usd: string;
    listing_live: number;
  };
  note: string;
};

type BatchRow = {
  batch_no: string;
  warehouse_code: string;
  qty_received: number;
  qty_remaining: number;
  unit_cost: Money;
  received_at: string;
  age_days: number;
  quality_status: string;
};

type PurchaseLine = {
  po_no: string;
  supplier: { code: string | null; name: string; country: string | null };
  ordered_at: string;
  status: string;
  status_label: string;
  mode: string;
  mode_label: string;
  eta: string | null;
  qty_ordered: number;
  qty_received: number;
  qty_open: number;
  unit_cost: Money;
  amount: Money;
  amount_usd: string;
  batches: BatchRow[];
};

type Detail = {
  sku: string;
  title: string;
  category: string | null;
  business_date: string;
  sourced: {
    candidate_no: string | null;
    status: string | null;
    status_label: string;
    decided_by: string | null;
    decided_at: string | null;
    est_cost: Money | null;
    target_price: Money | null;
    competition: string | null;
    est_monthly_qty: number | null;
    reason: string | null;
  };
  listing: {
    listing_no: string;
    store_name: string;
    marketplace: string;
    msku: string | null;
    asin: string | null;
    price: Money;
    status: string;
    status_label: string;
    online_at: string | null;
    days_online: number;
  } | null;
  purchase: {
    lines: PurchaseLine[];
    totals: {
      po_count: number;
      qty_ordered: number;
      qty_received: number;
      qty_open: number;
      amount_usd: string;
    };
  };
  warehouses: { code: string; name: string; region: string | null; qty: number; amount_usd: string; batches: number }[];
  stock: { qty_on_hand: number; amount_usd: string; oldest_days: number; avg_unit_cost: Money };
  sales: {
    qty_sold: number;
    revenue_est: Money;
    cogs: Money;
    gross_profit_est: Money;
    gross_margin_est: number;
    revenue_share: number;
  };
  money: {
    paid_supplier: MoneyBlock;
    unpaid_supplier: MoneyBlock;
    in_transit_cost: Money;
    in_stock_cost: Money;
    sold_cost: Money;
    received_platform_est: Money;
    receivable_est: Money;
  };
  checks: { key: string; label: string; ok: boolean; detail: string }[];
  gaps: string[];
  timeline: { date: string; stage: string; title: string; detail: string; amount: Money | null; ref: string | null }[];
  note: string;
};

const LISTING_TONE: Record<string, { label: string; color: string }> = {
  live: { label: "在售", color: "green" },
  paused: { label: "暂停", color: "orange" },
  draft: { label: "草稿", color: "default" },
  delisted: { label: "已下架", color: "red" },
};

const STAGE_COLOR: Record<string, string> = {
  选品: "purple",
  上架: "blue",
  采购: "geekblue",
  头程: "cyan",
  海外仓: "gold",
  销售: "green",
  回款: "green",
};

export default function F16Chain() {
  const index = useFin<IndexPayload>("/finance/trace");
  const [picked, setPicked] = useState<string>("");
  const activeSku = picked || index.data?.items[0]?.sku || "";
  const detail = useAsync<Detail | null>(
    () =>
      activeSku
        ? api.get<Detail>(`/finance/trace/${encodeURIComponent(activeSku)}`).then((res) => res.data)
        : Promise.resolve(null),
    [activeSku],
  );

  return (
    <FinPage loading={index.loading} error={index.error} reload={index.reload} tip="正在串货源与资金链路…">
      {index.data ? (
        <Body
          data={index.data}
          detail={detail.data}
          detailLoading={detail.loading}
          detailError={detail.error}
          activeSku={activeSku}
          onPick={setPicked}
          onRetryDetail={detail.reload}
        />
      ) : null}
    </FinPage>
  );
}

function Body({
  data,
  detail,
  detailLoading,
  detailError,
  activeSku,
  onPick,
  onRetryDetail,
}: {
  data: IndexPayload;
  detail: Detail | null;
  detailLoading: boolean;
  detailError: unknown;
  activeSku: string;
  onPick: (sku: string) => void;
  onRetryDetail: () => void;
}) {
  const { totals } = data;
  return (
    <div>
      <PageTitle
        title="货源与资金链路"
        desc={`业务日期 ${data.business_date}。左边选一件货，右边看它从「国内选品」到「钱回到账上」的完整一生：从哪个供应商、哪张采购单定的，走哪条头程，落在哪个海外仓，卖到哪个店，回了多少钱。`}
      />

      <KpiGrid cols={4}>
        <KpiCard
          title="采购下单（承诺）"
          value={fmt(totals.purchase_usd)}
          suffix="USD"
          hint={`${totals.sku_count} 个 SKU 的采购单金额合计 = 已付 ${fmt(totals.paid_supplier_usd)} + 未付 ${fmt(
            totals.unpaid_supplier_usd,
          )} + 未提请款 ${fmt(totals.unrequested_usd)} USD`}
        />
        <KpiCard
          title="压在路上的钱"
          value={fmt(totals.in_transit_usd)}
          suffix="USD"
          tone={Number(totals.in_transit_usd) > Number(totals.on_hand_usd) ? "warn" : "normal"}
          hint="已下单未到仓部分的采购成本，是「钱变成了货但还没到手」"
        />
        <KpiCard
          title="在海外仓的钱"
          value={fmt(totals.on_hand_usd)}
          suffix="USD"
          hint="批次剩余量 × 批次单位成本，与「资金与成本」页同一口径（存货截面）"
        />
        <KpiCard
          title="平台已回款（分摊）"
          value={fmt(totals.received_platform_usd)}
          suffix="USD"
          hint={`已确认到账的收款，按收入占比分摊到 SKU；另有未付供应商 ${fmt(totals.unpaid_supplier_usd)} USD`}
        />
      </KpiGrid>

      <Row gutter={[12, 12]}>
        <Col xs={24} xl={9}>
          <Card size="small" title="按 SKU 看链路" extra={<Text type="secondary" style={{ fontSize: 12 }}>点一行看右侧详情</Text>}>
            <Table
              size="small"
              rowKey="sku"
              pagination={false}
              dataSource={data.items}
              onRow={(row) => ({ onClick: () => onPick(row.sku), style: { cursor: "pointer" } })}
              rowClassName={(row) => (row.sku === activeSku ? "chain-row-active" : "")}
              columns={[
                {
                  title: "SKU / 品名",
                  dataIndex: "sku",
                  render: (sku: string, row: IndexItem) => (
                    <Space direction="vertical" size={0}>
                      <Text strong className="mono" style={{ fontSize: 12 }}>
                        {sku}
                      </Text>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {row.title}
                      </Text>
                    </Space>
                  ),
                },
                {
                  title: "货从哪来 / 到哪卖",
                  dataIndex: "suppliers",
                  render: (_: unknown, row: IndexItem) => (
                    <Space direction="vertical" size={0}>
                      <Text style={{ fontSize: 12 }}>{row.suppliers[0] || "无源单"}</Text>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.store_name || "未上架"} · {row.po_count} 张采购单
                      </Text>
                    </Space>
                  ),
                },
                {
                  title: "在库",
                  dataIndex: "on_hand_qty",
                  width: 78,
                  align: "right",
                  render: (qty: number, row: IndexItem) => (
                    <Space direction="vertical" size={0} style={{ alignItems: "flex-end" }}>
                      <span className="mono">{fmtInt(qty)} 件</span>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {fmt(row.on_hand_usd)} USD
                      </Text>
                    </Space>
                  ),
                },
                {
                  title: "毛利率（估）",
                  dataIndex: "gross_margin_est",
                  width: 88,
                  align: "right",
                  render: (value: number) => (
                    <Text type={value < 0.15 ? "warning" : undefined}>{pct(value)}</Text>
                  ),
                },
              ]}
            />
          </Card>
        </Col>

        <Col xs={24} xl={15}>
          {detailError ? (
            <Card size="small">
              <Space direction="vertical">
                <Text type="danger">链路详情加载失败</Text>
                <button type="button" className="todo-action" onClick={onRetryDetail}>
                  重试
                </button>
              </Space>
            </Card>
          ) : detailLoading || !detail ? (
            <Card size="small" loading />
          ) : (
            <DetailPane detail={detail} />
          )}
        </Col>
      </Row>

      <BasisNote>{data.note}</BasisNote>
    </div>
  );
}

function DetailPane({ detail }: { detail: Detail }) {
  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      <Card
        size="small"
        title={
          <Space size={8} wrap>
            <span>{detail.title}</span>
            <Text className="mono" type="secondary" style={{ fontSize: 12 }}>
              {detail.sku}
            </Text>
            {detail.listing ? <StatusTag value={detail.listing.status} map={LISTING_TONE} /> : <Tag>未上架</Tag>}
          </Space>
        }
        extra={
          detail.listing ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {detail.listing.store_name} · {detail.listing.msku || "—"} · 售价 {fmt(detail.listing.price.amount)}{" "}
              {detail.listing.price.currency}
            </Text>
          ) : null
        }
      >
        <Descriptions size="small" column={2} bordered>
          <Descriptions.Item label="选品单号">
            {detail.sourced.candidate_no || "—"}{" "}
            <Tag bordered={false} color="purple">
              {detail.sourced.status_label}
            </Tag>
          </Descriptions.Item>
          <Descriptions.Item label="立项决定">
            {detail.sourced.decided_by || "—"}
            {detail.sourced.decided_at ? ` · ${detail.sourced.decided_at}` : ""}
          </Descriptions.Item>
          <Descriptions.Item label="预估成本 / 目标售价">
            {detail.sourced.est_cost ? (
              <span className="mono">
                {fmt(detail.sourced.est_cost.amount)} / {fmt(detail.sourced.target_price?.amount)}
              </span>
            ) : (
              "—"
            )}
          </Descriptions.Item>
          <Descriptions.Item label="立项理由">
            <Text style={{ fontSize: 12 }}>{detail.sourced.reason || "—"}</Text>
          </Descriptions.Item>
        </Descriptions>
      </Card>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={12}>
          <Card size="small" title="货从哪来（供应商与采购单）">
            <Space direction="vertical" size={6} style={{ width: "100%" }}>
              {detail.purchase.lines.length === 0 ? (
                <Text type="secondary">没有采购单记录，只能追到批次。</Text>
              ) : (
                detail.purchase.lines.map((line) => (
                  <div key={line.po_no} className="chain-leg">
                    <Space size={6} wrap>
                      <Text strong className="mono" style={{ fontSize: 12 }}>
                        {line.po_no}
                      </Text>
                      <Tag bordered={false}>{line.status_label}</Tag>
                      <Tag bordered={false} color="cyan">
                        {line.mode_label}
                      </Tag>
                    </Space>
                    <div style={{ fontSize: 12 }}>
                      {line.supplier.name}
                      <Text type="secondary">（{line.supplier.country || "—"}）</Text> · 下单{" "}
                      <span className="mono">{fmtInt(line.qty_ordered)}</span> 件 × {fmt(line.unit_cost.amount)} ={" "}
                      <span className="mono">{fmt(line.amount.amount)}</span> {line.amount.currency}
                    </div>
                    <Text type="secondary" style={{ fontSize: 11 }}>
                      到仓 {fmtInt(line.qty_received)} 件{line.qty_open ? ` · 在途 ${fmtInt(line.qty_open)} 件` : ""}
                      {line.eta ? ` · ETA ${line.eta}` : ""}
                    </Text>
                  </div>
                ))
              )}
            </Space>
          </Card>
        </Col>
        <Col xs={24} lg={12}>
          <Card size="small" title="货现在在哪（海外仓分布）">
            <Space direction="vertical" size={6} style={{ width: "100%" }}>
              {detail.warehouses.length === 0 ? (
                <Text type="secondary">仓里没有这件货的库存。</Text>
              ) : (
                detail.warehouses.map((row) => (
                  <div key={row.code} className="chain-leg">
                    <Space size={6} wrap>
                      <Text strong style={{ fontSize: 13 }}>
                        {row.name}
                      </Text>
                      <Tag bordered={false}>{row.code}</Tag>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.region || "—"}
                      </Text>
                    </Space>
                    <div style={{ fontSize: 12 }}>
                      在库 <span className="mono">{fmtInt(row.qty)}</span> 件 · {row.batches} 个批次 ·{" "}
                      <span className="mono">{fmt(row.amount_usd)}</span> USD
                    </div>
                  </div>
                ))
              )}
              <Text type="secondary" style={{ fontSize: 11 }}>
                平均单位成本 {fmt(detail.stock.avg_unit_cost.amount)} USD · 最老批次 {detail.stock.oldest_days} 天
              </Text>
            </Space>
          </Card>
        </Col>
      </Row>

      <Card
        size="small"
        title="钱怎么走（四段资金）"
        extra={
          <Text type="secondary" style={{ fontSize: 12 }}>
            已付 / 未付是实际单据 · 回款是分摊估算
          </Text>
        }
      >
        <Row gutter={[12, 12]}>
          <MoneyCell
            label="已付供应商"
            block={detail.money.paid_supplier}
            hint="该 SKU 采购单对应的已付款请款单"
          />
          <MoneyCell
            label="未付供应商"
            block={detail.money.unpaid_supplier}
            hint="待审批 + 已批准待付款"
            warn={Number(detail.money.unpaid_supplier.usd_total) > 0}
          />
          <Col xs={12} md={6}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              在途成本
            </Text>
            <div style={{ fontSize: 18, fontWeight: 600 }}>
              <MoneyText value={detail.money.in_transit_cost} />
            </div>
            <Text type="secondary" style={{ fontSize: 11 }}>
              在路上，还没进仓
            </Text>
          </Col>
          <Col xs={12} md={6}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              平台已回款（估）
            </Text>
            <div style={{ fontSize: 18, fontWeight: 600 }}>
              <MoneyText value={detail.money.received_platform_est} />
            </div>
            <Text type="secondary" style={{ fontSize: 11 }}>
              占全部收入 {pct(detail.sales.revenue_share)}，按此比例分摊
            </Text>
          </Col>
        </Row>

        <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
          <Col xs={24} md={8}>
            <div className="chain-metric">
              <Text type="secondary" style={{ fontSize: 12 }}>
                已售 {fmtInt(detail.sales.qty_sold)} 件的收入（估）
              </Text>
              <div style={{ fontSize: 16, fontWeight: 600 }}>
                <MoneyText value={detail.sales.revenue_est} />
              </div>
            </div>
          </Col>
          <Col xs={24} md={8}>
            <div className="chain-metric">
              <Text type="secondary" style={{ fontSize: 12 }}>
                对应成本（批次加权）
              </Text>
              <div style={{ fontSize: 16, fontWeight: 600 }}>
                <MoneyText value={detail.sales.cogs} />
              </div>
            </div>
          </Col>
          <Col xs={24} md={8}>
            <div className="chain-metric">
              <Text type="secondary" style={{ fontSize: 12 }}>
                估算毛利 / 毛利率
              </Text>
              <div style={{ fontSize: 16, fontWeight: 600 }}>
                <MoneyText value={detail.sales.gross_profit_est} />
                <Text type="secondary" style={{ fontSize: 12, marginLeft: 6 }}>
                  {pct(detail.sales.gross_margin_est)}
                </Text>
              </div>
            </div>
          </Col>
        </Row>

        <div style={{ marginTop: 12 }}>
          {detail.checks.map((check) => (
            <div key={check.key} className="check-line">
              <span className={check.ok ? "check-ok" : "check-bad"}>{check.ok ? "✓" : "✗"}</span>
              <Text style={{ fontSize: 12 }}>{check.label}</Text>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {check.detail}
              </Text>
            </div>
          ))}
        </div>
      </Card>

      {detail.gaps.length > 0 ? (
        <Alert
          type="warning"
          showIcon
          message="链路里还有对不上的地方"
          description={
            <Space direction="vertical" size={2}>
              {detail.gaps.map((gap) => (
                <Text key={gap} style={{ fontSize: 12 }}>
                  {gap}
                </Text>
              ))}
            </Space>
          }
        />
      ) : null}

      <Card size="small" title="这件货的一生" extra={<Text type="secondary" style={{ fontSize: 12 }}>{detail.timeline.length} 个节点</Text>}>
        <Timeline
          items={detail.timeline.map((event) => ({
            color: STAGE_COLOR[event.stage] || "gray",
            children: (
              <div>
                <Space size={6} wrap>
                  <Tag bordered={false} color={STAGE_COLOR[event.stage] || "default"}>
                    {event.stage}
                  </Tag>
                  <Text strong style={{ fontSize: 12 }}>
                    {event.title}
                  </Text>
                  <Text type="secondary" className="mono" style={{ fontSize: 11 }}>
                    {event.date}
                  </Text>
                </Space>
                <div>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {event.detail}
                  </Text>
                </div>
              </div>
            ),
          }))}
        />
      </Card>

      <TableCard>
        <Table
          size="small"
          rowKey="po_no"
          pagination={false}
          dataSource={detail.purchase.lines}
          expandable={{
            expandedRowRender: (line: PurchaseLine) => (
              <Table
                size="small"
                rowKey="batch_no"
                pagination={false}
                dataSource={line.batches}
                locale={{ emptyText: "这一单还没有批次入库" }}
                columns={[
                  { title: "批次号", dataIndex: "batch_no", width: 110 },
                  { title: "仓库", dataIndex: "warehouse_code", width: 80 },
                  { title: "入库", dataIndex: "qty_received", width: 70, align: "right" },
                  { title: "剩余", dataIndex: "qty_remaining", width: 70, align: "right" },
                  {
                    title: "单位成本",
                    dataIndex: "unit_cost",
                    width: 120,
                    render: (value: Money) => <MoneyText value={value} />,
                  },
                  { title: "入库日", dataIndex: "received_at", width: 100 },
                  { title: "库龄", dataIndex: "age_days", width: 70, align: "right", render: (v: number) => `${v} 天` },
                ]}
              />
            ),
          }}
          columns={[
            { title: "采购单", dataIndex: "po_no", width: 130, render: (v: string) => <span className="mono">{v}</span> },
            {
              // 供应商名字长（"越南北宁家居有限责任公司"），给不够宽度会被压成一字一行，
              // 所以显式给宽 + 不换行。这是表格里最容易看出"没调过"的一处。
              title: "供应商",
              dataIndex: "supplier",
              width: 230,
              render: (value: PurchaseLine["supplier"]) => (
                <span style={{ fontSize: 12, whiteSpace: "nowrap" }}>
                  {value.name}
                  <Tag bordered={false} style={{ marginInlineStart: 6 }}>
                    {value.country || "—"}
                  </Tag>
                </span>
              ),
            },
            { title: "下单日", dataIndex: "ordered_at", width: 100 },
            { title: "状态", dataIndex: "status", width: 90, render: (_: string, row: PurchaseLine) => <Tag bordered={false}>{row.status_label}</Tag> },
            { title: "下单", dataIndex: "qty_ordered", width: 70, align: "right", render: (v: number) => fmtInt(v) },
            { title: "到仓", dataIndex: "qty_received", width: 70, align: "right", render: (v: number) => fmtInt(v) },
            { title: "在途", dataIndex: "qty_open", width: 70, align: "right", render: (v: number) => (v ? fmtInt(v) : "—") },
            {
              title: "金额",
              dataIndex: "amount",
              width: 150,
              render: (value: Money) => <MoneyText value={value} />,
            },
          ]}
        />
      </TableCard>

      <BasisNote>{detail.note}</BasisNote>
    </Space>
  );
}

function MoneyCell({
  label,
  block,
  hint,
  warn,
}: {
  label: string;
  block: MoneyBlock;
  hint: string;
  warn?: boolean;
}) {
  return (
    <Col xs={12} md={6}>
      <Text type="secondary" style={{ fontSize: 12 }}>
        {label}
      </Text>
      <div>
        <MoneyBlockView block={block} size={18} />
      </div>
      <Text type={warn ? "warning" : "secondary"} style={{ fontSize: 11 }}>
        {hint}
      </Text>
    </Col>
  );
}
