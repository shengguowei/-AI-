import { Alert, Button, Card, Col, Empty, Form, Input, InputNumber, Modal, Row, Select, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import { ErrorState } from "../components/StateViews";
import { PageTitle } from "../components/AgentOutput";

const { Text, Paragraph } = Typography;

type PromptRow = {
  agent: string;
  current: string;
  versions: string[];
  digest: string;
  applicable_models: string[];
  eval_cases: string[];
  changelog: { version: string; date: string | null; note: string }[];
  has_meta: boolean;
};

type ModelRow = {
  model: string;
  provider: string | null;
  runs: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  degraded: number;
};

type EvalRunRow = {
  run_no: string;
  verdict: string;
  trigger: string;
  case_total: number;
  case_passed: number;
  case_failed: number;
  duration_ms: number;
  cost_usd: string;
  degraded_count: number;
  llm_mode: string;
  created_at: string | null;
};

type EvalCaseRow = {
  case_no: string;
  agent: string;
  kind: string;
  title: string;
  ok: boolean;
  failures: string[];
  duration_ms: number;
  cost_usd: string;
  degraded: boolean;
  prompt_version: string | null;
  model: string | null;
};

type OutcomeRow = {
  outcome_no: string;
  run_id: string | null;
  agent: string;
  entity_type: string;
  entity_key: string;
  decision: string;
  reason: string | null;
  changes: { field: string; before: unknown; after: unknown }[];
  baseline: { days_of_supply?: number; available_qty?: number } | null;
  actual: { days_of_supply?: number; available_qty?: number } | null;
  verdict: string;
  verdict_note: string | null;
  decided_by: string | null;
  measured_at: string | null;
};

type RunRow = {
  run_id: string;
  agent: string;
  status: string;
  attempt_no: number;
  max_attempts: number;
  retry_of: string | null;
  timeout_ms: number | null;
  retryable: boolean;
  duration_ms: number | null;
};

// 效果回流：采纳≠有效，未判定≠无效，两个维度分开着色
const OUTCOME_COLOR: Record<string, string> = {
  effective: "green",
  ineffective: "red",
  pending: "blue",
  unknown: "default",
};
const OUTCOME_TEXT: Record<string, string> = {
  effective: "有效",
  ineffective: "未见效",
  pending: "待复盘",
  unknown: "无法归因",
};
const DECISION_TEXT: Record<string, string> = {
  adopted: "照做",
  modified: "改后采纳",
  rejected: "拒绝",
  expired: "过期未处理",
};

const VERDICT_COLOR: Record<string, string> = { pass: "green", warn: "orange", block: "red", unknown: "default" };
const VERDICT_TEXT: Record<string, string> = {
  pass: "可上线",
  warn: "需确认",
  block: "禁止上线",
  unknown: "无法比较",
};

const TIER_TEXT: Record<string, string> = { cheap: "省钱档", balanced: "均衡档", quality: "质量档" };
const RULE_TEXT: Record<string, string> = {
  consecutive_failures: "连续失败",
  error_rate: "失败率过高",
  slow: "响应过慢",
  cost: "成本超上限",
};

export function P21AiGovernance() {
  const [prompts, setPrompts] = useState<PromptRow[]>([]);
  const [promptSummary, setPromptSummary] = useState<{ agents: number; with_meta: number; missing_meta: string[] } | null>(null);
  const [models, setModels] = useState<ModelRow[]>([]);
  const [pricing, setPricing] = useState<{ model: string; in: number; out: number; source: string }[]>([]);
  const [budget, setBudget] = useState<{ cost_budget_usd: number; token_budget: number; enabled: boolean } | null>(null);
  const [runs, setRuns] = useState<EvalRunRow[]>([]);
  const [detail, setDetail] = useState<{ run_no: string; verdict: string; items: EvalCaseRow[]; provenance: Record<string, { prompt_version?: string; model?: string }> } | null>(null);
  const [compare, setCompare] = useState<{ verdict: string; reasons: string[]; regressions: { case_no: string }[]; cost: { delta_pct: number }; duration: { delta_pct: number } } | null>(null);
  const [outcomes, setOutcomes] = useState<OutcomeRow[]>([]);
  const [outcomeSummary, setOutcomeSummary] = useState<{
    total: number;
    adoption: { taken: number; rate: number | null; enough_sample: boolean };
    effect: { measured: number; effective: number; rate: number | null; enough_sample: boolean; pending: number };
    min_sample: number;
  } | null>(null);
  const [recentRuns, setRecentRuns] = useState<RunRow[]>([]);
  const [routing, setRouting] = useState<{
    profiles: { name: string; tier: string; cost_cap_usd: number; max_latency_ms: number; description: string; source: string }[];
    candidates: string[];
    fallbacks: string[];
    health: { model: string; runs: number; failures: number; consecutive_failures: number; error_rate: number; avg_duration_ms: number; avg_cost_usd: number }[];
    caps: { global_cost_cap_usd: number; token_budget: number; cost_budget_usd: number };
    eviction_rules: { consecutive_failures: number; error_rate: number; min_samples: number; slow_factor: number; cost_factor: number; lookback_hours: number };
  } | null>(null);
  const [plan, setPlan] = useState<{
    agent: string;
    policy: string;
    tier: string;
    candidates: string[];
    survivors: string[];
    selected: string | null;
    evicted: { model: string; rule: string; detail: string }[];
    cost_cap_usd: number;
    reason: string;
    degraded_by: string | null;
  } | null>(null);
  const [planOpen, setPlanOpen] = useState(false);
  const [planAgent, setPlanAgent] = useState<string>("inventory_risk");
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedbackRun, setFeedbackRun] = useState("");
  const [saving, setSaving] = useState(false);
  const [reaping, setReaping] = useState(false);
  const [form] = Form.useForm();
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const [loadError, setLoadError] = useState<unknown | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [promptRes, modelRes, runRes, outcomeRes, summaryRes, runsRes, routingRes] = await Promise.all([
        api.get<{ items: PromptRow[]; summary: { agents: number; with_meta: number; missing_meta: string[] } }>("/ai/prompts"),
        api.get<{ items: ModelRow[]; pricing: { model: string; in: number; out: number; source: string }[]; budget: { cost_budget_usd: number; token_budget: number; enabled: boolean } }>("/ai/models"),
        api.get<{ items: EvalRunRow[] }>("/ai/eval/runs?limit=20"),
        api.get<OutcomeRow[]>("/ai/outcomes?limit=20"),
        api.get<{
          total: number;
          adoption: { taken: number; rate: number | null; enough_sample: boolean };
          effect: { measured: number; effective: number; rate: number | null; enough_sample: boolean; pending: number };
          min_sample: number;
        }>("/ai/outcomes/summary"),
        api.get<RunRow[]>("/runs?limit=8"),
        api.get<{
          profiles: { name: string; tier: string; cost_cap_usd: number; max_latency_ms: number; description: string; source: string }[];
          candidates: string[];
          fallbacks: string[];
          health: { model: string; runs: number; failures: number; consecutive_failures: number; error_rate: number; avg_duration_ms: number; avg_cost_usd: number }[];
          caps: { global_cost_cap_usd: number; token_budget: number; cost_budget_usd: number };
          eviction_rules: { consecutive_failures: number; error_rate: number; min_samples: number; slow_factor: number; cost_factor: number; lookback_hours: number };
        }>("/ai/routing"),
      ]);
      setPrompts(promptRes.data.items);
      setPromptSummary(promptRes.data.summary);
      setModels(modelRes.data.items);
      setPricing(modelRes.data.pricing);
      setBudget(modelRes.data.budget);
      setRuns(runRes.data.items);
      setOutcomes(outcomeRes.data);
      setOutcomeSummary(summaryRes.data);
      setRecentRuns(runsRes.data);
      setRouting(routingRes.data);
    } catch (error) {
      setLoadError(error);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const previewRouting = async (agent: string) => {
    try {
      const res = await api.get<{
        agent: string;
        policy: string;
        tier: string;
        candidates: string[];
        survivors: string[];
        selected: string | null;
        evicted: { model: string; rule: string; detail: string }[];
        cost_cap_usd: number;
        reason: string;
        degraded_by: string | null;
      }>(`/ai/routing/plan?agent=${agent}`);
      setPlan(res.data);
      setPlanOpen(true);
    } catch (error) {
      message.error(`预演失败：${(error as Error).message}`);
    }
  };

  const runEval = async () => {
    setRunning(true);
    try {
      const report = await api.post<EvalRunRow & { items: EvalCaseRow[] }>("/ai/eval/run", {});
      message.success(
        `评测完成：${report.data.case_passed}/${report.data.case_total} 通过，门禁判定「${VERDICT_TEXT[report.data.verdict] || report.data.verdict}」`,
      );
      await load();
      setCompare(null);
    } catch (error) {
      message.error(`评测失败：${(error as Error).message}`);
    } finally {
      setRunning(false);
    }
  };

  const openDetail = async (runNo: string) => {
    const data = await api.get<{ run_no: string; verdict: string; items: EvalCaseRow[]; provenance: Record<string, { prompt_version?: string; model?: string }> }>(
      `/ai/eval/runs/${runNo}`,
    );
    setDetail(data.data);
    setCompare(null);
  };

  const doCompare = async () => {
    if (runs.length < 2) {
      message.info("至少要有两次评测记录才能做回归对比");
      return;
    }
    const data = await api.post<{ verdict: string; reasons: string[]; regressions: { case_no: string }[]; cost: { delta_pct: number }; duration: { delta_pct: number } }>(
      "/ai/eval/compare",
      { base_run_no: runs[1].run_no, candidate_run_no: runs[0].run_no },
    );
    setCompare(data.data);
    setDetail(null);
  };

  const submitFeedback = async () => {
    const values = await form.validateFields();
    setSaving(true);
    try {
      const response = await api.post<OutcomeRow>("/ai/outcomes", {
        run_id: values.run_id,
        agent: values.agent,
        entity_type: "sku",
        entity_key: values.entity_key,
        decision: values.decision,
        reason: values.reason || null,
        changes:
          values.decision === "modified"
            ? [{ field: values.field || "qty", before: values.before, after: values.after }]
            : [],
        entity: { sku: values.entity_key },
      });
      const detail = response as unknown as { data: OutcomeRow; meta?: { baseline_captured?: boolean; hint?: string | null } };
      if (detail.meta?.baseline_captured === false) {
        message.warning(`已登记，但${detail.meta.hint || "没抓到基线指标，无法做效果归因"}`);
      } else {
        message.success(`已登记运营结果 ${detail.data.outcome_no}：${DECISION_TEXT[detail.data.decision]}`);
      }
      setFeedbackOpen(false);
      form.resetFields();
      await load();
    } catch (error) {
      message.error(`登记失败：${(error as Error).message}`);
    } finally {
      setSaving(false);
    }
  };

  const measure = async (outcomeNo: string) => {
    try {
      const data = await api.post<OutcomeRow>(`/ai/outcomes/${outcomeNo}/measure`);
      const row = (data as unknown as { data: OutcomeRow }).data;
      message.success(`${outcomeNo} 复盘完成：${OUTCOME_TEXT[row.verdict] || row.verdict}｜${row.verdict_note || ""}`);
      await load();
    } catch (error) {
      message.error(`复盘失败：${(error as Error).message}`);
    }
  };

  const retryRun = async (runId: string) => {
    try {
      const response = await api.post<{ run_id: string }>(`/runs/${runId}/retry`);
      const meta = (response as unknown as { meta?: { reliability?: { attempt_no: number } } }).meta;
      message.success(`已重试：第 ${meta?.reliability?.attempt_no ?? 2} 次尝试`);
      await load();
    } catch (error) {
      message.error(`重试失败：${(error as Error).message}`);
    }
  };

  const reapRuns = async () => {
    setReaping(true);
    try {
      const data = await api.post<{ scanned: number; reaped: number }>("/runs/reap");
      const result = (data as unknown as { data: { scanned: number; reaped: number } }).data;
      message.success(
        result.reaped ? `已回收 ${result.reaped} 条卡死运行（扫描 ${result.scanned} 条）` : `扫描 ${result.scanned} 条，没有卡死任务`,
      );
      await load();
    } catch (error) {
      message.error(`回收失败：${(error as Error).message}`);
    } finally {
      setReaping(false);
    }
  };

  if (loadError) {
    return <ErrorState error={loadError as Error} onRetry={load} />;
  }

  const latest = runs[0];

  return (
    <div>
      <PageTitle
        title="AI 治理"
        desc="结果可还原（Prompt 版本 / 模型 / 成本）+ 离线评测与回归门禁：改模型或提示词之前有基线，改之后有对比"
      />

      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="三件事必须同时成立，AI 结论才可审计：每次结果能还原「哪版提示词 + 哪个模型写的」；模型成本可预算；改版本前有基线、改之后有对比报告。"
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <Card size="small">
            <Text type="secondary" style={{ fontSize: 12 }}>纳入版本登记的提示词</Text>
            <div style={{ fontSize: 22, fontWeight: 600 }}>
              {promptSummary ? `${promptSummary.with_meta}/${promptSummary.agents}` : "—"}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {promptSummary?.missing_meta.length ? `缺变更记录：${promptSummary.missing_meta.join("、")}` : "全部有变更记录"}
            </Text>
          </Card>
        </Col>
        <Col span={4}>
          <Card size="small">
            <Text type="secondary" style={{ fontSize: 12 }}>累计模型成本</Text>
            <div style={{ fontSize: 22, fontWeight: 600 }}>
              ${models.reduce((sum, item) => sum + item.cost_usd, 0).toFixed(4)}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {budget?.enabled ? `单次预算 $${budget.cost_budget_usd} / ${budget.token_budget} tokens` : "未设置预算（不告警）"}
            </Text>
          </Card>
        </Col>
        <Col span={4}>
          <Card size="small">
            <Text type="secondary" style={{ fontSize: 12 }}>最近一次评测</Text>
            <div style={{ fontSize: 22, fontWeight: 600 }}>
              {latest ? `${latest.case_passed}/${latest.case_total}` : "未运行"}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {latest ? `门禁：${VERDICT_TEXT[latest.verdict] || latest.verdict}` : "点「运行评测」建立第一条基线"}
            </Text>
          </Card>
        </Col>
        <Col span={4}>
          <Card size="small">
            <Text type="secondary" style={{ fontSize: 12 }}>降级运行占比</Text>
            <div style={{ fontSize: 22, fontWeight: 600 }}>
              {models.length ? `${Math.round((models.reduce((s, i) => s + i.degraded, 0) / Math.max(models.reduce((s, i) => s + i.runs, 0), 1)) * 100)}%` : "—"}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>降级=未启用模型，结论来自规则模板</Text>
          </Card>
        </Col>
        <Col span={4}>
          <Card size="small">
            <Text type="secondary" style={{ fontSize: 12 }}>建议采纳率</Text>
            <div style={{ fontSize: 22, fontWeight: 600 }}>
              {outcomeSummary?.adoption.rate != null ? `${Math.round(outcomeSummary.adoption.rate * 100)}%` : "—"}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {outcomeSummary?.adoption.enough_sample
                ? `${outcomeSummary.adoption.taken}/${outcomeSummary.total} 被采纳`
                : `样本 ${outcomeSummary?.total ?? 0} 条，不足 ${outcomeSummary?.min_sample ?? 5} 条`}
            </Text>
          </Card>
        </Col>
        <Col span={4}>
          <Card size="small">
            <Text type="secondary" style={{ fontSize: 12 }}>建议有效率</Text>
            <div style={{ fontSize: 22, fontWeight: 600 }}>
              {outcomeSummary?.effect.rate != null ? `${Math.round(outcomeSummary.effect.rate * 100)}%` : "—"}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {outcomeSummary?.effect.enough_sample
                ? `${outcomeSummary.effect.effective}/${outcomeSummary.effect.measured} 已复盘有效`
                : `已复盘 ${outcomeSummary?.effect.measured ?? 0} 条（待复盘 ${outcomeSummary?.effect.pending ?? 0}）`}
            </Text>
          </Card>
        </Col>
      </Row>

      <Card
        size="small"
        title="Prompt 版本"
        extra={<Button size="small" onClick={load} loading={loading}>刷新</Button>}
        style={{ marginBottom: 12 }}
      >
        <Table
          rowKey="agent"
          size="small"
          loading={loading}
          dataSource={prompts}
          pagination={false}
          columns={[
            { title: "Agent", dataIndex: "agent", width: 150 },
            { title: "当前版本", dataIndex: "current", width: 90, render: (value: string) => <Tag color="blue">{value}</Tag> },
            {
              title: "历史版本",
              dataIndex: "versions",
              width: 110,
              render: (value: string[]) => <Text type="secondary">{value.join(" / ")}</Text>,
            },
            {
              title: "内容指纹",
              dataIndex: "digest",
              width: 130,
              render: (value: string) => (
                <Tooltip title="指纹用于发现「版本号没变、文件被改」——只存版本号查不出这种情况">
                  <Text code>{value}</Text>
                </Tooltip>
              ),
            },
            {
              title: "适用模型",
              dataIndex: "applicable_models",
              width: 110,
              render: (value: string[]) => (value.length ? value.join("、") : <Text type="secondary">未限定</Text>),
            },
            {
              title: "最近变更",
              dataIndex: "changelog",
              render: (value: { version: string; date: string | null; note: string }[]) => {
                const last = value[value.length - 1];
                return last ? `${last.version}｜${last.note}` : "—";
              },
            },
            {
              title: "评测样本",
              dataIndex: "eval_cases",
              width: 160,
              render: (value: string[]) => (value.length ? value.map((item) => <Tag key={item}>{item}</Tag>) : <Text type="secondary">未绑定</Text>),
            },
          ]}
        />
      </Card>

      <Row gutter={[12, 12]}>
        <Col span={14}>
          <Card
            size="small"
            title="离线评测"
            extra={
              <Space>
                <Button size="small" onClick={doCompare} disabled={runs.length < 2}>
                  与上一次对比
                </Button>
                <Button size="small" type="primary" loading={running} onClick={runEval}>
                  运行评测
                </Button>
              </Space>
            }
          >
            <Table
              rowKey="run_no"
              size="small"
              dataSource={runs}
              pagination={{ pageSize: 6, size: "small" }}
              locale={{ emptyText: <Empty description="还没有评测记录，先跑一次建立基线" /> }}
              columns={[
                { title: "评测号", dataIndex: "run_no", width: 130 },
                {
                  title: "门禁",
                  dataIndex: "verdict",
                  width: 100,
                  render: (value: string) => <Tag color={VERDICT_COLOR[value] || "default"}>{VERDICT_TEXT[value] || value}</Tag>,
                },
                {
                  title: "通过",
                  width: 90,
                  render: (_: unknown, row: EvalRunRow) => `${row.case_passed}/${row.case_total}`,
                },
                { title: "降级", dataIndex: "degraded_count", width: 70 },
                { title: "耗时", dataIndex: "duration_ms", width: 90, render: (value: number) => `${value} ms` },
                {
                  title: "模型",
                  dataIndex: "llm_mode",
                  width: 90,
                  render: (value: string) => <Tag color={value === "live" ? "green" : "default"}>{value}</Tag>,
                },
                {
                  title: "操作",
                  width: 80,
                  render: (_: unknown, row: EvalRunRow) => (
                    <Button type="link" size="small" onClick={() => void openDetail(row.run_no)}>
                      明细
                    </Button>
                  ),
                },
              ]}
            />

            {compare ? (
              <Card size="small" style={{ marginTop: 12 }} title={`回归对比（${VERDICT_TEXT[compare.verdict] || compare.verdict}）`}>
                <Paragraph style={{ marginBottom: 4 }}>
                  {compare.reasons.map((item) => (
                    <div key={item}>· {item}</div>
                  ))}
                </Paragraph>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  成本变化 {compare.cost.delta_pct}% · 耗时变化 {compare.duration.delta_pct}%
                </Text>
              </Card>
            ) : null}

            {detail ? (
              <Card size="small" style={{ marginTop: 12 }} title={`${detail.run_no} 用例明细`}>
                <Table
                  rowKey="case_no"
                  size="small"
                  dataSource={detail.items}
                  pagination={false}
                  columns={[
                    { title: "用例", dataIndex: "case_no", width: 160 },
                    {
                      title: "结果",
                      dataIndex: "ok",
                      width: 80,
                      render: (value: boolean) => <Tag color={value ? "green" : "red"}>{value ? "通过" : "未达标"}</Tag>,
                    },
                    {
                      title: "明细",
                      dataIndex: "failures",
                      render: (value: string[]) =>
                        value.length ? value.map((item) => <div key={item}>· {item}</div>) : <Text type="secondary">全部断言通过</Text>,
                    },
                  ]}
                />
              </Card>
            ) : null}
          </Card>
        </Col>

        <Col span={10}>
          <Card size="small" title="模型与成本">
            <Table
              rowKey="model"
              size="small"
              dataSource={models}
              pagination={false}
              locale={{ emptyText: <Empty description="还没有产生模型调用" /> }}
              columns={[
                { title: "模型", dataIndex: "model", width: 130 },
                { title: "供应商", dataIndex: "provider", width: 90 },
                { title: "运行", dataIndex: "runs", width: 60 },
                {
                  title: "成本",
                  dataIndex: "cost_usd",
                  width: 90,
                  render: (value: number) => `$${value.toFixed(4)}`,
                },
              ]}
            />
            <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 8 }}>
              单价口径（USD / 1M tokens）
            </Text>
            <Table
              rowKey="model"
              size="small"
              dataSource={pricing}
              pagination={{ pageSize: 5, size: "small" }}
              columns={[
                { title: "模型", dataIndex: "model" },
                { title: "输入", dataIndex: "in", width: 70 },
                { title: "输出", dataIndex: "out", width: 70 },
                {
                  title: "来源",
                  dataIndex: "source",
                  width: 80,
                  render: (value: string) => (
                    <Tooltip title="override=账单口径配置；table=内置参考价；default=未登记模型的估算价">
                      <Tag>{value}</Tag>
                    </Tooltip>
                  ),
                },
              ]}
            />
          </Card>
        </Col>
      </Row>

      <Card
        size="small"
        title="模型路由与成本上限"
        style={{ marginTop: 12 }}
        extra={
          <Space>
            <Select
              size="small"
              style={{ width: 180 }}
              placeholder="选一个 Agent 预演路由"
              value={planAgent}
              onChange={(value: string) => setPlanAgent(value)}
              options={[
                { value: "inventory_risk", label: "补货风险" },
                { value: "discrepancy", label: "账实差异" },
                { value: "aging_disposition", label: "库龄处置" },
                { value: "returns_grading", label: "退货定级" },
              ]}
            />
            <Button size="small" disabled={!planAgent} onClick={() => void previewRouting(planAgent)}>
              预演一次
            </Button>
          </Space>
        }
      >
        <Row gutter={12}>
          <Col span={12}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              任务画像：不同任务的档位与上限不同，全都用同一个模型就等于没有路由
            </Text>
            <Table
              rowKey="name"
              size="small"
              style={{ marginTop: 8 }}
              dataSource={routing?.profiles || []}
              pagination={false}
              columns={[
                { title: "任务", dataIndex: "name", width: 150 },
                {
                  title: "档位",
                  dataIndex: "tier",
                  width: 80,
                  render: (value: string) => <Tag color={value === "quality" ? "blue" : value === "cheap" ? "green" : "default"}>{TIER_TEXT[value] || value}</Tag>,
                },
                {
                  title: "成本上限",
                  dataIndex: "cost_cap_usd",
                  width: 100,
                  render: (value: number) => `$${Number(value || 0).toFixed(4)}`,
                },
                {
                  title: "延迟预算",
                  dataIndex: "max_latency_ms",
                  width: 90,
                  render: (value: number) => `${value} ms`,
                },
                {
                  title: "来源",
                  dataIndex: "source",
                  width: 80,
                  render: (value: string) => (
                    <Tooltip title="override=环境变量覆盖；profile=内置画像；default=未登记任务的兜底">
                      <Tag>{value}</Tag>
                    </Tooltip>
                  ),
                },
              ]}
            />
          </Col>
          <Col span={12}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              模型健康度（近 {routing?.eviction_rules?.lookback_hours ?? 24} 小时）：连续失败、高失败率、过慢或超上限的模型会在路由时被跳过
            </Text>
            <Table
              rowKey="model"
              size="small"
              style={{ marginTop: 8 }}
              dataSource={routing?.health || []}
              pagination={false}
              locale={{ emptyText: <Empty description="窗口内还没有模型调用" /> }}
              columns={[
                { title: "模型", dataIndex: "model", width: 130 },
                { title: "运行", dataIndex: "runs", width: 60 },
                {
                  title: "失败率",
                  dataIndex: "error_rate",
                  width: 80,
                  render: (value: number) => `${(Number(value || 0) * 100).toFixed(0)}%`,
                },
                {
                  title: "平均耗时",
                  dataIndex: "avg_duration_ms",
                  width: 90,
                  render: (value: number) => `${Number(value || 0).toFixed(0)} ms`,
                },
                {
                  title: "平均成本",
                  dataIndex: "avg_cost_usd",
                  render: (value: number) => `$${Number(value || 0).toFixed(6)}`,
                },
              ]}
            />
          </Col>
        </Row>
      </Card>

      <Card
        size="small"
        title="业务效果回流"
        style={{ marginTop: 12 }}
        extra={
          <Space>
            <Button
              size="small"
              onClick={() => {
                const candidate = recentRuns.find((item) => item.status === "succeeded" || item.status === "degraded");
                setFeedbackRun(candidate?.run_id || recentRuns[0]?.run_id || "");
                form.setFieldsValue({
                  run_id: candidate?.run_id || recentRuns[0]?.run_id || "",
                  agent: candidate?.agent || recentRuns[0]?.agent || "",
                  decision: "adopted",
                });
                setFeedbackOpen(true);
              }}
            >
              登记运营结果
            </Button>
          </Space>
        }
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="离线评测只能证明「建议算得对」，证明不了「建议有用」：人到底照做了、改了再做、还是直接忽略，必须记下来才能归因。基线在决策当下就抓，事后补的基线等于自己给自己打分；样本不足时比例一律标注，不拿三条数据当结论。"
        />
        <Table
          rowKey="outcome_no"
          size="small"
          dataSource={outcomes}
          pagination={{ pageSize: 6, size: "small" }}
          locale={{ emptyText: <Empty description="还没有运营结果记录：AI 的建议有没有被采纳，目前无从得知" /> }}
          columns={[
            { title: "单号", dataIndex: "outcome_no", width: 120 },
            { title: "Agent", dataIndex: "agent", width: 130 },
            { title: "对象", dataIndex: "entity_key", width: 100 },
            {
              title: "决策",
              dataIndex: "decision",
              width: 100,
              render: (value: string) => <Tag color={value === "adopted" ? "green" : value === "rejected" ? "red" : "orange"}>{DECISION_TEXT[value] || value}</Tag>,
            },
            {
              title: "改了什么",
              dataIndex: "changes",
              width: 150,
              render: (value: { field: string; before: unknown; after: unknown }[]) =>
                value.length ? (
                  <Text code>
                    {value[0].field} {String(value[0].before)} → {String(value[0].after)}
                  </Text>
                ) : (
                  <Text type="secondary">未改</Text>
                ),
            },
            {
              title: "可供天数（基线 → 实际）",
              width: 170,
              render: (_: unknown, row: OutcomeRow) => {
                const before = row.baseline?.days_of_supply;
                const after = row.actual?.days_of_supply;
                if (before == null) return <Text type="secondary">无基线</Text>;
                if (after == null) return <Text>{before} 天 → 待复盘</Text>;
                const better = after > before;
                return (
                  <Text style={{ color: better ? "#3f8600" : "#cf1322" }}>
                    {before} → {after} 天
                  </Text>
                );
              },
            },
            {
              title: "判定",
              dataIndex: "verdict",
              width: 90,
              render: (value: string) => <Tag color={OUTCOME_COLOR[value] || "default"}>{OUTCOME_TEXT[value] || value}</Tag>,
            },
            {
              title: "依据",
              dataIndex: "verdict_note",
              render: (value: string | null) => <Text type="secondary" style={{ fontSize: 12 }}>{value || "—"}</Text>,
            },
            {
              title: "操作",
              width: 90,
              render: (_: unknown, row: OutcomeRow) => (
                <Button type="link" size="small" onClick={() => void measure(row.outcome_no)} disabled={row.decision === "rejected" || row.decision === "expired"}>
                  复盘
                </Button>
              ),
            },
          ]}
        />
      </Card>

      <Card
        size="small"
        title="任务可靠性"
        style={{ marginTop: 12 }}
        extra={
          <Button size="small" loading={reaping} onClick={() => void reapRuns()}>
            回收卡死任务
          </Button>
        }
      >
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginBottom: 8 }}>
          幂等键：同一把 key 24 小时内重复提交直接回放上次结果，不再花一次模型钱；超时预算：超了记 timeout 并告警，混在 succeeded 里会让成功率失真；重试：只有 failed / timeout / cancelled 能重试，且带次数上限与来源链；回收：进程被杀时卡在 running 的任务会在下次启动时判死，进入可重试集合。
        </Text>
        <Table<RunRow>
          rowKey="run_id"
          size="small"
          dataSource={recentRuns}
          pagination={{ pageSize: 5, size: "small" }}
          columns={[
            { title: "运行号", dataIndex: "run_id", width: 220, render: (value: string) => <Text code>{value}</Text> },
            { title: "Agent", dataIndex: "agent", width: 130 },
            { title: "状态", dataIndex: "status", width: 90 },
            {
              title: "第几次",
              width: 80,
              render: (_: unknown, row: RunRow) => `${row.attempt_no}/${row.max_attempts}`,
            },
            {
              title: "重试来源",
              dataIndex: "retry_of",
              width: 200,
              render: (value: string | null) => (value ? <Text code>{value}</Text> : <Text type="secondary">首次</Text>),
            },
            {
              title: "耗时 / 预算",
              width: 110,
              render: (_: unknown, row: RunRow) => (
                <Text type={row.timeout_ms && row.duration_ms && row.duration_ms > row.timeout_ms ? "danger" : undefined}>
                  {row.duration_ms ?? "—"} / {row.timeout_ms ?? "—"} ms
                </Text>
              ),
            },
            {
              title: "操作",
              width: 80,
              render: (_: unknown, row: RunRow) => (
                <Button type="link" size="small" disabled={!row.retryable} onClick={() => void retryRun(row.run_id)}>
                  重试
                </Button>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title="登记运营结果：这条建议，人是怎么处理的"
        open={feedbackOpen}
        onCancel={() => setFeedbackOpen(false)}
        onOk={() => void submitFeedback()}
        okText="登记"
        confirmLoading={saving}
        width={560}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" style={{ marginTop: 12 }}>
          <Form.Item name="run_id" label="对应的运行号" rules={[{ required: true, message: "请选择运行记录" }]}>
            <Select
              showSearch
              placeholder="选一次 AI 运行"
              options={recentRuns.map((item) => ({
                value: item.run_id,
                label: `${item.agent}｜${item.status}｜${item.run_id.slice(0, 12)}…`,
              }))}
            />
          </Form.Item>
          <Form.Item name="agent" label="Agent" rules={[{ required: true }]}>
            <Input disabled />
          </Form.Item>
          <Form.Item name="entity_key" label="对象 SKU" rules={[{ required: true, message: "填 SKU" }]}>
            <Input placeholder="如 SKU-A" />
          </Form.Item>
          <Form.Item name="decision" label="处理方式" rules={[{ required: true }]}>
            <Select
              options={[
                { value: "adopted", label: "照做" },
                { value: "modified", label: "改了再做（需填改前改后）" },
                { value: "rejected", label: "拒绝（需填原因）" },
              ]}
            />
          </Form.Item>
          <Form.Item noStyle shouldUpdate={(prev, next) => prev.decision !== next.decision}>
            {({ getFieldValue }) =>
              getFieldValue("decision") === "modified" ? (
                <Space size={8} style={{ display: "flex", marginBottom: 12 }}>
                  <Form.Item name="field" label="改了哪个字段" initialValue="qty" style={{ marginBottom: 0 }}>
                    <Input style={{ width: 110 }} />
                  </Form.Item>
                  <Form.Item name="before" label="改前" rules={[{ required: true, message: "必填" }]} style={{ marginBottom: 0 }}>
                    <InputNumber style={{ width: 110 }} />
                  </Form.Item>
                  <Form.Item name="after" label="改后" rules={[{ required: true, message: "必填" }]} style={{ marginBottom: 0 }}>
                    <InputNumber style={{ width: 110 }} />
                  </Form.Item>
                </Space>
              ) : null
            }
          </Form.Item>
          <Form.Item
            name="reason"
            label="原因（改了或拒绝时必填，至少 4 个字）"
            rules={[
              {
                validator: async (_rule, value) => {
                  const decision = form.getFieldValue("decision");
                  if (decision !== "modified" && decision !== "rejected") return;
                  if (!value || String(value).trim().length < 4) {
                    throw new Error("改了或拒绝时必须写清原因，「不合适」等于没写");
                  }
                },
              },
            ]}
          >
            <Input.TextArea rows={2} placeholder="如：资金紧张，先按六成下单" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`路由预演：${plan?.agent || ""} 这次会用哪个模型`}
        open={planOpen}
        onCancel={() => setPlanOpen(false)}
        footer={null}
        width={620}
        destroyOnHidden
      >
        {plan ? (
          <div>
            <Space direction="vertical" size={8} style={{ width: "100%", marginTop: 8 }}>
              <div>
                首选模型：
                {plan.selected ? <Tag color="blue">{plan.selected}</Tag> : <Tag color="red">不调用模型（{plan.degraded_by}）</Tag>}
                <Tag>{TIER_TEXT[plan.tier] || plan.tier}</Tag>
                <Tag>策略来源 {plan.policy}</Tag>
              </div>
              <div>
                候选链：<Text code>{plan.candidates.join(" → ") || "无"}</Text>
              </div>
              {plan.survivors.length ? <div>淘汰后可用：<Text code>{plan.survivors.join(" → ")}</Text></div> : null}
              {plan.evicted.length ? (
                <div>
                  已淘汰：
                  {plan.evicted.map((item) => (
                    <Tag color="orange" key={item.model}>
                      {item.model}（{RULE_TEXT[item.rule] || item.rule}）
                    </Tag>
                  ))}
                </div>
              ) : null}
              <div>单次成本上限：<Text code>${Number(plan.cost_cap_usd || 0).toFixed(6)}</Text></div>
              <Alert type="info" showIcon message={plan.reason} />
            </Space>
          </div>
        ) : null}
      </Modal>
    </div>
  );
}

export default P21AiGovernance;
