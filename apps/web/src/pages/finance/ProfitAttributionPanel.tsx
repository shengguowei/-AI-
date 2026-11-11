import { useState } from "react";
import { Alert, Button, Card, Col, Descriptions, Input, Row, Space, Table, Tag, Typography, message } from "antd";
import { ExperimentOutlined } from "@ant-design/icons";
import { runAgent, type AgentOutput } from "../../api/client";
import { useAuth } from "../../auth/AuthProvider";
import { AgentOutputView } from "../../components/AgentOutput";

const { Text } = Typography;

type Factor = {
  code: string;
  label: string;
  current: string;
  baseline: string;
  delta: string;
  impact: string;
  share: number | null;
  share_of_movement: number | null;
  rate_current: number | null;
  rate_baseline: number | null;
};

const money = (value: string | number | undefined) => {
  const num = Number(value ?? 0);
  return `${num < 0 ? "-" : ""}${Math.abs(num).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};

const pct = (value: number | null | undefined) =>
  value === null || value === undefined ? "—" : `${(value * 100).toFixed(1)}%`;

/**
 * 利润归因面板（A5）。
 *
 * 为什么放在利润报表页里而不是单开一页：归因回答的是"这张表为什么长这样"，
 * 它脱离报表就没有锚点。单独一页会让人先看结论、再回头找数，顺序反了。
 *
 * 面板刻意不提供任何写操作：这个 Agent 的白名单里没有 action 类工具，
 * 页面上也不该出现"应用建议"这类按钮——财务 Agent 一旦能改数，
 * 它的每一次幻觉都要用真金白银买单。
 */
export default function ProfitAttributionPanel() {
  const { has } = useAuth();
  // 报表是 finance:read，跑归因是 finance:run。管理层能看报表但没有 run——
  // 按钮照常显示但置灰，比让人点下去吃 403 好：403 会被当成系统坏了。
  const canRun = has("finance:run");
  const [current, setCurrent] = useState("");
  const [baseline, setBaseline] = useState("");
  const [loading, setLoading] = useState(false);
  const [output, setOutput] = useState<AgentOutput | null>(null);
  // 降级标记取自封套 meta，不放在 AgentOutput 上：降级是"这次运行"的属性
  // （没配模型 / 模型超时），不是输出的内容。放在内容里会诱导后端写死一个 false。
  const [degraded, setDegraded] = useState(false);

  const run = async () => {
    setLoading(true);
    try {
      const input: Record<string, unknown> = {};
      if (current.trim()) input.current_period = current.trim();
      if (baseline.trim()) input.baseline_period = baseline.trim();
      const res = await runAgent("profit_attribution", input);
      setOutput(res.data);
      setDegraded(Boolean(res.meta?.degraded));
      if (res.meta?.degraded) {
        message.warning("未配置模型，结论由规则模板生成；拆解数值不受影响");
      }
    } catch (error) {
      message.error((error as Error).message);
    } finally {
      setLoading(false);
    }
  };

  const extra = (output?.extra || {}) as Record<string, any>;
  const factors: Factor[] = extra.factors || [];
  const notes: string[] = extra.notes || [];
  const daily = extra.daily_view || {};
  const partial = daily?.complete?.current === false;

  return (
    <Card
      size="small"
      style={{ marginTop: 12 }}
      title={
        <Space>
          <ExperimentOutlined />
          <span>利润归因（A5）</span>
          <Tag color="blue">只读</Tag>
          {degraded ? <Tag color="orange">规则模板</Tag> : null}
        </Space>
      }
      extra={
        <Space wrap>
          <Input
            size="small"
            style={{ width: 120 }}
            placeholder="当期 如 2026-10"
            value={current}
            onChange={(event) => setCurrent(event.target.value)}
          />
          <Input
            size="small"
            style={{ width: 120 }}
            placeholder="基期 如 2026-09"
            value={baseline}
            onChange={(event) => setBaseline(event.target.value)}
          />
          <Button size="small" type="primary" loading={loading} disabled={!canRun} onClick={run}>
            运行归因
          </Button>
        </Space>
      }
    >
      {canRun ? null : (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="当前角色可以看报表，但不能运行归因"
          description="运行归因需要 finance:run（财务分析 / 财务主管）。它和 finance:read 分开：跑一次要花一次模型调用并写一条运行记录，读报表不该带这个成本。"
        />
      )}
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="净利 = 成交额 − 退款 − 成本 − 平台费 − 广告费 − 其他费用，六项全为加减项，所以差额可以被精确分摊，残差恒为 0"
        description="两个期间留空时自动取最近两个可比月份：跳过没过完的当月，因为拿 11 天的数据和整月比，差额里有一大半只是天数少。当期确实没过完时会同时给日均口径——它不受天数影响，结论可能与金额相反。"
      />

      {output ? (
        <>
          {notes.length ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="期间选择说明"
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
                  <Descriptions.Item label="对比期间">
                    <span className="mono">
                      {extra.baseline_period} → {extra.current_period}
                    </span>
                  </Descriptions.Item>
                  <Descriptions.Item label="净利变化">
                    <Text strong type={Number(extra.net_change) < 0 ? "danger" : "success"}>
                      {money(extra.net_change)} USD
                    </Text>
                  </Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>
            <Col xs={24} md={8}>
              <Card size="small">
                <Descriptions column={1} size="small" colon={false}>
                  <Descriptions.Item label="总变动幅度">{money(extra.gross_movement)} USD</Descriptions.Item>
                  <Descriptions.Item label="反向抵消">{money(extra.offset_amount)} USD</Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>
            <Col xs={24} md={8}>
              <Card size="small">
                <Descriptions column={1} size="small" colon={false}>
                  <Descriptions.Item label="日均净利变化">
                    {daily.net_change_daily ? `${money(daily.net_change_daily)} USD` : "—"}
                  </Descriptions.Item>
                  <Descriptions.Item label="当期已过天数">
                    {daily.elapsed_days ? `${daily.elapsed_days.current} / ${daily.elapsed_days.baseline} 天` : "—"}
                  </Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>
          </Row>

          <Table<Factor>
            size="small"
            rowKey="code"
            dataSource={factors}
            pagination={false}
            scroll={{ x: 720 }}
            style={{ marginBottom: 12 }}
            columns={[
              { title: "因素", dataIndex: "label", width: 110 },
              { title: "当期", dataIndex: "current", align: "right", render: (value: string) => <span className="mono">{money(value)}</span> },
              { title: "基期", dataIndex: "baseline", align: "right", render: (value: string) => <span className="mono">{money(value)}</span> },
              {
                title: "对净利影响",
                dataIndex: "impact",
                align: "right",
                render: (value: string) => (
                  <Text type={Number(value) < 0 ? "danger" : "success"} className="mono">
                    {money(value)}
                  </Text>
                ),
              },
              {
                title: "占总变动",
                dataIndex: "share_of_movement",
                align: "right",
                width: 100,
                render: (value: number | null) => pct(value),
              },
            ]}
          />

          {partial ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={`当期只过了 ${daily.elapsed_days?.current ?? "—"} 天，与完整月不可直接比`}
              description="表格里的金额差包含天数差。要判断经营质量，看上面的「日均净利变化」与本页下方的月度成本费用结构（费率不受天数影响）。"
            />
          ) : null}

          <AgentOutputView output={output} />
        </>
      ) : (
        <Text type="secondary" style={{ fontSize: 12 }}>
          点「运行归因」：会用六因素精确拆解 + 渠道贡献 + 费率对比，给出可反证的假设与核查清单。只读，不改任何账。
        </Text>
      )}
    </Card>
  );
}
