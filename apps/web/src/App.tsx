import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  App as AntApp,
  Avatar,
  Badge,
  Button,
  Dropdown,
  Layout,
  Menu,
  Space,
  Spin,
  Tag,
  Typography,
} from "antd";
import {
  AlertOutlined,
  ApartmentOutlined,
  AuditOutlined,
  ClusterOutlined,
  DashboardOutlined,
  ExperimentOutlined,
  HomeOutlined,
  InboxOutlined,
  LogoutOutlined,
  MonitorOutlined,
  OneToOneOutlined,
  ReconciliationOutlined,
  RollbackOutlined,
  SafetyCertificateOutlined,
  SafetyOutlined,
  ShoppingOutlined,
  TeamOutlined,
  UserOutlined,
} from "@ant-design/icons";
import { api } from "./api/client";
import { AuthProvider, useAuth } from "./auth/AuthProvider";
import ErrorBoundary from "./components/ErrorBoundary";
import ForcePassword from "./components/ForcePassword";
import Login from "./pages/Login";
import P0Company from "./pages/P0Company";
import DeptWorkbench from "./pages/DeptWorkbench";
import P1Workbench from "./pages/P1Workbench";
import P2Replenishment from "./pages/P2Replenishment";
import P3Discrepancy from "./pages/P3Discrepancy";
import P4Aging from "./pages/P4Aging";
import P5Returns from "./pages/P5Returns";
import P6Audit from "./pages/P6Audit";
import P7Mock from "./pages/P7Mock";
import P8Observability from "./pages/P8Observability";
import P9Users from "./pages/P9Users";
import P10Roles from "./pages/P10Roles";
import P11Profile from "./pages/P11Profile";
import P12Purchasing from "./pages/P12Purchasing";
import P13Operations from "./pages/P13Operations";
import P14Service from "./pages/P14Service";
import P15Finance from "./pages/P15Finance";
import P16Logistics from "./pages/P16Logistics";
import P17InboundQc from "./pages/P17InboundQc";

const { Header, Sider, Content } = Layout;
const { Text } = Typography;

type PageKey =
  | "home"
  | "p0"
  | "p1"
  | "p2"
  | "p3"
  | "p4"
  | "p5"
  | "p6"
  | "p7"
  | "p8"
  | "p9"
  | "p10"
  | "p11"
  | "p12"
  | "p13"
  | "p14"
  | "p15"
  | "p16"
  | "p17";

type Nav = (key: string) => void;

type PageDef = {
  key: PageKey;
  /** 菜单分组。同一组的项会被 antd 渲染成带标题的一段。 */
  group: string;
  label: string;
  icon: React.ReactNode;
  /** 进入该页所需的权限点。这是菜单可见性的唯一依据，不写任何角色名。 */
  permission: string;
  desc: string;
  render: (nav: Nav, deptCode?: string) => React.ReactNode;
};

/**
 * 页面注册表。
 *
 * 关键约束：**这里的 permission 必须与 tests/test_auth.py 的 MENU_PERMISSION 一致**。
 * 不一致的后果是"菜单能点开但接口 403"，或者更糟——"接口能访问但菜单看不到"，
 * 后者在前端表现为功能凭空消失，排查起来非常费劲。
 */
