import { useEffect, useState } from "react";
import { Alert, Button, Card, Col, Descriptions, Row, Select, Space, Table, Tag, Typography, message } from "antd";
import { api, idempotencyKey, runAgent, type AgentOutput, type Envelope } from "../api/client";
import { AgentOutputView, PageTitle } from "../components/AgentOutput";
import { ErrorState } from "../components/StateViews";
import { useRevision } from "../components/useRevision";
import { KpiCard } from "../components/ui";

const { Text } = Typography;

const GRADING_TEXT: Record<string, string> = {
  sellable: "可售",
  refurbish: "返修",
  scrap: "报废",
};

const STATUS_TEXT: Record<string, string> = {
  done: "已完成",
  pending: "待处理",
  received: "已回仓",
  in_progress: "进行中",
  passed: "已通过",
  failed: "未通过",
};

export default function P5Returns() {
  const [cases, setCases] = useState<any[]>([]);
  const [rma, setRma] = useState<string>();
  const [result, setResult] = useState<Envelope<AgentOutput> | null>(null);
  const revision = useRevision(result, setResult);
  const [loading, setLoading] = useState(false);

  const loadCases = () => {
    api
      .get<any[]>("/returns/cases")
      .then((res) => {
        setCases(res.data);
        if (res.data.length && !rma) setRma(res.data[0].rma_no);
      })
      .catch((error) => message.error(error.message));
  };

  useEffect(loadCases, []);

  const [runError, setRunError] = useState<unknown | null>(null);
  const [actionError, setActionError] = useState<unknown | null>(null);

  const run = async () => {
    if (!rma) return;
    setLoading(true);
    setRunError(null);
    try {
      const res = await runAgent("returns_grading", { rma_no: rma });
      setResult(res);
      message.success("分级建议已生成（只写建议，不切状态）");
    } catch (error: any) {
      setRunError(error);
      message.error(`${error.code || ""} ${error.message}`);
    } finally {
      setLoading(false);
    }
  };

  const extra = result?.data.extra || {};
  const caseId = extra.case_id;

  const confirmGrading = async (grading: string) => {
    if (!caseId) return;
    const decisions = [{ grading, qty: extra.suggestions?.[0]?.qty ?? 0 }];
    try {
      await api.post(`/returns/cases/${caseId}/grading/confirm`, {
        decisions,
        // 键里带上「哪张单 + 什么分级 + 多少件」：内容没变就是重试，内容变了才是新请求。
        // 原来用 Date.now()，每次点都是新键，重复确认根本拦不住。
        idempotency_key: idempotencyKey("confirm", caseId, grading, String(decisions[0].qty)),
      });
      message.success("分级已确认（说明质检已通过）");
      loadCases();
    } catch (error: any) {
      // 未质检就回写可售，接口层直接 422：这是设计如此，要把原因留在页面上
      setActionError(error);
      message.error(`${error.code}：${error.message}`);
    }
  };

  const createQcTask = async () => {
    if (!caseId) return;
    try {
      await api.post(`/returns/cases/${caseId}/qc-tasks`, { assignee: "质检-王", due_in_days: 1 });
      setActionError(null);
      message.success("质检任务已创建");
    } catch (error: any) {
      setActionError(error);
      message.error(`${error.code}：${error.message}`);
    }
  };

  return (
    <div>
      <PageTitle
        title="P5 退货分级（A4）"
        desc="退款、实物、质检三态分离。未通过质检就回写可售，一律被硬规则拦下——这不是提示词能兜住的，是接口层的 422。"
      />

      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap size={10}>
          <span>退货单</span>
          <Select
            style={{ width: 210 }}
            value={rma}
            onChange={setRma}
            placeholder="选择 RMA"
            options={cases.map((item) => ({ value: item.rma_no, label: `${item.rma_no}（${item.qty} 件）` }))}
          />
          <Button type="primary" loading={loading} onClick={run}>
            运行 A4
          </Button>
          <Button onClick={loadCases}>刷新</Button>
        </Space>
      </Card>

      <Card size="small" title="退货单列表" styles={{ body: { padding: 0 } }} style={{ marginBottom: 12 }}>
        <Table
          size="small"
          rowKey="case_id"
          dataSource={cases}
          pagination={false}
          columns={[
            { title: "RMA", dataIndex: "rma_no", width: 170 },
            { title: "SKU", dataIndex: "sku", width: 100 },
            { title: "数量", dataIndex: "qty", width: 76 },
            { title: "原因", dataIndex: "reason_code", width: 150 },
            { title: "退款", dataIndex: "refund_status", width: 100, render: (v: string) => <Tag>{STATUS_TEXT[v] || v}</Tag> },
            { title: "实物", dataIndex: "physical_status", width: 100, render: (v: string) => <Tag>{STATUS_TEXT[v] || v}</Tag> },
            {
              title: "质检",
              dataIndex: "qc_status",
              width: 100,
              render: (v: string) => <Tag color={v === "passed" ? "green" : "orange"}>{STATUS_TEXT[v] || v}</Tag>,
            },
            { title: "图像分", dataIndex: "image_score", width: 90, render: (v: number) => (v ?? "—") },
            {
              // 接口给的是 proposed_grading（A4 建议）与 final_grading（人工确认），
              // 之前列绑在不存在的 grading 字段上，跑完 A4 也看不到分级结果。
              title: "建议分级",
              width: 130,
              render: (_: unknown, row: any) =>
                row.proposed_grading ? (
                  <Space size={4}>
                    <Tag color={row.proposed_grading === "sellable" ? "green" : row.proposed_grading === "scrap" ? "red" : "orange"}>
                      {GRADING_TEXT[row.proposed_grading] || row.proposed_grading}
                    </Tag>
                    {row.final_grading ? <Tag color="blue">已确认</Tag> : null}
                  </Space>
                ) : (
                  <Text type="secondary" style={{ fontSize: 12 }}>未分级</Text>
                ),
            },
          ]}
        />
      </Card>

      {runError ? <ErrorState error={runError} onRetry={run} /> : null}
      {actionError ? (
        <ErrorState
          error={actionError}
          compact
          onRetry={() => setActionError(null)}
        />
      ) : null}

      {result ? (
        <>
          <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
            <Col xs={12} md={5}>
              <KpiCard title="退款" value={STATUS_TEXT[extra.refund_status] || extra.refund_status} />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard title="实物" value={STATUS_TEXT[extra.physical_status] || extra.physical_status} />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard
                title="质检"
                value={STATUS_TEXT[extra.qc_status] || extra.qc_status}
                tone={extra.qc_status === "passed" ? "normal" : "warn"}
              />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard title="图像分" value={extra.image_score} hint={extra.require_manual_full_check ? "低于 0.65，需人工全检" : "可参考"} />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard
                title="可售数量变化"
                value={extra.available_increased ? "+" : "0"}
                suffix="件"
                hint="未质检不计可售"
                tone={extra.available_increased ? "warn" : "normal"}
              />
            </Col>
          </Row>

          <Card
            size="small"
            title="分级建议（仅建议，最终以人工确认为准）"
            extra={
              <Space>
                <Button size="small" onClick={createQcTask}>
                  建质检任务
                </Button>
                <Button size="small" danger onClick={() => confirmGrading("sellable")}>
                  尝试确认「可售」
                </Button>
              </Space>
            }
            styles={{ body: { padding: 0 } }}
            style={{ marginBottom: 12 }}
          >
            <Table
              size="small"
              rowKey="grading"
              dataSource={extra.suggestions || []}
              pagination={false}
              columns={[
                { title: "分级", dataIndex: "grading", width: 130, render: (value: string) => <Tag color={value === "sellable" ? "green" : value === "scrap" ? "red" : "orange"}>{value}</Tag> },
                { title: "数量", dataIndex: "qty", width: 90 },
                { title: "依据", dataIndex: "reason" },
              ]}
            />
            {extra.blocked_reason ? (
              <Alert style={{ margin: 12 }} type="warning" showIcon message={`回写可售当前被拦截：${extra.blocked_reason}`} />
            ) : null}
          </Card>

          <AgentOutputView output={result.data} />
        </>
      ) : (
        <Alert type="info" showIcon message="点「运行 A4」：图像辅助分 + 原因聚类 → 建议分级；同时创建质检任务，但绝不直接回写可售" />
      )}

      {result && extra.rules ? (
        <Card size="small" title="本次命中的硬规则" style={{ marginTop: 12 }}>
          <Descriptions size="small" column={1}>
            {Object.entries(extra.rules).map(([key, value]) => (
              <Descriptions.Item key={key} label={key}>
                <Text>{String(value)}</Text>
              </Descriptions.Item>
            ))}
          </Descriptions>
        </Card>
      ) : null}
      {revision.revisionPanel}
    </div>
  );
}
