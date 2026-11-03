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
  Tooltip,
  Typography,
} from "antd";
import {
  AlertOutlined,
  ApartmentOutlined,
  AuditOutlined,
  BookOutlined,
  CheckSquareOutlined,
  ClusterOutlined,
  DashboardOutlined,
  ExperimentOutlined,
  HomeOutlined,
  InboxOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  MonitorOutlined,
  OneToOneOutlined,
  QuestionCircleOutlined,
  ReconciliationOutlined,
  RobotOutlined,
  RollbackOutlined,
  SafetyCertificateOutlined,
  SafetyOutlined,
  SearchOutlined,
  ShoppingOutlined,
  TeamOutlined,
  UserOutlined,
  AppstoreOutlined,
  BarChartOutlined,
  CalendarOutlined,
  CarOutlined,
  BranchesOutlined,
  FileDoneOutlined,
  FileTextOutlined,
  GlobalOutlined,
  LineChartOutlined,
  MoneyCollectOutlined,
  PayCircleOutlined,
  PercentageOutlined,
  SwapOutlined,
  WalletOutlined,
} from "@ant-design/icons";
import { api } from "./api/client";
import type { MenuProps } from "antd";
import { AuthProvider, useAuth } from "./auth/AuthProvider";
import AppTabs, { type AppTab } from "./components/AppTabs";
import AssistantDrawer from "./components/AssistantDrawer";
import ErrorBoundary from "./components/ErrorBoundary";
import ForcePassword from "./components/ForcePassword";
import GlobalSearch from "./components/GlobalSearch";
import OnboardingTour, { markTourDone, resetTour, tourDone } from "./components/OnboardingTour";
import PageHelp from "./components/PageHelp";
import TodoCenter from "./components/TodoCenter";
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
import P21AiGovernance from "./pages/P21AiGovernance";
import P9Users from "./pages/P9Users";
import P10Roles from "./pages/P10Roles";
import P11Profile from "./pages/P11Profile";
import P12Purchasing from "./pages/P12Purchasing";
import P13Operations from "./pages/P13Operations";
import P14Service from "./pages/P14Service";
import P15Finance from "./pages/P15Finance";
import P16Logistics from "./pages/P16Logistics";
import P17InboundQc from "./pages/P17InboundQc";
import P18Help from "./pages/P18Help";
import P19Sourcing from "./pages/P19Sourcing";
import P20Orders from "./pages/P20Orders";
import P22Fba from "./pages/P22Fba";
import P23Review from "./pages/P23Review";
import F0Overview from "./pages/finance/F0Overview";
import F1PayPool from "./pages/finance/F1PayPool";
import F2Payments from "./pages/finance/F2Payments";
import F3Receipts from "./pages/finance/F3Receipts";
import F4Ledger from "./pages/finance/F4Ledger";
import F5Settlement from "./pages/finance/F5Settlement";
import F6PeriodClose from "./pages/finance/F6PeriodClose";
import F7Invoices from "./pages/finance/F7Invoices";
import F8Profit from "./pages/finance/F8Profit";
import F9Performance from "./pages/finance/F9Performance";
import F10Expenses from "./pages/finance/F10Expenses";
import F11Receivable from "./pages/finance/F11Receivable";
import F12Shipment from "./pages/finance/F12Shipment";
import F13ChannelOrders from "./pages/finance/F13ChannelOrders";
import F14Tax from "./pages/finance/F14Tax";
import F15Fx from "./pages/finance/F15Fx";
import F16Chain from "./pages/finance/F16Chain";
import F17Fix from "./pages/finance/F17Fix";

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
  | "p21"
  | "p9"
  | "p10"
  | "p11"
  | "p12"
  | "p13"
  | "p14"
  | "p15"
  | "p16"
  | "p17"
  | "p18"
  | "p19"
  | "p20"
  | "p22"
  | "p23"
  | "f0"
  | "f1"
  | "f2"
  | "f3"
  | "f4"
  | "f5"
  | "f6"
  | "f7"
  | "f8"
  | "f9"
  | "f10"
  | "f11"
  | "f12"
  | "f13"
  | "f14"
  | "f15"
  | "f16"
  | "f17";