const PAGES: PageDef[] = [
  {
    key: "home",
    group: "我的工作台",
    label: "部门工作台",
    icon: <HomeOutlined />,
    permission: "workbench:view",
    desc: "本部门今日待办与指标",
    // 第二个参数只在管理员/管理层（workbench:cross）从全公司总览点进来时才有值，
    // 用来"以该部门视角"渲染同一套指标。
    render: (nav, deptCode) => <DeptWorkbench onNavigate={nav} deptCode={deptCode} />,
  },
  {
    key: "p0",
    group: "我的工作台",
    label: "全公司总览",
    icon: <ApartmentOutlined />,
    permission: "workbench:cross",
    desc: "八个部门的指标与待办",
    render: (nav) => <P0Company onNavigate={nav} />,
  },
  {
    key: "p1",
    group: "我的工作台",
    label: "全局概览",
    icon: <DashboardOutlined />,
    // 原来是 workbench:view，等于所有部门都能看到全公司库存金额与断货清单。
    // 部门工作台已经回答了"我该看什么"，这一页是给管理员/管理层的仓储纵深视图。
    permission: "workbench:cross",
    desc: "库存、断货、审批的总览",
    render: (nav) => <P1Workbench onNavigate={nav} />,
  },
  {
    key: "p2",
    group: "仓储作业",
    label: "补货与断货",
    icon: <AlertOutlined />,
    permission: "replenishment:read",
    desc: "A1 库存风险",
    render: () => <P2Replenishment />,
  },
  {
    key: "p3",
    group: "仓储作业",
    label: "账实差异",
    icon: <ReconciliationOutlined />,
    permission: "discrepancy:read",
    desc: "A2 差异诊断",
    render: () => <P3Discrepancy />,
  },
  {
    key: "p4",
    group: "仓储作业",
    label: "库龄与处置",
    icon: <InboxOutlined />,
    permission: "aging:read",
    desc: "A3 库龄处置",
    render: () => <P4Aging />,
  },
  {
    key: "p5",
    group: "仓储作业",
    label: "退货分级",
    icon: <RollbackOutlined />,
    permission: "returns:read",
    desc: "A4 退货定级",
    render: () => <P5Returns />,
  },
  {
    // 卡点排在仓储作业首页之后：它是这批货"能不能算库存"的前置条件，
    // 排在补货后面会让人以为补货建议已经把在检的货算进去了。
    key: "p17",
    group: "仓储作业",
    label: "入库质检",
    icon: <SafetyCertificateOutlined />,
    permission: "inbound:read",
    desc: "八道卡点 / 异常回流",
    render: () => <P17InboundQc />,
  },
  {
    key: "p6",
    group: "决策与审计",
    label: "审批与审计",
    icon: <AuditOutlined />,
    permission: "approval:read",
    desc: "闸门 / 回放",
    render: () => <P6Audit />,
  },
  {
    key: "p12",
    group: "采购与物流",
    label: "采购管理",
    icon: <ShoppingOutlined />,
    permission: "purchase:read",
    desc: "净需求 / 采购单 / 供应商",
    render: () => <P12Purchasing />,
  },
  {
    key: "p16",
    group: "采购与物流",
    label: "在途与入仓",
    icon: <OneToOneOutlined />,
    permission: "logistics:read",
    desc: "在途批次 / ETA / 及时率",
    render: () => <P16Logistics />,
  },
  {
    key: "p13",
    group: "运营与客服",
    label: "促销与页面",
    icon: <ExperimentOutlined />,
    permission: "promotion:read",
    desc: "促销方案 / 页面健康 / 清货",
    render: () => <P13Operations />,
  },
  {
    key: "p14",
    group: "运营与客服",
    label: "客服工单",
    icon: <TeamOutlined />,
    permission: "service:read",
    desc: "工单 / SLA / 客户声音",
    render: () => <P14Service />,
  },
  {
    key: "p15",
    group: "财务与成本",
    label: "资金与成本",
    icon: <ReconciliationOutlined />,
    permission: "finance:read",
    desc: "估值 / 持有成本 / 敞口",
    render: () => <P15Finance />,
  },
  {
    key: "p9",
    group: "组织与系统",
    label: "账号管理",
    icon: <TeamOutlined />,
    permission: "user:manage",
    desc: "部门、账号、口令",
    render: () => <P9Users />,
  },
  {
    key: "p10",
    group: "组织与系统",
    label: "角色权限",
    icon: <SafetyOutlined />,
    permission: "role:manage",
    desc: "权限矩阵",
    render: () => <P10Roles />,
  },
  {
    key: "p7",
    group: "组织与系统",
    label: "仿真控制台",
    icon: <ExperimentOutlined />,
    permission: "mock:manage",
    desc: "时钟 / 故障 / 场景",
    render: () => <P7Mock />,
  },
  {
    key: "p8",
    group: "组织与系统",
    label: "运行监控",
    icon: <MonitorOutlined />,
    permission: "observability:read",
    desc: "链路 / 指标 / 告警",
    render: () => <P8Observability />,
  },
  {
    key: "p11",
    group: "组织与系统",
    label: "我的账号",
    icon: <UserOutlined />,
    permission: "profile:view",
    desc: "身份、权限清单、改密",
    render: () => <P11Profile />,
  },
];

const PAGE_BY_KEY = new Map(PAGES.map((item) => [item.key, item]));
const KEYS = PAGES.map((item) => item.key);

