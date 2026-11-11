import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Col,
  DatePicker,
  Form,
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
import dayjs, { type Dayjs } from "dayjs";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, MoneyText } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 价格与折扣：调价队列 + 商品折扣。
 *
 * 为什么价格不能直接在 Listing 列表里改：价格有三个来源（跟价、清货、促销）。
 * 直接改字段等于"最后保存的人赢"，输的那一方不会收到任何通知，而毛利要等到月底
 * 才发现少了。所以调价走「申请 → 审批 → 生效」三步，`listing.price` 只在生效时写一次。
 *
 * 折扣与促销是两个字段：促销方案里 `uplift_ratio` 描述的是**销量倍数**，折扣描述的是
 * **价格**。二者不能互推——打折不一定带来等比例的销量提升。混成一个字段，
 * 等于把营销判断当成了数学恒等式。
 */

type PriceTask = {
  task_no: string;
  sku: string;
  store_name: string;
  market: string;
  current_price: number;
  target_price: number;
  delta: number;
  change_pct: number | null;
  currency: string;
  reason_code: string;
  reason_text: string;
  status: string;
  requested_by: string | null;
  decided_by: string | null;
  decided_at: string | null;
  effective_at: string | null;
  created_at: string | null;
};

type PriceData = {
  items: PriceTask[];
  summary: { total: number; pending: number; approved: number; applied: number; rejected: number; expired: number };
};

type Discount = {
  plan_id: string;
  sku: string;
  marketplace: string;
  start_date: string;
  end_date: string;
  status: string;
  active: boolean;
  discount_type: string;
  discount_value: number | null;
  discount_price: number | null;
  list_price: number | null;
  off_pct: number | null;
};

type DiscountData = { items: Discount[]; summary: { total: number; active: number; avg_off_pct: number } };

const TASK_STATUS: Record<string, { color: string; text: string }> = {
  pending: { color: "processing", text: "待审批" },
  approved: { color: "blue", text: "已批准待生效" },
  applied: { color: "green", text: "已生效" },
  rejected: { color: "red", text: "已驳回" },
  expired: { color: "default", text: "已过期" },
};

const REASON_TEXT: Record<string, string> = {
  price_war: "跟价",
  clearance: "清货",
  promo: "促销",
  cost_up: "成本上涨",
  manual: "人工",
};

