import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  InputNumber,
  Modal,
  Progress,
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
import dayjs, { type Dayjs } from "dayjs";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, MoneyText } from "../components/ui";
import { totalOf } from "../calc";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text } = Typography;

/**
 * 运营部工作台：促销、页面健康、清货。
 *
 * 运营真正要回答的是"这个 SKU 现在能不能推"。所以页面健康分不是拍出来的，
 * 而是四项扣分的和：断货风险、退货率、Listing 状态、不可售占比。每一项都能
 * 点开看依据，评审问"为什么 55 分"时能直接指着扣分项回答。
 *
 * 促销写入的是 `promotion_plan`——这张表原本只有种子数据，A3 库龄 Agent
 * 读它判断"滞销件有没有促销承接"，一直是"无计划"。运营能往里写之后，
 * 那条建议才真正闭环。
 */

type Promotion = {
  plan_id: string;
  sku: string;
  marketplace: string;
  start_date: string;
  end_date: string;
  days: number;
  status: string;
  status_label: string;
  uplift_ratio: number;
  daily_qty: number | null;
  available_qty: number | null;
  coverage_days: number | null;
  incremental_qty: number;
  incremental_amount: { amount: string; currency: string };
  risk: string | null;
  is_current: boolean;
};

type HealthRow = {
  sku: string;
  title: string | null;
  marketplace: string | null;
  listing_state: string;
  variant_state: string;
  buybox_rate: number;
  available_qty: number | null;
  coverage_days: number | null;
  daily_qty: number | null;
  trend: string;
  return_rate: number;
  health_score: number;
  issues: string[];
};

type ClearanceRow = {
  sku: string;
  batches: number;
  qty: number;
  amount: { amount: string; currency: string };
  max_age_days: number;
  suggestion: string;
  urgency: string;
};

// 数据集里有 `running` 这种历史写法：它语义上等同 active。
// 不认它，这条方案会显示成灰色 + 操作列写"已归档"，与实际"进行中"矛盾。
const STATUS_COLORS: Record<string, string> = {
  planned: "default",
  active: "green",
  running: "green",
  ended: "default",
  cancelled: "red",
};

const ACTIVE_STATES = new Set(["active", "running"]);

