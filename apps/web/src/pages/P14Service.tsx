import { useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Form,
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
import { PlusOutlined } from "@ant-design/icons";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text, Paragraph } = Typography;

/**
 * 客服部工作台：工单、SLA、客户声音。
 *
 * 退货单记录"货回来了"，工单记录"客户在等答复"——时间尺度完全不同，
 * 所以 SLA 挂在工单上。逾期判定用业务时钟：演示时把时钟拨快，所有工单
 * 立刻变红，这比静态标签更能说明这套系统在盯什么。
 */

type Ticket = {
  ticket_id: string;
  ticket_no: string;
  sku: string | null;
  summary: string | null;
  reason_code: string | null;
  reason_label: string;
  priority: string;
  priority_label: string;
  status: string;
  status_label: string;
  assignee: string | null;
  created_at: string;
  due_at: string | null;
  closed_at: string | null;
  overdue_hours: number;
  sla_breached: boolean;
  notes: { at: string; by: string; status: string; note: string }[];
};

type SlaPayload = {
  by_priority: { priority: string; label: string; total: number; open: number; breached: number; sla_hours: number }[];
  by_reason: { reason_code: string; label: string; count: number; open: number }[];
  open_total: number;
  breached_total: number;
  as_of: string;
};

type VoiceItem = { reason_code: string; label: string; returns: number; qty: number; tickets: number };

const PRIORITY_COLORS: Record<string, string> = { urgent: "red", high: "orange", normal: "blue", low: "default" };
const STATUS_COLORS: Record<string, string> = { open: "orange", pending: "blue", resolved: "green", closed: "default" };

