import { Alert, Button, Card, Col, Descriptions, Empty, Row, Space, Table, Tag, Timeline, Tooltip, Typography } from "antd";
import type { AgentOutput, Evidence } from "../api/client";
import { JsonBlock, MoneyText } from "./ui";

const { Text, Paragraph, Title } = Typography;

/** 七段式输出面板：结论 → 证据 → 假设 → 协作 → 动作 → 待确认 → 风险 → 复盘 */
export function AgentOutputView(props: {
  output: AgentOutput | null;
  loading?: boolean;
  onEvidence?: (row: Evidence) => void;
  onRevise?: () => void;
  runId?: string | null;
}) {
  const output = props.output;
  if (!output) {
    return (
      <Card size="small">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有运行结果：点上方「运行 Agent」生成结论" />
      </Card>
    );
  }
  const extra = output.extra || {};

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      <Card
        size="small"
        title={
          <Space>
            <span>① 结论</span>
            {output.revision_no ? (
              <Tooltip title={`最后一次人工修订：${output.revised_by || "—"} @ ${output.revised_at || ""}`}>
                <Tag color="blue">已人工修订 r{output.revision_no}</Tag>
              </Tooltip>
            ) : (
              <Tag>模型原始输出</Tag>
            )}
          </Space>
        }
        extra={
          props.onRevise && props.runId ? (
            <Button size="small" onClick={props.onRevise}>
              人工修订
            </Button>
          ) : null
        }
        styles={{ body: { paddingTop: 12 } }}
      >
        <Paragraph style={{ marginBottom: 0, fontSize: 15, lineHeight: 1.9, whiteSpace: "pre-wrap" }}>
          {output.conclusion}
        </Paragraph>
        {(extra.manual_notes || []).length ? (
          <Alert
            style={{ marginTop: 12 }}
            type="warning"
            showIcon
            message={`人工备注 ${extra.manual_notes.length} 条`}
            description={
              <Space direction="vertical" size={2}>
                {extra.manual_notes.map((note: { by: string; at: string; text: string }, index: number) => (
                  <Text key={index} style={{ fontSize: 12 }}>
                    [{note.by} {new Date(note.at).toLocaleString("zh-CN")}] {note.text}
                  </Text>
                ))}
              </Space>
            }
          />
        ) : null}
        {extra.draft ? (
          <Alert
            style={{ marginTop: 12 }}
            type={extra.draft.duplicate ? "warning" : "info"}
            showIcon
            message={
              extra.draft.duplicate
                ? `已存在同键草稿 ${extra.draft.action_no}（幂等命中，未重复创建）`
                : `草稿已生成 ${extra.draft.action_no}，状态 ${extra.draft.status}`
            }
            description={extra.draft.approval_no ? `审批单 ${extra.draft.approval_no} 等待人工决定` : undefined}
          />
        ) : null}
      </Card>

      <Card size="small" title={`② 证据（${output.evidence.length} 条，可点开溯源）`} styles={{ body: { padding: 0 } }}>
        <Table<Evidence>
          size="small"
          rowKey={(row, index) => `${row.source_table}-${row.source_pk}-${index}`}
          dataSource={output.evidence}
          pagination={false}
          scroll={{ x: 760 }}
          onRow={(row) => ({ onClick: () => props.onEvidence?.(row), style: { cursor: "pointer" } })}
          columns={[
            { title: "事实", dataIndex: "claim", width: 260 },
            {
              title: "数值",
              dataIndex: "value",
              width: 120,
              render: (value: unknown, row: Evidence) =>
                typeof value === "number" ? <MoneyText value={String(value)} /> : <Text>{String(value ?? "—")}</Text>,
            },
            { title: "来源表", dataIndex: "source_table", width: 160, render: (value: string) => <Text code>{value}</Text> },
            { title: "主键", dataIndex: "source_pk", width: 180, ellipsis: true },
            { title: "快照", dataIndex: "snapshot_version", width: 180, render: (value: string) => <Text type="secondary">{value}</Text> },
          ]}
        />
      </Card>

      {output.hypotheses.length ? (
        <Card size="small" title="③ 归因假设（按分数降序，每条必须可反证）">
          <Timeline
            items={output.hypotheses.map((item) => ({
              color: item.confidence >= 0.7 ? "red" : item.confidence >= 0.5 ? "orange" : "blue",
              children: (
                <div>
                  <Space size={6} wrap>
                    <Tag color="blue">{item.id}</Tag>
                    <Text strong>{item.statement}</Text>
                    <Tag>置信度 {item.confidence.toFixed(2)}</Tag>
                  </Space>
                  <div style={{ marginTop: 4 }}>
                    <Text type="secondary">反证条件：{item.falsify_if}</Text>
                  </div>
                </div>
              ),
            }))}
          />
        </Card>
      ) : null}

      {output.collaboration.length ? (
        <Card size="small" title="④ 岗位协作">
          <Row gutter={[12, 12]}>
            {output.collaboration.map((item, index) => (
              <Col xs={24} md={12} key={index}>
                <Card size="small" type="inner" title={<Tag color="geekblue">{item.role}</Tag>}>
                  <Text>{item.ask}</Text>
                  {item.due_hint ? <div><Text type="secondary">时限：{item.due_hint}</Text></div> : null}
                </Card>
              </Col>
            ))}
          </Row>
        </Card>
      ) : null}

      <Card size="small" title={`⑤ 建议动作（${output.actions.length} 项，全部为草稿）`} styles={{ body: { padding: 0 } }}>
        <Table
          size="small"
          rowKey={(row: any, index) => `${row.action}-${index}`}
          dataSource={output.actions}
          pagination={false}
          scroll={{ x: 780 }}
          columns={[
            { title: "优先级", dataIndex: "priority", width: 76 },
            { title: "动作", dataIndex: "action" },
            { title: "数量", dataIndex: "qty", width: 90, render: (v: number | null) => v ?? "—" },
            { title: "可售日", dataIndex: "arrival_date", width: 120, render: (v: string | null) => v || "—" },
            {
              title: "金额",
              dataIndex: "cost",
              width: 140,
              render: (cost: { amount: string; currency: string } | null) =>
                cost ? `${Number(cost.amount).toLocaleString()} ${cost.currency}` : "—",
            },
            {
              title: "状态",
              dataIndex: "status",
              width: 110,
              render: (status: string) =>
                status === "blocked" ? <Tag color="red">被拦截</Tag> : <Tag color="gold">待审批</Tag>,
            },
          ]}
        />
      </Card>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={12}>
          <Card size="small" title="⑥ 待人工确认" style={{ height: "100%" }}>
            {output.human_confirm.length ? (
              <Space direction="vertical" size={10} style={{ width: "100%" }}>
                {output.human_confirm.map((item, index) => (
                  <Alert key={index} type="info" showIcon message={item} />
                ))}
              </Space>
            ) : (
              <Text type="secondary">无需人工确认</Text>
            )}
          </Card>
        </Col>
        <Col xs={24} lg={12}>
          <Card size="small" title="⑦ 风险与缺失数据 / 复盘计划" style={{ height: "100%" }}>
            {output.risks_and_gaps.length ? (
              <Space direction="vertical" size={8} style={{ width: "100%" }}>
                {output.risks_and_gaps.map((item, index) => (
                  <div key={index}>
                    <Tag>{item.type}</Tag>
                    <Text>{item.detail}</Text>
                    <div>
                      <Text type="secondary">影响：{item.impact}</Text>
                    </div>
                  </div>
                ))}
              </Space>
            ) : (
              <Text type="secondary">无</Text>
            )}
            <Descriptions size="small" column={1} style={{ marginTop: 12 }}>
              <Descriptions.Item label="复盘周期">{output.review_plan.after_days} 天后</Descriptions.Item>
              <Descriptions.Item label="复盘指标">{output.review_plan.metrics.join("、")}</Descriptions.Item>
              <Descriptions.Item label="责任人">{output.review_plan.owner || "库存计划"}</Descriptions.Item>
            </Descriptions>
          </Card>
        </Col>
      </Row>

      <Card size="small" title="工具轨迹（可回放的最小单元）" styles={{ body: { padding: 0 } }}>
        <Table
          size="small"
          rowKey="seq"
          dataSource={output.tool_trace || []}
          pagination={false}
          scroll={{ x: 700 }}
          columns={[
            { title: "#", dataIndex: "seq", width: 56 },
            { title: "工具", dataIndex: "tool_name" },
            { title: "类型", dataIndex: "type", width: 90 },
            { title: "结果", dataIndex: "ok", width: 80, render: (ok: boolean) => (ok ? <Tag color="green">ok</Tag> : <Tag color="red">fail</Tag>) },
            { title: "耗时", dataIndex: "elapsed_ms", width: 90, render: (v: number) => `${v} ms` },
            { title: "摘要", dataIndex: "result_digest", width: 140, ellipsis: true },
          ]}
        />
      </Card>

      <Card size="small" title="原始 extra（数值口径全在这里）">
        <JsonBlock value={extra} maxHeight={320} />
      </Card>
    </Space>
  );
}

export function RunHeader(props: { agent: string; runId?: string; snapshot?: string | null; degraded?: boolean; elapsed?: number | null }) {
  return (
    <Space size={8} wrap style={{ marginBottom: 8 }}>
      <Tag color="purple">{props.agent}</Tag>
      {props.snapshot ? <Tag>快照 {props.snapshot}</Tag> : null}
      {props.runId ? <Tag>run {props.runId.slice(-8)}</Tag> : null}
      {props.elapsed ? <Tag>{props.elapsed} ms</Tag> : null}
      {props.degraded ? <Tag color="gold">降级运行</Tag> : <Tag color="green">LLM 在线</Tag>}
    </Space>
  );
}

export function PageTitle({ title, desc }: { title: string; desc: string }) {
  return (
    <div style={{ marginBottom: 12 }}>
      <Title level={4} style={{ margin: 0 }}>
        {title}
      </Title>
      <Text type="secondary">{desc}</Text>
    </div>
  );
}