export default function P25Price({ initialTab }: { initialTab?: string }) {
  const [tab, setTab] = useState(initialTab || "price");
  const [priceOpen, setPriceOpen] = useState(false);
  const [discountOpen, setDiscountOpen] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [priceForm] = Form.useForm();
  const [discountForm] = Form.useForm();

  const prices = useAsync<PriceData>(() => fetchData<PriceData>("/catalog-ops/price-tasks"), []);
  const discounts = useAsync<DiscountData>(() => fetchData<DiscountData>("/ops-center/discounts"), []);
  const listings = useAsync<{ items: { sku: string; store_name: string; price: number }[] }>(
    () => fetchData<{ items: { sku: string; store_name: string; price: number }[] }>("/catalog-ops/listings?status=live"),
    [],
  );

  const refresh = () => {
    prices.reload();
    discounts.reload();
  };

  const createTask = async () => {
    const values = await priceForm.validateFields();
    setBusy("create");
    try {
      const { data: result } = await api.post<{ task_no: string; change_pct: number }>("/catalog-ops/price-tasks", {
        sku: values.sku,
        store_name: values.store_name,
        target_price: values.target_price,
        reason_code: values.reason_code,
        reason_text: values.reason_text,
      });
      message.success(`已创建 ${result.task_no}，变动 ${result.change_pct}%`);
      setPriceOpen(false);
      priceForm.resetFields();
      refresh();
    } catch (error) {
      message.error((error as { message?: string }).message || "创建失败");
    } finally {
      setBusy(null);
    }
  };

  const decide = async (task: PriceTask, decision: "approve" | "reject") => {
    const run = async (reason: string) => {
      setBusy(task.task_no);
      try {
        await api.post(`/catalog-ops/price-tasks/${task.task_no}/decide`, { decision, reason });
        message.success(decision === "approve" ? "已批准" : "已驳回");
        refresh();
      } catch (error) {
        message.error((error as { message?: string }).message || "操作失败");
      } finally {
        setBusy(null);
      }
    };
    if (decision === "reject") {
      let reason = "";
      Modal.confirm({
        title: `驳回 ${task.task_no}`,
        content: (
          <Input.TextArea
            rows={3}
            placeholder="驳回原因（至少 4 个字）"
            onChange={(event) => {
              reason = event.target.value;
            }}
          />
        ),
        onOk: () => run(reason),
      });
      return;
    }
    await run("");
  };

  const apply = async (task: PriceTask) => {
    setBusy(task.task_no);
    try {
      const { data: result } = await api.post<{ before_price: number; after_price: number }>(
        `/catalog-ops/price-tasks/${task.task_no}/apply`,
      );
      message.success(`已生效：${result.before_price} → ${result.after_price}`);
      refresh();
    } catch (error) {
      message.error((error as { message?: string }).message || "生效失败");
    } finally {
      setBusy(null);
    }
  };

  const createDiscount = async () => {
    const values = await discountForm.validateFields();
    const range = values.range as [Dayjs, Dayjs];
    setBusy("discount");
    try {
      const { data: result } = await api.post<{ discount_price: number; off_pct: number; below_cost: boolean }>(
        "/ops-center/discounts",
        {
          sku: values.sku,
          discount_type: values.discount_type,
          discount_value: values.discount_value,
          start_date: range[0].format("YYYY-MM-DD"),
          end_date: range[1].format("YYYY-MM-DD"),
          ack_loss: values.ack_loss || false,
          reason: values.reason || "",
        },
      );
      message.success(
        result.below_cost
          ? `已设置：折后 ${result.discount_price}（低于成本，已按亏本促销记录）`
          : `已设置：折后 ${result.discount_price}，降幅 ${result.off_pct}%`,
      );
      setDiscountOpen(false);
      discountForm.resetFields();
      refresh();
    } catch (error) {
      message.error((error as { message?: string }).message || "设置失败");
    } finally {
      setBusy(null);
    }
  };

  if (prices.loading && !prices.data) return <LoadingState />;
  if (prices.error) return <ErrorState error={prices.error} onRetry={prices.reload} />;

  const summary = prices.data!.summary;
  const skuOptions = (listings.data?.items || []).map((row) => ({
    value: row.sku,
    label: `${row.sku} · ${row.store_name} · ${row.price}`,
  }));

  return (
    <div>
      <PageTitle title="价格与折扣" desc="调价申请、审批与生效；商品折扣设置" />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard title="待审批" value={summary.pending} suffix="单" hint="含跟价与清货" />
        </Col>
        <Col span={4}>
          <KpiCard title="待生效" value={summary.approved} suffix="单" hint="已批准但未写回价格" />
        </Col>
        <Col span={4}>
          <KpiCard title="本月生效" value={summary.applied} suffix="单" />
        </Col>
        <Col span={4}>
          <KpiCard title="已驳回" value={summary.rejected} suffix="单" hint="驳回必须写原因" />
        </Col>
        <Col span={4}>
          <KpiCard title="过期未执行" value={summary.expired} suffix="单" hint="审批拖过了窗口" />
        </Col>
        <Col span={4}>
          <KpiCard
            title="折扣生效中"
            value={discounts.data?.summary.active ?? "—"}
            suffix="个"
            hint={discounts.data ? `平均降幅 ${discounts.data.summary.avg_off_pct}%` : ""}
          />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            {
              key: "price",
              label: `调价队列（${summary.total}）`,
              children: (
                <>
                  <Space style={{ marginBottom: 12 }}>
                    <Button type="primary" icon={<PlusOutlined />} onClick={() => setPriceOpen(true)}>
                      新建调价申请
                    </Button>
                    <Text type="secondary">改价不直接写 Listing：审批批的是一个具体数字，不是一次改价许可。</Text>
                  </Space>
                  <Table<PriceTask>
                    rowKey="task_no"
                    size="small"
                    dataSource={prices.data!.items}
                    pagination={{ pageSize: 10, hideOnSinglePage: true }}
                    columns={[
                      { title: "单号", dataIndex: "task_no", width: 130 },
                      { title: "SKU", dataIndex: "sku", width: 100, render: (value: string) => <Text strong>{value}</Text> },
                      { title: "店铺", dataIndex: "store_name", width: 140 },
                      {
                        title: "当前价 → 目标价",
                        width: 170,
                        render: (_: unknown, row: PriceTask) => (
                          <Space size={4}>
                            <MoneyText value={row.current_price.toFixed(2)} />
                            <span>→</span>
                            <Text strong>{row.target_price.toFixed(2)}</Text>
                          </Space>
                        ),
                      },
                      {
                        title: "变动",
                        dataIndex: "change_pct",
                        width: 90,
                        align: "right" as const,
                        render: (value: number | null) =>
                          value === null ? "—" : value > 0 ? <Text type="danger">+{value}%</Text> : <Text type="success">{value}%</Text>,
                      },
                      {
                        title: "原因",
                        width: 200,
                        render: (_: unknown, row: PriceTask) => (
                          <Space direction="vertical" size={0}>
                            <Tag>{REASON_TEXT[row.reason_code] || row.reason_code}</Tag>
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {row.reason_text}
                            </Text>
                          </Space>
                        ),
                      },
                      {
                        title: "状态",
                        dataIndex: "status",
                        width: 120,
                        render: (value: string) => (
                          <Tag color={TASK_STATUS[value]?.color}>{TASK_STATUS[value]?.text || value}</Tag>
                        ),
                      },
                      {
                        title: "操作",
                        width: 150,
                        render: (_: unknown, row: PriceTask) => (
                          <Space size={4}>
                            {row.status === "pending" ? (
                              <>
                                <Button size="small" type="link" loading={busy === row.task_no} onClick={() => decide(row, "approve")}>
                                  批准
                                </Button>
                                <Button size="small" type="link" danger loading={busy === row.task_no} onClick={() => decide(row, "reject")}>
                                  驳回
                                </Button>
                              </>
                            ) : row.status === "approved" ? (
                              <Button size="small" loading={busy === row.task_no} onClick={() => apply(row)}>
                                生效
                              </Button>
                            ) : (
                              <Text type="secondary">—</Text>
                            )}
                          </Space>
                        ),
                      },
                    ]}
                  />
                </>
              ),
            },
            {
              key: "discount",
              label: `商品折扣（${discounts.data?.summary.total ?? 0}）`,
              children: (
                <>
                  <Space style={{ marginBottom: 12 }}>
                    <Button type="primary" icon={<PlusOutlined />} onClick={() => setDiscountOpen(true)}>
                      设置折扣
                    </Button>
                    <Text type="secondary">折后价低于成本时会要求显式承认亏本——亏本清货可以做，但不能是算错了。</Text>
                  </Space>
                  <Table<Discount>
                    rowKey="plan_id"
                    size="small"
                    dataSource={discounts.data?.items || []}
                    pagination={{ pageSize: 10, hideOnSinglePage: true }}
                    columns={[
                      { title: "SKU", dataIndex: "sku", width: 110 },
                      { title: "站点", dataIndex: "marketplace", width: 80 },
                      {
                        title: "标价 → 折后价",
                        width: 170,
                        render: (_: unknown, row: Discount) => (
                          <Space size={4}>
                            <MoneyText value={row.list_price === null ? "—" : row.list_price.toFixed(2)} />
                            <span>→</span>
                            <Text strong>{row.discount_price === null ? "—" : row.discount_price.toFixed(2)}</Text>
                          </Space>
                        ),
                      },
                      {
                        title: "降幅",
                        dataIndex: "off_pct",
                        width: 90,
                        align: "right" as const,
                        render: (value: number | null) => (value === null ? "—" : `${value}%`),
                      },
                      {
                        title: "有效期",
                        width: 200,
                        render: (_: unknown, row: Discount) => `${row.start_date} ~ ${row.end_date}`,
                      },
                      {
                        title: "状态",
                        width: 100,
                        render: (_: unknown, row: Discount) => (
                          <Tag color={row.active ? "green" : "default"}>{row.active ? "生效中" : row.status}</Tag>
                        ),
                      },
                    ]}
                  />
                </>
              ),
            },
          ]}
        />
      </Card>

      <Modal title="新建调价申请" open={priceOpen} onCancel={() => setPriceOpen(false)} onOk={createTask} confirmLoading={busy === "create"}>
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="降幅超过 30% 时，原因必须选清货或促销"
          description="把清货伪装成日常跟价，毛利会在月底才暴露。"
        />
        <Form form={priceForm} layout="vertical" initialValues={{ reason_code: "manual" }}>
          <Form.Item name="sku" label="SKU" rules={[{ required: true, message: "请选择 SKU" }]}>
            <Select showSearch options={skuOptions} placeholder="选择在售 Listing" />
          </Form.Item>
          <Form.Item noStyle shouldUpdate>
            {() => (
              <Form.Item name="store_name" label="店铺" rules={[{ required: true, message: "请选择店铺" }]}>
                <Select
                  options={(listings.data?.items || [])
                    .filter((row) => row.sku === priceForm.getFieldValue("sku"))
                    .map((row) => ({ value: row.store_name, label: row.store_name }))}
                />
              </Form.Item>
            )}
          </Form.Item>
          <Form.Item name="target_price" label="目标价" rules={[{ required: true, message: "填写目标价" }]}>
            <InputNumber min={0.01} step={0.5} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item name="reason_code" label="原因码" rules={[{ required: true }]}>
            <Select
              options={[
                { value: "price_war", label: "跟价" },
                { value: "clearance", label: "清货" },
                { value: "promo", label: "促销" },
                { value: "cost_up", label: "成本上涨" },
                { value: "manual", label: "人工" },
              ]}
            />
          </Form.Item>
          <Form.Item name="reason_text" label="原因说明" rules={[{ required: true, min: 4, message: "至少 4 个字，「跟价」这种等于没写" }]}>
            <Input.TextArea rows={3} placeholder="具体到竞品、批次或活动，审批人才判断得了" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="设置商品折扣"
        open={discountOpen}
        onCancel={() => setDiscountOpen(false)}
        onOk={createDiscount}
        confirmLoading={busy === "discount"}
      >
        <Form form={discountForm} layout="vertical" initialValues={{ discount_type: "percent", discount_value: 15 }}>
          <Form.Item name="sku" label="SKU" rules={[{ required: true, message: "请选择 SKU" }]}>
            <Select showSearch options={skuOptions} placeholder="选择在售 Listing" />
          </Form.Item>
          <Form.Item name="discount_type" label="折扣方式" rules={[{ required: true }]}>
            <Select
              options={[
                { value: "percent", label: "按百分比" },
                { value: "amount", label: "直减金额" },
              ]}
            />
          </Form.Item>
          <Form.Item name="discount_value" label="折扣值" rules={[{ required: true, message: "填写折扣值" }]}>
            <InputNumber min={0.01} style={{ width: "100%" }} addonAfter={discountForm.getFieldValue("discount_type") === "percent" ? "%" : "USD"} />
          </Form.Item>
          <Form.Item name="range" label="有效期" rules={[{ required: true, message: "选择起止日期" }]}>
            <DatePicker.RangePicker style={{ width: "100%" }} defaultValue={[dayjs(), dayjs().add(14, "day")]} />
          </Form.Item>
          <Form.Item name="ack_loss" valuePropName="checked" label=" ">
            <Checkbox>我知道折后价可能低于成本，本批按亏本促销处理</Checkbox>
          </Form.Item>
          <Form.Item name="reason" label="亏本原因（低于成本时必填）">
            <Input placeholder="如：尾货清仓，回笼资金" />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