export default function P14Service() {
  const { has } = useAuth();
  const canHandle = has("service:case");
  const { data, error, loading, reload } = useAsync(async () => {
    const [tickets, sla, voice] = await Promise.all([
      api.get<{ items: Ticket[]; summary: { total: number; open: number; pending: number; breached: number } }>(
        "/service/tickets",
      ),
      api.get<SlaPayload>("/service/sla"),
      api.get<{ items: VoiceItem[]; window_days: number }>("/service/voice?days=30"),
    ]);
    return { tickets: tickets.data, sla: sla.data, voice: voice.data };
  }, []);

  const [open, setOpen] = useState(false);
  const [form] = Form.useForm();
  const [resolveTarget, setResolveTarget] = useState<Ticket | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  const create = async () => {
    const values = await form.validateFields();
    setBusy(true);
    try {
      await api.post("/service/tickets", values);
      message.success("工单已建立，SLA 开始计时");
      setOpen(false);
      form.resetFields();
      reload();
    } catch (caught: any) {
      message.error(caught.message || "建单失败");
    } finally {
      setBusy(false);
    }
  };

  const move = async (ticket: Ticket, status: string, reason = "") => {
    setBusy(true);
    try {
      await api.post(`/service/tickets/${ticket.ticket_id}/transition`, { status, note: reason });
      message.success(`${ticket.ticket_no} → ${status}`);
      setResolveTarget(null);
      setNote("");
      reload();
    } catch (caught: any) {
      message.error(caught.message || "流转失败");
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <LoadingState tip="正在加载工单与 SLA…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { tickets, sla, voice } = data;

  return (
    <div>
      <PageTitle
        title="客服工单与客户声音"
        desc="SLA 按优先级挂在工单上（紧急 4h / 高 8h / 普通 24h / 低 72h），逾期按业务时钟判定；标记已解决必须写处理说明。"
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard
            title="待处理工单"
            value={tickets.summary.open}
            suffix="单"
            tone={tickets.summary.open ? "warn" : "normal"}
            hint={`处理中 ${tickets.summary.pending} 单`}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="SLA 逾期"
            value={sla.breached_total}
            suffix="单"
            tone={sla.breached_total ? "danger" : "normal"}
            hint="超过承诺响应时限"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="近 30 天退货"
            value={voice.items.reduce((sum, item) => sum + item.returns, 0)}
            suffix="单"
            hint="退货单口径，与工单分开计"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="高频原因"
            value={voice.items[0]?.label || "—"}
            hint={voice.items[0] ? `${voice.items[0].returns} 单退货 · ${voice.items[0].tickets} 张工单` : "近 30 天无记录"}
          />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          defaultActiveKey="tickets"
          tabBarExtraContent={
            canHandle ? (
              <Button type="primary" size="small" icon={<PlusOutlined />} onClick={() => setOpen(true)}>
                新建工单
              </Button>
            ) : null
          }
          items={[
            {
              key: "tickets",
              label: `工单（${tickets.items.length}）`,
              children: (
                <Table<Ticket>
                  size="small"
                  rowKey="ticket_id"
                  dataSource={tickets.items}
                  pagination={{ pageSize: 10, size: "small" }}
                  scroll={{ x: 1080 }}
                  locale={{ emptyText: "还没有工单，点右上角新建" }}
                  expandable={{
                    expandedRowRender: (row) =>
                      row.notes.length ? (
                        <div>
                          {row.notes.map((item) => (
                            <div key={`${item.at}-${item.status}`} style={{ fontSize: 12.5, marginBottom: 4 }}>
                              <Tag bordered={false}>{item.status}</Tag>
                              <Text type="secondary">
                                {item.at.slice(0, 16).replace("T", " ")} · {item.by}
                              </Text>
                              <span style={{ marginLeft: 8 }}>{item.note || "（无说明）"}</span>
                            </div>
                          ))}
                        </div>
                      ) : (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          暂无处理记录
                        </Text>
                      ),
                  }}
                  columns={[
                    { title: "工单号", dataIndex: "ticket_no", width: 156, className: "mono", fixed: "left" },
                    {
                      title: "摘要",
                      dataIndex: "summary",
                      width: 240,
                      ellipsis: true,
                      render: (value: string | null, row) => (
                        <Space size={6}>
                          {row.sku ? <Tag bordered={false} className="mono">{row.sku}</Tag> : null}
                          <span>{value}</span>
                        </Space>
                      ),
                    },
                    {
                      title: "原因",
                      dataIndex: "reason_label",
                      width: 108,
                      render: (value: string) => <Tag bordered={false}>{value}</Tag>,
                    },
                    {
                      title: "优先级",
                      dataIndex: "priority",
                      width: 88,
                      render: (value: string, row) => (
                        <Tag color={PRIORITY_COLORS[value]}>{row.priority_label}</Tag>
                      ),
                    },
                    {
                      title: "状态",
                      dataIndex: "status",
                      width: 92,
                      render: (value: string, row) => <Tag color={STATUS_COLORS[value]}>{row.status_label}</Tag>,
                    },
                    { title: "处理人", dataIndex: "assignee", width: 96 },
                    {
                      title: "SLA",
                      width: 148,
                      render: (_: unknown, row) =>
                        row.sla_breached ? (
                          <Tag color="red">已逾期 {row.overdue_hours}h</Tag>
                        ) : row.due_at ? (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            截止 {row.due_at.slice(5, 16).replace("T", " ")}
                          </Text>
                        ) : (
                          "—"
                        ),
                    },
                    {
                      title: "操作",
                      width: 168,
                      fixed: "right",
                      render: (_: unknown, row) => {
                        if (!canHandle) {
                          return (
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              只读
                            </Text>
                          );
                        }
                        if (row.status === "closed") {
                          return (
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              已关闭
                            </Text>
                          );
                        }
                        return (
                          <Space size={4}>
                            {row.status === "open" ? (
                              <Button size="small" type="link" loading={busy} onClick={() => move(row, "pending")}>
                                接手
                              </Button>
                            ) : null}
                            {row.status !== "resolved" ? (
                              <Button size="small" type="link" onClick={() => setResolveTarget(row)}>
                                标记解决
                              </Button>
                            ) : (
                              <Button size="small" type="link" loading={busy} onClick={() => move(row, "closed")}>
                                关闭
                              </Button>
                            )}
                          </Space>
                        );
                      },
                    },
                  ]}
                />
              ),
            },
            {
              key: "sla",
              label: "SLA 概览",
              children: (
                <Row gutter={[12, 12]}>
                  <Col xs={24} lg={12}>
                    <Card size="small" title="按优先级" type="inner">
                      <Table
                        size="small"
                        rowKey="priority"
                        dataSource={sla.by_priority}
                        pagination={false}
                        columns={[
                          { title: "优先级", dataIndex: "label", width: 90 },
                          { title: "承诺", dataIndex: "sla_hours", width: 80, render: (value: number) => `${value}h` },
                          { title: "总量", dataIndex: "total", width: 70, align: "right" },
                          { title: "未结", dataIndex: "open", width: 70, align: "right" },
                          {
                            title: "逾期",
                            dataIndex: "breached",
                            width: 76,
                            align: "right",
                            render: (value: number) => (
                              <Tag color={value ? "red" : "default"} bordered={false}>
                                {value}
                              </Tag>
                            ),
                          },
                        ]}
                      />
                    </Card>
                  </Col>
                  <Col xs={24} lg={12}>
                    <Card size="small" title="按原因" type="inner">
                      <Table
                        size="small"
                        rowKey="reason_code"
                        dataSource={sla.by_reason}
                        pagination={false}
                        locale={{ emptyText: "暂无工单" }}
                        columns={[
                          { title: "原因", dataIndex: "label" },
                          { title: "工单", dataIndex: "count", width: 76, align: "right" },
                          { title: "未结", dataIndex: "open", width: 76, align: "right" },
                        ]}
                      />
                    </Card>
                  </Col>
                </Row>
              ),
            },
            {
              key: "voice",
              label: "客户声音",
              children: (
                <Table<VoiceItem>
                  size="small"
                  rowKey="reason_code"
                  dataSource={voice.items}
                  pagination={false}
                  locale={{ emptyText: "近 30 天没有客户反馈记录" }}
                  columns={[
                    { title: "原因码", dataIndex: "reason_code", width: 150, className: "mono" },
                    { title: "归类", dataIndex: "label", width: 140 },
                    { title: "退货单", dataIndex: "returns", width: 90, align: "right" },
                    { title: "退货件数", dataIndex: "qty", width: 100, align: "right" },
                    { title: "工单数", dataIndex: "tickets", width: 90, align: "right" },
                    {
                      title: "解读",
                      render: (_: unknown, row) => (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {row.returns > 0 && row.tickets > 0
                            ? "退货与工单同时出现，说明问题被反复投诉"
                            : row.returns > 0
                              ? "只有退货没有工单，客户直接退了没沟通"
                              : "只有工单没有退货，属于咨询类"}
                        </Text>
                      ),
                    },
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
        message="工单状态机是单向的：待处理 → 处理中 → 已解决 → 已关闭"
        description="已解决的工单不允许直接回到待处理（只能退回处理中），已关闭的不能再打开。标记已解决必须写处理说明——没有说明的「已解决」等于没解决，下一班接手的人要从零再问一遍客户。"
      />

      <Modal
        open={open}
        title="新建客服工单"
        onCancel={() => setOpen(false)}
        onOk={create}
        confirmLoading={busy}
        okText="建单"
        width={560}
      >
        <Form form={form} layout="vertical" initialValues={{ priority: "normal", reason_code: "LOGISTICS" }}>
          <Form.Item name="summary" label="客户问题摘要" rules={[{ required: true, min: 4, message: "至少 4 个字" }]}>
            <Input.TextArea rows={3} placeholder="例：客户反馈外箱压坏，要求补发并退款" />
          </Form.Item>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item name="priority" label="优先级">
                <Select
                  options={[
                    { value: "urgent", label: "紧急（4h）" },
                    { value: "high", label: "高（8h）" },
                    { value: "normal", label: "普通（24h）" },
                    { value: "low", label: "低（72h）" },
                  ]}
                />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="reason_code" label="原因">
                <Select
                  options={[
                    { value: "DAMAGED", label: "运输破损" },
                    { value: "SIZE_MISMATCH", label: "尺码不符" },
                    { value: "NOT_AS_DESCRIBED", label: "描述不符" },
                    { value: "QUALITY_DEFECT", label: "质量缺陷" },
                    { value: "WRONG_ITEM", label: "错发漏发" },
                    { value: "LOGISTICS", label: "物流异常" },
                    { value: "REFUND", label: "退款进度" },
                  ]}
                />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="sku" label="关联 SKU（可选）">
            <Input placeholder="SKU-A" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        open={!!resolveTarget}
        title={resolveTarget ? `标记已解决 · ${resolveTarget.ticket_no}` : ""}
        onCancel={() => setResolveTarget(null)}
        onOk={() => resolveTarget && move(resolveTarget, "resolved", note)}
        confirmLoading={busy}
        okText="确认已解决"
        okButtonProps={{ disabled: note.trim().length < 4 }}
        width={520}
      >
        <Paragraph type="secondary" style={{ fontSize: 12.5 }}>
          处理说明会写进工单时间线，至少 4 个字。示例：已安排补发并致歉，预计 3 天送达。
        </Paragraph>
        <Input.TextArea rows={3} value={note} onChange={(event) => setNote(event.target.value)} placeholder="处理说明" />
      </Modal>
    </div>
  );
}
