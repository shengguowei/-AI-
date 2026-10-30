import { useCallback, useEffect, useMemo, useState } from "react";
import { Alert, Badge, Button, Layout, Menu, Select, Space, Tag, Typography, message } from "antd";
import {
  AlertOutlined,
  AuditOutlined,
  DashboardOutlined,
  ExperimentOutlined,
  InboxOutlined,
  MonitorOutlined,
  ReconciliationOutlined,
  RollbackOutlined,
} from "@ant-design/icons";
import { api, currentRole, setRole } from "./api/client";
import ErrorBoundary from "./components/ErrorBoundary";
import P1Workbench from "./pages/P1Workbench";
import P2Replenishment from "./pages/P2Replenishment";
import P3Discrepancy from "./pages/P3Discrepancy";
import P4Aging from "./pages/P4Aging";
import P5Returns from "./pages/P5Returns";
import P6Audit from "./pages/P6Audit";
import P7Mock from "./pages/P7Mock";
import P8Observability from "./pages/P8Observability";

const { Header, Sider, Content } = Layout;
const { Text } = Typography;

type PageKey = "p1" | "p2" | "p3" | "p4" | "p5" | "p6" | "p7" | "p8";

type Nav = (key: string) => void;

const PAGES: { key: PageKey; label: string; icon: React.ReactNode; render: (nav: Nav) => React.ReactNode; desc: string }[] = [
  { key: "p1", label: "P1 工作台", icon: <DashboardOutlined />, render: (nav) => <P1Workbench onNavigate={nav} />, desc: "首屏聚合" },
  { key: "p2", label: "P2 补货与断货", icon: <AlertOutlined />, render: () => <P2Replenishment />, desc: "A1 库存风险" },
  { key: "p3", label: "P3 账实差异", icon: <ReconciliationOutlined />, render: () => <P3Discrepancy />, desc: "A2 差异诊断" },
  { key: "p4", label: "P4 库龄与处置", icon: <InboxOutlined />, render: () => <P4Aging />, desc: "A3 库龄处置" },
  { key: "p5", label: "P5 退货分级", icon: <RollbackOutlined />, render: () => <P5Returns />, desc: "A4 退货定级" },
  { key: "p6", label: "P6 审批与审计", icon: <AuditOutlined />, render: () => <P6Audit />, desc: "闸门 / 回放" },
  { key: "p7", label: "P7 Mock 控制台", icon: <ExperimentOutlined />, render: () => <P7Mock />, desc: "时钟 / 故障 / 场景" },
  { key: "p8", label: "P8 运行监控", icon: <MonitorOutlined />, render: () => <P8Observability />, desc: "链路 / 指标 / 告警" },
];

const KEYS = PAGES.map((item) => item.key);

function isPageKey(value: string): value is PageKey {
  return (KEYS as string[]).includes(value);
}

/** 从 location.hash 读当前页：#p5 → p5。刷新、分享链接、浏览器后退都靠它。 */
function pageFromHash(): PageKey {
  const raw = window.location.hash.replace(/^#\/?/, "").trim();
  return isPageKey(raw) ? raw : "p1";
}

export default function App() {
  const [page, setPageState] = useState<PageKey>(pageFromHash);
  const [role, setRoleState] = useState(currentRole());
  const [health, setHealth] = useState<any>(null);
  const [healthError, setHealthError] = useState<string | null>(null);

  // 切页写回 hash：刷新不丢当前位置，也方便演示时直接把某一屏的链接发出去
  const setPage = useCallback((key: string) => {
    if (!isPageKey(key)) return;
    setPageState(key);
    if (window.location.hash !== `#${key}`) window.location.hash = key;
  }, []);

  useEffect(() => {
    const onHashChange = () => setPageState(pageFromHash());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  useEffect(() => {
    const current_ = PAGES.find((item) => item.key === page);
    document.title = current_ ? `${current_.label} · 仓储 AI Agent` : "仓储 AI Agent 工作台";
  }, [page]);

  const probe = useCallback(() => {
    api
      .get<any>("/health")
      .then((res) => {
        setHealth(res.data);
        setHealthError(null);
      })
      .catch((error) => {
        // 不再用一次性 toast：后端挂了要让用户一直看得见，而不是 3 秒后消失
        setHealth(null);
        setHealthError(error.message || "无法连接后端");
      });
  }, []);

  useEffect(() => {
    probe();
  }, [probe, page, role]);

  const current = useMemo(() => PAGES.find((item) => item.key === page)!, [page]);

  return (
    <Layout style={{ minHeight: "100vh" }}>
      {/* 窄屏自动折叠：210px 固定侧栏在 768px 以下会把内容压成一条缝 */}
      <Sider width={210} theme="dark" breakpoint="lg" collapsedWidth={0}>
        <div className="brand">
          <div className="brand-title">仓储 AI Agent</div>
          <div className="brand-sub">WH-CORE MVP</div>
        </div>
        <Menu
          theme="dark"
          mode="inline"
          aria-label="页面导航"
          selectedKeys={[page]}
          onClick={(info) => setPage(info.key)}
          items={PAGES.map((item) => ({ key: item.key, icon: item.icon, label: item.label }))}
        />
      </Sider>
      <Layout>
        <Header className="topbar">
          <Space size={10} wrap>
            <Text strong>{current.label}</Text>
            <Text type="secondary">{current.desc}</Text>
          </Space>
          <Space size={10} wrap>
            {health ? (
              <>
                <Tag color={health.snapshot_version ? "blue" : "default"}>快照 {health.snapshot_version || "—"}</Tag>
                <Tag color={health.auth_mode === "token" ? "green" : "orange"}>
                  {health.auth_mode === "token" ? "鉴权 token" : "鉴权 dev"}
                </Tag>
                <Tag color={health.mock_mode === "mock" ? "geekblue" : "green"}>数据源 {health.mock_mode}</Tag>
                <Badge
                  status={health.llm_mode === "live" ? "success" : "warning"}
                  text={health.llm_mode === "live" ? "LLM 在线" : "LLM 降级"}
                />
              </>
            ) : (
              <Tag color={healthError ? "red" : "default"}>{healthError ? "后端断开" : "连接中…"}</Tag>
            )}
            <Select
              size="small"
              value={role}
              style={{ width: 118 }}
              aria-label="当前角色"
              onChange={(value) => {
                setRole(value);
                setRoleState(value);
                message.success(`已切换为 ${value}`);
              }}
              options={[
                { value: "viewer", label: "viewer 只读" },
                { value: "operator", label: "operator 操作" },
                { value: "approver", label: "approver 审批" },
                { value: "admin", label: "admin 管理" },
              ]}
            />
          </Space>
        </Header>
        {healthError ? (
          <Alert
            banner
            type="error"
            showIcon
            message={`后端不可达：${healthError}`}
            action={
              <Button size="small" onClick={probe}>
                重新探测
              </Button>
            }
          />
        ) : null}
        <Content className="content">
          <ErrorBoundary key={page} scope={current.label}>
            {current.render((key) => setPage(key as PageKey))}
          </ErrorBoundary>
        </Content>
      </Layout>
    </Layout>
  );
}
