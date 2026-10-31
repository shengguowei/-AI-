import { useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Input,
  Modal,
  Row,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import { api, idempotencyKey, type ActionLogRow, type ApprovalRow } from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { ErrorState } from "../components/StateViews";
import { PageTitle } from "../components/AgentOutput";
import { JsonBlock } from "../components/ui";

const { Text } = Typography;

export default function P6Audit() {
  const { has } = useAuth();
  const [approvals, setApprovals] = useState<ApprovalRow[]>([]);
  const [logs, setLogs] = useState<ActionLogRow[]>([]);
  const [runs, setRuns] = useState<any[]>([]);
  const [replay, setReplay] = useState<any>(null);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<unknown | null>(null);
  // 正在执行的动作 id：按钮据此置灰，避免手快点两下
  const [executing, setExecuting] = useState<string | null>(null);

  const load = () => {
    setLoading(true);
    setLoadError(null);
    // 三个接口的权限要求不同：审批要 approval:read，审计明细要 audit:read，
    // 运行记录只要 read。采购/财务有审批权但没有审计权，原来用 Promise.all
    // 无条件拉三个接口，结果一个 403 把整页打成"没有这个权限"——审批单明明
    // 有权看，却一条都显示不出来。这里按权限各拉各的，缺哪个只少那一块。
    Promise.all([
      api.get<{ items: ApprovalRow[] }>("/approvals?status=all"),
      has("audit:read") ? api.get<ActionLogRow[]>("/audit/action-logs?limit=30") : Promise.resolve(null),
      api.get<any[]>("/runs?limit=20"),
    ])
      .then(([approvalRes, logRes, runRes]) => {
        setApprovals(approvalRes.data.items);
        setLogs(logRes?.data || []);
        setRuns(runRes.data);
      })
      .catch((error) => {
        setLoadError(error);
        message.error(error.message);
      })
      .finally(() => setLoading(false));
  };

  useEffect(load, []);

  const decide = async (row: ApprovalRow, decision: "approve" | "reject") => {
    try {
      await api.post(`/approvals/${row.approval_id}/decide`, {
        decision,
        reason: reasons[row.approval_id] || "",
      });
      message.success(decision === "approve" ? "已通过" : "已驳回");
      load();
    } catch (error: any) {
      message.error(`${error.code}：${error.message}`);
    }
  };

  const execute = async (row: ApprovalRow) => {
    if (!row.action || executing) return;
    setExecuting(row.action.action_id);
    try {
      const res = await api.post<any>(
        `/actions/${row.action.action_id}/execute`,
        undefined,
        // 键必须跟着动作走：同一个动作重复提交要拿到同一个键，后端才认得出这是重试
        { "Idempotency-Key": idempotencyKey("exec", row.action.action_id) },
      );
      message.success(`执行成功：${res.data.effects?.po_no || res.data.effects?.moved_qty || res.data.action_no}`);
      load();
    } catch (error: any) {
      const receipt = error.details?.receipt;
      if (error.code === "WH-409-DUPLICATE" && receipt) {
        // 这不是失败：动作此前已经执行成功，这里只是把首次回执再取给你看一遍。
        // 用红色 error 提示会让人以为没生效，转头就再下一单。
        message.warning(`该动作已于 ${receipt.executed_at || "此前"} 执行成功（${receipt.action_no}），未重复执行`);
        load();
      } else if (error.code === "WH-409-DUPLICATE" && error.details?.retry_after_seconds) {
        message.warning(`上一次请求还在处理中，请 ${error.details.retry_after_seconds} 秒后刷新查看结果`);
      } else {
        message.error(`${error.code}：${error.message}`);
      }
    } finally {
      setExecuting(null);
    }
  };

  const openReplay = (runId: string) => {
    api
      .get<any>(`/audit/runs/${runId}/replay`)
      .then((res) => setReplay(res.data))
      .catch((error) => {
        setReplay(null);
        setLoadError(error);
        message.error(error.message);
      });
  };

  const pending = approvals.filter((item) => item.status === "pending");

  return (
    <div>
      <PageTitle
        title="P6 审批与审计"
        desc="写操作一律过闸门：24h 过期、驳回需理由、幂等键防重、执行即生成新快照。每次运行都能按 run_id 回放。"
      />

      {loadError ? <ErrorState error={loadError} onRetry={load} /> : null}

      <Tabs
        items={[
          {
            key: "approvals",
            label: `待审批 / 全部（${pending.length}）`,
            children: (
              <Card size="small" styles={{ body: { padding: 0 } }}>
                <Table
                  size="small"
                  rowKey="approval_id"
                  loading={loading}
                  dataSource={approvals}
                  pagination={{ pageSize: 8 }}
                  scroll={{ x: 1100 }}
                  columns={[
                    { title: "审批单", dataIndex: "approval_no", width: 170 },
                    {
                      title: "发起",
                      width: 150,
                      render: (_: unknown, row: ApprovalRow) => (
                        <Space size={4}>
                          <Text style={{ fontSize: 12 }}>{row.requester?.display_name || row.requested_by}</Text>
                          {row.requester?.dept ? (
                            <Tag bordered={false} style={{ fontSize: 10.5 }}>
                              {row.requester.dept.name}
                            </Tag>
                          ) : null}
                        </Space>
                      ),
                    },
                    { title: "类型", dataIndex: "biz_type", width: 150 },
                    {
                      title: "内容",
                      width: 240,
                      render: (_: unknown, row: ApprovalRow) => {
                        // 调拨单 payload 里没有 sku（按 batch_ids 走），
                        // 用同一套模板拼会渲染成「× 920 @」这种残句，必须按类型分开。
                        const payload = (row.action?.payload || {}) as Record<string, any>;
                        const text =
                          row.biz_type === "transfer_request"
                            ? `${payload.from_warehouse} → ${payload.to_warehouse} · ${payload.qty} 件 · ${(payload.batch_ids || []).length} 个批次`
                            : row.biz_type === "count_task"
                              ? `${payload.sku} · 盘点复核 · ${payload.assignee || "待指派"}`
                              : `${payload.sku} × ${payload.qty} @${payload.warehouse_code}`;
                        return <Text style={{ fontSize: 12 }}>{text}</Text>;
                      },
                    },
                    {
                      title: "金额",
                      width: 110,
                      align: "right" as const,
                      render: (_: unknown, row: ApprovalRow) =>
                        row.amount ? (
                          <Text style={{ fontSize: 12 }}>
                            {Number(row.amount.amount).toLocaleString()} {row.amount.currency}
                          </Text>
                        ) : (
                          <Text type="secondary" style={{ fontSize: 12 }}>—</Text>
                        ),
                    },
                    {
                      title: "状态",
                      dataIndex: "status",
                      width: 100,
                      render: (value: string) => (
                        <Tag color={value === "approved" ? "green" : value === "rejected" ? "red" : value === "expired" ? "default" : "orange"}>
                          {value}
                        </Tag>
                      ),
                    },
                    { title: "快照", dataIndex: "snapshot_version", width: 180, render: (v: string) => <Text type="secondary" style={{ fontSize: 11 }}>{v}</Text> },
                    { title: "过期时间", dataIndex: "expires_at", width: 160, render: (v: string) => v.replace("T", " ").slice(0, 19) },
                    {
                      title: "操作",
                      width: 300,
                      render: (_: unknown, row: ApprovalRow) =>
                        row.status === "pending" && row.can_decide === false ? (
                          // 有 approval:read 但没这类单的审批权（采购员、仓储作业员）：
                          // 给他看，不给他按钮。写成 disabled 按钮更糟——用户会反复点、
                          // 以为是系统卡了，而实际上是"这单不该由你批"。
                          <Tag bordered={false} color="default">
                            非本岗审批
                          </Tag>
                        ) : row.status === "pending" ? (
                          <Space>
                            <Input
                              size="small"
                              placeholder="驳回原因（≥5 字）"
                              style={{ width: 130 }}
                              value={reasons[row.approval_id] || ""}
                              onChange={(event) => setReasons({ ...reasons, [row.approval_id]: event.target.value })}
                            />
                            <Button size="small" type="primary" onClick={() => decide(row, "approve")}>
                              通过
                            </Button>
                            <Button size="small" danger onClick={() => decide(row, "reject")}>
                              驳回
                            </Button>
                          </Space>
                        ) : row.can_execute === false && row.status === "approved" ? (
                          // 管理层能批但不能执行（没有 execute 能力）：批完由仓储落地。
                          // 这是职责分离的正常结果，不是故障，所以给一句解释而不是灰按钮。
                          <Tag bordered={false}>已批 · 待执行方落地</Tag>
                        ) : (
                          <Button
                            size="small"
                            disabled={row.status !== "approved"}
                            loading={executing === row.action?.action_id}
                            onClick={() => execute(row)}
                          >
                            执行
                          </Button>
                        ),
                    },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: "logs",
            label: "动作日志",
            // 有审批权不等于有审计权：采购能看审批单，但动作日志属审计范围。
            // 藏掉页签会让人以为是系统少了个功能，留一个说明更诚实。
            children: !has("audit:read") ? (
              <Alert
                type="info"
                showIcon
                message="动作日志需要 audit:read 权限"
                description="审批单你可以看，但动作日志、证据链与运行回放属于审计范围，由仓储主管、管理层与系统管理员持有。"
              />
            ) : (
              <Card size="small" styles={{ body: { padding: 0 } }}>
                <Table
                  size="small"
                  rowKey="log_id"
                  loading={loading}
                  dataSource={logs}
                  pagination={{ pageSize: 10 }}
                  scroll={{ x: 1000 }}
                  columns={[
                    { title: "日志号", dataIndex: "log_no", width: 130 },
                    { title: "Agent", dataIndex: "agent", width: 140 },
                    { title: "决定", dataIndex: "decision", width: 100, render: (v: string) => <Tag color={v === "executed" ? "green" : "blue"}>{v}</Tag> },
                    { title: "提示词版本", dataIndex: "prompt_version", width: 110 },
                    { title: "模型", dataIndex: "model", width: 90 },
                    { title: "快照", dataIndex: "snapshot_version", width: 180, render: (v: string) => <Text type="secondary" style={{ fontSize: 11 }}>{v}</Text> },
                    {
                      title: "回放",
                      width: 90,
                      render: (_: unknown, row: ActionLogRow) => <Button type="link" size="small" style={{ padding: 0, height: "auto" }} onClick={() => openReplay(row.run_id)}>
                        查看
                      </Button>,
                    },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: "runs",
            label: "运行记录",
            children: (
              <Card size="small" styles={{ body: { padding: 0 } }}>
                <Table
                  size="small"
                  rowKey="run_id"
                  loading={loading}
                  dataSource={runs}
                  pagination={{ pageSize: 10 }}
                  columns={[
                    { title: "run_id", dataIndex: "run_id", width: 220, render: (v: string) => <Text className="mono">{v}</Text> },
                    { title: "Agent", dataIndex: "agent", width: 150 },
                    { title: "状态", dataIndex: "status", width: 100, render: (v: string) => <Tag color={v === "succeeded" ? "green" : v === "degraded" ? "gold" : "default"}>{v}</Tag> },
                    { title: "触发", dataIndex: "trigger", width: 90 },
                    { title: "耗时", dataIndex: "duration_ms", width: 90, render: (v: number) => `${v} ms` },
                    { title: "结论", dataIndex: "conclusion", ellipsis: true },
                    { title: "回放", width: 80, render: (_: unknown, row: any) => <Button type="link" size="small" style={{ padding: 0, height: "auto" }} onClick={() => openReplay(row.run_id)}>
                      回放
                    </Button> },
                  ]}
                />
              </Card>
            ),
          },
        ]}
      />

      <Modal
        open={!!replay}
        width={900}
        title="运行回放（prompt 版本 / 模型 / 工具轨迹 / 快照版本）"
        footer={null}
        onCancel={() => setReplay(null)}
      >
        {replay ? (
          <>
            <Descriptions size="small" column={2} bordered style={{ marginBottom: 12 }}>
              <Descriptions.Item label="agent">{replay.agent}</Descriptions.Item>
              <Descriptions.Item label="可回放">{replay.replayable ? "是" : "否"}</Descriptions.Item>
              <Descriptions.Item label="prompt 版本">{replay.prompt_version}</Descriptions.Item>
              <Descriptions.Item label="模型">{replay.model}</Descriptions.Item>
              <Descriptions.Item label="快照版本" span={2}>
                {(replay.snapshot_versions || []).join(" / ")}
              </Descriptions.Item>
            </Descriptions>
            <Table
              size="small"
              rowKey="seq"
              dataSource={replay.tool_trace || []}
              pagination={false}
              scroll={{ y: 260 }}
              columns={[
                { title: "#", dataIndex: "seq", width: 48 },
                { title: "工具", dataIndex: "tool_name" },
                { title: "类型", dataIndex: "type", width: 90 },
                { title: "结果", dataIndex: "ok", width: 76, render: (ok: boolean) => (ok ? <Tag color="green">ok</Tag> : <Tag color="red">fail</Tag>) },
                { title: "摘要", dataIndex: "result_digest", width: 150, ellipsis: true },
              ]}
            />
            <div style={{ marginTop: 12 }}>
              <Text strong>当时输出的结论</Text>
              <Alert style={{ marginTop: 6 }} type="info" message={replay.output?.conclusion || "—"} />
            </div>
            <div style={{ marginTop: 12 }}>
              <Row gutter={8}>
                <Col span={24}>
                  <JsonBlock value={replay.output?.extra} maxHeight={200} />
                </Col>
              </Row>
            </div>
          </>
        ) : null}
      </Modal>
    </div>
  );
}
