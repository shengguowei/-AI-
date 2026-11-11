import { useState } from "react";
import { Alert, Button, Card, Col, Input, Modal, Row, Select, Space, Table, Tabs, Tag, Typography, message } from "antd";
import { EditOutlined } from "@ant-design/icons";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * 运营工作台：运营日志 + 运营待办。
 *
 * 两者共用一条判断链：**日志记发生了什么 → 待办是日志里需要有人动手的那部分**。
 *
 * 与 `action_log`（审计）的分工写在 OpsLog 的模型注释里：审计记的是状态变更，
 * 带改前改后；这里记的是判断与沟通（"这个 listing 图片太旧，让设计改"），
 * 没有 before/after，但它是交接班的依据。合成一张表的后果是审计被大量无状态变更的记录
 * 稀释，出问题时反而找不到关键动作。
 *
 * 待办必须指回一个真实对象（订单 / SKU / 调价单），否则它会退化成
 * "一个可以随便勾掉的列表"，勾完什么也没发生。
 */

type LogRow = {
  log_id: string;
  actor: string;
  object_type: string;
  object_ref: string | null;
  action: string;
  summary: string;
  created_at: string | null;
};

type LogData = { items: LogRow[]; summary: { total: number; today: number; actors: number }; window_days: number };

type TodoRow = {
  todo_no: string;
  title: string;
  source_type: string;
  source_ref: string | null;
  priority: string;
  status: string;
  assign_role: string | null;
  due_at: string | null;
  created_at: string | null;
  closed_at: string | null;
  overdue: boolean;
};

type TodoData = { items: TodoRow[]; summary: { total: number; open: number; doing: number; done: number; p0: number; overdue: number } };

const OBJ_TEXT: Record<string, string> = {
  listing: "刊登",
  price: "价格",
  promotion: "促销",
  stock: "库存",
  service: "客服",
  other: "其他",
};

const PRIORITY_COLOR: Record<string, string> = { P0: "red", P1: "orange", P2: "default" };

const STATUS_TEXT: Record<string, string> = { open: "待处理", doing: "处理中", done: "已完成", dropped: "已搁置" };