type Nav = (key: string) => void;

type PageDef = {
  key: PageKey;
  /** 一级模块。同一个 module 的页面会出现在左侧二级菜单里。 */
  module: string;
  /**
   * 二级菜单里的分组标题（可选）。
   *
   * 财务模块有 17 页，平铺下来要滚两屏才看得完，而且"请款池"和"利润报表"
   * 在业务上不是一类东西。分组只影响**显示**，不参与权限判定——
   * 分组不是权限边界，权限边界永远是 permission。
   */
  group?: string;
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
 *
 * 结构上对齐领星那类 ERP 的两级导航：`module` 是一级（顶部横排），
 * 页面是二级（左侧纵列）。一级模块不单独配权限——模块内的页面全被过滤掉时，
 * 模块自然消失，不需要为模块再维护一份权限。
 */
const PAGES: PageDef[] = [
  {
    key: "home",
    module: "我的工作台",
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
    module: "我的工作台",
    label: "全公司总览",
    icon: <ApartmentOutlined />,
    permission: "workbench:cross",
    desc: "八个部门的指标与待办",
    render: (nav) => <P0Company onNavigate={nav} />,
  },
  {
    key: "p1",
    module: "我的工作台",
    label: "全局概览",
    icon: <DashboardOutlined />,
    permission: "workbench:cross",
    desc: "库存、断货、审批的总览",
    render: () => <P1Workbench />,
  },
  {
    key: "p2",
    module: "仓储作业",
    label: "补货与断货",
    icon: <AlertOutlined />,
    permission: "replenishment:read",
    desc: "A1 库存风险",
    render: () => <P2Replenishment />,
  },
  {
    key: "p3",
    module: "仓储作业",
    label: "账实差异",
    icon: <ReconciliationOutlined />,
    permission: "discrepancy:read",
    desc: "A2 差异诊断",
    render: () => <P3Discrepancy />,
  },
  {
    key: "p4",
    module: "仓储作业",
    label: "库龄与处置",
    icon: <InboxOutlined />,
    permission: "aging:read",
    desc: "A3 库龄处置",
    render: () => <P4Aging />,
  },
  {
    key: "p5",
    module: "仓储作业",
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
    module: "仓储作业",
    label: "入库质检",
    icon: <SafetyCertificateOutlined />,
    permission: "inbound:read",
    desc: "八道卡点 / 异常回流",
    render: () => <P17InboundQc />,
  },
  {
    // 审核台排在审批页之前：日常入口是"今天有什么事要处理"，而不是"翻审批历史"。
    // 两页分工：这里管处理过程（认领/倒计时/升级/抽检），P6 管单据结果与回放。
    key: "p23",
    module: "决策与审计",
    label: "审核与决策",
    icon: <CheckSquareOutlined />,
    permission: "review:read",
    desc: "统一待办 / 认领 / 超时升级 / 批量 / 抽检",
    render: () => <P23Review />,
  },
  {
    key: "p6",
    module: "决策与审计",
    label: "审批与审计",
    icon: <AuditOutlined />,
    permission: "approval:read",
    desc: "闸门 / 回放",
    render: () => <P6Audit />,
  },
  {
    key: "p19",
    module: "采购与物流",
    label: "选品与建档",
    icon: <AppstoreOutlined />,
    permission: "purchase:read",
    desc: "选品立项 / 新品建档 / 首笔报价",
    render: () => <P19Sourcing />,
  },
  {
    key: "p12",
    module: "采购与物流",
    label: "采购管理",
    icon: <ShoppingOutlined />,
    permission: "purchase:read",
    desc: "净需求 / 采购单 / 供应商",
    render: () => <P12Purchasing />,
  },
  {
    key: "p20",
    module: "采购与物流",
    label: "订单信息",
    icon: <FileTextOutlined />,
    permission: "purchase:read",
    desc: "订单明细 / 采购计划 / 到货预定",
    render: () => <P20Orders />,
  },
  {
    key: "p16",
    module: "采购与物流",
    label: "在途与入仓",
    icon: <OneToOneOutlined />,
    permission: "logistics:read",
    desc: "在途批次 / ETA / 及时率",
    render: () => <P16Logistics />,
  },
  {
    // FBA 排在「在途与入仓」之后：自有仓的到货看 p16，发到亚马逊的货看这一页。
    // 两者的分界线是"收货方是谁"——收货方是我们还是平台，后续动作完全不同。
    key: "p22",
    module: "采购与物流",
    label: "FBA 货件",
    icon: <GlobalOutlined />,
    permission: "fba:read",
    desc: "海外仓货件 / 平台回执 / 索赔窗口 / FBA 库存",
    render: () => <P22Fba />,
  },
  {
    key: "p13",
    module: "运营与客服",
    label: "促销与页面",
    icon: <ExperimentOutlined />,
    permission: "promotion:read",
    desc: "促销方案 / 页面健康 / 清货",
    render: () => <P13Operations />,
  },
  {
    key: "p14",
    module: "运营与客服",
    label: "客服工单",
    icon: <TeamOutlined />,
    permission: "service:read",
    desc: "工单 / SLA / 客户声音",
    render: () => <P14Service />,
  },
  {
    key: "f0",
    module: "财务与成本",
    group: "总览",
    label: "财务概览",
    icon: <DashboardOutlined />,
    permission: "finance:read",
    desc: "本月赚多少 / 欠多少 / 收多少 / 缺多少票",
    render: (nav) => <F0Overview onNavigate={nav} />,
  },
  {
    key: "f1",
    module: "财务与成本",
    group: "往来管理",
    label: "请款池",
    icon: <AlertOutlined />,
    permission: "finance:read",
    desc: "逾期 / 本周到期 / 观察中 / 草稿",
    render: (nav) => <F1PayPool onNavigate={nav} />,
  },
  {
    key: "f2",
    module: "财务与成本",
    group: "往来管理",
    label: "请款单",
    icon: <FileTextOutlined />,
    permission: "finance:read",
    desc: "全部请款单台账与状态流转",
    render: () => <F2Payments />,
  },
  {
    key: "f3",
    module: "财务与成本",
    group: "往来管理",
    label: "收款单",
    icon: <WalletOutlined />,
    permission: "finance:read",
    desc: "平台回款 / 理赔 / 未匹配",
    render: () => <F3Receipts />,
  },
  {
    key: "f4",
    module: "财务与成本",
    group: "往来管理",
    label: "往来流水",
    icon: <SwapOutlined />,
    permission: "finance:read",
    desc: "逐笔收付与滚动余额",
    render: () => <F4Ledger />,
  },
  {
    key: "f5",
    module: "财务与成本",
    group: "财务结算",
    label: "结算中心",
    icon: <ReconciliationOutlined />,
    permission: "finance:read",
    desc: "平台应结 vs 银行实收",
    render: () => <F5Settlement />,
  },
  {
    key: "f6",
    module: "财务与成本",
    group: "财务结算",
    label: "结账",
    icon: <CalendarOutlined />,
    permission: "finance:read",
    desc: "期间试算与关账校验",
    render: () => <F6PeriodClose />,
  },
  {
    key: "f7",
    module: "财务与成本",
    group: "财务结算",
    label: "广告发票",
    icon: <FileDoneOutlined />,
    permission: "finance:read",
    desc: "发票台账与缺票税额",
    render: () => <F7Invoices />,
  },
  {
    key: "f15",
    module: "财务与成本",
    group: "财务结算",
    label: "汇率折算",
    icon: <SwapOutlined />,
    permission: "finance:read",
    desc: "按日汇率与折算口径",
    render: () => <F15Fx />,
  },
  {
    key: "f16",
    module: "财务与成本",
    group: "全链路溯源",
    label: "货源与资金链路",
    icon: <BranchesOutlined />,
    permission: "finance:read",
    desc: "从哪定的货 / 到哪个海外仓 / 卖了多少 / 回了多少钱",
    render: () => <F16Chain />,
  },
  {
    key: "f17",
    module: "财务与成本",
    group: "数据治理",
    label: "补录与修正",
    icon: <SafetyCertificateOutlined />,
    // 菜单按 read 权限渲染：看得见缺口 ≠ 能改。真正的写操作由页面内的
    // can_fix 与后端的 finance:fix 双重把关，财务分析能看到清单但按钮是灰的。
    permission: "finance:read",
    desc: "漏录的补进来 / 录错的改过来 / 每笔都留改前改后",
    render: () => <F17Fix />,
  },
  {
    key: "f8",
    module: "财务与成本",
    group: "财务报告",
    label: "利润报表",
    icon: <LineChartOutlined />,
    permission: "finance:read",
    desc: "收入 - 成本 - 费用 = 净利",
    render: () => <F8Profit />,
  },
  {
    key: "f9",
    module: "财务与成本",
    group: "财务报告",
    label: "业绩报表",
    icon: <BarChartOutlined />,
    permission: "finance:read",
    desc: "按店铺看订单、客单价、退款率",
    render: () => <F9Performance />,
  },
  {
    key: "f10",
    module: "财务与成本",
    group: "财务报告",
    label: "费用管理",
    icon: <PayCircleOutlined />,
    permission: "finance:read",
    desc: "费用结构 / 归属期 / 明细",
    render: () => <F10Expenses />,
  },
  {
    key: "f11",
    module: "财务与成本",
    group: "财务报告",
    label: "应收报告",
    icon: <MoneyCollectOutlined />,
    permission: "finance:read",
    desc: "平台还欠我多少、欠了多久",
    render: () => <F11Receivable />,
  },
  {
    key: "f12",
    module: "财务与成本",
    group: "财务报告",
    label: "发货结算报告",
    icon: <CarOutlined />,
    permission: "finance:read",
    desc: "按货件看到仓、成本与预计毛利",
    render: () => <F12Shipment />,
  },
  {
    key: "f13",
    module: "财务与成本",
    group: "财务报告",
    label: "多渠道订单管理",
    icon: <AppstoreOutlined />,
    permission: "finance:read",
    desc: "渠道 × 店铺的量、额、费、利",
    render: () => <F13ChannelOrders />,
  },
  {
    key: "f14",
    module: "财务与成本",
    group: "财务报告",
    label: "涉税报表",
    icon: <PercentageOutlined />,
    permission: "finance:read",
    desc: "销项 / 进项 / 缺票影响",
    render: () => <F14Tax />,
  },
  {
    key: "p15",
    module: "财务与成本",
    group: "资产与成本",
    label: "资金与成本",
    icon: <ReconciliationOutlined />,
    permission: "finance:read",
    desc: "估值 / 持有成本 / 敞口",
    render: () => <P15Finance />,
  },
  {
    key: "p9",
    module: "组织与系统",
    label: "账号管理",
    icon: <TeamOutlined />,
    permission: "user:manage",
    desc: "部门、账号、口令",
    render: () => <P9Users />,
  },
  {
    key: "p10",
    module: "组织与系统",
    label: "角色权限",
    icon: <SafetyOutlined />,
    permission: "role:manage",
    desc: "权限矩阵",
    render: () => <P10Roles />,
  },
  {
    key: "p7",
    module: "组织与系统",
    label: "仿真控制台",
    icon: <ExperimentOutlined />,
    permission: "mock:manage",
    desc: "时钟 / 故障 / 场景",
    render: () => <P7Mock />,
  },
  {
    key: "p8",
    module: "组织与系统",
    label: "运行监控",
    icon: <MonitorOutlined />,
    permission: "observability:read",
    desc: "链路 / 指标 / 告警",
    render: () => <P8Observability />,
  },
  {
    key: "p21",
    module: "组织与系统",
    label: "AI 治理",
    icon: <RobotOutlined />,
    permission: "ai:govern",
    desc: "Prompt 版本 / 模型成本 / 评测门禁",
    render: () => <P21AiGovernance />,
  },
  {
    key: "p11",
    module: "组织与系统",
    label: "我的账号",
    icon: <UserOutlined />,
    permission: "profile:view",
    desc: "身份、权限清单、改密",
    render: () => <P11Profile />,
  },
  {
    // 帮助中心放在最后且只要求 profile:view：所有人都有，它不该是需要争取的权限。
    key: "p18",
    module: "组织与系统",
    label: "使用说明",
    icon: <BookOutlined />,
    permission: "profile:view",
    desc: "分模块说明 / 术语 / 常见问题",
    render: (nav) => <P18Help onNavigate={nav} />,
  },
];

const PAGE_BY_KEY = new Map(PAGES.map((item) => [item.key, item]));
const KEYS = PAGES.map((item) => item.key);

/** 一级模块的图标。模块是导航结构不是页面，图标只起视觉锚点作用。 */
const MODULE_ICONS: Record<string, React.ReactNode> = {
  我的工作台: <HomeOutlined />,
  仓储作业: <InboxOutlined />,
  决策与审计: <AuditOutlined />,
  采购与物流: <ShoppingOutlined />,
  运营与客服: <TeamOutlined />,
  财务与成本: <ReconciliationOutlined />,
  组织与系统: <SafetyOutlined />,
};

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

function tabIdOf(route: Route): string {
  return route.dept ? `${route.page}/${route.dept}` : route.page;
}

/** 正在输入框里打字时，单键快捷键（?）不该抢走按键。 */
function isTyping(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  if (!element) return false;
  const tag = element.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || element.isContentEditable;
}

function AppShell() {
  const { profile, ready, has, signOut } = useAuth();
  // 用 App.useApp() 而不是 antd 静态 message：静态版本拿不到 ConfigProvider 的
  // 主题与 locale，而且 React 18 并发渲染下它的队列挂在全局，切换页面时提示会串。
  const { message } = AntApp.useApp();
  const [route, setRouteState] = useState<Route>(routeFromHash);
  const page = route.page;
  const activeTabId = tabIdOf(route);

  const [health, setHealth] = useState<any>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [helpPage, setHelpPage] = useState<string>(page);
  const [tourOpen, setTourOpen] = useState(false);
  const [tabs, setTabs] = useState<AppTab[]>([]);
  const [reloadNonce, setReloadNonce] = useState(0);

  /** 当前账号能看到的页面。菜单、路由、标题、搜索全部从这一个列表推导。 */
  const visiblePages = useMemo(() => PAGES.filter((item) => has(item.permission)), [has]);
  const allowedKeys = useMemo(() => new Set(visiblePages.map((item) => item.key)), [visiblePages]);

  /** 一级模块：按注册顺序去重，只留有可见页面的模块。 */
  const modules = useMemo(() => {
    const seen: { name: string; icon: React.ReactNode; first: PageKey; count: number }[] = [];
    for (const item of visiblePages) {
      const existing = seen.find((group) => group.name === item.module);
      if (existing) existing.count += 1;
      else seen.push({ name: item.module, icon: MODULE_ICONS[item.module], first: item.key, count: 1 });
    }
    return seen;
  }, [visiblePages]);

  const currentModule = PAGE_BY_KEY.get(page)?.module || modules[0]?.name || "";
  const modulePages = useMemo(() => visiblePages.filter((item) => item.module === currentModule), [visiblePages, currentModule]);

  /**
   * 二级菜单：带 group 的页面按分组合并，其余平铺。
   *
   * 分组标题只是视觉分隔，不参与选中态，也不影响权限——权限过滤在 visiblePages
   * 那一步已经做完，这里拿到的都是当前账号能进的页面。分组的另一个好处是
   * 财务 17 页不再是一长串：往来、结算、报告三组各自独立，找不到页面时
   * 只需要在三组里扫一眼，而不是从上滚到下。
   */
  const menuItems = useMemo<MenuProps["items"]>(() => {
    const nodes: NonNullable<MenuProps["items"]> = [];
    const groups: { name: string; items: PageDef[] }[] = [];
    for (const item of modulePages) {
      if (!item.group) {
        nodes.push({ key: item.key, icon: item.icon, label: item.label });
        continue;
      }
      const found = groups.find((group) => group.name === item.group);
      if (found) found.items.push(item);
      else groups.push({ name: item.group, items: [item] });
    }
    for (const group of groups) {
      // 分组内的条目不再显示图标：一个组 4~7 项，每行一个图标只会把菜单撑宽，
      // 也不帮助辨认（几个钱相关的图标长得都差不多）。
      nodes.push({
        type: "group",
        label: group.name,
        children: group.items.map((item) => ({ key: item.key, label: item.label })),
      });
    }
    return nodes;
  }, [modulePages]);

  // 记住每个模块上次停留的页面：来回切模块时回到原处，而不是永远跳第一页。
  const [lastPageByModule, setLastPageByModule] = useState<Record<string, string>>({});
  useEffect(() => {
    setLastPageByModule((prev) => (prev[currentModule] === page ? prev : { ...prev, [currentModule]: page }));
  }, [page, currentModule]);

  const canAccess = useCallback((key: string) => allowedKeys.has(key as PageKey), [allowedKeys]);

  const setPage = useCallback((key: string) => {
    const [pageKey, sub] = key.split("/");
    if (!isPageKey(pageKey)) return;
    const dept = sub ? sub.toUpperCase() : undefined;
    setRouteState({ page: pageKey, dept });
    const hash = dept ? `#${pageKey}/${dept}` : `#${pageKey}`;
    if (window.location.hash !== hash) window.location.hash = hash;
  }, []);

  const openHelp = useCallback((key: string) => {
    setHelpPage(key);
    setHelpOpen(true);
  }, []);

  // 路由 → 页签：从菜单、搜索、AI 助手、外部链接进来的页面都要有对应页签，
  // 否则会出现"内容变了但页签栏没变"的错位。
  useEffect(() => {
    const def = PAGE_BY_KEY.get(page);
    if (!def) return;
    const id = activeTabId;
    setTabs((prev) => {
      if (prev.some((tab) => tab.id === id)) return prev;
      const label = route.dept ? `${def.label} · ${route.dept}` : def.label;
      // 只有「本部门工作台」这一个页签常驻，全关掉之后内容区会空白，用户会以为系统挂了。
      // 注意判定用的是 tab id 而不是 page key：从全公司总览点进来的 `home/WH`
      // 也算 home 页，但它必须能关——否则逛完八个部门会留下八个关不掉的页签。
      return [...prev, { id, label, closable: id !== "home" }];
    });
  }, [page, route.dept, activeTabId]);

  /** 关闭页签后要落到哪个页签：优先右邻，其次左邻。 */
  const closeTab = useCallback(
    (id: string) => {
      const index = tabs.findIndex((tab) => tab.id === id);
      if (index < 0) return;
      const target = tabs[index + 1] || tabs[index - 1];
      const next = tabs.filter((tab) => tab.id !== id);
      setTabs(next);
      if (id === activeTabId && target) setPage(target.id);
    },
    [tabs, activeTabId, setPage],
  );

  const closeOthers = useCallback(
    (id: string) => {
      const keep = tabs.filter((tab) => tab.id === id || !tab.closable);
      setTabs(keep);
      setPage(id);
    },
    [tabs, setPage],
  );

  const closeAll = useCallback(() => {
    const keep = tabs.filter((tab) => !tab.closable);
    setTabs(keep);
    const fallback = keep[keep.length - 1]?.id || visiblePages[0]?.key || "home";
    setPage(fallback);
  }, [tabs, setPage, visiblePages]);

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
  }, [ready, profile, page, canAccess, visiblePages, setPage, message]);

  useEffect(() => {
    const current = PAGE_BY_KEY.get(page);
    document.title = current ? `${current.label} · 智能电商管理平台` : "智能电商管理平台";
  }, [page]);

  // 首次进入自动播一遍引导。放在 profile 就绪之后，否则高亮的目标元素还没渲染出来。
  useEffect(() => {
    if (profile && !tourDone()) setTourOpen(true);
  }, [profile]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const meta = event.ctrlKey || event.metaKey;
      if (meta && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setSearchOpen(true);
      } else if (meta && event.key.toLowerCase() === "j") {
        event.preventDefault();
        setAssistantOpen(true);
      } else if (meta && event.key.toLowerCase() === "b") {
        event.preventDefault();
        setCollapsed((prev) => !prev);
      } else if (event.key === "?" && !isTyping(event.target)) {
        event.preventDefault();
        openHelp(page);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [page, openHelp]);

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
    <Layout className="app-shell">
      <Header className="topbar-v2">
        <div className="topbar-left">
          <Button
            type="text"
            size="small"
            className="topbar-icon-btn topbar-collapse"
            onClick={() => setCollapsed((prev) => !prev)}
            icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
            aria-label={collapsed ? "展开菜单" : "收起菜单"}
          />
          <div className="brand-inline">
            <span className="brand-inline-mark">WH</span>
            <span className="brand-inline-text">智能电商平台</span>
          </div>
          <nav className="module-nav" data-tour="module-nav" aria-label="一级模块">
            {modules.map((group) => (
              <button
                key={group.name}
                type="button"
                className={`module-tab${group.name === currentModule ? " is-active" : ""}`}
                onClick={() => setPage(lastPageByModule[group.name] || group.first)}
                title={`${group.name}（${group.count} 个页面）`}
              >
                <span className="module-tab-icon">{group.icon}</span>
                <span>{group.name}</span>
              </button>
            ))}
          </nav>
        </div>

        <div className="topbar-tools">
          <Button className="topbar-search" onClick={() => setSearchOpen(true)} aria-label="全局搜索">
            <SearchOutlined />
            <span className="topbar-search-text">搜索</span>
            <kbd className="topbar-kbd">Ctrl K</kbd>
          </Button>
          <TodoCenter onNavigate={setPage} />
          <Dropdown
            placement="bottomRight"
            menu={{
              items: [
                {
                  key: "page-help",
                  icon: <QuestionCircleOutlined />,
                  label: `本页说明：${current?.label || ""}`,
                  onClick: () => openHelp(page),
                },
                { key: "center", icon: <BookOutlined />, label: "使用说明中心", onClick: () => setPage("p18") },
                { key: "tour", icon: <RobotOutlined />, label: "重看新手引导", onClick: () => { resetTour(); setTourOpen(true); } },
                { type: "divider" },
                {
                  key: "shortcut",
                  label: <Text type="secondary" style={{ fontSize: 12 }}>Ctrl K 搜索 · Ctrl J 助手 · ? 本页说明</Text>,
                  disabled: true,
                },
              ],
            }}
          >
            <Button
              type="text"
              size="small"
              className="topbar-icon-btn"
              data-tour="page-help"
              icon={<QuestionCircleOutlined style={{ fontSize: 16 }} />}
              aria-label="帮助"
            />
          </Dropdown>
          <Tooltip title="AI 助手（Ctrl J）">
            <Button
              type="text"
              size="small"
              className="topbar-icon-btn topbar-ai"
              data-tour="assistant"
              onClick={() => setAssistantOpen(true)}
              icon={<RobotOutlined style={{ fontSize: 16 }} />}
              aria-label="AI 助手"
            />
          </Tooltip>
          <Dropdown
            menu={{
              items: [
                {
                  key: "profile",
                  icon: <UserOutlined />,
                  label: "我的账号与权限",
                  onClick: () => setPage("p11"),
                },
                { key: "help", icon: <BookOutlined />, label: "使用说明", onClick: () => setPage("p18") },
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
        </div>
      </Header>

      <Layout>
        <Sider
          width={200}
          theme="dark"
          collapsedWidth={0}
          collapsed={collapsed}
          trigger={null}
          className="side-v2"
        >
          <div className="side-head" data-tour="side-menu">
            <div className="side-head-title">{currentModule}</div>
            <div className="side-head-sub">{modulePages.length} 个页面</div>
          </div>
          <Menu
            theme="dark"
            mode="inline"
            aria-label="二级菜单"
            selectedKeys={[page]}
            onClick={(info) => setPage(info.key)}
            items={menuItems}
          />
          <div className="sider-foot">
            <div className="sider-foot-line">
              <ClusterOutlined /> {dept.name} · {profile.role.name}
            </div>
            <div className="sider-foot-line sider-foot-muted">{profile.permissions.length} 项权限 · 菜单按权限渲染</div>
            <div className="sider-foot-line sider-foot-muted">
              {health ? (
                <Space size={6} wrap>
                  {/* 版本号是 26 位的时间戳串，200px 的侧栏放不下，会换行把下面几行顶到重叠。
                      这里只留尾部编号，完整值放 title，需要核对时悬停即可。 */}
                  <Tag
                    bordered={false}
                    color="blue"
                    title={`快照 ${health.snapshot_version || "—"}`}
                    style={{ marginInlineEnd: 0 }}
                  >
                    快照 #{(health.snapshot_version || "").slice(-4) || "—"}
                  </Tag>
                  <Badge
                    status={health.llm_mode === "live" ? "success" : "warning"}
                    text={<span style={{ fontSize: 11 }}>{health.llm_mode === "live" ? "LLM 在线" : "LLM 降级"}</span>}
                  />
                </Space>
              ) : (
                <Tag bordered={false} color={healthError ? "red" : "default"}>
                  {healthError ? "后端断开" : "连接中…"}
                </Tag>
              )}
            </div>
          </div>
        </Sider>

        <Layout>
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
          <div className="workspace-bar">
            <AppTabs
              tabs={tabs}
              active={activeTabId}
              onChange={setPage}
              onClose={closeTab}
              onCloseOthers={closeOthers}
              onCloseAll={closeAll}
              onReload={() => setReloadNonce((prev) => prev + 1)}
            />
            <Space size={8} className="workspace-actions">
              <Button
                size="small"
                type="text"
                icon={<QuestionCircleOutlined />}
                onClick={() => openHelp(page)}
                className="workspace-help"
              >
                本页说明
              </Button>
              <Tag bordered={false} className="workspace-desc" title={current?.desc}>
                {current?.desc}
              </Tag>
            </Space>
          </div>
          <Content className="content">
            <ErrorBoundary key={`${page}-${reloadNonce}`} scope={current?.label || "页面"}>
              {current ? current.render(setPage, route.dept) : <Alert type="warning" message="当前账号没有可访问的页面" />}
            </ErrorBoundary>
          </Content>
        </Layout>
      </Layout>

      <GlobalSearch
        open={searchOpen}
        onClose={() => setSearchOpen(false)}
        onNavigate={setPage}
        onOpenHelp={openHelp}
        pages={visiblePages.map((item) => ({ key: item.key, label: item.label, desc: item.desc, group: item.module }))}
        allowedPages={allowedKeys}
      />
      <AssistantDrawer
        open={assistantOpen}
        onClose={() => setAssistantOpen(false)}
        onNavigate={setPage}
        onOpenPageHelp={openHelp}
        currentPage={page}
        canAccess={canAccess}
      />
      <PageHelp
        pageKey={helpPage}
        open={helpOpen}
        onClose={() => setHelpOpen(false)}
        onNavigate={setPage}
      />
      <OnboardingTour
        open={tourOpen}
        onClose={() => {
          markTourDone();
          setTourOpen(false);
        }}
      />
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
