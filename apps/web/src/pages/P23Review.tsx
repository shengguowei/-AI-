import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  Descriptions,
  Drawer,
  Empty,
  Input,
  InputNumber,
  Modal,
  Progress,
  Row,
  Segmented,
  Select,
  Space,
  Switch,
  Table,
  Tabs,
  Tag,
  Timeline,
  Tooltip,
  Typography,
  message,
} from "antd";
import { CheckOutlined, ReloadOutlined, SafetyOutlined, ThunderboltOutlined } from "@ant-design/icons";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAuth } from "../auth/AuthProvider";

const { Text, Paragraph } = Typography;

/**
 * 审核与决策台。
 *
 * 这一页不是"审批页的第二版"，两者回答的问题不同：
 * P6 回答"这张单该不该过"，这一页回答"这件事有没有人在管"——谁认领了、卡了多久、
 * 该不该升级、驳回的真实原因是什么、批完之后有没有人复查。
 *
 * 设计参照国内商家后台（千牛工作台 / 京东商家后台 / 拼多多商家后台）的统一待办形态：
 * 一个池子、认领才归你、剩余时间倒计时、原因码下拉、支持批量与抽检。
 * 但**没有做"超时自动同意"**：这里的每一张单都涉及资金或库存，无人签字放行
 * 等于没有审批。超时只升级或告警，规则页也不提供那个选项。
 */

type ReviewItem = {
  review_id: string;
  review_no: string;
  source_type: "approval" | "fba_claim" | "discrepancy" | string;
  source_label: string;
  source_id: string;
  source_no: string;
  title: string;
  summary: string;
  risk_level: "low" | "medium" | "high" | string;
  risk_label: string;
  amount: number | null;
  currency: string | null;
  status: string;
  status_label: string;
  assignee: string | null;
  assign_role: string;
  decision: string | null;
  decision_label: string | null;
  reason_code: string | null;
  reason_label: string | null;
  decision_note: string | null;
  decided_by: string | null;
  decided_at: string | null;
  due_at: string;
  hours_left: number | null;
  overdue: boolean;
  urgent: boolean;
  sla_hours: number;
  timeout_action: string;
  timeout_action_label: string;
  escalate_level: number;
  rework_count: number;
  sample_status: string;
  sampled_by: string | null;
  sampled_at: string | null;
  sample_note: string | null;
  is_mine: boolean;
  can_claim: boolean;
  can_decide: boolean;
  created_at: string;
};

type ReviewEvent = {
  event_id: string;
  action: string;
  action_label: string;
  actor: string;
  role: string | null;
  note: string | null;
  reason_code: string | null;
  created_at: string;
};

type ReviewDetail = ReviewItem & {
  suggested: Record<string, unknown> | null;
  final_action: Record<string, unknown> | null;
  evidence: string[] | null;
  snapshot_version: string | null;
  source: Record<string, any> | null;
  events: ReviewEvent[];
  reason_options: { code: string; label: string; hint: string }[];
  allowed_decisions: string[];
};

type Overview = {
  open_total: number;
  mine: number;
  unassigned: number;
  overdue: number;
  escalated: number;
  returned: number;
  decided_window: number;
  decided_today: number;
  avg_minutes: number | null;
  adoption_rate: number | null;
  modified_rate: number | null;
  sample_pass_rate: number | null;
  sample_total: number;
  rework_total: number;
  by_source: Record<string, number>;
  by_reason: Record<string, number>;
  window_days: number;
};

type ReviewRule = {
  rule_id: string;
  source_type: string;
  source_label: string;
  risk_level: string;
  risk_label: string;
  sla_hours: number;
  timeout_action: string;
  timeout_action_label: string;
  assign_role: string;
  active: boolean;
};

const RISK_COLOR: Record<string, string> = { low: "green", medium: "orange", high: "red" };
const STATUS_COLOR: Record<string, string> = {
  pending: "default",
  claimed: "processing",
  escalated: "purple",
  returned: "gold",
  decided: "green",
  cancelled: "default",
};