/** 一级分组的图标。分组是导航结构不是页面，图标只起视觉锚点作用。 */
const GROUP_ICONS: Record<string, React.ReactNode> = {
  我的工作台: <HomeOutlined />,
  仓储作业: <InboxOutlined />,
  决策与审计: <AuditOutlined />,
  采购与物流: <ShoppingOutlined />,
  运营与客服: <TeamOutlined />,
  财务与成本: <ReconciliationOutlined />,
  组织与系统: <SafetyOutlined />,
};

const groupKeyOf = (group: string) => `group:${group}`;

function groupOfPage(key: PageKey): string {
  const group = PAGE_BY_KEY.get(key)?.group;
  return group ? groupKeyOf(group) : "";
}

function isPageKey(value: string): value is PageKey {
  return (KEYS as string[]).includes(value);
}

/** 从 location.hash 读当前页：#p5 → p5。刷新、分享链接、浏览器后退都靠它。
 *
 *  注意正则必须连同 `#` 一起去掉：只去掉可选的 `/` 会让 `#p5` 变成 `#p5`，
 *  匹配不上任何 key 而静默回落到首页——表现为"点菜单没反应"，是最难查的一类。
 *
 *  另外支持 `#home/PUR` 这种二级路由：管理员从全公司总览点「进入工作台」时，
 *  需要在不换页面的前提下切换部门视角。把部门编码放在 hash 里而不是塞进
 *  组件 state，是为了刷新后仍停在同一部门的视角上。
 */
type Route = { page: PageKey; dept?: string };