export default function P30OpsCenter({ initialTab }: { initialTab?: string }) {
  const [tab, setTab] = useState(initialTab || "todos");
  const [logOpen, setLogOpen] = useState(false);
  const [logForm, setLogForm] = useState({ object_type: "listing", object_ref: "", summary: "" });
  const [busy, setBusy] = useState<string | null>(null);

  const logs = useAsync<LogData>(() => fetchData<LogData>("/ops-center/logs?days=14"), []);
  const todos = useAsync<TodoData>(() => fetchData<TodoData>("/ops-center/todos"), []);

  const writeLog = async () => {
    if (logForm.summary.trim().length < 6) {
      message.error("日志内容至少 6 个字，否则交接时看不懂");
      return;
    }
    setBusy("log");
    try {
      await api.post("/ops-center/logs", logForm);
      message.success("已记录");
      setLogOpen(false);
      setLogForm({ object_type: "listing", object_ref: "", summary: "" });
      logs.reload();
    } catch (error) {
      message.error((error as { message?: string }).message || "记录失败");
    } finally {
      setBusy(null);
    }
  };

  const moveTodo = async (row: TodoRow, status: string) => {
    setBusy(row.todo_no);
    try {
      await api.post(`/ops-center/todos/${row.todo_no}/status`, { status, note: "" });
      message.success(`已更新为${STATUS_TEXT[status]}`);
      todos.reload();
      logs.reload();
    } catch (error) {
      message.error((error as { message?: string }).message || "更新失败");
    } finally {
      setBusy(null);
    }
  };

  if (todos.loading && !todos.data) return <LoadingState />;
  if (todos.error) return <ErrorState error={todos.error} onRetry={todos.reload} />;

  const summary = todos.data!.summary;

  return (
    <div>
      <PageTitle title="运营工作台" desc="运营待办与日志；促销与运营计划在「促销与页面」页" />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard title="待处理" value={summary.open} suffix="条" hint="未开始" />
        </Col>
        <Col span={4}>
          <KpiCard title="处理中" value={summary.doing} suffix="条" />
        </Col>
        <Col span={4}>
          <KpiCard title="P0" value={summary.p0} suffix="条" hint="今天必须处理" />
        </Col>
        <Col span={4}>
          <KpiCard title="已逾期" value={summary.overdue} suffix="条" hint="超过截止时间" />
        </Col>
        <Col span={4}>
          <KpiCard title="14 天日志" value={logs.data?.summary.total ?? "—"} suffix="条" hint={`${logs.data?.summary.actors ?? 0} 人在写`} />
        </Col>
        <Col span={4}>
          <KpiCard title="今日日志" value={logs.data?.summary.today ?? "—"} suffix="条" />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            {
              key: "todos",
              label: `运营待办（${summary.total}）`,
              children: (
                <>
                  <Alert
                    type="info"
                    showIcon
                    style={{ marginBottom: 12 }}
                    message="每条待办都指回一个真实对象"
                    description="没有来源对象的待办最后会变成可以随便勾掉的备忘录，勾完什么也不会发生。"
                  />
                  <Table<TodoRow>
                    rowKey="todo_no"
                    size="small"
                    dataSource={todos.data!.items}
                    pagination={{ pageSize: 12, hideOnSinglePage: true }}
                    columns={[
                      {
                        title: "优先级",
                        dataIndex: "priority",
                        width: 80,
                        render: (value: string) => <Tag color={PRIORITY_COLOR[value]}>{value}</Tag>,
                      },
                      { title: "待办", dataIndex: "title", ellipsis: true },
                      {
                        title: "来源",
                        width: 170,
                        render: (_: unknown, row: TodoRow) => (
                          <Space size={4}>
                            <Tag>{OBJ_TEXT[row.source_type] || row.source_type}</Tag>
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {row.source_ref || "—"}
                            </Text>
                          </Space>
                        ),
                      },
                      {
                        title: "截止",
                        dataIndex: "due_at",
                        width: 150,
                        render: (value: string | null, row: TodoRow) =>
                          value ? (
                            <Space size={4}>
                              <span>{value.slice(0, 10)}</span>
                              {row.overdue ? <Tag color="red">逾期</Tag> : null}
                            </Space>
                          ) : (
                            "—"
                          ),
                      },
                      {
                        title: "状态",
                        dataIndex: "status",
                        width: 100,
                        render: (value: string) => <Tag>{STATUS_TEXT[value] || value}</Tag>,
                      },
                      {
                        title: "操作",
                        width: 150,
                        render: (_: unknown, row: TodoRow) =>
                          row.status === "done" || row.status === "dropped" ? (
                            <Text type="secondary">已终态</Text>
                          ) : (
                            <Space size={4}>
                              {row.status === "open" ? (
                                <Button size="small" type="link" loading={busy === row.todo_no} onClick={() => moveTodo(row, "doing")}>
                                  开始
                                </Button>
                              ) : null}
                              <Button size="small" type="link" loading={busy === row.todo_no} onClick={() => moveTodo(row, "done")}>
                                完成
                              </Button>
                              <Button size="small" type="link" danger loading={busy === row.todo_no} onClick={() => moveTodo(row, "dropped")}>
                                搁置
                              </Button>
                            </Space>
                          ),
                      },
                    ]}
                  />
                </>
              ),
            },
            {
              key: "logs",
              label: `运营日志（${logs.data?.summary.total ?? 0}）`,
              children: (
                <>
                  <Space style={{ marginBottom: 12 }}>
                    <Button type="primary" icon={<EditOutlined />} onClick={() => setLogOpen(true)}>
                      写一条
                    </Button>
                    <Text type="secondary">日志记判断与沟通，不记状态变更（那是审计的活）。</Text>
                  </Space>
                  <Table<LogRow>
                    rowKey="log_id"
                    size="small"
                    dataSource={logs.data?.items || []}
                    pagination={{ pageSize: 14, hideOnSinglePage: true }}
                    columns={[
                      {
                        title: "时间",
                        dataIndex: "created_at",
                        width: 150,
                        render: (value: string | null) => (value ? value.slice(5, 16).replace("T", " ") : "—"),
                      },
                      { title: "操作人", dataIndex: "actor", width: 100 },
                      {
                        title: "对象",
                        width: 170,
                        render: (_: unknown, row: LogRow) => (
                          <Space size={4}>
                            <Tag>{OBJ_TEXT[row.object_type] || row.object_type}</Tag>
                            <Text strong>{row.object_ref || "—"}</Text>
                          </Space>
                        ),
                      },
                      { title: "内容", dataIndex: "summary" },
                    ]}
                  />
                </>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title="写运营日志"
        open={logOpen}
        onCancel={() => setLogOpen(false)}
        onOk={writeLog}
        confirmLoading={busy === "log"}
      >
        <Space direction="vertical" style={{ width: "100%" }}>
          <div>
            <Text type="secondary">对象类型</Text>
            <Select
              style={{ width: "100%" }}
              value={logForm.object_type}
              onChange={(value) => setLogForm({ ...logForm, object_type: value })}
              options={Object.entries(OBJ_TEXT).map(([value, label]) => ({ value, label }))}
            />
          </div>
          <div>
            <Text type="secondary">对象（SKU / 单号）</Text>
            <Input value={logForm.object_ref} onChange={(event) => setLogForm({ ...logForm, object_ref: event.target.value })} />
          </div>
          <div>
            <Text type="secondary">发生了什么（至少 6 个字）</Text>
            <Input.TextArea
              rows={4}
              value={logForm.summary}
              onChange={(event) => setLogForm({ ...logForm, summary: event.target.value })}
              placeholder="写清楚判断依据，下一个接手的人要能看懂"
            />
          </div>
        </Space>
      </Modal>
    </div>
  );
}
