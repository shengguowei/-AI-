import { useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Progress,
  Row,
  Select,
  Space,
  Steps,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { PlusOutlined, RocketOutlined } from "@ant-design/icons";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text, Paragraph } = Typography;

/**
 * AI 治理闭环：运行 → 采纳/修订 → 样本 → 评测 → 发布门禁。
 *
 * 这五段原先各做各的，链路上有三个断点，而断点正是"看起来治理完备、其实没闭环"的地方：
 *
 * 1. **评测跑完就完了**——`verdict=block` 没有任何东西去消费，发布照样发；
 * 2. **人工修订散落着**——审核人改过的结论是最贵的信号，但只躺在 `output_revision` 里；
 * 3. **没人能回答"现在到底闭没闭环"**——要分别查五张表再自己拼。
 *
 * 这个页面把三处补齐：门禁消费评测结论（block 直接拦住并说明依据）、
 * 修订一键沉淀成回归样本、`gaps` 直接把"哪一环没在真正使用"列出来。
 */

type Gate = {
  verdict: string;
  blocked: boolean;
  reason: string;
  run_no: string | null;
  case_total?: number;
  case_passed?: number;
  case_failed?: number;
  evaluated_at?: string | null;
  window_hours: number;
  checked_at: string;
};

type Release = {
  release_no: string;
  agent: string;
  prompt_version: string | null;
  model: string | null;
  eval_run_no: string | null;
  verdict: string | null;
  status: string;
  requested_by: string;
  reason: string | null;
  created_at: string | null;
};

type Sample = {
  case_no: string;
  agent: string;
  title: string;
  source: string;
  source_ref: string | null;
  enabled: boolean;
  created_by: string;
  created_at: string | null;
};

type Closure = {
  window_days: number;
  runs: { total: number; failed_or_cancelled: number; success_rate: number };
  outcomes: {
    total: number;
    adopted: number;
    modified: number;
    rejected: number;
    adoption_rate: number;
    revision_rate: number;
  };
  revisions: { total: number; per_run: number };
  evaluation: { runs: number; samples: number; gate: Gate };
  releases: number;
  gaps: string[];
  closed: boolean;
};

const AGENTS = [
  { value: "inventory_risk", label: "补货风险" },
  { value: "discrepancy", label: "账实差异" },
  { value: "aging_disposition", label: "库龄处置" },
  { value: "returns_grading", label: "退货定级" },
];

const VERDICT: Record<string, { color: string; text: string }> = {
  pass: { color: "green", text: "通过" },
  warn: { color: "orange", text: "有退化但不阻断" },
  block: { color: "red", text: "阻断发布" },
  no_eval: { color: "default", text: "没有评测依据" },
};

const pct = (value: number) => `${(value * 100).toFixed(1)}%`;