function routeFromHash(): Route {
  const raw = window.location.hash.replace(/^#\/?/, "").trim();
  const [key, sub] = raw.split("/");
  if (isPageKey(key)) return { page: key, dept: sub ? sub.toUpperCase() : undefined };
  return { page: "home" };
}

function AppShell() {
  const { profile, ready, has, signOut } = useAuth();
  // 用 App.useApp() 而不是 antd 静态 message：静态版本拿不到 ConfigProvider 的
  // 主题与 locale，而且 React 18 并发渲染下它的队列挂在全局，切换页面时提示会串。
  const { message } = AntApp.useApp();
  const [route, setRouteState] = useState<Route>(routeFromHash);
  const page = route.page;
  const [health, setHealth] = useState<any>(null);
  const [healthError, setHealthError] = useState<string | null>(null);

  /** 当前账号能看到的页面。菜单、路由、标题全部从这一个列表推导。 */
  const visiblePages = useMemo(() => PAGES.filter((item) => has(item.permission)), [has]);

  // 分级菜单：一级 = 模块分组（可折叠），二级 = 组内页面。
  // 组本身不配权限点——组内页面全部被权限过滤掉时组自然消失，
  // "财务角色看不到仓储组"就是这句话的直接结果，不需要为组再写一份权限。
  const menuItems = useMemo(() => {
    const groups = Array.from(new Set(visiblePages.map((item) => item.group)));
    return groups.map((group) => ({
      key: `group:${group}`,
      icon: GROUP_ICONS[group],
      label: group,
      children: visiblePages
        .filter((item) => item.group === group)
        .map((item) => ({ key: item.key, icon: item.icon, label: item.label })),
    }));
  }, [visiblePages]);

  // 当前页所在分组自动展开；手动收起的分组保持收起，不跟页面切换抢状态。
  const [openGroups, setOpenGroups] = useState<string[]>(() => [groupOfPage(route.page)]);
  useEffect(() => {
    const target = groupOfPage(page);
    setOpenGroups((prev) => (prev.includes(target) ? prev : [...prev, target]));
  }, [page]);

  const canAccess = useCallback((key: PageKey) => visiblePages.some((item) => item.key === key), [visiblePages]);

  const setPage = useCallback((key: string) => {
    const [pageKey, sub] = key.split("/");
    if (!isPageKey(pageKey)) return;
    const dept = sub ? sub.toUpperCase() : undefined;
    setRouteState({ page: pageKey, dept });
    const hash = dept ? `#${pageKey}/${dept}` : `#${pageKey}`;
    if (window.location.hash !== hash) window.location.hash = hash;
  }, []);

  useEffect(() => {
    const onHashChange = () => setRouteState(routeFromHash());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  // 无权限的地址（例如客服收到别人发来的 #p10 链接）回落到工作台，
  // 而不是渲染一个空白页让人以为系统坏了。
  useEffect(() => {
    if (!ready || !profile) return;
    if (!canAccess(page)) {
      const fallback = visiblePages[0]?.key || "home";
      if (page !== fallback) {
        message.info("当前账号没有该页面的权限，已返回工作台");
        setPage(fallback);
      }
    }
  }, [ready, profile, page, canAccess, visiblePages, setPage]);

  useEffect(() => {
    const current = PAGE_BY_KEY.get(page);
    document.title = current ? `${current.label} · 智能电商管理平台` : "智能电商管理平台";
  }, [page]);

  const probe = useCallback(() => {
    api
      .get<any>("/health")
      .then((res) => {
        setHealth(res.data);
        setHealthError(null);
      })
      .catch((error) => {
        setHealth(null);
        setHealthError(error.message || "无法连接后端");
      });
  }, []);

  useEffect(() => {
    if (profile) probe();
  }, [probe, page, profile]);

  // 首帧身份校验：既不能先渲染登录页（已登录用户会看到闪一下），
  // 也不能先渲染主界面（未登录用户会看到菜单再被打回）。
  if (!ready) {
    return (
      <div className="app-boot">
        <Spin size="large" />
        <Text type="secondary">正在校验登录状态…</Text>
      </div>
    );
  }

  if (!profile) return <Login />;

  // 管理员重置出来的初始口令是公开的，不强制改掉就等于全公司长期共用一个口令。
  // 这个弹窗不可关闭，改完会直接登出重新登录。
  if (profile.must_change_password) {
    return (
      <>
        <div className="app-boot">
          <Text type="secondary">首次登录，需要先修改口令</Text>
        </div>
        <ForcePassword />
      </>
    );
  }

  const current = PAGE_BY_KEY.get(page) || visiblePages[0];
  const dept = profile.dept;

  return (
    <Layout style={{ minHeight: "100vh" }}>
      <Sider width={216} theme="dark" breakpoint="lg" collapsedWidth={0}>
        <div className="brand">
          <div className="brand-title">智能电商平台</div>
          <div className="brand-sub">
            {dept.short_name} · {profile.role.name}
          </div>
        </div>
        <Menu
          theme="dark"
          mode="inline"
          aria-label="页面导航"
          selectedKeys={[page]}
          openKeys={openGroups}
          onOpenChange={(keys) => setOpenGroups(keys as string[])}
          onClick={(info) => setPage(info.key)}
          items={menuItems}
        />
        <div className="sider-foot">
          <div className="sider-foot-line">
            <ClusterOutlined /> {dept.name}
          </div>
          <div className="sider-foot-line sider-foot-muted">
            {profile.permissions.length} 项权限 · 菜单按权限分级展示
          </div>
        </div>
      </Sider>
      <Layout>
        <Header className="topbar">
          <Space size={10} wrap>
            <Text strong>{current?.label}</Text>
            <Text type="secondary">{current?.desc}</Text>
          </Space>
          <Space size={10} wrap>
            {health ? (
              <>
                <Tag color={health.snapshot_version ? "blue" : "default"}>快照 {health.snapshot_version || "—"}</Tag>
                <Tag color={health.auth_mode === "jwt" ? "green" : "orange"}>
                  {health.auth_mode === "jwt" ? "令牌登录" : `${health.auth_mode} 鉴权`}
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
            <Dropdown
              menu={{
                items: [
                  {
                    key: "profile",
                    icon: <UserOutlined />,
                    label: "我的账号与权限",
                    onClick: () => setPage("p11"),
                  },
                  { type: "divider" },
                  {
                    key: "logout",
                    icon: <LogoutOutlined />,
                    danger: true,
                    label: "退出登录",
                    onClick: () => signOut(),
                  },
                ],
              }}
              placement="bottomRight"
            >
              <Button type="text" size="small" className="user-chip">
                <Space size={6}>
                  <Avatar size={22} style={{ backgroundColor: "#1f5fbf", fontSize: 12 }}>
                    {profile.display_name.slice(0, 1)}
                  </Avatar>
                  <span>{profile.display_name}</span>
                  <Tag bordered={false} className="user-chip-dept">
                    {dept.short_name}
                  </Tag>
                </Space>
              </Button>
            </Dropdown>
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
          <ErrorBoundary key={page} scope={current?.label || "页面"}>
            {current ? current.render(setPage, route.dept) : <Alert type="warning" message="当前账号没有可访问的页面" />}
          </ErrorBoundary>
        </Content>
      </Layout>
    </Layout>
  );
}

export default function App() {
  return (
    <AuthProvider>
      <AppShell />
    </AuthProvider>
  );
}
