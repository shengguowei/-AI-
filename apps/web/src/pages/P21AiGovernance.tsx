import { Alert, Button, Card, Col, Empty, Row, Space, Table, Tag, Tooltip, Typography, message } from "antd";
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

const VERDICT_COLOR: Record<string, string> = { pass: "green", warn: "orange", block: "red", unknown: "default" };
const VERDICT_TEXT: Record<string, string> = {
  pass: "可上线",
  warn: "需确认",
  block: "禁止上线",
  unknown: "无法比较",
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
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const [loadError, setLoadError] = useState<unknown | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [promptRes, modelRes, runRes] = await Promise.all([
        api.get<{ items: PromptRow[]; summary: { agents: number; with_meta: number; missing_meta: string[] } }>("/ai/prompts"),
        api.get<{ items: ModelRow[]; pricing: { model: string; in: number; out: number; source: string }[]; budget: { cost_budget_usd: number; token_budget: number; enabled: boolean } }>("/ai/models"),
        api.get<{ items: EvalRunRow[] }>("/ai/eval/runs?limit=20"),
      ]);
      setPrompts(promptRes.data.items);
      setPromptSummary(promptRes.data.summary);
      setModels(modelRes.data.items);
      setPricing(modelRes.data.pricing);
      setBudget(modelRes.data.budget);
      setRuns(runRes.data.items);
    } catch (error) {
      setLoadError(error);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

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
        <Col span={6}>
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
        <Col span={6}>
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
        <Col span={6}>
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
        <Col span={6}>
          <Card size="small">
            <Text type="secondary" style={{ fontSize: 12 }}>降级运行占比</Text>
            <div style={{ fontSize: 22, fontWeight: 600 }}>
              {models.length ? `${Math.round((models.reduce((s, i) => s + i.degraded, 0) / Math.max(models.reduce((s, i) => s + i.runs, 0), 1)) * 100)}%` : "—"}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>降级=未启用模型，结论来自规则模板</Text>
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
    </div>
  );
}

export default P21AiGovernance;
