import { useCallback } from "react";
import { Alert, Button, Card, Col, Row, Space, Table, Tag, Typography } from "antd";
import { api, type Overview, type RiskRow } from "../api/client";
import { KpiCard, LevelTag } from "../components/ui";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, EmptyState, LoadingState } from "../components/StateViews";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

type WorkbenchData = { overview: Overview; risks: RiskRow[] };

export default function P1Workbench({ onNavigate }: { onNavigate?: (key: string) => void }) {
  const load = useCallback(
    () =>
      Promise.all([api.get<Overview>("/workbench/overview"), api.get<{ items: RiskRow[] }>("/replenishment/risks")]).then(
        ([overviewRes, riskRes]) => ({ overview: overviewRes.data, risks: riskRes.data.items }) as WorkbenchData,
      ),
    [],
  );

  const { data, error, loading, reload } = useAsync<WorkbenchData>(load, []);
  const overview = data?.overview;
  const risks = data?.risks || [];

  const kpi = overview?.kpi;
  const traceId = (() => {
    try {
      return localStorage.getItem("wh.last_trace");
    } catch {
      return null;
    }
  })();

  // 首屏挂了就整屏报错并给重试；绝不能让 KPI 显示成「—」冒充「今天没数据」
  if (error) {
    return (
      <div>
        <PageTitle title="P1 工作台" desc="首屏聚合：断货、待审批、账实准确度。" />
        <ErrorState error={error} onRetry={reload} traceId={traceId} />
        <Text type="secondary" style={{ fontSize: 12 }}>
          首屏数据来自后端聚合接口；连不上时不要相信页面上的任何数字。
        </Text>
      </div>
    );
  }

  if (loading) {
    return (
      <div>
        <PageTitle title="P1 工作台" desc="首屏聚合：断货、待审批、账实准确度。" />
        <LoadingState rows={6} tip="正在加载首屏聚合数据（KPI + 风险清单 + 断货推演）…" />
      </div>
    );
  }

  return (
    <div>
      <PageTitle
        title="P1 工作台"
        desc="首屏只回答一件事：现在有没有要断货的、有没有待审批的、库存账还准不准。所有数字来自当前快照。"
      />

      {overview?.degraded ? (
        <Alert
          style={{ marginBottom: 12 }}
          type="warning"
          showIcon
          message="当前为降级运行：未配置 LLM，解释文字由规则模板生成，数值与方案不受影响"
        />
      ) : null}

      <Row gutter={[12, 12]}>
        <Col xs={12} md={6}>
          <KpiCard title="在库 SKU" value={kpi?.sku_in_stock ?? "—"} suffix="个" hint="当前快照有库存的 SKU 数" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="库存金额"
            value={kpi ? Number(kpi.stock_value.amount).toLocaleString("en-US") : "—"}
            suffix={kpi?.stock_value.currency || "USD"}
            hint="按批次在库量 × 单价"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="超 90 天占比"
            value={kpi ? `${(kpi.age_over_90_ratio * 100).toFixed(1)}%` : "—"}
            tone={kpi && kpi.age_over_90_ratio > 0.3 ? "warn" : "normal"}
            hint="库龄按首次入库日计算"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="库存可信度"
            value={kpi ? kpi.inventory_trust_score.toFixed(2) : "—"}
            tone={kpi && kpi.inventory_trust_score < 0.8 ? "danger" : "normal"}
            hint="有未闭环差异会扣分"
          />
        </Col>
      </Row>

      <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
        <Col xs={24} lg={15}>
          <Card size="small" title="风险清单（按严重度排序）" styles={{ body: { padding: 0 } }}>
            <Table
              size="small"
              rowKey={(row) => `${row.sku}-${row.warehouse_code}-${row.type}`}
              loading={loading}
              dataSource={overview?.risks || []}
              pagination={false}
              locale={{
                emptyText: (
                  <EmptyState
                    title="当前快照没有需要处理的风险"
                    hint="想验证告警链路，可到 P7 注入故障或推进时间后重跑。"
                  />
                ),
              }}
              columns={[
                { title: "级别", dataIndex: "level", width: 100, render: (level: string) => <LevelTag level={level} /> },
                { title: "对象", width: 150, render: (_: unknown, row: any) => `${row.sku} / ${row.warehouse_code}` },
                { title: "说明", dataIndex: "message" },
                {
                  title: "动作",
                  width: 120,
                  render: (_: unknown, row: any) => (
                    <Button
                      type="link"
                      size="small"
                      style={{ padding: 0, height: "auto" }}
                      onClick={() =>
                        onNavigate?.(row.type === "discrepancy" ? "p3" : row.type === "return_pending" ? "p5" : row.type === "aging" ? "p4" : "p2")
                      }
                    >
                      {row.action_hint || "查看"}
                    </Button>
                  ),
                },
              ]}
            />
          </Card>
        </Col>
        <Col xs={24} lg={9}>
          <Card size="small" title="断货推演（可直接进 A1）" styles={{ body: { padding: 0 } }}>
            <Table
              size="small"
              rowKey={(row) => `${row.sku}-${row.warehouse_code}`}
              loading={loading}
              dataSource={risks}
              pagination={false}
              locale={{
                emptyText: <EmptyState title="没有覆盖不足的 SKU" hint="默认按 60 天窗口推演，无缺口即不列出。" />,
              }}
              columns={[
                { title: "级别", dataIndex: "level", width: 92, render: (level: string) => <LevelTag level={level} /> },
                { title: "SKU", dataIndex: "sku" },
                {
                  title: "覆盖",
                  dataIndex: "coverage_days",
                  width: 86,
                  render: (value: number) => <Text strong>{value} 天</Text>,
                },
                { title: "缺口日", dataIndex: "gap_date", width: 110, render: (value: string) => value || "—" },
              ]}
            />
          </Card>
          <Card size="small" title="待办" style={{ marginTop: 12 }}>
            <Space direction="vertical" size={10}>
              <div>
                <Tag color={overview?.pending_approvals ? "orange" : "default"}>待审批 {overview?.pending_approvals ?? 0}</Tag>
                <Button type="link" size="small" style={{ padding: 0, height: "auto" }} onClick={() => onNavigate?.("p6")}>
                  去审批
                </Button>
              </div>
              <div>
                <Tag color={overview?.pending_returns ? "orange" : "default"}>待质检 {overview?.pending_returns ?? 0}</Tag>
                <Button type="link" size="small" style={{ padding: 0, height: "auto" }} onClick={() => onNavigate?.("p5")}>
                  去分级
                </Button>
              </div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                快照时间 {overview?.as_of?.replace("T", " ").slice(0, 19) || "—"}
              </Text>
            </Space>
          </Card>
        </Col>
      </Row>
    </div>
  );
}
