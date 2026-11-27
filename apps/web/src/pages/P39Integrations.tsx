import { useState } from "react";
import { Alert, Button, Card, Col, Empty, InputNumber, Row, Slider, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import { ApiOutlined, ExperimentOutlined, ReloadOutlined } from "@ant-design/icons";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAuth } from "../auth/AuthProvider";
import { useAsync } from "../hooks/useAsync";

const { Text, Paragraph } = Typography;

/**
 * 对外接口（当前全部是虚拟实现）。
 *
 * 这个页面存在的理由不是"展示架构图"，而是回答三个运维问题：
 *
 * 1. **接了哪些外部系统、各自什么契约版本** —— 换真实系统时按 `name` 换实现，调用方不改；
 * 2. **现在通不通、被调过几次** —— `kind=virtual` 是明示标注，不是"假装真实"；
 * 3. **连不上时系统会怎么表现** —— 在这里注入延迟与失败率，然后去业务页面看降级路径。
 *    第三条最重要：降级路径只有在"真的挂了"的时候才被执行，等真实系统挂了才发现
 *    没写过降级，代价是一次业务停摆。
 */

type Integration = {
  name: string;
  label: string;
  system: string;
  kind: string;
  mode: string;
  contract_version: string;
  methods: string[];
  notes: string;
  latency_ms: number;
  failure_rate: number;
  stats: { calls: number; failures: number; avg_ms: number; last_call_at: string | null; last_error: string | null };
  recent_calls: { method: string; ok: boolean; elapsed_ms: number; at: string; error?: string | null }[];
};

type IntegrationData = {
  items: Integration[];
  summary: {
    total: number;
    virtual: number;
    real: number;
    calls: number;
    failures: number;
    contract_versions: string[];
  };
};

