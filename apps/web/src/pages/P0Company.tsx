import { Button, Card, Col, Row, Space, Statistic, Tag, Typography } from "antd";
import { ArrowRightOutlined, ClusterOutlined } from "@ant-design/icons";
import { api, type Overview } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text, Paragraph } = Typography;

/**
 * 全公司总览。
 *
 * 这一页是为「管理员登录后看不到别的部门在干什么」补的。之前管理员权限是全集，
 * 但菜单里只有仓储口径的「全局概览」——权限给足了，视角没给。八个部门的指标
 * 摆在一屏上，点任意一张进入该部门的工作台，这才叫"看得到"。
 *
 * 数据全部来自 `/workbench/departments`：每个部门三个**该部门自己认的**指标，
 * 而不是把库存金额复制八遍。采购关心在途敞口、客服关心 SLA 逾期、财务关心
 * 持有成本——同一批表，不同的问题。
 */

type DeptMetric = { key: string; label: string; value: number | string; unit: string; tone: string };
type DeptCard = {
  code: string;
  name: string;
  short_name: string;
  color: string;
  description: string;
  roles: string[];
  metrics: DeptMetric[];
  todo: number;
  target: string;
};

const DEPT_COLORS: Record<string, string> = {
  blue: "#1f5fbf",
  cyan: "#13a8a8",
  geekblue: "#2f54eb",
  purple: "#722ed1",
  gold: "#d48806",
  orange: "#d46b08",
  magenta: "#c41d7f",
  default: "#8c8c8c",
};

const TONE_COLORS: Record<string, string> = {
  danger: "#cf1322",
  warn: "#d46b08",
  normal: "#1f2d3d",
};

function formatValue(metric: DeptMetric) {
  if (typeof metric.value !== "number") return metric.value;
  if (metric.unit === "USD") {
    return metric.value.toLocaleString("en-US", { maximumFractionDigits: 0 });
  }
  return metric.value.toLocaleString("en-US");
}

export default function P0Company({ onNavigate }: { onNavigate?: (key: string) => void }) {
  const { data, error, loading, reload } = useAsync(async () => {
    const [departments, overview] = await Promise.all([
      api.get<{ items: DeptCard[]; totals: { dept_count: number; todo: number } }>("/workbench/departments"),
      // 部门卡片之外的全局数字仍取自工作台口径，避免两处各算一套
      api.get<Overview>("/workbench/overview"),
    ]);
    return { departments: departments.data, overview: overview.data };
  }, []);

  if (loading) return <LoadingState tip="正在汇总八个部门…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data) return null;

  const { departments, overview } = data;
  const totalTodo = departments.items.reduce((sum, item) => sum + item.todo, 0);

  return (
    <div>
      <PageTitle
        title="全公司总览"
        desc="八个部门各自的三个关键指标与待办。点任意部门进入它的工作台；部门账号登录后只会看到自己那一张。"
      />

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={6}>
          <KpiCard title="在管部门" value={departments.totals.dept_count} suffix="个" hint="含管理层与系统管理" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="跨部门待办合计"
            value={totalTodo}
            suffix="项"
            hint="各部门口径直接相加，不做去重"
            tone={totalTodo > 20 ? "warn" : "normal"}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="待审批"
            value={overview.pending_approvals}
            suffix="单"
            hint="超 24h 自动过期"
            tone={overview.pending_approvals > 0 ? "warn" : "normal"}
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="库存占用金额"
            value={Number(overview.kpi.stock_value.amount).toLocaleString("en-US", { maximumFractionDigits: 0 })}
            suffix={overview.kpi.stock_value.currency}
            hint="按批次单位成本累加"
          />
        </Col>
      </Row>

      <Row gutter={[12, 12]}>
        {departments.items.map((dept) => {
          const color = DEPT_COLORS[dept.color] || DEPT_COLORS.blue;
          return (
            <Col xs={24} md={12} xl={8} key={dept.code}>
              <Card
                size="small"
                className="dept-card company-card"
                style={{ borderTop: `3px solid ${color}` }}
                title={
                  <Space size={8}>
                    <span className="dept-badge" style={{ background: `${color}14`, color }}>
                      {dept.short_name}
                    </span>
                    <span>{dept.name}</span>
                    <Tag bordered={false} className="mono">
                      {dept.code}
                    </Tag>
                  </Space>
                }
                extra={
                  dept.todo > 0 ? (
                    <Tag color={dept.todo > 5 ? "red" : "orange"} bordered={false}>
                      待办 {dept.todo}
                    </Tag>
                  ) : (
                    <Tag bordered={false}>无待办</Tag>
                  )
                }
              >
                <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 10, minHeight: 36 }}>
                  {dept.description}
                </Paragraph>
                <Row gutter={8}>
                  {dept.metrics.map((metric) => (
                    <Col span={8} key={metric.key}>
                      <Statistic
                        title={<span style={{ fontSize: 11.5 }}>{metric.label}</span>}
                        value={formatValue(metric)}
                        suffix={<span style={{ fontSize: 11, color: "#8c96a3" }}>{metric.unit}</span>}
                        valueStyle={{
                          fontSize: 18,
                          fontWeight: 600,
                          color: TONE_COLORS[metric.tone] || TONE_COLORS.normal,
                        }}
                      />
                    </Col>
                  ))}
                </Row>
                <div className="company-card-foot">
                  <Text type="secondary" style={{ fontSize: 11.5 }}>
                    <ClusterOutlined /> {dept.roles.join(" / ") || "—"}
                  </Text>
                  <Button
                    type="link"
                    size="small"
                    icon={<ArrowRightOutlined />}
                    onClick={() => onNavigate?.(`home/${dept.code}`)}
                  >
                    进入工作台
                  </Button>
                </div>
              </Card>
            </Col>
          );
        })}
      </Row>

      <Card size="small" style={{ marginTop: 12 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          这一页需要 <span className="mono">workbench:cross</span> 权限，只有系统管理员与管理层持有。
          其余角色的首页是本部门工作台——同一个人看到什么，由部门决定，不是由「有没有登录」决定。
        </Text>
      </Card>
    </div>
  );
}