export default function P40AiClosure() {
  const [days, setDays] = useState(30);
  const [releaseOpen, setReleaseOpen] = useState(false);
  const [sampleOpen, setSampleOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const closure = useAsync<Closure>(() => fetchData<Closure>(`/ai/closure?days=${days}`), [days]);
  const releases = useAsync<{ items: Release[] }>(() => fetchData<{ items: Release[] }>("/ai/releases?limit=20"), []);
  const samples = useAsync<{ items: Sample[] }>(() => fetchData<{ items: Sample[] }>("/ai/samples?limit=30"), []);

  const gate = closure.data?.evaluation.gate;

  const reloadAll = () => {
    closure.reload();
    releases.reload();
    samples.reload();
  };

  const submitRelease = async (values: {
    agent: string;
    prompt_version?: string;
    model?: string;
    reason?: string;
  }) => {
    setBusy(true);
    try {
      const result = await api.post<{ release_no: string; verdict: string }>("/ai/releases", values);
      message.success(`已登记发布 ${result.data.release_no}（门禁判定 ${result.data.verdict}）`);
      setReleaseOpen(false);
      reloadAll();
    } catch (error) {
      // 门禁 block 时后端返回 409 并带回评测单号——这是设计生效，不是故障
      const err = error as { status?: number; message?: string; details?: Record<string, unknown> };
      if (err.status === 409) {
        Modal.error({
          title: "发布被门禁拦住了",
          content: `${err.message}。这不是系统故障，而是评测判定为 block：先修回归用例再发。`,
        });
      } else {
        message.error(err.message || "登记发布失败");
      }
    } finally {
      setBusy(false);
    }
  };

  const submitSample = async (values: { run_id: string; revision_no?: number; note?: string }) => {
    setBusy(true);
    try {
      const result = await api.post<{ case_no: string }>("/ai/samples", values);
      message.success(`已沉淀为回归样本 ${result.data.case_no}`);
      setSampleOpen(false);
      reloadAll();
    } catch (error) {
      message.error((error as Error).message || "创建样本失败");
    } finally {
      setBusy(false);
    }
  };

  const stepStatus = (done: boolean): "finish" | "wait" => (done ? "finish" : "wait");

  return (
    <div>
      <PageTitle
        title="AI 治理闭环"
        desc="运行 → 采纳/修订 → 回归样本 → 评测 → 发布门禁：五段串起来，缺口直接点名"
      />

      {closure.error ? <ErrorState error={closure.error} onRetry={closure.reload} /> : null}
      {closure.loading && !closure.data ? <LoadingState rows={5} /> : null}

      {closure.data ? (
        <>
          <Card size="small" style={{ marginBottom: 12 }}>
            <Space style={{ marginBottom: 12 }} wrap>
              <Text>统计窗口</Text>
              <InputNumber min={1} max={365} value={days} onChange={(value) => setDays(value ?? 30)} addonAfter="天" />
              <Button onClick={reloadAll}>刷新</Button>
              <Badge
                status={closure.data.closed ? "success" : "warning"}
                text={closure.data.closed ? "闭环完整" : `${closure.data.gaps.length} 处缺口`}
              />
            </Space>
            <Steps
              size="small"
              items={[
                {
                  title: "运行",
                  description: `${closure.data.runs.total} 次 · 成功率 ${pct(closure.data.runs.success_rate)}`,
                  status: stepStatus(closure.data.runs.total > 0),
                },
                {
                  title: "采纳/修订",
                  description: `${closure.data.outcomes.total} 条 · 采纳 ${pct(closure.data.outcomes.adoption_rate)}`,
                  status: stepStatus(closure.data.outcomes.total > 0),
                },
                {
                  title: "回归样本",
                  description: `${closure.data.evaluation.samples} 条`,
                  status: stepStatus(closure.data.evaluation.samples > 0),
                },
                {
                  title: "评测",
                  description: `${closure.data.evaluation.runs} 次 · ${VERDICT[gate?.verdict || "no_eval"]?.text || "—"}`,
                  status: stepStatus(closure.data.evaluation.runs > 0),
                },
                {
                  title: "发布",
                  description: `${closure.data.releases} 次`,
                  status: stepStatus(closure.data.releases > 0 && !gate?.blocked),
                },
              ]}
            />
          </Card>

          {closure.data.gaps.length ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="闭环缺口（这些环节当前没有在真正使用）"
              description={
                <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>
                  {closure.data.gaps.map((gap) => (
                    <li key={gap}>{gap}</li>
                  ))}
                </ul>
              }
            />
          ) : (
            <Alert type="success" showIcon style={{ marginBottom: 12 }} message="五段都在运转，闭环完整" />
          )}

          <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
            <Col xs={12} md={6}>
              <KpiCard
                title="运行"
                value={closure.data.runs.total}
                hint={`失败 ${closure.data.runs.failed_or_cancelled} 次`}
              />
            </Col>
            <Col xs={12} md={6}>
              <KpiCard
                title="采纳率"
                value={pct(closure.data.outcomes.adoption_rate)}
                hint={`采纳 ${closure.data.outcomes.adopted} / 修订 ${closure.data.outcomes.modified}`}
              />
            </Col>
            <Col xs={12} md={6}>
              <KpiCard
                title="修订率"
                value={pct(closure.data.outcomes.revision_rate)}
                tone={closure.data.outcomes.revision_rate > closure.data.outcomes.adoption_rate ? "warn" : "normal"}
                hint="高说明方向对但细节要人补"
              />
            </Col>
            <Col xs={12} md={6}>
              <KpiCard
                title="门禁"
                value={VERDICT[gate?.verdict || "no_eval"]?.text || "—"}
                tone={gate?.blocked ? "danger" : gate?.verdict === "no_eval" ? "warn" : "normal"}
                hint={`窗口 ${gate?.window_hours ?? 72} 小时`}
              />
            </Col>
          </Row>

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={10}>
              <Card
                size="small"
                title="发布门禁"
                extra={
                  <Tooltip title={gate?.blocked ? "评测判定为 block：先修用例再发" : "登记一次发布（需要 ai:govern）"}>
                    <Button
                      size="small"
                      type="primary"
                      icon={<RocketOutlined />}
                      onClick={() => setReleaseOpen(true)}
                      // 门禁 block 时不隐藏按钮，而是拦住并解释原因——
                      // 按钮消失会让人以为是权限问题，去申请权限而永远解决不了
                    >
                      登记发布
                    </Button>
                  </Tooltip>
                }
              >
                {gate ? (
                  <Descriptions size="small" column={1} bordered>
                    <Descriptions.Item label="判定">
                      <Tag color={VERDICT[gate.verdict]?.color}>{VERDICT[gate.verdict]?.text || gate.verdict}</Tag>
                      {gate.blocked ? <Text type="danger">已阻断发布</Text> : null}
                    </Descriptions.Item>
                    <Descriptions.Item label="依据">
                      <Text style={{ fontSize: 12 }}>{gate.reason}</Text>
                    </Descriptions.Item>
                    <Descriptions.Item label="评测单号">{gate.run_no || "—"}</Descriptions.Item>
                    <Descriptions.Item label="通过/总数">
                      {gate.case_total ? `${gate.case_passed} / ${gate.case_total}` : "—"}
                    </Descriptions.Item>
                    <Descriptions.Item label="评测时间">{gate.evaluated_at || "—"}</Descriptions.Item>
                  </Descriptions>
                ) : null}
                <Paragraph type="secondary" style={{ fontSize: 12, marginTop: 8, marginBottom: 0 }}>
                  门禁消费最近一次评测的结论：<Text code>block</Text> 直接拒绝发布并带回评测单号；
                  没有评测时才放行，但如实标 <Text code>no_eval</Text>——不拦不等于有依据。
                </Paragraph>
              </Card>
            </Col>

            <Col xs={24} lg={14}>
              <Card
                size="small"
                title="回归样本"
                extra={
                  <Button size="small" icon={<PlusOutlined />} onClick={() => setSampleOpen(true)}>
                    从修订沉淀
                  </Button>
                }
              >
                {samples.error ? <ErrorState error={samples.error} onRetry={samples.reload} compact /> : null}
                {samples.data ? (
                  <Table<Sample>
                    size="small"
                    rowKey="case_no"
                    dataSource={samples.data.items}
                    pagination={{ pageSize: 6, size: "small" }}
                    locale={{ emptyText: "还没有样本。审核人改过的结论应当在这里变成下次评测的考点。" }}
                    columns={[
                      { title: "样本号", dataIndex: "case_no", width: 110 },
                      { title: "Agent", dataIndex: "agent", width: 140 },
                      { title: "标题", dataIndex: "title", ellipsis: true },
                      {
                        title: "来源",
                        dataIndex: "source",
                        width: 110,
                        render: (value: string) =>
                          value === "revision" ? <Tag color="blue">人工修订</Tag> : <Tag>{value}</Tag>,
                      },
                      {
                        title: "启用",
                        dataIndex: "enabled",
                        width: 70,
                        render: (value: boolean) => (value ? <Tag color="green">是</Tag> : <Tag>否</Tag>),
                      },
                    ]}
                  />
                ) : null}
              </Card>
            </Col>
          </Row>

          <Card size="small" title="发布记录" style={{ marginTop: 12 }}>
            {releases.error ? <ErrorState error={releases.error} onRetry={releases.reload} compact /> : null}
            {releases.data ? (
              <Table<Release>
                size="small"
                rowKey="release_no"
                dataSource={releases.data.items}
                pagination={{ pageSize: 8, size: "small" }}
                locale={{ emptyText: "还没有发布记录" }}
                columns={[
                  { title: "发布号", dataIndex: "release_no", width: 130 },
                  { title: "Agent", dataIndex: "agent", width: 140 },
                  { title: "Prompt", dataIndex: "prompt_version", width: 120, render: (value: string) => value || "—" },
                  { title: "模型", dataIndex: "model", width: 140, render: (value: string) => value || "—" },
                  {
                    title: "门禁判定",
                    dataIndex: "verdict",
                    width: 120,
                    render: (value: string) => {
                      const item = VERDICT[value] || { color: "default", text: value || "—" };
                      return <Tag color={item.color}>{item.text}</Tag>;
                    },
                  },
                  { title: "评测单号", dataIndex: "eval_run_no", width: 130, render: (value: string) => value || "—" },
                  { title: "登记人", dataIndex: "requested_by", width: 110 },
                  {
                    title: "时间",
                    dataIndex: "created_at",
                    width: 160,
                    render: (value: string) => (value ? value.replace("T", " ").slice(0, 19) : "—"),
                  },
                ]}
                expandable={{
                  expandedRowRender: (row) => (
                    <Text style={{ fontSize: 12 }} type="secondary">
                      发布原因：{row.reason || "—"}
                    </Text>
                  ),
                }}
              />
            ) : null}
          </Card>

          <Card size="small" title="分段明细" style={{ marginTop: 12 }}>
            <Row gutter={[16, 12]}>
              <Col xs={24} md={12}>
                <Text strong style={{ fontSize: 13 }}>
                  采纳结构
                </Text>
                <Progress
                  percent={Math.round(closure.data.outcomes.adoption_rate * 100)}
                  success={{ percent: Math.round(closure.data.outcomes.revision_rate * 100) }}
                  format={() => `采纳 ${closure.data.outcomes.adopted} · 修订 ${closure.data.outcomes.modified}`}
                />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  采纳率高说明结论可用；修订率高说明结论方向对但细节要人补。两者都高是健康状态。
                </Text>
              </Col>
              <Col xs={24} md={12}>
                <Text strong style={{ fontSize: 13 }}>
                  修订密度
                </Text>
                <Progress
                  percent={Math.min(Math.round(closure.data.revisions.per_run * 100), 100)}
                  format={() => `${closure.data.revisions.per_run.toFixed(2)} 次/运行`}
                />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  每次运行平均被改几处。持续偏高说明某个 Agent 的产出结构性不足，而不是偶发笔误。
                </Text>
              </Col>
            </Row>
          </Card>
        </>
      ) : null}

      <Modal
        title="登记一次 AI 能力发布"
        open={releaseOpen}
        onCancel={() => setReleaseOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="门禁会先判定再决定收不收"
          description="评测判定为 block 时这里会直接失败并显示评测单号——那说明回归没通过，不是权限问题。"
        />
        <Form
          layout="vertical"
          initialValues={{ agent: "inventory_risk" }}
          onFinish={submitRelease}
        >
          <Form.Item name="agent" label="Agent" rules={[{ required: true }]}>
            <Select options={AGENTS} showSearch placeholder="选一个 Agent" />
          </Form.Item>
          <Form.Item name="prompt_version" label="Prompt 版本">
            <Input placeholder="如 pv-2026-11-01" />
          </Form.Item>
          <Form.Item name="model" label="模型">
            <Input placeholder="如 deepseek-chat" />
          </Form.Item>
          <Form.Item name="reason" label="发布原因">
            <Input.TextArea rows={2} maxLength={300} placeholder="改了什么、为什么现在发" />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={busy} block icon={<RocketOutlined />}>
            提交（过门禁）
          </Button>
        </Form>
      </Modal>

      <Modal title="把人工修订沉淀为回归样本" open={sampleOpen} onCancel={() => setSampleOpen(false)} footer={null} destroyOnClose>
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="样本的输入取自那次运行，而不是修订后的结论"
          description="否则等于把答案一起考进去：模型照着答案答，评测永远是满分。"
        />
        <Form layout="vertical" onFinish={submitSample}>
          <Form.Item name="run_id" label="运行 ID" rules={[{ required: true, min: 4 }]}>
            <Input placeholder="在审核与决策页面复制 run_id" />
          </Form.Item>
          <Form.Item name="revision_no" label="修订序号" extra="留空则取该运行最近一次修订">
            <InputNumber min={1} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item name="note" label="备注">
            <Input.TextArea rows={2} maxLength={500} placeholder="这次改的是什么类型的问题" />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={busy} block>
            创建样本
          </Button>
        </Form>
      </Modal>
    </div>
  );
}