const DECISION_OPTIONS: { value: string; label: string; hint: string }[] = [
  { value: "approve", label: "采纳建议", hint: "按原建议推进，审批单从此生效" },
  { value: "modify", label: "改后重提", hint: "人改了内容：原单驳回、按新内容重新走审批" },
  { value: "reject", label: "驳回", hint: "必须选原因码并写清该怎么改" },
  { value: "escalate", label: "升级", hint: "争议或超权限：交给上一级处理" },
  { value: "request_info", label: "要求补充", hint: "退回发起方补材料，单子不会消失" },
];

// 已决策的行不再显示"已决策"这个笼统状态，改显示当时到底怎么处理的：
// 一排"已决策"看不出这批单是被采纳还是被打回，而这正是回看时最想知道的事。
const DECISION_COLOR: Record<string, string> = {
  approve: "green",
  modify: "blue",
  reject: "red",
  escalate: "purple",
  request_info: "gold",
};

function pct(value: number | null): string {
  return value === null || value === undefined ? "—" : `${Math.round(value * 100)}%`;
}

function hoursText(item: ReviewItem): string {
  if (item.hours_left === null || item.hours_left === undefined) return "—";
  const value = Math.abs(item.hours_left);
  const text = value >= 24 ? `${(value / 24).toFixed(1)} 天` : `${value.toFixed(1)} 小时`;
  return item.overdue ? `已超时 ${text}` : `剩 ${text}`;
}

/** 把分钟数说成人话。1340 分钟没人算得出来是两天多，直接给"22.3 小时"。 */
function minutesText(value: number): string {
  if (value < 60) return `${Math.round(value)} 分钟`;
  if (value < 60 * 24) return `${(value / 60).toFixed(1)} 小时`;
  return `${(value / 60 / 24).toFixed(1)} 天`;
}