export default function P39Integrations() {
  const { has } = useAuth();
  const canFault = has("mock:manage");
  const state = useAsync<IntegrationData>(() => fetchData<IntegrationData>("/integrations"), []);

  const [draft, setDraft] = useState<Record<string, { latency: number; failure: number }>>({});

  const setFault = async (name: string, latency: number, failure: number) => {
    try {
      await api.post(`/integrations/${name}/fault`, { latency_ms: latency, failure_rate: failure });
      message.success(`${name}：延迟 ${latency}ms、失败率 ${(failure * 100).toFixed(0)}%`);
      state.reload();
    } catch (error) {
      message.error((error as Error).message || "故障注入失败");
    }
  };

  const reset = async (name: string) => {
    try {
      await api.post(`/integrations/${name}/reset?clear_fault=true`);
      message.success(`${name} 已复位`);
      state.reload();
    } catch (error) {
      message.error((error as Error).message || "复位失败");
    }
  };

  const summary = state.data?.summary;

  return (
    <div>
      <PageTitle
        title="对外接口"
        desc="外部系统的契约与实时健康：当前全部为虚拟实现（kind=virtual），可注入延迟与失败率验证降级路径"
      />

      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="virtual 是明示标注，不是掩饰"
        description={
          <Text style={{ fontSize: 12 }}>
            六个外部系统（WMS / OMS / ERP / TMS / SCM / BI）现在都由本项目的仿真适配器实现，
            因此所有接口都标 <Text code>kind=virtual</Text>。接真实系统时只替换适配器实现，
            这层代理（延迟、失败率、计数）继续保留，业务代码与页面一行不用改。
          </Text>
        }
      />

      {state.error ? <ErrorState error={state.error} onRetry={state.reload} /> : null}
      {state.loading && !state.data ? <LoadingState rows={4} /> : null}

      {summary ? (
        <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
          <Col xs={12} md={4}>
            <KpiCard title="接口数" value={summary.total} hint={`虚拟 ${summary.virtual} · 真实 ${summary.real}`} />
          </Col>
          <Col xs={12} md={5}>
            <KpiCard title="累计调用" value={summary.calls} hint="本次进程启动以来" />
          </Col>
          <Col xs={12} md={5}>
            <KpiCard
              title="失败次数"
              value={summary.failures}
              tone={summary.failures > 0 ? "warn" : "normal"}
              hint="含故障注入造成的失败"
            />
          </Col>
          <Col xs={12} md={5}>
            <KpiCard
              title="契约版本"
              value={summary.contract_versions.join(" / ") || "—"}
              hint="接口签名变更必须升版本"
            />
          </Col>
          <Col xs={12} md={5}>
            <KpiCard
              title="真实接入进度"
              value={summary.total ? `${summary.real}/${summary.total}` : "—"}
              hint="替换适配器即可推进，不影响调用方"
            />
          </Col>
        </Row>
      ) : null}

      {state.data && state.data.items.length === 0 ? (
        <Empty description="当前没有注册任何外部接口（适配器未加载）" />
      ) : null}

      <Row gutter={[12, 12]}>
        {state.data?.items.map((item) => {
          const current = draft[item.name] || { latency: item.latency_ms, failure: Math.round(item.failure_rate * 100) };
          return (
            <Col xs={24} lg={12} key={item.name}>
              <Card
                size="small"
                title={
                  <Space size={6}>
                    <ApiOutlined />
                    <Text strong>{item.label}</Text>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {item.name}
                    </Text>
                    <Tag color={item.kind === "virtual" ? "gold" : "green"}>{item.kind}</Tag>
                  </Space>
                }
                extra={
                  canFault ? (
                    <Tooltip title="清零统计并去掉注入的延迟与失败率">
                      <Button size="small" icon={<ReloadOutlined />} onClick={() => reset(item.name)}>
                        复位
                      </Button>
                    </Tooltip>
                  ) : null
                }
              >
                <Space direction="vertical" size={8} style={{ width: "100%" }}>
                  <Space size={12} wrap>
                    <Text style={{ fontSize: 12 }}>
                      契约 <Text code>{item.contract_version}</Text>
                    </Text>
                    <Text style={{ fontSize: 12 }}>
                      调用 <Text strong>{item.stats.calls}</Text> 次
                    </Text>
                    <Text style={{ fontSize: 12 }}>
                      失败 <Text strong style={{ color: item.stats.failures ? "#cf1322" : undefined }}>{item.stats.failures}</Text> 次
                    </Text>
                    <Text style={{ fontSize: 12 }}>平均 {item.stats.avg_ms} ms</Text>
                  </Space>

                  <Space size={4} wrap>
                    {item.methods.slice(0, 8).map((method) => (
                      <Tag key={method} style={{ fontFamily: "monospace", fontSize: 11 }}>
                        {method}
                      </Tag>
                    ))}
                    {item.methods.length > 8 ? <Text type="secondary" style={{ fontSize: 11 }}>+{item.methods.length - 8}</Text> : null}
                  </Space>

                  <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 0 }}>
                    {item.notes}
                  </Paragraph>

                  {canFault ? (
                    <Card size="small" style={{ background: "var(--wb-surface-2)" }} styles={{ body: { padding: 10 } }}>
                      <Space direction="vertical" size={4} style={{ width: "100%" }}>
                        <Space size={8}>
                          <ExperimentOutlined />
                          <Text style={{ fontSize: 12 }}>注入延迟</Text>
                          <InputNumber
                            size="small"
                            min={0}
                            max={30000}
                            step={50}
                            value={current.latency}
                            onChange={(value) =>
                              setDraft((prev) => ({
                                ...prev,
                                [item.name]: { ...current, latency: value ?? 0 },
                              }))
                            }
                            addonAfter="ms"
                          />
                        </Space>
                        <Space size={8} style={{ width: "100%" }}>
                          <Text style={{ fontSize: 12, width: 60 }}>失败率</Text>
                          <Slider
                            style={{ width: 200 }}
                            min={0}
                            max={100}
                            value={current.failure}
                            onChange={(value) =>
                              setDraft((prev) => ({
                                ...prev,
                                [item.name]: { ...current, failure: value },
                              }))
                            }
                          />
                          <Text style={{ fontSize: 12 }}>{current.failure}%</Text>
                        </Space>
                        <Space>
                          <Button size="small" onClick={() => setFault(item.name, current.latency, current.failure / 100)}>
                            应用
                          </Button>
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            注入后去业务页面确认降级路径真的走得通
                          </Text>
                        </Space>
                      </Space>
                    </Card>
                  ) : null}

                  {item.stats.last_error ? (
                    <Alert type="error" showIcon message={<Text style={{ fontSize: 12 }}>{item.stats.last_error}</Text>} />
                  ) : null}

                  {item.recent_calls.length ? (
                    <Table
                      size="small"
                      rowKey={(row) => `${row.at}-${row.method}`}
                      dataSource={item.recent_calls}
                      pagination={false}
                      columns={[
                        { title: "方法", dataIndex: "method", render: (value: string) => <Text code style={{ fontSize: 11 }}>{value}</Text> },
                        {
                          title: "结果",
                          dataIndex: "ok",
                          width: 70,
                          render: (value: boolean) => (value ? <Tag color="green">OK</Tag> : <Tag color="red">失败</Tag>),
                        },
                        { title: "耗时", dataIndex: "elapsed_ms", width: 80, render: (value: number) => `${value} ms` },
                      ]}
                    />
                  ) : (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      还没有调用记录。去补货、入库、对账等页面触发一次，这里就会出现实时轨迹。
                    </Text>
                  )}
                </Space>
              </Card>
            </Col>
          );
        })}
      </Row>
    </div>
  );
}
