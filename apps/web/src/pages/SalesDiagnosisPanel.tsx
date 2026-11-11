import { useState } from "react";
import { Alert, Button, Card, Col, Descriptions, Input, Row, Select, Space, Table, Tag, Typography, message } from "antd";
import { ExperimentOutlined } from "@ant-design/icons";
import { runAgent, type AgentOutput } from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { AgentOutputView } from "../components/AgentOutput";

const { Text } = Typography;

type Item = {
  code: string;
  label: string;
  kind: "explain" | "consistency" | "boundary";
  verdict: "confirmed" | "partial" | "ruled_out" | "unable";
  detail: string;
  explained_daily: number | null;
  bound: string;
};

const VERDICT_TAG: Record<string, { color: string; text: string }> = {
  confirmed: { color: "green", text: "确定" },
  partial: { color: "blue", text: "部分" },
  ruled_out: { color: "default", text: "已排除" },
  unable: { color: "orange", text: "判不了" },
};

const KIND_TAG: Record<string, { color: string; text: string }> = {
  explain: { color: "geekblue", text: "解释" },
  consistency: { color: "magenta", text: "不一致" },
  boundary: { color: "gold", text: "边界" },
};

const num = (value: number | null | undefined, digits = 2) =>
  value === null || value === undefined ? "—" : Number(value).toFixed(digits);

const pct = (value: number | null | undefined) =>
  value === null || value === undefined ? "—" : `${(Number(value) * 100).toFixed(1)}%`;

/**
 * 销量变化诊断面板（A6）。
 *
 * 为什么挂在商品与刊登页的 Listing 表下面，不单开一页：诊断回答的是
 * "这一行的销量为什么长这样"，离开商品列表就没有锚点。单开一页会让人
 * 先看结论、再回头找 SKU，顺序反了。
 *
 * 面板刻意不提供任何写操作：这个 Agent 的白名单里没有 action 类工具。
 * 运营 Agent 判断错一次的代价是一条链接的流量与权重，恢复起来要几周，
 * 比财务改错一个数更难挽回——所以页面上也不该出现"一键调价"这类按钮。
 */