export default function P23Review() {
  const { has } = useAuth();
  const [tab, setTab] = useState<"mine" | "unassigned" | "open" | "done">("mine");
  const [overview, setOverview] = useState<Overview | null>(null);
  const [items, setItems] = useState<ReviewItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [selected, setSelected] = useState<string[]>([]);

  const [detail, setDetail] = useState<ReviewDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [decision, setDecision] = useState("approve");
  const [reasonCode, setReasonCode] = useState("");
  const [note, setNote] = useState("");
  const [changesText, setChangesText] = useState("");
  const [evidenceText, setEvidenceText] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const [rules, setRules] = useState<ReviewRule[]>([]);
  const [ruleDraft, setRuleDraft] = useState<Record<string, { sla_hours: number; timeout_action: string }>>({});
  const [samples, setSamples] = useState<ReviewItem[]>([]);
  const [sampleOpen, setSampleOpen] = useState(false);
  const [sampleVerdict, setSampleVerdict] = useState<Record<string, "pass" | "fail">>({});
  const [sampleNote, setSampleNote] = useState<Record<string, string>>({});

  const load = useCallback(() => {
    setLoading(true);
    setLoadError(null);
    Promise.all([
      api.get<Overview>("/review/overview"),
      api.get<{ items: ReviewItem[] }>(`/review/items?scope=${tab}&limit=80`),
      api.get<{ items: ReviewRule[] }>("/review/rules"),
    ])
      .then(([overviewRes, listRes, ruleRes]) => {
        setOverview(overviewRes.data);
        setItems(listRes.data.items);
        setRules(ruleRes.data.items);
        setSelected([]);
      })
      .catch((error) => setLoadError(error))
      .finally(() => setLoading(false));
  }, [tab]);

  useEffect(load, [load]);

  const openDetail = async (row: ReviewItem) => {
    setDetailLoading(true);
    setDecision("approve");
    setReasonCode("");
    setNote("");
    setChangesText(JSON.stringify((row as any).suggested?.payload ?? {}, null, 2));
    setEvidenceText("");
    try {
      const response = await api.get<ReviewDetail>(`/review/items/${row.review_id}`);
      setDetail(response.data);
      // 改后重提的编辑框预填"原建议内容"：让人在原文上改，而不是对着空白框重写。
      const payload = (response.data.suggested as any)?.payload;
      setChangesText(payload ? JSON.stringify(payload, null, 2) : "");
      setEvidenceText(((response.data.evidence as string[] | null) || []).join("\n"));
      if (!response.data.allowed_decisions.includes("approve")) {
        setDecision(response.data.allowed_decisions[0] || "escalate");
      }
    } catch (error: any) {
      message.error(error.message);
    } finally {
      setDetailLoading(false);
    }
  };

  const claim = async (row: ReviewItem) => {
    try {
      await api.post(`/review/items/${row.review_id}/claim`, {});
      message.success("已认领，15 分钟内归你处理");
      load();
    } catch (error: any) {
      message.error(error.message);
    }
  };

  const submit = async () => {
    if (!detail) return;
    const body: Record<string, unknown> = { decision, reason_code: reasonCode, note };
    if (decision === "modify") {
      try {
        body.changes = JSON.parse(changesText || "{}");
      } catch {
        message.error("修改内容必须是合法 JSON");
        return;
      }
    }
    if (decision === "approve" && detail.source_type === "fba_claim") {
      const list = evidenceText
        .split("\n")
        .map((row) => row.trim())
        .filter(Boolean);
      if (!list.length) {
        message.error("提交索赔必须附证据（装箱单 / 签收单 / 照片）");
        return;
      }
      body.evidence = list;
    }
    setSubmitting(true);
    try {
      const response = await api.post(`/review/items/${detail.review_id}/decide`, body);
      const data = response.data as any;
      if (data.resubmitted) {
        message.success(`已驳回原单并重提：${data.resubmitted.action_no}`);
      } else if (data.claim_status === "submitted") {
        message.success("索赔已提交，窗口期内等平台裁定");
      } else if (data.review?.status === "pending") {
        message.success("本级通过，已转下一级");
      } else {
        message.success("决策已记录");
      }
      setDetail(null);
      load();
    } catch (error: any) {
      message.error(error.message);
    } finally {
      setSubmitting(false);
    }
  };

  /** 释放认领：点开抽屉去问人、去开会时，把单子还回池子，别占着不让别人处理。 */
  const releaseClaim = async () => {
    if (!detail) return;
    try {
      await api.post(`/review/items/${detail.review_id}/release`, {});
      message.success("已释放");
      setDetail(null);
      load();
    } catch (error: any) {
      message.error(error.message);
    }
  };

  const batch = async () => {
    if (!selected.length) return;
    Modal.confirm({
      title: `批量采纳 ${selected.length} 条`,
      content: "仅低风险审批单可批量处理；逐条留痕，失败的会单独列出。",
      okText: "确认采纳",
      onOk: async () => {
        try {
          const response = await api.post("/review/items/batch-approve", { ids: selected, note: "批量采纳" });
          const data = response.data as any;
          message.success(`成功 ${data.ok} 条，失败 ${data.failed} 条`);
          setSelected([]);
          load();
        } catch (error: any) {
          message.error(error.message);
        }
      },
    });
  };

  const pickSamples = async () => {
    try {
      const response = await api.post("/review/samples/pick?days=7&limit=5", {});
      const data = response.data as { items: ReviewItem[] };
      setSamples(data.items);
      setSampleVerdict({});
      setSampleNote({});
      setSampleOpen(true);
      if (!data.items.length) message.info("近 7 天没有待抽检的已决策事项");
    } catch (error: any) {
      message.error(error.message);
    }
  };

  const judge = async (row: ReviewItem, verdict: "pass" | "fail") => {
    const text = sampleNote[row.review_id] || "";
    if (verdict === "fail" && text.trim().length < 5) {
      message.error("认定不合格必须写清问题");
      return;
    }
    try {
      await api.post(`/review/items/${row.review_id}/sample`, { verdict, note: text });
      setSamples((rows) =>
        rows.map((item) => (item.review_id === row.review_id ? { ...item, sample_status: verdict === "pass" ? "passed" : "failed" } : item)),
      );
      message.success(verdict === "pass" ? "已记为合格" : "已打回重审");
      load();
    } catch (error: any) {
      message.error(error.message);
    }
  };

  const saveRule = async (row: ReviewRule) => {
    const draft = ruleDraft[row.rule_id];
    if (!draft) return;
    try {
      await api.put(`/review/rules/${row.rule_id}`, {
        sla_hours: draft.sla_hours,
        timeout_action: draft.timeout_action,
      });
      message.success("规则已更新");
      load();
    } catch (error: any) {
      message.error(error.message);
    }
  };

  const columns = useMemo(
    () => [
      {
        title: "事项",
        dataIndex: "title",
        render: (_: unknown, row: ReviewItem) => (
          <div>
            <Space size={6} wrap>
              <Text strong>{row.title}</Text>
              <Tag color={RISK_COLOR[row.risk_level]}>{row.risk_label}风险</Tag>
              {row.escalate_level > 1 ? <Tag color="purple">已升级 L{row.escalate_level}</Tag> : null}
              {row.rework_count > 0 ? <Tag color="red">打回 {row.rework_count} 次</Tag> : null}
            </Space>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {row.summary}
              </Text>
            </div>
          </div>
        ),
      },
      {
        title: "来源",
        dataIndex: "source_label",
        width: 96,
        render: (value: string, row: ReviewItem) => (
          <Space direction="vertical" size={0}>
            <Tag>{value}</Tag>
            <Text type="secondary" className="mono" style={{ fontSize: 11 }}>
              {row.source_no}
            </Text>
          </Space>
        ),
      },
      {
        title: "剩余时间",
        width: 150,
        render: (_: unknown, row: ReviewItem) =>
          row.status === "decided" || row.status === "cancelled" ? (
            <Text type="secondary">已结束</Text>
          ) : (
            <Tooltip title={`SLA ${row.sla_hours} 小时，超时动作：${row.timeout_action_label}`}>
              <div>
                <Text type={row.overdue ? "danger" : row.urgent ? "warning" : undefined} style={{ fontSize: 12 }}>
                  {hoursText(row)}
                </Text>
                <Progress
                  percent={
                    row.overdue
                      ? 100
                      : row.hours_left === null
                        ? 0
                        : Math.max(0, Math.min(100, (row.hours_left / Math.max(row.sla_hours, 1)) * 100))
                  }
                  size="small"
                  showInfo={false}
                  status={row.overdue ? "exception" : row.urgent ? "active" : "normal"}
                  strokeColor={row.overdue ? "#cf1322" : row.urgent ? "#d46b08" : "#1677ff"}
                />
              </div>
            </Tooltip>
          ),
      },
      {
        title: "归属",
        width: 120,
        render: (_: unknown, row: ReviewItem) => (
          <Space direction="vertical" size={0}>
            <Tag color={row.assignee ? "blue" : "default"}>{row.assignee || "待认领"}</Tag>
            <Text type="secondary" style={{ fontSize: 11 }}>
              应审 {row.assign_role}
            </Text>
          </Space>
        ),
      },
      {
        title: "状态",
        dataIndex: "status_label",
        width: 96,
        render: (value: string, row: ReviewItem) =>
          row.status === "decided" && row.decision ? (
            <Tag color={DECISION_COLOR[row.decision] ?? "green"}>{row.decision_label || "已决策"}</Tag>
          ) : (
            <Tag color={STATUS_COLOR[row.status]}>{value}</Tag>
          ),
      },
      {
        title: "操作",
        width: 150,
        render: (_: unknown, row: ReviewItem) => (
          <Space size={4}>
            {row.can_claim && row.status !== "decided" ? (
              <Button size="small" onClick={() => claim(row)}>
                认领
              </Button>
            ) : null}
            <Button size="small" type="link" onClick={() => openDetail(row)}>
              {row.status === "decided" ? "查看" : "处理"}
            </Button>
          </Space>
        ),
      },
    ],
    [tab],
  );

  if (loadError) return <ErrorState error={loadError} onRetry={load} />;
  if (loading && !overview) return <LoadingState />;

  const mineCount = overview?.mine ?? 0;
  const canSupervise = has("review:supervise");

  return (
    <div>
      <PageTitle
        title="审核与决策台"
        desc="跨模块的统一待办：认领才归你、超时自动升级、驳回必须选原因、批完会被抽检。"
      />

      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard title="待我处理" value={mineCount} hint="含归我角色但未认领的" tone={mineCount > 0 ? "warn" : "normal"} />
        </Col>
        <Col span={4}>
          <KpiCard title="未认领" value={overview?.unassigned ?? 0} hint="全池没人接手" />
        </Col>
        <Col span={4}>
          <KpiCard
            title="已超时"
            value={overview?.overdue ?? 0}
            hint="超时只升级，不会自动通过"
            tone={(overview?.overdue ?? 0) > 0 ? "danger" : "normal"}
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title={`近 ${overview?.window_days ?? 7} 日已决策`}
            value={overview?.decided_window ?? 0}
            hint={overview?.avg_minutes ? `平均 ${minutesText(overview.avg_minutes)}` : "样本不足"}
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title="采纳率"
            value={pct(overview?.adoption_rate ?? null)}
            hint={overview?.modified_rate ? `其中改后采纳 ${pct(overview.modified_rate)}` : "采纳 + 改后重提"}
          />
        </Col>
        <Col span={4}>
          <KpiCard
            title="抽检合格率"
            value={pct(overview?.sample_pass_rate ?? null)}
            hint={overview?.sample_total ? `已抽 ${overview.sample_total} 单` : "暂无抽检"}
            tone={overview?.sample_pass_rate !== null && (overview?.sample_pass_rate ?? 1) < 0.9 ? "danger" : "normal"}
          />
        </Col>
      </Row>

      <Card size="small" styles={{ body: { paddingTop: 8 } }}>
        <Space style={{ marginBottom: 8 }} wrap>
          <Segmented
            value={tab}
            onChange={(value) => setTab(value as typeof tab)}
            options={[
              { label: `待我处理${mineCount ? ` (${mineCount})` : ""}`, value: "mine" },
              { label: `待认领 (${overview?.unassigned ?? 0})`, value: "unassigned" },
              { label: `全部在办 (${overview?.open_total ?? 0})`, value: "open" },
              { label: "已完成", value: "done" },
            ]}
          />
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
          <Button icon={<CheckOutlined />} disabled={!selected.length} onClick={batch}>
            批量采纳{selected.length ? `（${selected.length}）` : ""}
          </Button>
          {canSupervise ? (
            <Button icon={<SafetyOutlined />} onClick={pickSamples}>
              随机抽检
            </Button>
          ) : null}
          <Text type="secondary" style={{ fontSize: 12 }}>
            批量只对低风险审批单生效；每一条都会单独留痕
          </Text>
        </Space>

        <Table<ReviewItem>
          rowKey="review_id"
          size="small"
          loading={loading}
          dataSource={items}
          columns={columns as any}
          pagination={{ pageSize: 12, showSizeChanger: false }}
          rowSelection={
            tab === "done"
              ? undefined
              : {
                  selectedRowKeys: selected,
                  onChange: (keys) => setSelected(keys as string[]),
                  getCheckboxProps: (row) => ({ disabled: row.risk_level !== "low" }),
                }
          }
          locale={{
            emptyText: (
              <Empty
                description={
                  tab === "mine" ? "没有归你处理的单——这本身是个好消息" : "这个视图暂时是空的"
                }
              />
            ),
          }}
        />
      </Card>

      <Card size="small" style={{ marginTop: 12 }} title="规则：多久算超时、超时怎么办、归谁审">
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 10 }}
          message="超时动作没有「自动通过」这一项"
          description="审核单涉及资金与库存，无人签字放行等于没有审批。超时只能升级给上级（小二介入）、退回发起方补材料，或仅告警留给人处理。"
        />
        <Table<ReviewRule>
          rowKey="rule_id"
          size="small"
          dataSource={rules}
          pagination={false}
          columns={[
            { title: "来源", dataIndex: "source_label", width: 110 },
            { title: "风险", dataIndex: "risk_label", width: 80, render: (v: string) => <Tag>{v}</Tag> },
            {
              title: "SLA（小时）",
              width: 160,
              render: (_: unknown, row: ReviewRule) => (
                <InputNumber
                  min={1}
                  max={720}
                  value={ruleDraft[row.rule_id]?.sla_hours ?? row.sla_hours}
                  disabled={!canSupervise}
                  onChange={(value) =>
                    setRuleDraft((prev) => ({
                      ...prev,
                      [row.rule_id]: {
                        sla_hours: Number(value || row.sla_hours),
                        timeout_action: prev[row.rule_id]?.timeout_action ?? row.timeout_action,
                      },
                    }))
                  }
                />
              ),
            },
            {
              title: "超时动作",
              width: 210,
              render: (_: unknown, row: ReviewRule) => (
                <Select
                  style={{ width: 190 }}
                  disabled={!canSupervise}
                  value={ruleDraft[row.rule_id]?.timeout_action ?? row.timeout_action}
                  onChange={(value) =>
                    setRuleDraft((prev) => ({
                      ...prev,
                      [row.rule_id]: {
                        sla_hours: prev[row.rule_id]?.sla_hours ?? row.sla_hours,
                        timeout_action: value,
                      },
                    }))
                  }
                  options={[
                    { value: "escalate", label: "升级给上级（小二介入）" },
                    { value: "return", label: "退回发起方补充材料" },
                    { value: "alert", label: "仅告警，留给人处理" },
                  ]}
                />
              ),
            },
            { title: "应审角色", dataIndex: "assign_role", width: 140 },
            {
              title: "",
              width: 90,
              render: (_: unknown, row: ReviewRule) => (
                <Button size="small" type="link" disabled={!ruleDraft[row.rule_id]} onClick={() => saveRule(row)}>
                  保存
                </Button>
              ),
            },
          ]}
        />
      </Card>

      <Drawer
        open={Boolean(detail)}
        onClose={() => setDetail(null)}
        width={860}
        title={
          detail ? (
            <Space>
              <span>{detail.title}</span>
              <Tag color={RISK_COLOR[detail.risk_level]}>{detail.risk_label}风险</Tag>
              <Tag color={STATUS_COLOR[detail.status]}>{detail.status_label}</Tag>
            </Space>
          ) : null
        }
        loading={detailLoading}
        footer={
          /* 决策按钮固定在抽屉底部：详情有原始建议 + 业务上下文 + 轨迹三段，
             小屏幕上"提交决策"会被推到很下面，处理一张单要滚到底才能点，
             滚动过程中还容易漏看上面选的原因码。 */
          detail && detail.allowed_decisions.length ? (
            <Space style={{ float: "right" }}>
              {detail.status === "claimed" ? <Button onClick={releaseClaim}>释放认领</Button> : null}
              <Button type="primary" loading={submitting} onClick={submit}>
                提交决策
              </Button>
            </Space>
          ) : null
        }
      >
        {detail ? (
          <Space direction="vertical" size={14} style={{ width: "100%" }}>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label="审核单号">{detail.review_no}</Descriptions.Item>
              <Descriptions.Item label="业务单号">{detail.source_no}</Descriptions.Item>
              <Descriptions.Item label="归属">
                {detail.assignee || "待认领"} · 应审角色 {detail.assign_role}
              </Descriptions.Item>
              <Descriptions.Item label="到期">
                {detail.due_at ? new Date(detail.due_at).toLocaleString() : "—"}（{hoursText(detail)}）
              </Descriptions.Item>
              <Descriptions.Item label="金额">
                {detail.amount === null ? "无金额" : `${detail.amount.toLocaleString()} ${detail.currency || ""}`}
              </Descriptions.Item>
              <Descriptions.Item label="快照">{detail.snapshot_version || "—"}</Descriptions.Item>
            </Descriptions>

            <Card size="small" title="系统 / AI 的原始建议" styles={{ body: { padding: 12 } }}>
              {detail.suggested ? (
                <>
                  <Paragraph style={{ marginBottom: 8 }}>
                    {(detail.suggested as any).rationale || "（未提供理由）"}
                  </Paragraph>
                  <pre className="mono" style={{ fontSize: 12, margin: 0, whiteSpace: "pre-wrap" }}>
                    {JSON.stringify((detail.suggested as any).payload ?? detail.suggested, null, 2)}
                  </pre>
                </>
              ) : (
                <Text type="secondary">该来源没有结构化建议</Text>
              )}
            </Card>

            {detail.source ? (
              <Card size="small" title="业务上下文（决策前必须看的）" styles={{ body: { padding: 12 } }}>
                <Descriptions size="small" column={3}>
                  {Object.entries(detail.source)
                    .filter(([, value]) => value === null || typeof value !== "object")
                    .map(([key, value]) => (
                      <Descriptions.Item key={key} label={key}>
                        {String(value ?? "—")}
                      </Descriptions.Item>
                    ))}
                </Descriptions>
                {detail.source.steps?.length ? (
                  <Timeline
                    style={{ marginTop: 8 }}
                    items={detail.source.steps.map((step: any) => ({
                      color: step.status === "approved" ? "green" : step.status === "rejected" ? "red" : "gray",
                      children: `L${step.level} ${step.label} · ${step.status}${step.note ? ` · ${step.note}` : ""}`,
                    }))}
                  />
                ) : null}
              </Card>
            ) : null}

            <Card size="small" title="处置轨迹" styles={{ body: { padding: 12 } }}>
              <Timeline
                items={detail.events.map((event) => ({
                  color: event.action === "rejected" ? "red" : event.action === "approved" ? "green" : "blue",
                  children: (
                    <div>
                      <Text strong>{event.action_label}</Text>
                      <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
                        {event.actor}
                        {event.role ? ` · ${event.role}` : ""} ·{" "}
                        {event.created_at ? new Date(event.created_at).toLocaleString() : ""}
                      </Text>
                      {event.note ? <div style={{ fontSize: 12 }}>{event.note}</div> : null}
                    </div>
                  ),
                }))}
              />
            </Card>

            {detail.allowed_decisions.length ? (
              <Card size="small" title="决策" styles={{ body: { padding: 12 } }}>
                <Space direction="vertical" size={10} style={{ width: "100%" }}>
                  <Space wrap>
                    {DECISION_OPTIONS.filter((option) => detail.allowed_decisions.includes(option.value)).map(
                      (option) => (
                        <Tooltip key={option.value} title={option.hint}>
                          <Button
                            type={decision === option.value ? "primary" : "default"}
                            danger={option.value === "reject"}
                            onClick={() => setDecision(option.value)}
                          >
                            {option.label}
                          </Button>
                        </Tooltip>
                      ),
                    )}
                  </Space>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {DECISION_OPTIONS.find((option) => option.value === decision)?.hint}
                  </Text>

                  {decision === "reject" || decision === "request_info" ? (
                    <Select
                      style={{ width: "100%" }}
                      placeholder="选择原因（原因码是结构化的，月底能统计）"
                      value={reasonCode || undefined}
                      onChange={setReasonCode}
                      options={detail.reason_options.map((row) => ({
                        value: row.code,
                        label: row.label,
                        title: row.hint,
                      }))}
                    />
                  ) : null}

                  {decision === "modify" ? (
                    <div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        修改后的内容（JSON）。提交后原单会被驳回，新内容重新走审批——不绕过签字。
                      </Text>
                      <Input.TextArea
                        rows={6}
                        className="mono"
                        value={changesText}
                        onChange={(event) => setChangesText(event.target.value)}
                      />
                    </div>
                  ) : null}

                  {decision === "approve" && detail.source_type === "fba_claim" ? (
                    <div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        证据清单（每行一条：装箱单号 / 签收单 / 照片文件名）。没有证据的提交基本必被平台驳回。
                      </Text>
                      <Input.TextArea
                        rows={3}
                        value={evidenceText}
                        onChange={(event) => setEvidenceText(event.target.value)}
                      />
                    </div>
                  ) : null}

                  <Input.TextArea
                    rows={3}
                    placeholder={
                      decision === "reject"
                        ? "写清楚问题与该怎么改（不少于 5 个字）"
                        : decision === "escalate"
                          ? "写清楚为什么需要上级介入"
                          : decision === "request_info"
                            ? "写清楚需要补充什么材料"
                            : "备注（可选）"
                    }
                    value={note}
                    onChange={(event) => setNote(event.target.value)}
                  />
                </Space>
              </Card>
            ) : (
              <Alert
                type="success"
                showIcon
                message={`已决策：${detail.decision_label || "—"}`}
                description={
                  <span>
                    {detail.decided_by || "—"} · {detail.decided_at ? new Date(detail.decided_at).toLocaleString() : ""}
                    {detail.reason_label ? ` · 原因：${detail.reason_label}` : ""}
                    {detail.decision_note ? ` · ${detail.decision_note}` : ""}
                  </span>
                }
              />
            )}
          </Space>
        ) : null}
      </Drawer>

      <Modal
        open={sampleOpen}
        onCancel={() => setSampleOpen(false)}
        footer={null}
        width={720}
        title={
          <Space>
            <ThunderboltOutlined />
            <span>随机抽检（近 7 天已决策）</span>
          </Space>
        }
      >
        {samples.length ? (
          <Space direction="vertical" style={{ width: "100%" }} size={12}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              抽检是随机的，不看"哪个可疑"。认定不合格会把原决策打回重审，并留下返工次数。
            </Text>
            {samples.map((row) => (
              <Card key={row.review_id} size="small" styles={{ body: { padding: 10 } }}>
                <Space direction="vertical" style={{ width: "100%" }} size={6}>
                  <Space wrap>
                    <Text strong>{row.title}</Text>
                    <Tag color={RISK_COLOR[row.risk_level]}>{row.risk_label}</Tag>
                    <Tag>{row.decision_label || "—"}</Tag>
                    {row.sample_status !== "none" ? (
                      <Tag color={row.sample_status === "passed" ? "green" : "red"}>
                        {row.sample_status === "passed" ? "已判合格" : "已打回"}
                      </Tag>
                    ) : null}
                  </Space>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {row.decided_by} · {row.decision_note || "无备注"}
                  </Text>
                  <Input
                    size="small"
                    placeholder="抽检意见（判不合格必填）"
                    value={sampleNote[row.review_id] || ""}
                    onChange={(event) =>
                      setSampleNote((prev) => ({ ...prev, [row.review_id]: event.target.value }))
                    }
                  />
                  <Space>
                    <Button size="small" onClick={() => judge(row, "pass")}>
                      合格
                    </Button>
                    <Button size="small" danger onClick={() => judge(row, "fail")}>
                      不合格，打回
                    </Button>
                  </Space>
                </Space>
              </Card>
            ))}
          </Space>
        ) : (
          <Empty description="没有可抽检的事项" />
        )}
      </Modal>
    </div>
  );
}
