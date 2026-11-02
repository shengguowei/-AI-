import { useState } from "react";
import { Alert, Card, Col, Row, Segmented, Space, Table, Tabs, Tag, Typography } from "antd";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, MoneyText } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 财务部工作台。
 *
 * 五个页签回答五个问题：钱压在哪些货上（估值）、压着的代价是多少（持有成本）、
 * 还有多少钱在外面（采购敞口）、多少钱在等批（审批台账）、
 * 换个成本口径账面会怎么变（成本口径对照）。
 *
 * 全是 GET —— 这一页是**存货口径**，不允许写。财务在系统里对库存做的是核对与
 * 记账，改库存、批采购属于业务侧；财务一旦能直接改，账实差异就再也查不清是谁改的。
 * 单据口径（请款/收款/结算/关账）的写操作在 pages/finance/ 下，用另外两个权限点控制。
 */

type ValuationGroup = {
  key: string;
  sku: string;
  warehouse_code: string;
  qty: number;
  available_qty: number;
  unsellable_qty: number;
  max_age_days: number;
  amount: { amount: string; currency: string };
  share: number;
};

type HoldingRow = {
  sku: string;
  qty: number;
  amount: { amount: string; currency: string };
  holding_cost: { amount: string; currency: string };
  cost_ratio: number;
  max_age_days: number;
};

type ExposurePayload = {
  total: { amount: string; currency: string };
  by_status: { status: string; lines: number; amount: { amount: string; currency: string } }[];
  by_supplier: { supplier_id: string; lines: number; amount: { amount: string; currency: string }; overdue_lines: number }[];
};

type LedgerRow = {
  approval_no: string;
  biz_type: string;
  status: string;
  requested_by: string;
  requested_at: string;
  decided_by: string | null;
  amount: { amount: string; currency: string };
  reject_reason: string | null;
  expired: boolean;
};

type LedgerPayload = {
  items: LedgerRow[];
  by_month: { month: string; count: number; amount: { amount: string; currency: string }; pending: number }[];
  totals: { count: number; pending_amount: { amount: string; currency: string } };
};

type CostBasisItem = {
  batch_id: string;
  batch_no: string | null;
  sku: string;
  warehouse_code: string;
  qty: number;
  batch: { unit_cost: string; amount: string };
  weighted: { unit_cost: string; amount: string };
  diff_amount: string;
  diff_reason: string;
};

type CostBasisPayload = {
  items: CostBasisItem[];
  by_sku: {
    sku: string;
    qty: number;
    weighted_unit_cost: string;
    batch_amount: string;
    weighted_amount: string;
    diff_amount: string;
  }[];
  totals: {
    qty: number;
    batch_amount: string;
    weighted_amount: string;
    diff_amount: string;
    qty_matches: boolean;
  };
  note: string;
};

const STATUS_LABELS: Record<string, { label: string; color: string }> = {
  draft: { label: "草稿", color: "default" },
  pending_approval: { label: "待审批", color: "orange" },
  approved: { label: "已批准", color: "green" },
  rejected: { label: "已驳回", color: "red" },
  shipped: { label: "已发运", color: "blue" },
  in_transit: { label: "在途", color: "blue" },
  pending: { label: "待审批", color: "orange" },
  expired: { label: "已过期", color: "default" },
};