export default function SalesDiagnosisPanel({ sku: preset }: { sku?: string }) {
  const { has } = useAuth();
  // 看商品是 listing:read，跑诊断是 sales:run。两者分开：跑一次要花一次模型调用
  // 并写一条运行记录，而且它读的是销量明细，不只是页面状态。
  const canRun = has("sales:run");
  const [sku, setSku] = useState(preset || "");
  const [windowDays, setWindowDays] = useState(7);
  const [loading, setLoading] = useState(false);
  const [output, setOutput] = useState<AgentOutput | null>(null);
  // 降级标记取自封套 meta：降级是"这次运行"的属性（没配模型 / 超时），
  // 不是输出内容的一部分。
  const [degraded, setDegraded] = useState(false);

  const run = async () => {
    setLoading(true);
    try {
      const input: Record<string, unknown> = { window_days: windowDays };
      if (sku.trim()) input.sku = sku.trim().toUpperCase();
      const res = await runAgent("sales_diagnosis", input);
      setOutput(res.data);
      setDegraded(Boolean(res.meta?.degraded));
      if (res.meta?.degraded) {
        message.warning("未配置模型，结论由规则模板生成；窗口数值与排除结论不受影响");
      }
    } catch (error) {
      message.error((error as Error).message);
    } finally {
      setLoading(false);
    }
  };

  const extra = (output?.extra || {}) as Record<string, any>;
  const items: Item[] = extra.items || [];
  const near = extra.near || {};
  const far = extra.far || {};
  const windows: { near?: string[]; far?: string[] } = extra.windows || {};
  const notes: string[] = extra.notes || [];
  const alerts = items.filter((item) => item.kind === "consistency" && item.verdict === "confirmed");
  const judged = items.filter((item) => item.verdict === "unable");

  return (
    <Card
      size="small"
      style={{ marginTop: 12 }}
      title={
        <Space>
          <ExperimentOutlined />
          <span>销量变化诊断（A6）</span>
          <Tag color="blue">只读</Tag>
          {degraded ? <Tag color="orange">规则模板</Tag> : null}
        </Space>
      }
      extra={
        <Space wrap>
          <Input
            size="small"
            style={{ width: 140 }}
            placeholder="SKU 如 SKU-D"
            value={sku}
            onChange={(event) => setSku(event.target.value)}
          />
          <Select
            size="small"
            style={{ width: 110 }}
            value={windowDays}
            onChange={setWindowDays}
            options={[
              { value: 7, label: "近 7 天" },
              { value: 14, label: "近 14 天" },
              { value: 28, label: "近 28 天" },
            ]}
          />
          <Button size="small" type="primary" loading={loading} disabled={!canRun} onClick={run}>
            运行诊断
          </Button>
        </Space>
      }
    >
      {canRun ? null : (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="当前角色可以看商品与页面，但不能运行销量诊断"
          description="运行诊断需要 sales:run（运营专员）。它和 listing:read 分开：跑一次要花一次模型调用并写一条运行记录，而且它要读销量明细，不只是页面状态。"
        />
      )}
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="诊断只做三件事：把窗口变化算准、逐项排除、把说不清的部分明说出来"
        description="SKU 留空时自动挑近窗口跌得最多的那个。系统没有曝光、点击与会话数据，所以「流量为什么掉了」这类问题这里不会给答案——它在报告里会写成「判断不了」，而不是编一个原因。"
      />

      {output ? (
        <>
          {notes.length ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="口径说明"
              description={
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {notes.map((note) => (
                    <li key={note}>
                      <Text style={{ fontSize: 12 }}>{note}</Text>
                    </li>
                  ))}
                </ul>
              }
            />
          ) : null}

          <Row gutter={12} style={{ marginBottom: 12 }}>
            <Col xs={24} md={8}>
              <Card size="small">
                <Descriptions column={1} size="small" colon={false}>
                  <Descriptions.Item label="近窗口">
                    <span className="mono">
                      {num(near.avg_daily)} 件/天（{windows.near?.join("~") || "—"}）
                    </span>
                  </Descriptions.Item>
                  <Descriptions.Item label="基窗口">
                    <span className="mono">
                      {num(far.avg_daily)} 件/天（{windows.far?.join("~") || "—"}）
                    </span>
                  </Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>
            <Col xs={24} md={8}>
              <Card size="small">
                <Descriptions column={1} size="small" colon={false}>
                  <Descriptions.Item label="日均变化">
                    <Text strong type={Number(extra.delta_daily) < 0 ? "danger" : "success"}>
                      {num(extra.delta_daily)} 件/天
                    </Text>
                  </Descriptions.Item>
                  <Descriptions.Item label="变化率">{pct(extra.change_rate)}</Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>
            <Col xs={24} md={8}>
              <Card size="small">
                <Descriptions column={1} size="small" colon={false}>
                  <Descriptions.Item label="已解释">{num(extra.attributed_daily)} 件/天</Descriptions.Item>
                  <Descriptions.Item label={extra.overlap ? "重叠（上界）" : "未解释"}>
                    {num(extra.unexplained_daily)} 件/天
                  </Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>
          </Row>

          {extra.summary ? (
            <Alert type="success" showIcon style={{ marginBottom: 12 }} message={extra.summary} />
          ) : null}

          {alerts.length ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message="状态与事实对不上，需要人去看一眼"
              description={
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {alerts.map((item) => (
                    <li key={item.code}>
                      <Text style={{ fontSize: 12 }}>{item.detail}</Text>
                    </li>
                  ))}
                </ul>
              }
            />
          ) : null}

          <Table<Item>
            size="small"
            rowKey="code"
            dataSource={items}
            pagination={false}
            scroll={{ x: 720 }}
            style={{ marginBottom: 12 }}
            columns={[
              {
                title: "维度",
                width: 90,
                render: (_: unknown, row: Item) => {
                  const kind = KIND_TAG[row.kind] || KIND_TAG.explain;
                  return <Tag color={kind.color}>{kind.text}</Tag>;
                },
              },
              { title: "项目", dataIndex: "label", width: 190 },
              {
                title: "判定",
                width: 90,
                render: (_: unknown, row: Item) => {
                  const tag = VERDICT_TAG[row.verdict];
                  return <Tag color={tag.color}>{tag.text}</Tag>;
                },
              },
              {
                title: "折算影响",
                width: 110,
                align: "right" as const,
                render: (_: unknown, row: Item) =>
                  row.explained_daily === null ? (
                    <Text type="secondary">—</Text>
                  ) : (
                    <span className="mono">
                      {num(row.explained_daily)}
                      {row.bound === "upper_bound" ? " ≤" : ""}
                    </span>
                  ),
              },
              { title: "说明", dataIndex: "detail" },
            ]}
          />

          {judged.length ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={`有 ${judged.length} 个维度本轮判不了`}
              description="这不是模型能力问题，是数据不存在：库存流水反推不出每日可售，全库没有曝光与点击。报告里会写成「判断不了」，并指出缺哪份数据。"
            />
          ) : null}

          <AgentOutputView output={output} />
        </>
      ) : (
        <Text type="secondary" style={{ fontSize: 12 }}>
          点「运行诊断」：会用两窗口日均对比 + 逐项排除（下架 / 活动 / 调价 / 库存 / 退款），
          给出可反证的假设与核查清单，并明说哪一部分判断不了。只读，不动商品、价格与库存。
        </Text>
      )}
    </Card>
  );
}
