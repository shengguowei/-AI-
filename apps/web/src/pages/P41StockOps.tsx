import { useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Row,
  Segmented,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import {
  AuditOutlined,
  DeleteOutlined,
  SwapOutlined,
  WarningOutlined,
} from "@ant-design/icons";
import { fetchData, postData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAuth } from "../auth/AuthProvider";
import { useAsync } from "../hooks/useAsync";

const { Text, Paragraph } = Typography;

/**
 * 库存作业：盘点 / 调拨 / 报损。
 *
 * 这个页面的存在本身就是一个修复。在此之前库存模块只有四个 GET——库存只能看不能动，
 * 而期初导入的说明里写着「改数量请走盘点差异」，指向一个界面上根本不存在的功能。
 *
 * 界面上要反复讲清三件事，否则用户一定会误解：
 *
 * 1. **提交不等于生效。** 三个动作都要仓储主管批准后才会改动批次与四量。表单提交后
 *    单据停在「待审批」，库存一分没动。不把这句话摆在显眼位置，用户第二天会来问
 *    「我昨天盘完怎么数没变」。
 * 2. **未盘不等于盘亏。** 盘点表里没录数的行显示「—」而不是 0；提交时会被拦住。
 *    把没数的行当 0，一次盘点就能凭空写出几十条盘亏。
 * 3. **调拨不重置库龄。** 目标仓的新批次继承原批次的首次入库时间，页面上直接显示
 *    继承结果，免得有人以为「调到新仓就是新货」。
 */

type CountLine = {
  batch_no: string;
  sku: string;
  warehouse_code: string;
  book_qty: number;
  counted_qty: number | null;
  diff_qty: number;
  note: string | null;
};

type CountRow = {
  count_no: string;
  warehouse_code: string;
  scope_sku: string | null;
  status: string;
  status_label: string;
  book_qty: number;
  counted_qty: number;
  diff_qty: number;
  diff_amount: string;
  currency: string;
  created_by: string;
  created_at: string;
  applied_at: string | null;
  approval_id: string | null;
  lines?: CountLine[];
};

type TransferRow = {
  transfer_no: string;
  sku: string;
  from_warehouse: string;
  to_warehouse: string;
  from_batch_no: string;
  to_batch_no: string | null;
  qty: number;
  status: string;
  status_label: string;
  reason: string | null;
  created_at: string;
  applied_at: string | null;
};

type ScrapRow = {
  scrap_no: string;
  batch_no: string;
  sku: string;
  warehouse_code: string;
  segment: string;
  segment_label: string;
  qty: number;
  amount: string;
  currency: string;
  reason: string;
  attachment_no: string | null;
  status: string;
  status_label: string;
  created_at: string;
  applied_at: string | null;
};

type BatchRow = {
  batch_id: string;
  batch_no: string;
  sku: string;
  warehouse_code: string;
  qty_remaining: number;
  unit_cost: string;
  first_received_at: string;
};

const STATUS_TONE: Record<string, string> = {
  counting: "blue",
  submitted: "orange",
  approved: "cyan",
  applied: "green",
  rejected: "red",
  cancelled: "default",
};

const SEGMENT_OPTIONS = [
  { value: "available", label: "可售" },
  { value: "unsellable", label: "不可售（残次）" },
  { value: "frozen", label: "冻结" },
  { value: "reserved", label: "预留" },
];

function statusTag(status: string, label: string) {
  return <Tag color={STATUS_TONE[status] || "default"}>{label}</Tag>;
}

export default function P41StockOps() {
  const { has } = useAuth();
  const canCount = has("inventory:count");
  const canTransfer = has("inventory:transfer");
  const canScrap = has("inventory:scrap");

  const [tab, setTab] = useState<"count" | "transfer" | "scrap">(
    canCount ? "count" : canTransfer ? "transfer" : "scrap",
  );
  const [reloadKey, setReloadKey] = useState(0);
  const bump = () => setReloadKey((value) => value + 1);

  const counts = useAsync(
    () => fetchData<{ items: CountRow[]; summary: Record<string, number> }>("/inventory/counts?page_size=50"),
    [reloadKey],
  );
  const transfers = useAsync(
    () =>
      fetchData<{ items: TransferRow[]; summary: Record<string, number> }>(
        "/inventory/transfers?page_size=50",
      ),
    [reloadKey],
  );
  const scraps = useAsync(
    () => fetchData<{ items: ScrapRow[]; summary: Record<string, number> }>("/inventory/scraps?page_size=50"),
    [reloadKey],
  );
  const batches = useAsync(() => fetchData<BatchRow[]>("/inventory/batches"), [reloadKey]);

  const batchOptions = useMemo(
    () =>
      (batches.data || []).map((row) => ({
        value: row.batch_no,
        label: `${row.batch_no} · ${row.sku} · ${row.warehouse_code} · 余 ${row.qty_remaining}`,
        row,
      })),
    [batches.data],
  );

  const pending =
    (counts.data?.items || []).filter((row) => row.status === "submitted").length +
    (transfers.data?.items || []).filter((row) => row.status === "submitted").length +
    (scraps.data?.items || []).filter((row) => row.status === "submitted").length;

  return (
    <div>
      <PageTitle
        title="库存作业"
        desc="盘点 / 调拨 / 报损：三类会改变账面库存的动作，全部走审批后才落库"
      />

      <Alert
        type="warning"
        showIcon
        icon={<WarningOutlined />}
        style={{ marginBottom: 12 }}
        message="提交不等于生效"
        description={
          <span>
            这三个动作都会改变账面库存，所以提交后单据停在「待审批」，<b>库存一分不动</b>。
            仓储主管在审批页通过后，才会扣减/增加批次与四量分段，并重建库存快照。
          </span>
        }
      />

      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="待审批" value={pending} hint="三类单据合计" tone={pending ? "warn" : "normal"} />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard title="盘点单" value={(counts.data?.items || []).length} hint="最近 50 条" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard title="调拨单" value={(transfers.data?.items || []).length} hint="最近 50 条" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="报损单"
            value={(scraps.data?.items || []).length}
            hint="最近 50 条"
            tone={(scraps.data?.items || []).some((row) => row.status === "submitted") ? "warn" : "normal"}
          />
        </Col>
      </Row>

      <Card size="small">
        {/* Segmented 的根节点是 inline-block，直接跟一个 inline-flex 的 Space
            会被排到同一行——页签和「新建盘点单」挤在一起，看着像两个不相关的控件
            同属一组。包一层块级容器把它压成独立一行。 */}
        <div style={{ marginBottom: 12 }}>
          <Segmented
            value={tab}
            onChange={(value) => setTab(value as "count" | "transfer" | "scrap")}
            options={[
              { value: "count", label: "盘点", icon: <AuditOutlined /> },
              { value: "transfer", label: "调拨", icon: <SwapOutlined /> },
              { value: "scrap", label: "报损", icon: <DeleteOutlined /> },
            ]}
          />
        </div>
        {tab === "count" ? (
          <CountPane
            state={counts}
            batches={batchOptions}
            canWrite={canCount}
            onChanged={() => {
              bump();
              counts.reload();
            }}
          />
        ) : null}
        {tab === "transfer" ? (
          <TransferPane
            state={transfers}
            batches={batchOptions}
            canWrite={canTransfer}
            onChanged={() => {
              bump();
              transfers.reload();
            }}
          />
        ) : null}
        {tab === "scrap" ? (
          <ScrapPane
            state={scraps}
            batches={batchOptions}
            canWrite={canScrap}
            onChanged={() => {
              bump();
              scraps.reload();
            }}
          />
        ) : null}
      </Card>
    </div>
  );
}

// ---------------------------------------------------------------- 盘点

function CountPane({
  state,
  batches,
  canWrite,
  onChanged,
}: {
  state: ReturnType<typeof useAsync<{ items: CountRow[]; summary: Record<string, number> }>>;
  batches: { value: string; label: string; row: BatchRow }[];
  canWrite: boolean;
  onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [detail, setDetail] = useState<CountRow | null>(null);
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const [draft, setDraft] = useState<Record<string, number>>({});

  const warehouses = useMemo(
    () => Array.from(new Set(batches.map((item) => item.row.warehouse_code))).sort(),
    [batches],
  );

  const create = async () => {
    const values = await form.validateFields();
    setSaving(true);
    try {
      const created = await postData<CountRow>("/inventory/counts", values);
      message.success(`已建盘点单 ${created.count_no}，账面 ${created.book_qty} 件`);
      setOpen(false);
      form.resetFields();
      onChanged();
    } catch (error) {
      message.error((error as { message?: string }).message || "建单失败");
    } finally {
      setSaving(false);
    }
  };

  const loadDetail = async (countNo: string) => {
    try {
      const row = await fetchData<CountRow>(`/inventory/counts/${countNo}`);
      setDetail(row);
      setDraft(
        Object.fromEntries(
          (row.lines || [])
            .filter((line) => line.counted_qty !== null)
            .map((line) => [line.batch_no, Number(line.counted_qty)]),
        ),
      );
    } catch (error) {
      message.error((error as { message?: string }).message || "加载明细失败");
    }
  };

  const saveLines = async () => {
    if (!detail) return;
    const entries = Object.entries(draft).map(([batch_no, counted_qty]) => ({
      batch_no,
      counted_qty,
    }));
    if (!entries.length) {
      message.warning("还没有录入任何实盘数");
      return;
    }
    setSaving(true);
    try {
      const summary = await postData<{ diff_qty: number; pending_lines: number }>(
        `/inventory/counts/${detail.count_no}/lines`,
        { entries },
      );
      message.success(`已保存：差异 ${summary.diff_qty} 件，还有 ${summary.pending_lines} 个批次没盘`);
      onChanged();
      await loadDetail(detail.count_no);
    } catch (error) {
      message.error((error as { message?: string }).message || "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const submit = async () => {
    if (!detail) return;
    setSaving(true);
    try {
      const result = await postData<CountRow & { approval_no: string }>(
        `/inventory/counts/${detail.count_no}/submit`,
      );
      message.success(`已提交审批：${result.approval_no}`);
      setDetail(null);
      onChanged();
    } catch (error) {
      message.error((error as { message?: string }).message || "提交失败");
    } finally {
      setSaving(false);
    }
  };

  if (state.loading) return <LoadingState rows={4} />;
  if (state.error) return <ErrorState error={state.error} onRetry={state.reload} />;

  const rows = state.data?.items || [];

  return (
    <>
      <Space style={{ marginBottom: 12 }}>
        <Button type="primary" disabled={!canWrite} onClick={() => setOpen(true)}>
          新建盘点单
        </Button>
        <Text type="secondary" style={{ fontSize: 12 }}>
          账面数在建单那一刻固化，盘点期间业务继续跑也不会让差异变成移动靶
        </Text>
      </Space>

      <Table<CountRow>
        size="small"
        rowKey="count_no"
        dataSource={rows}
        pagination={{ pageSize: 10, hideOnSinglePage: true }}
        scroll={{ x: 960 }}
        columns={[
          { title: "盘点单", dataIndex: "count_no", width: 120 },
          { title: "仓库", dataIndex: "warehouse_code", width: 90 },
          {
            title: "范围",
            width: 110,
            render: (_, row) => row.scope_sku || <Text type="secondary">全仓</Text>,
          },
          {
            title: "状态",
            width: 100,
            render: (_, row) => statusTag(row.status, row.status_label),
          },
          { title: "账面", dataIndex: "book_qty", width: 80, align: "right" },
          { title: "实盘", dataIndex: "counted_qty", width: 80, align: "right" },
          {
            title: "差异",
            width: 90,
            align: "right",
            render: (_, row) =>
              row.diff_qty ? (
                <Text type={row.diff_qty > 0 ? "success" : "danger"}>
                  {row.diff_qty > 0 ? "+" : ""}
                  {row.diff_qty}
                </Text>
              ) : (
                <Text type="secondary">0</Text>
              ),
          },
          {
            title: "差异金额",
            width: 120,
            align: "right",
            render: (_, row) => `${row.currency} ${row.diff_amount}`,
          },
          { title: "建单人", dataIndex: "created_by", width: 100 },
          { title: "建单时间", dataIndex: "created_at", width: 170 },
          {
            title: "操作",
            width: 100,
            fixed: "right",
            render: (_, row) => (
              <Button type="link" size="small" onClick={() => loadDetail(row.count_no)}>
                {row.status === "counting" ? "录数" : "查看"}
              </Button>
            ),
          },
        ]}
      />

      <Modal
        title="新建盘点单"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={create}
        confirmLoading={saving}
        okText="建立盘点单"
      >
        <Form form={form} layout="vertical">
          <Form.Item name="warehouse_code" label="盘点仓库" rules={[{ required: true }]}>
            <Select
              placeholder="选择仓库"
              options={warehouses.map((code) => ({ value: code, label: code }))}
            />
          </Form.Item>
          <Form.Item name="scope_sku" label="只盘某个 SKU（留空表示全仓）">
            <Input placeholder="SKU-A" allowClear />
          </Form.Item>
          <Form.Item name="note" label="备注">
            <Input.TextArea rows={2} placeholder="零差异盘点必须写盘点范围或依据" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={detail ? `盘点明细 · ${detail.count_no}` : "盘点明细"}
        open={detail !== null}
        onCancel={() => setDetail(null)}
        width={900}
        footer={
          <Space>
            <Button onClick={() => setDetail(null)}>关闭</Button>
            {detail?.status === "counting" ? (
              <>
                <Button onClick={saveLines} loading={saving} disabled={!canWrite}>
                  保存实盘数
                </Button>
                <Button type="primary" onClick={submit} loading={saving} disabled={!canWrite}>
                  提交审批
                </Button>
              </>
            ) : null}
          </Space>
        }
      >
        {detail ? (
          <>
            <Descriptions size="small" column={4} style={{ marginBottom: 12 }}>
              <Descriptions.Item label="状态">{detail.status_label}</Descriptions.Item>
              <Descriptions.Item label="账面">{detail.book_qty}</Descriptions.Item>
              <Descriptions.Item label="实盘">{detail.counted_qty}</Descriptions.Item>
              <Descriptions.Item label="差异">{detail.diff_qty}</Descriptions.Item>
            </Descriptions>
            <Paragraph type="secondary" style={{ fontSize: 12 }}>
              没有录数的行显示「—」而不是 0：未盘不等于盘亏，提交时会被拦住。
            </Paragraph>
            <Table<CountLine>
              size="small"
              rowKey="batch_no"
              dataSource={detail.lines || []}
              pagination={{ pageSize: 8, hideOnSinglePage: true }}
              columns={[
                { title: "批次", dataIndex: "batch_no", width: 140 },
                { title: "SKU", dataIndex: "sku", width: 100 },
                { title: "仓库", dataIndex: "warehouse_code", width: 80 },
                { title: "账面", dataIndex: "book_qty", width: 80, align: "right" },
                {
                  title: "实盘",
                  width: 140,
                  render: (_, row) => (
                    <InputNumber
                      size="small"
                      min={0}
                      style={{ width: 110 }}
                      value={draft[row.batch_no]}
                      placeholder="—"
                      disabled={detail.status !== "counting" || !canWrite}
                      onChange={(value) =>
                        setDraft((prev) => {
                          const next = { ...prev };
                          if (value === null || value === undefined) delete next[row.batch_no];
                          else next[row.batch_no] = Number(value);
                          return next;
                        })
                      }
                    />
                  ),
                },
                {
                  title: "差异",
                  width: 90,
                  align: "right",
                  render: (_, row) => {
                    const counted = draft[row.batch_no];
                    if (counted === undefined) return <Text type="secondary">—</Text>;
                    const diff = counted - row.book_qty;
                    return diff ? (
                      <Text type={diff > 0 ? "success" : "danger"}>
                        {diff > 0 ? "+" : ""}
                        {diff}
                      </Text>
                    ) : (
                      "0"
                    );
                  },
                },
              ]}
            />
          </>
        ) : null}
      </Modal>
    </>
  );
}

// ---------------------------------------------------------------- 调拨

function TransferPane({
  state,
  batches,
  canWrite,
  onChanged,
}: {
  state: ReturnType<typeof useAsync<{ items: TransferRow[]; summary: Record<string, number> }>>;
  batches: { value: string; label: string; row: BatchRow }[];
  canWrite: boolean;
  onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const [targetWarehouse, setTargetWarehouse] = useState<string>("WH-B");

  const warehouses = useMemo(
    () => Array.from(new Set(batches.map((item) => item.row.warehouse_code))).sort(),
    [batches],
  );

  const submit = async () => {
    const values = await form.validateFields();
    setSaving(true);
    try {
      const result = await postData<TransferRow & { approval_no: string }>("/inventory/transfers", values);
      message.success(`已提交审批：${result.approval_no}（批准后才会移库）`);
      setOpen(false);
      form.resetFields();
      onChanged();
    } catch (error) {
      message.error((error as { message?: string }).message || "提交失败");
    } finally {
      setSaving(false);
    }
  };

  if (state.loading) return <LoadingState rows={4} />;
  if (state.error) return <ErrorState error={state.error} onRetry={state.reload} />;

  return (
    <>
      <Space style={{ marginBottom: 12 }}>
        <Button type="primary" disabled={!canWrite} onClick={() => setOpen(true)}>
          发起调拨
        </Button>
        <Text type="secondary" style={{ fontSize: 12 }}>
          只从「可售」分段扣；预留、冻结的货不能调走
        </Text>
      </Space>

      <Table<TransferRow>
        size="small"
        rowKey="transfer_no"
        dataSource={state.data?.items || []}
        pagination={{ pageSize: 10, hideOnSinglePage: true }}
        scroll={{ x: 1000 }}
        columns={[
          { title: "调拨单", dataIndex: "transfer_no", width: 110 },
          { title: "SKU", dataIndex: "sku", width: 100 },
          {
            title: "流向",
            width: 150,
            render: (_, row) => (
              <Space size={4}>
                <Tag>{row.from_warehouse}</Tag>
                <SwapOutlined />
                <Tag color="blue">{row.to_warehouse}</Tag>
              </Space>
            ),
          },
          { title: "数量", dataIndex: "qty", width: 80, align: "right" },
          { title: "调出批次", dataIndex: "from_batch_no", width: 130 },
          {
            title: "调入批次",
            width: 160,
            render: (_, row) =>
              row.to_batch_no ? (
                <Tooltip title="继承原批次的首次入库时间，库龄不会从零重算">
                  <Text code>{row.to_batch_no}</Text>
                </Tooltip>
              ) : (
                <Text type="secondary">批准后生成</Text>
              ),
          },
          { title: "状态", width: 100, render: (_, row) => statusTag(row.status, row.status_label) },
          { title: "原因", dataIndex: "reason", ellipsis: true },
          { title: "提交时间", dataIndex: "created_at", width: 170 },
        ]}
      />

      <Modal
        title="发起调拨"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={submit}
        confirmLoading={saving}
        okText="提交审批"
      >
        <Form form={form} layout="vertical">
          <Form.Item name="batch_no" label="调出批次" rules={[{ required: true }]}>
            <Select
              showSearch
              placeholder="选择批次"
              options={batches.map((item) => ({ value: item.value, label: item.label }))}
              onChange={(value) => {
                const hit = batches.find((item) => item.value === value);
                if (hit) {
                  const next = warehouses.find((code) => code !== hit.row.warehouse_code);
                  if (next) setTargetWarehouse(next);
                }
              }}
            />
          </Form.Item>
          <Form.Item name="to_warehouse" label="调入仓库" rules={[{ required: true }]}>
            <Select
              placeholder="选择仓库"
              value={targetWarehouse}
              onChange={setTargetWarehouse}
              options={warehouses.map((code) => ({ value: code, label: code }))}
            />
          </Form.Item>
          <Form.Item name="qty" label="调拨数量" rules={[{ required: true }]}>
            <InputNumber min={1} style={{ width: "100%" }} placeholder="只从可售分段扣" />
          </Form.Item>
          <Form.Item name="reason" label="原因">
            <Input.TextArea rows={2} placeholder="例如：美东订单集中，前置库存" />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}

// ---------------------------------------------------------------- 报损

function ScrapPane({
  state,
  batches,
  canWrite,
  onChanged,
}: {
  state: ReturnType<typeof useAsync<{ items: ScrapRow[]; summary: Record<string, number> }>>;
  batches: { value: string; label: string; row: BatchRow }[];
  canWrite: boolean;
  onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);

  const submit = async () => {
    const values = await form.validateFields();
    setSaving(true);
    try {
      const result = await postData<ScrapRow & { approval_no: string }>("/inventory/scraps", values);
      message.success(`已提交审批：${result.approval_no}（批准后才会扣减库存）`);
      setOpen(false);
      form.resetFields();
      onChanged();
    } catch (error) {
      message.error((error as { message?: string }).message || "提交失败");
    } finally {
      setSaving(false);
    }
  };

  if (state.loading) return <LoadingState rows={4} />;
  if (state.error) return <ErrorState error={state.error} onRetry={state.reload} />;

  return (
    <>
      <Space style={{ marginBottom: 12 }}>
        <Button type="primary" danger disabled={!canWrite} onClick={() => setOpen(true)}>
          发起报损
        </Button>
        <Text type="secondary" style={{ fontSize: 12 }}>
          原因必填；500 美元以上会自动加一道管理层审批
        </Text>
      </Space>

      <Table<ScrapRow>
        size="small"
        rowKey="scrap_no"
        dataSource={state.data?.items || []}
        pagination={{ pageSize: 10, hideOnSinglePage: true }}
        scroll={{ x: 1000 }}
        columns={[
          { title: "报损单", dataIndex: "scrap_no", width: 110 },
          { title: "批次", dataIndex: "batch_no", width: 130 },
          { title: "SKU", dataIndex: "sku", width: 100 },
          { title: "仓库", dataIndex: "warehouse_code", width: 80 },
          { title: "分段", dataIndex: "segment_label", width: 110 },
          { title: "数量", dataIndex: "qty", width: 80, align: "right" },
          {
            title: "金额",
            width: 130,
            align: "right",
            render: (_, row) => `${row.currency} ${row.amount}`,
          },
          { title: "原因", dataIndex: "reason", ellipsis: true },
          { title: "状态", width: 100, render: (_, row) => statusTag(row.status, row.status_label) },
          { title: "提交时间", dataIndex: "created_at", width: 170 },
        ]}
      />

      <Modal
        title="发起报损"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={submit}
        confirmLoading={saving}
        okText="提交审批"
      >
        <Form form={form} layout="vertical" initialValues={{ segment: "available" }}>
          <Form.Item name="batch_no" label="报损批次" rules={[{ required: true }]}>
            <Select
              showSearch
              placeholder="选择批次"
              options={batches.map((item) => ({ value: item.value, label: item.label }))}
            />
          </Form.Item>
          <Form.Item name="segment" label="从哪个分段报损" rules={[{ required: true }]}>
            <Select options={SEGMENT_OPTIONS} />
          </Form.Item>
          <Form.Item name="qty" label="报损数量" rules={[{ required: true }]}>
            <InputNumber min={1} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="reason"
            label="原因"
            rules={[{ required: true, min: 5, message: "原因必填且不少于 5 个字" }]}
          >
            <Input.TextArea rows={2} placeholder="例如：纸箱受潮，外包装破损无法销售" />
          </Form.Item>
          <Form.Item name="attachment_no" label="凭证附件号（可选）">
            <Input placeholder="在附件中心上传破损照片后填 FILE-xxxxxx" allowClear />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