export default function P15Finance() {
  const [groupBy, setGroupBy] = useState<"sku" | "warehouse" | "warehouse_sku">("sku");
  const { data, error, loading, reload } = useAsync(async () => {
    const [valuation, holding, exposure, ledger, costBasis] = await Promise.all([
      api.get<{ groups: ValuationGroup[]; totals: { amount: { amount: string; currency: string }; qty: number; sku_count: number } }>(
        `/finance/valuation?group_by=${groupBy}`,
      ),
      api.get<{ items: HoldingRow[]; total: { amount: string; currency: string }; annual_rate: number; note: string }>(
        "/finance/holding-cost",
      ),
      api.get<ExposurePayload>("/finance/purchase-exposure"),
      api.get<LedgerPayload>("/finance/approval-ledger"),
      api.get<CostBasisPayload>("/finance/cost-basis"),
    ]);
    return {
      valuation: valuation.data,
      holding: holding.data,
      exposure: exposure.data,
      ledger: ledger.data,
      costBasis: costBasis.data,
    };
  }, [groupBy]);

  if (loading) return <LoadingState tip="正在按快照口径估值…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { valuation, holding, exposure, ledger, costBasis } = data;

  return (
    <div>
      <PageTitle
        title="资金与成本"
        desc="金额一律按快照口径（数量 × 批次单位成本），同一份快照给出同一个数才可复核；持有成本按实际库龄摊，不是一律按 30 天。"
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard
            title="库存占用金额"
            value={Number(valuation.totals.amount.amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
            suffix={valuation.totals.amount.currency}
            hint={`${valuation.totals.sku_count} 个 SKU · ${valuation.totals.qty} 件`}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="30 天持有成本"
            value={Number(holding.total.amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
            suffix="USD"
            hint={`年化 ${(holding.annual_rate * 100).toFixed(0)}% × 实际库龄`}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="采购在途敞口"
            value={Number(exposure.total.amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
            suffix="USD"
            hint="已下单未到货部分"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="待批金额"
            value={Number(ledger.totals.pending_amount.amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
            suffix="USD"
            tone="warn"
            hint={`共 ${ledger.totals.count} 张金额类审批`}
          />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          defaultActiveKey="valuation"
          items={[
            {
              key: "valuation",
              label: "库存估值",
              children: (
                <div>
                  <Space style={{ marginBottom: 10 }}>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      拆分口径
                    </Text>
                    <Segmented
                      size="small"
                      value={groupBy}
                      onChange={(value) => setGroupBy(value as typeof groupBy)}
                      options={[
                        { label: "按 SKU", value: "sku" },
                        { label: "按仓", value: "warehouse" },
                        { label: "按 SKU×仓", value: "warehouse_sku" },
                      ]}
                    />
                  </Space>
                  <Table<ValuationGroup>
                    size="small"
                    rowKey="key"
                    dataSource={valuation.groups}
                    pagination={{ pageSize: 12, size: "small" }}
                    scroll={{ x: 880 }}
                    columns={[
                      { title: "对象", dataIndex: "key", className: "mono", width: 160 },
                      { title: "件数", dataIndex: "qty", width: 90, align: "right" },
                      { title: "可售", dataIndex: "available_qty", width: 90, align: "right" },
                      {
                        title: "不可售",
                        dataIndex: "unsellable_qty",
                        width: 90,
                        align: "right",
                        render: (value: number) => (
                          <Text type={value ? "warning" : undefined}>{value}</Text>
                        ),
                      },
                      {
                        title: "占用金额",
                        dataIndex: "amount",
                        width: 130,
                        align: "right",
                        render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
                      },
                      {
                        title: "占比",
                        dataIndex: "share",
                        width: 90,
                        align: "right",
                        render: (value: number) => `${(value * 100).toFixed(1)}%`,
                      },
                      {
                        title: "最长库龄",
                        dataIndex: "max_age_days",
                        width: 100,
                        align: "right",
                        render: (value: number) => (
                          <Tag color={value > 180 ? "red" : value > 90 ? "orange" : "default"} bordered={false}>
                            {value} 天
                          </Tag>
                        ),
                      },
                    ]}
                  />
                </div>
              ),
            },
            {
              key: "holding",
              label: "持有成本",
              children: (
                <div>
                  <Table<HoldingRow>
                    size="small"
                    rowKey="sku"
                    dataSource={holding.items}
                    pagination={{ pageSize: 12, size: "small" }}
                    columns={[
                      { title: "SKU", dataIndex: "sku", width: 100, className: "mono" },
                      { title: "件数", dataIndex: "qty", width: 90, align: "right" },
                      {
                        title: "占用金额",
                        dataIndex: "amount",
                        width: 130,
                        align: "right",
                        render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
                      },
                      {
                        title: "30 天持有成本",
                        dataIndex: "holding_cost",
                        width: 140,
                        align: "right",
                        render: (value: { amount: string; currency: string }) => (
                          <Text strong>
                            <MoneyText value={value.amount} />
                          </Text>
                        ),
                      },
                      {
                        title: "成本率",
                        dataIndex: "cost_ratio",
                        width: 90,
                        align: "right",
                        render: (value: number) => `${(value * 100).toFixed(2)}%`,
                      },
                      {
                        title: "最长库龄",
                        dataIndex: "max_age_days",
                        width: 100,
                        align: "right",
                        render: (value: number) => (
                          <Tag color={value > 180 ? "red" : value > 90 ? "orange" : "default"} bordered={false}>
                            {value} 天
                          </Tag>
                        ),
                      },
                    ]}
                  />
                  <Alert type="info" showIcon style={{ marginTop: 10 }} message={holding.note} />
                </div>
              ),
            },
            {
              key: "exposure",
              label: "采购敞口",
              children: (
                <Row gutter={[12, 12]}>
                  <Col xs={24} lg={11}>
                    <Card size="small" title="按单据状态" type="inner">
                      <Table
                        size="small"
                        rowKey="status"
                        dataSource={exposure.by_status}
                        pagination={false}
                        locale={{ emptyText: "没有在途采购" }}
                        columns={[
                          {
                            title: "状态",
                            dataIndex: "status",
                            render: (value: string) => {
                              const meta = STATUS_LABELS[value] || { label: value, color: "default" };
                              return <Tag color={meta.color}>{meta.label}</Tag>;
                            },
                          },
                          { title: "行数", dataIndex: "lines", width: 80, align: "right" },
                          {
                            title: "金额",
                            dataIndex: "amount",
                            width: 130,
                            align: "right",
                            render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
                          },
                        ]}
                      />
                    </Card>
                  </Col>
                  <Col xs={24} lg={13}>
                    <Card size="small" title="按供应商" type="inner">
                      <Table
                        size="small"
                        rowKey="supplier_id"
                        dataSource={exposure.by_supplier}
                        pagination={false}
                        locale={{ emptyText: "没有在途采购" }}
                        columns={[
                          { title: "供应商 ID", dataIndex: "supplier_id", className: "mono", ellipsis: true },
                          { title: "行数", dataIndex: "lines", width: 70, align: "right" },
                          {
                            title: "已逾期行",
                            dataIndex: "overdue_lines",
                            width: 90,
                            align: "right",
                            render: (value: number) => (
                              <Tag color={value ? "red" : "default"} bordered={false}>
                                {value}
                              </Tag>
                            ),
                          },
                          {
                            title: "金额",
                            dataIndex: "amount",
                            width: 130,
                            align: "right",
                            render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
                          },
                        ]}
                      />
                    </Card>
                  </Col>
                </Row>
              ),
            },
            {
              key: "cost-basis",
              label: "成本口径",
              children: (
                <div>
                  <Row gutter={[12, 12]} style={{ marginBottom: 10 }}>
                    <Col xs={12} md={6}>
                      <KpiCard
                        title="批次口径合计"
                        value={Number(costBasis.totals.batch_amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
                        suffix="USD"
                        hint="按每批实价计价（估值口径）"
                      />
                    </Col>
                    <Col xs={12} md={6}>
                      <KpiCard
                        title="加权口径合计"
                        value={Number(costBasis.totals.weighted_amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
                        suffix="USD"
                        hint="按 SKU 现存数量加权后重估"
                      />
                    </Col>
                    <Col xs={12} md={6}>
                      <KpiCard
                        title="合计差额"
                        value={Number(costBasis.totals.diff_amount).toFixed(2)}
                        suffix="USD"
                        tone="warn"
                        hint="恒为 0：重加权不改变总额"
                      />
                    </Col>
                    <Col xs={12} md={6}>
                      <KpiCard
                        title="数量一致性"
                        value={costBasis.totals.qty_matches ? "一致" : "不一致"}
                        hint={`两口径合计 ${costBasis.totals.qty} 件`}
                      />
                    </Col>
                  </Row>
                  <Table<CostBasisItem>
                    size="small"
                    rowKey="batch_id"
                    dataSource={costBasis.items}
                    pagination={{ pageSize: 10, size: "small" }}
                    scroll={{ x: 920 }}
                    locale={{ emptyText: "当前快照没有可计价批次" }}
                    columns={[
                      { title: "批次", dataIndex: "batch_no", width: 120, className: "mono" },
                      { title: "SKU", dataIndex: "sku", width: 100, className: "mono" },
                      { title: "仓", dataIndex: "warehouse_code", width: 80, className: "mono" },
                      { title: "件数", dataIndex: "qty", width: 80, align: "right" },
                      {
                        title: "批次单价",
                        dataIndex: "batch",
                        width: 110,
                        align: "right",
                        render: (value: { unit_cost: string }) => <MoneyText value={value.unit_cost} />,
                      },
                      {
                        title: "加权单价",
                        dataIndex: "weighted",
                        width: 110,
                        align: "right",
                        render: (value: { unit_cost: string }) => <Text type="secondary">{Number(value.unit_cost).toFixed(2)}</Text>,
                      },
                      {
                        title: "批次金额",
                        dataIndex: "batch",
                        width: 120,
                        align: "right",
                        render: (value: { amount: string }) => <MoneyText value={value.amount} />,
                      },
                      {
                        title: "重估差额",
                        dataIndex: "diff_amount",
                        width: 120,
                        align: "right",
                        render: (value: string) => (
                          <Text type={Number(value) < 0 ? "danger" : Number(value) > 0 ? "success" : "secondary"}>
                            {Number(value) > 0 ? "+" : ""}
                            {Number(value).toFixed(2)}
                          </Text>
                        ),
                      },
                      {
                        title: "差异原因",
                        dataIndex: "diff_reason",
                        ellipsis: true,
                        render: (value: string) => <Text type="secondary" style={{ fontSize: 12 }}>{value}</Text>,
                      },
                    ]}
                  />
                  <Alert type="info" showIcon style={{ marginTop: 10 }} message="两个口径怎么读" description={costBasis.note} />
                </div>
              ),
            },
            {
              key: "ledger",
              label: `审批台账（${ledger.items.length}）`,
              children: (
                <Table<LedgerRow>
                  size="small"
                  rowKey="approval_no"
                  dataSource={ledger.items}
                  pagination={{ pageSize: 12, size: "small" }}
                  scroll={{ x: 980 }}
                  locale={{ emptyText: "没有带金额的审批单" }}
                  columns={[
                    { title: "审批单号", dataIndex: "approval_no", width: 160, className: "mono" },
                    { title: "业务类型", dataIndex: "biz_type", width: 140 },
                    {
                      title: "状态",
                      dataIndex: "status",
                      width: 100,
                      render: (value: string, row) =>
                        row.expired ? (
                          <Tag color="default">已过期</Tag>
                        ) : (
                          <Tag color={(STATUS_LABELS[value] || { color: "default" }).color}>
                            {(STATUS_LABELS[value] || { label: value }).label}
                          </Tag>
                        ),
                    },
                    { title: "发起人", dataIndex: "requested_by", width: 110 },
                    {
                      title: "发起时间",
                      dataIndex: "requested_at",
                      width: 140,
                      render: (value: string) => value.slice(0, 16).replace("T", " "),
                    },
                    {
                      title: "金额",
                      dataIndex: "amount",
                      width: 130,
                      align: "right",
                      render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
                    },
                    { title: "审批人", dataIndex: "decided_by", width: 100, render: (value: string | null) => value || "—" },
                    {
                      title: "驳回原因",
                      dataIndex: "reject_reason",
                      render: (value: string | null) => value || "—",
                    },
                  ]}
                />
              ),
            },
          ]}
        />
      </Card>

      <Alert
        type="warning"
        showIcon
        className="basis-note"
        style={{ marginTop: 12 }}
        message="这一页是存货口径，只读；单据口径的写操作在往来管理里"
        description="本页所有接口都是 GET：库存估值、持有成本、采购敞口都由快照算出来，财务能直接改库存数字，账实差异就再也查不清是谁改的。请款提交、收款确认、结算确认、关账走的是另一套权限（finance:draft / finance:settle），在往来管理、财务结算两组页面里。"
      />
    </div>
  );
}