export default function P13Operations() {
  const { has } = useAuth();
  const canDraft = has("promotion:draft");
  const { data, error, loading, reload } = useAsync(async () => {
    const [promotions, health, clearance] = await Promise.all([
      api.get<{ items: Promotion[]; summary: { total: number; active: number; planned: number; current: number } }>(
        "/operations/promotions",
      ),
      api.get<{ items: HealthRow[]; summary: { sku_count: number; at_risk: number; avg_score: number } }>(
        "/operations/listing-health",
      ),
      api.get<{ items: ClearanceRow[] }>("/operations/clearance-candidates"),
    ]);
    return { promotions: promotions.data, health: health.data, clearance: clearance.data.items };
  }, []);

  const [open, setOpen] = useState(false);
  const [sku, setSku] = useState<string | undefined>();
  const [range, setRange] = useState<[Dayjs, Dayjs] | null>(null);
  const [uplift, setUplift] = useState(1.2);
  const [busy, setBusy] = useState(false);

  const create = async () => {
    if (!sku || !range) {
      message.warning("请选择 SKU 与促销起止日期");
      return;
    }
    setBusy(true);
    try {
      await api.post("/operations/promotions", {
        sku,
        start_date: range[0].format("YYYY-MM-DD"),
        end_date: range[1].format("YYYY-MM-DD"),
        uplift_ratio: uplift,
      });
      message.success("促销方案已建立（待启动）");
      setOpen(false);
      setRange(null);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "创建失败");
    } finally {
      setBusy(false);
    }
  };

  const setStatus = async (plan: Promotion, next: string) => {
    setBusy(true);
    try {
      await api.post(`/operations/promotions/${plan.plan_id}/status`, { status: next });
      message.success(`${plan.sku} 已${next === "active" ? "启动" : next === "ended" ? "结束" : "取消"}`);
      reload();
    } catch (caught: any) {
      message.error(caught.message || "状态变更失败");
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <LoadingState tip="正在计算页面健康度…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { promotions, health, clearance } = data;
  const skuOptions = health.items.map((item) => ({ value: item.sku, label: `${item.sku} · ${item.title || ""}` }));
  // 金额累加走整数域：几十条清仓单的尾差累起来，会让合计和明细对不上
  const clearanceAmount = totalOf(clearance.map((item) => item.amount.amount), 0);

  return (
    <div>
      <PageTitle
        title="促销与页面健康"
        desc="促销方案落 promotion_plan（库龄 Agent 会读它），页面健康分由断货风险、退货率、Listing 状态、不可售占比四项扣分构成，每一项都能追问。"
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="进行中促销" value={promotions.summary.active} suffix="个" hint={`共 ${promotions.summary.total} 个方案`} />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="待启动方案"
            value={promotions.summary.planned}
            suffix="个"
            tone={promotions.summary.planned ? "warn" : "normal"}
            hint="启动前确认在途"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="平均页面健康"
            value={health.summary.avg_score}
            suffix="分"
            tone={health.summary.avg_score < 70 ? "warn" : "normal"}
            hint={`${health.summary.at_risk} 个 SKU 低于 60 分`}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="清货在库金额"
            value={clearanceAmount}
            suffix="USD"
            hint={`${clearance.length} 个 SKU 超 90 天`}
          />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          defaultActiveKey="promotions"
          tabBarExtraContent={
            canDraft ? (
              <Button type="primary" size="small" icon={<PlusOutlined />} onClick={() => setOpen(true)}>
                新建促销
              </Button>
            ) : null
          }
          items={[
            {
              key: "promotions",
              label: `促销方案（${promotions.items.length}）`,
              children: (
                <Table<Promotion>
                  size="small"
                  rowKey="plan_id"
                  dataSource={promotions.items}
                  pagination={{ pageSize: 10, size: "small" }}
                  scroll={{ x: 1040 }}
                  locale={{ emptyText: "还没有促销方案" }}
                  columns={[
                    { title: "SKU", dataIndex: "sku", width: 92, className: "mono" },
                    { title: "站点", dataIndex: "marketplace", width: 66 },
                    {
                      title: "档期",
                      width: 190,
                      render: (_: unknown, row) => (
                        <span>
                          {row.start_date} → {row.end_date}
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            {" "}
                            ({row.days} 天)
                          </Text>
                        </span>
                      ),
                    },
                    {
                      title: "状态",
                      dataIndex: "status",
                      width: 96,
                      render: (value: string, row) => (
                        <Space size={4}>
                          <Tag color={STATUS_COLORS[value]}>{row.status_label}</Tag>
                          {row.is_current ? <Tag color="blue" bordered={false}>进行中</Tag> : null}
                        </Space>
                      ),
                    },
                    {
                      title: "提升系数",
                      dataIndex: "uplift_ratio",
                      width: 92,
                      align: "right",
                      render: (value: number) => `×${value.toFixed(2)}`,
                    },
                    { title: "可售", dataIndex: "available_qty", width: 82, align: "right" },
                    {
                      title: "覆盖天数",
                      dataIndex: "coverage_days",
                      width: 96,
                      align: "right",
                      render: (value: number | null) => (value === null ? "—" : `${value} 天`),
                    },
                    {
                      title: "增量件数",
                      dataIndex: "incremental_qty",
                      width: 92,
                      align: "right",
                      render: (value: number, row) => (
                        <span>
                          {value}
                          {row.risk ? (
                            <Tag color="orange" bordered={false} style={{ marginLeft: 4 }}>
                              断货
                            </Tag>
                          ) : null}
                        </span>
                      ),
                    },
                    {
                      title: "增量成本",
                      dataIndex: "incremental_amount",
                      width: 110,
                      align: "right",
                      render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
                    },
                    {
                      title: "操作",
                      width: 128,
                      fixed: "right",
                      render: (_: unknown, row) =>
                        !canDraft ? (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            只读
                          </Text>
                        ) : row.status === "planned" ? (
                          <Button size="small" type="link" loading={busy} onClick={() => setStatus(row, "active")}>
                            启动
                          </Button>
                        ) : ACTIVE_STATES.has(row.status) ? (
                          <Button size="small" type="link" loading={busy} onClick={() => setStatus(row, "ended")}>
                            结束
                          </Button>
                        ) : (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            已归档
                          </Text>
                        ),
                    },
                  ]}
                />
              ),
            },
            {
              key: "health",
              label: `页面健康（${health.items.length}）`,
              children: (
                <Table<HealthRow>
                  size="small"
                  rowKey="sku"
                  dataSource={health.items}
                  pagination={{ pageSize: 12, size: "small" }}
                  scroll={{ x: 1000 }}
                  columns={[
                    { title: "SKU", dataIndex: "sku", width: 92, className: "mono" },
                    { title: "标题", dataIndex: "title", width: 200, ellipsis: true },
                    {
                      title: "Listing",
                      dataIndex: "listing_state",
                      width: 96,
                      render: (value: string) => (
                        <Tag color={value === "active" ? "green" : "red"} bordered={false}>
                          {value}
                        </Tag>
                      ),
                    },
                    {
                      title: "健康分",
                      dataIndex: "health_score",
                      width: 168,
                      render: (value: number) => (
                        <Progress
                          percent={value}
                          size="small"
                          status={value < 60 ? "exception" : value < 80 ? "active" : "success"}
                          format={(percent) => `${percent} 分`}
                        />
                      ),
                    },
                    {
                      title: "覆盖",
                      dataIndex: "coverage_days",
                      width: 82,
                      align: "right",
                      render: (value: number | null) => (value === null ? "—" : `${value.toFixed(0)} 天`),
                    },
                    {
                      title: "日销",
                      dataIndex: "daily_qty",
                      width: 76,
                      align: "right",
                      render: (value: number | null, row) => (
                        <span>
                          {value ?? "—"}
                          {row.trend === "up" ? " ↑" : row.trend === "down" ? " ↓" : ""}
                        </span>
                      ),
                    },
                    {
                      title: "退货率",
                      dataIndex: "return_rate",
                      width: 90,
                      align: "right",
                      render: (value: number) => (
                        <Tag color={value > 0.12 ? "red" : "default"} bordered={false}>
                          {(value * 100).toFixed(1)}%
                        </Tag>
                      ),
                    },
                    {
                      title: "扣分项",
                      dataIndex: "issues",
                      render: (value: string[]) =>
                        value.length ? (
                          <Space size={4} wrap>
                            {value.map((item) => (
                              <Tag color="orange" key={item} bordered={false}>
                                {item}
                              </Tag>
                            ))}
                          </Space>
                        ) : (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            无
                          </Text>
                        ),
                    },
                  ]}
                />
              ),
            },
            {
              key: "clearance",
              label: `清货候选（${clearance.length}）`,
              children: (
                <Table<ClearanceRow>
                  size="small"
                  rowKey="sku"
                  dataSource={clearance}
                  pagination={false}
                  scroll={{ x: 760 }}
                  locale={{ emptyText: "没有超过 90 天的库存" }}
                  columns={[
                    { title: "SKU", dataIndex: "sku", width: 100, className: "mono" },
                    { title: "批次", dataIndex: "batches", width: 70, align: "right" },
                    { title: "剩余件数", dataIndex: "qty", width: 100, align: "right" },
                    {
                      title: "占用金额",
                      dataIndex: "amount",
                      width: 130,
                      align: "right",
                      render: (value: { amount: string; currency: string }) => <MoneyText value={value.amount} />,
                    },
                    {
                      title: "最长库龄",
                      dataIndex: "max_age_days",
                      width: 100,
                      align: "right",
                      render: (value: number) => (
                        <Tag color={value > 180 ? "red" : "orange"} bordered={false}>
                          {value} 天
                        </Tag>
                      ),
                    },
                    { title: "建议动作", dataIndex: "suggestion" },
                  ]}
                />
              ),
            },
          ]}
        />
      </Card>

      <Alert
        type="info"
        showIcon
        style={{ marginTop: 12 }}
        message="不可售库存不允许进促销池；促销期预计出货超过可售库存会被直接拒绝"
        description="这两条是硬规则，没有 force 开关。放行等于批准一个必然断货的方案——运营点得下去，仓库却发不出货，最后背锅的是客服。清货走的是另一条路径（清货渠道 / 报废），不是促销。"
      />

      <Modal
        open={open}
        title="新建促销方案"
        onCancel={() => setOpen(false)}
        onOk={create}
        confirmLoading={busy}
        okText="建立方案"
        width={520}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <div>
            <div style={{ marginBottom: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                SKU
              </Text>
            </div>
            <Select
              style={{ width: "100%" }}
              placeholder="选择要促销的 SKU"
              value={sku}
              onChange={setSku}
              options={skuOptions}
              showSearch
              optionFilterProp="label"
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                促销档期（最长 60 天）
              </Text>
            </div>
            <DatePicker.RangePicker
              value={range}
              onChange={(value) => setRange(value as [Dayjs, Dayjs] | null)}
              disabledDate={(current) => current && current < dayjs().startOf("day")}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                销量提升系数
              </Text>
            </div>
            <InputNumber min={1} max={3} step={0.1} value={uplift} onChange={(value) => setUplift(Number(value || 1.2))} />
            <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
              1.2 表示预计销量提升 20%
            </Text>
          </div>
          <Alert
            type="info"
            showIcon
            message="提交时会校验可售库存是否够支撑整个档期"
            description="不够会被拒绝并给出建议（缩短档期 / 下调系数 / 先补货）。这条校验刻意不给跳过。"
          />
        </Space>
      </Modal>
    </div>
  );
}
