import { useEffect, useState } from "react";
import { Alert, Card, Col, Row, Space, Table, Tag, Typography, message } from "antd";
import { api, type Overview, type RiskRow } from "../api/client";
import { KpiCard, LevelTag } from "../components/ui";
import { PageTitle } from "../components/AgentOutput";

const { Text } = Typography;

export default function P1Workbench({ onNavigate }: { onNavigate?: (key: string) => void }) {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [risks, setRisks] = useState<RiskRow[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    Promise.all([api.get<Overview>("/workbench/overview"), api.get<{ items: RiskRow[] }>("/replenishment/risks")])
      .then(([overviewRes, riskRes]) => {
        if (!alive) return;
        setOverview(overviewRes.data);
        setRisks(riskRes.data.items);
      })
      .catch((error) => message.error(error.message))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
  }, []);

  const kpi = overview?.kpi;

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
              columns={[
                { title: "级别", dataIndex: "level", width: 100, render: (level: string) => <LevelTag level={level} /> },
                { title: "对象", width: 150, render: (_: unknown, row: any) => `${row.sku} / ${row.warehouse_code}` },
                { title: "说明", dataIndex: "message" },
                {
                  title: "动作",
                  width: 120,
                  render: (_: unknown, row: any) => (
                    <a
                      onClick={() =>
                        onNavigate?.(row.type === "discrepancy" ? "p3" : row.type === "return_pending" ? "p5" : row.type === "aging" ? "p4" : "p2")
                      }
                    >
                      {row.action_hint || "查看"}
                    </a>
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
                <a onClick={() => onNavigate?.("p6")}>去审批</a>
              </div>
              <div>
                <Tag color={overview?.pending_returns ? "orange" : "default"}>待质检 {overview?.pending_returns ?? 0}</Tag>
                <a onClick={() => onNavigate?.("p5")}>去分级</a>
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
