import { Suspense, lazy, useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  App as AntApp,
  Avatar,
  Badge,
  Button,
  Dropdown,
  Layout,
  Menu,
  Skeleton,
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
  ShopOutlined,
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
  FolderOpenOutlined,
  GlobalOutlined,
  ImportOutlined,
  LineChartOutlined,
  MoneyCollectOutlined,
  PayCircleOutlined,
  PercentageOutlined,
  ReadOutlined,
  SwapOutlined,
  SyncOutlined,
  ApiOutlined,
  DeploymentUnitOutlined,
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
import StoreSwitcher from "./components/StoreSwitcher";
import { StoreScopeProvider, useStoreScope } from "./scope/StoreScope";
import OnboardingTour, { markTourDone, resetTour, tourDone } from "./components/OnboardingTour";
import PageHelp from "./components/PageHelp";
import { AppearanceButton } from "./components/AppearanceDrawer";
import TodoCenter from "./components/TodoCenter";
import Login from "./pages/Login";
const P0Company = lazy(() => import("./pages/P0Company"));
const DeptWorkbench = lazy(() => import("./pages/DeptWorkbench"));
const P1Workbench = lazy(() => import("./pages/P1Workbench"));
const P2Replenishment = lazy(() => import("./pages/P2Replenishment"));
const P3Discrepancy = lazy(() => import("./pages/P3Discrepancy"));
const P4Aging = lazy(() => import("./pages/P4Aging"));
const P5Returns = lazy(() => import("./pages/P5Returns"));
const P6Audit = lazy(() => import("./pages/P6Audit"));
const P7Mock = lazy(() => import("./pages/P7Mock"));
const P8Observability = lazy(() => import("./pages/P8Observability"));
const P21AiGovernance = lazy(() => import("./pages/P21AiGovernance"));
const P9Users = lazy(() => import("./pages/P9Users"));
const P10Roles = lazy(() => import("./pages/P10Roles"));
const P11Profile = lazy(() => import("./pages/P11Profile"));
const P12Purchasing = lazy(() => import("./pages/P12Purchasing"));
const P13Operations = lazy(() => import("./pages/P13Operations"));
const P14Service = lazy(() => import("./pages/P14Service"));
const P15Finance = lazy(() => import("./pages/P15Finance"));
const P16Logistics = lazy(() => import("./pages/P16Logistics"));
const P17InboundQc = lazy(() => import("./pages/P17InboundQc"));
const P18Help = lazy(() => import("./pages/P18Help"));
const P19Sourcing = lazy(() => import("./pages/P19Sourcing"));
const P20Orders = lazy(() => import("./pages/P20Orders"));
const P22Fba = lazy(() => import("./pages/P22Fba"));
const P23Review = lazy(() => import("./pages/P23Review"));
const P24Catalog = lazy(() => import("./pages/P24Catalog"));
const P25Price = lazy(() => import("./pages/P25Price"));
const P26Orders = lazy(() => import("./pages/P26Orders"));
const P27Shipment = lazy(() => import("./pages/P27Shipment"));
const P28Stockout = lazy(() => import("./pages/P28Stockout"));
const P29Nfe = lazy(() => import("./pages/P29Nfe"));
const P30OpsCenter = lazy(() => import("./pages/P30OpsCenter"));
const P37Files = lazy(() => import("./pages/P37Files"));
const P38DataImport = lazy(() => import("./pages/P38DataImport"));
const P39Integrations = lazy(() => import("./pages/P39Integrations"));
const P40AiClosure = lazy(() => import("./pages/P40AiClosure"));
const P41StockOps = lazy(() => import("./pages/P41StockOps"));
const P42AiMonitor = lazy(() => import("./pages/P42AiMonitor"));
const P43Stores = lazy(() => import("./pages/P43Stores"));
const P44Knowledge = lazy(() => import("./pages/knowledge/KnowledgePage"));
const P45CompetitorBoard = lazy(() => import("./pages/P45CompetitorBoard"));
const F0Overview = lazy(() => import("./pages/finance/F0Overview"));
const F1PayPool = lazy(() => import("./pages/finance/F1PayPool"));
const F2Payments = lazy(() => import("./pages/finance/F2Payments"));
const F3Receipts = lazy(() => import("./pages/finance/F3Receipts"));
const F4Ledger = lazy(() => import("./pages/finance/F4Ledger"));
const F5Settlement = lazy(() => import("./pages/finance/F5Settlement"));
const F6PeriodClose = lazy(() => import("./pages/finance/F6PeriodClose"));
const F7Invoices = lazy(() => import("./pages/finance/F7Invoices"));
const F8Profit = lazy(() => import("./pages/finance/F8Profit"));
const F9Performance = lazy(() => import("./pages/finance/F9Performance"));
const F10Expenses = lazy(() => import("./pages/finance/F10Expenses"));
const F11Receivable = lazy(() => import("./pages/finance/F11Receivable"));
const F12Shipment = lazy(() => import("./pages/finance/F12Shipment"));
const F13ChannelOrders = lazy(() => import("./pages/finance/F13ChannelOrders"));
const F14Tax = lazy(() => import("./pages/finance/F14Tax"));
const F15Fx = lazy(() => import("./pages/finance/F15Fx"));
const F16Chain = lazy(() => import("./pages/finance/F16Chain"));
const F17Fix = lazy(() => import("./pages/finance/F17Fix"));

const { Header, Sider, Content } = Layout;
const { Text } = Typography;

/**
 * 页面懒加载占位。
 *
 * 用骨架而不是 Spin：切页时 Spin 是个小圆环浮在空白里，内容一到位整页高度
 * 突然撑开，看起来像"闪了一下"。骨架先把大致高度占住，眼睛就不会被拽动。
 */
function PageSkeleton() {
  return (
    <div aria-busy="true" aria-label="页面加载中" style={{ paddingTop: 4 }}>
      <Skeleton active title={{ width: 220 }} paragraph={{ rows: 1, width: ["55%"] }} />
      <Skeleton active title={false} paragraph={{ rows: 7 }} style={{ marginTop: 24 }} />
    </div>
  );
}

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
  | "p24"
  | "p25"
  | "p26"
  | "p27"
  | "p28"
  | "p29"
  | "p30"
  | "p31"
  | "p32"
  | "p33"
  | "p34"
  | "p35"
  | "p36"
  | "p37"
  | "p38"
  | "p39"
  | "p40"
  | "p41"
  | "p42"
  | "p43"
  | "p44"
  | "p45"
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
  /**
   * `tab` 是「一个页面承载多个菜单项」时的默认页签。
   *
   * 为什么允许两个菜单项指向同一页：商品、订单、运营三组各自有 3–7 个菜单，
   * 拆成独立页面会出现大量只有一张表的薄页，且它们共享同一份数据与同一套操作。
   * 但菜单项仍保留独立入口——用户找东西是按名字找的，不是按页签结构找的。
   */
  tab?: string;
  /**
   * 帮助条目的 key，默认等于 `key`。
   *
   * 存在的意义只有一个：菜单项复用了别的页面（比如「售后工单」直接渲染 P14），
   * 这时它自己不该再写一份内容相同的说明。指过去，改一处两处都对。
   */
  helpKey?: string;
  render: (nav: Nav, deptCode?: string, tab?: string) => React.ReactNode;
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
    // 库存作业排在入库质检之后：质检管"货能不能算库存"，这里管"账上的数怎么改"。
    // 它是三类写动作的入口（盘点/调拨/报损），也是"改数量请走盘点差异"那句话说的地方。
    //
    // 菜单权限用 inventory:count 而不是 inventory:read：read 是全角色都有的，
    // 挂 read 会让客服、财务也看到一个按钮全部禁用的页面——"菜单能点开但什么都做不了"
    // 和"接口能访问但菜单看不到"是同一种坏体验。
    // 三类写权限当前由 _STOCK_DOC_ROLES 同授同撤（wh_operator / wh_manager 都拿全三样），
    // 所以取其中任一个都等价；将来若把三类拆给不同岗位，这里要改成"任一即可"的判定。
    key: "p41",
    module: "仓储作业",
    label: "库存作业",
    icon: <AuditOutlined />,
    permission: "inventory:count",
    desc: "盘点 / 调拨 / 报损",
    render: () => <P41StockOps />,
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
  // ==== 商品与运营（2026-11）====
  // 这一组菜单的结构直接对标商业 ERP（领星/积加）的侧边栏，22 个条目分 9 组。
  // 为什么保留这种"条目多、每页不大"的形态：一线运营是按名字找功能的
  // （"调价队列在哪"），不是按信息架构找的。合并成大页再让人找页签，反而更慢。
  // 但实现上 13 个条目复用 7 个页面 —— 菜单是导航，页面是工作台，两者不必一一对应。
  {
    key: "p31",
    helpKey: "p19",
    module: "商品与运营",
    group: "商品管理",
    label: "商品管理",
    icon: <AppstoreOutlined />,
    permission: "purchase:read",
    desc: "商品档案与首笔报价（选品与建档）",
    render: () => <P19Sourcing />,
  },
  {
    key: "p24",
    module: "商品与运营",
    group: "商品管理",
    tab: "listing",
    label: "Listing",
    icon: <AppstoreOutlined />,
    permission: "listing:read",
    desc: "在售 Listing、价格与库存",
    render: (_nav, _dept, tab) => <P24Catalog initialTab={tab} />,
  },
  {
    key: "p24",
    module: "商品与运营",
    group: "商品管理",
    tab: "fba",
    label: "FBA 费差异",
    icon: <GlobalOutlined />,
    permission: "listing:read",
    desc: "平台短收、货值损失与索赔窗口",
    render: (_nav, _dept, tab) => <P24Catalog initialTab={tab} />,
  },
  {
    key: "p24",
    module: "商品与运营",
    group: "商品管理",
    tab: "publish",
    label: "刊登管理",
    icon: <FileTextOutlined />,
    permission: "listing:read",
    desc: "按能否上线分组的刊登看板",
    render: (_nav, _dept, tab) => <P24Catalog initialTab={tab} />,
  },
  {
    key: "p24",
    module: "商品与运营",
    group: "商品管理",
    tab: "aplus",
    label: "A+ 商品描述",
    icon: <FileDoneOutlined />,
    permission: "listing:read",
    desc: "A+ 图文审核状态与重提",
    render: (_nav, _dept, tab) => <P24Catalog initialTab={tab} />,
  },
  {
    key: "p25",
    module: "商品与运营",
    group: "商品管理",
    tab: "price",
    label: "调价队列",
    icon: <MoneyCollectOutlined />,
    permission: "listing:read",
    desc: "调价申请、审批与生效",
    render: (_nav, _dept, tab) => <P25Price initialTab={tab} />,
  },
  {
    key: "p24",
    module: "商品与运营",
    group: "商品管理",
    tab: "sync",
    label: "自动同步库存",
    icon: <SyncOutlined />,
    permission: "listing:read",
    desc: "采集时间与滞后告警（未接平台接口，诚实标注）",
    render: (_nav, _dept, tab) => <P24Catalog initialTab={tab} />,
  },
  {
    key: "p26",
    module: "商品与运营",
    group: "平台订单",
    tab: "list",
    label: "订单列表",
    icon: <FileTextOutlined />,
    permission: "order:read",
    desc: "订单生命周期与发货进度",
    render: (_nav, _dept, tab) => <P26Orders initialTab={tab} />,
  },
  {
    key: "p26",
    module: "商品与运营",
    group: "平台订单",
    tab: "after",
    label: "售后订单",
    icon: <RollbackOutlined />,
    permission: "order:read",
    desc: "退款与售后中的订单行",
    render: (_nav, _dept, tab) => <P26Orders initialTab={tab} />,
  },
  {
    key: "p32",
    helpKey: "p12",
    module: "商品与运营",
    group: "补货建议",
    label: "全平台补货建议",
    icon: <ShoppingOutlined />,
    permission: "purchase:read",
    desc: "按 SKU × 仓现算净需求（不区分渠道）",
    render: () => <P12Purchasing />,
  },
  {
    key: "p27",
    module: "商品与运营",
    group: "自发货管理",
    tab: "orders",
    label: "订单管理",
    icon: <FileTextOutlined />,
    permission: "order:read",
    desc: "全部自发货订单",
    render: (_nav, _dept, tab) => <P27Shipment initialTab={tab} />,
  },
  {
    key: "p27",
    module: "商品与运营",
    group: "自发货管理",
    tab: "rules",
    label: "订单规则",
    icon: <BranchesOutlined />,
    permission: "order:read",
    desc: "自动标发 / 挂起 / 指定承运商",
    render: (_nav, _dept, tab) => <P27Shipment initialTab={tab} />,
  },
  {
    key: "p27",
    module: "商品与运营",
    group: "自发货管理",
    tab: "ship",
    label: "订单标发",
    icon: <CarOutlined />,
    permission: "order:read",
    desc: "待标发队列与承运商录入",
    render: (_nav, _dept, tab) => <P27Shipment initialTab={tab} />,
  },
  {
    key: "p35",
    helpKey: "p16",
    module: "商品与运营",
    group: "自发货分析",
    label: "物流追踪看板",
    icon: <OneToOneOutlined />,
    permission: "logistics:read",
    desc: "在途批次与 ETA（复用「在途与入仓」）",
    render: () => <P16Logistics />,
  },
  {
    key: "p28",
    module: "商品与运营",
    group: "自发货分析",
    label: "缺货看板",
    icon: <AlertOutlined />,
    permission: "replenishment:read",
    desc: "断货倒计时与最晚下单日",
    render: () => <P28Stockout />,
  },
  {
    key: "p29",
    module: "商品与运营",
    group: "发票",
    label: "NFe 发票管理",
    icon: <FileDoneOutlined />,
    permission: "finance:read",
    desc: "巴西电子发票签发与作废",
    render: (_nav, _dept, tab) => <P29Nfe initialTab={tab} />,
  },
  {
    // 店铺排在「运营日志」之前：日志回答"谁在什么时候动了哪个商品"，
    // 而店铺回答"这些商品的数据从哪来、还准不准"。先有管道，再谈管道里发生了什么。
    //
    // 权限用 store:read 而不是 listing:read：能看商品页面，不等于能看
    // 这家店的授权还在不在、令牌什么时候到期。
    key: "p43",
    module: "商品与运营",
    group: "运营管理",
    label: "店铺管理",
    icon: <ShopOutlined />,
    permission: "store:read",
    desc: "多店铺授权状态与数据同步",
    render: () => <P43Stores />,
  },
  {
    // 竞品看板用 competitor:read 而不是 listing:read：能改 Listing 的人不一定有
    // 竞品观测的读取权限，反过来财务角色也不该因为能看报表就看到竞品池。
    // 四块数据由 /competitors/board 一次给，权限点与该端点的 require_perm 对齐。
    key: "p45",
    module: "商品与运营",
    group: "竞品分析",
    label: "竞品看板",
    icon: <DashboardOutlined />,
    permission: "competitor:read",
    desc: "优先跟进 / 价格走势 / 评论评分 / 覆盖新鲜度（四块）",
    render: () => <P45CompetitorBoard />,
  },
  {
    // 知识库是平台级能力，与导入、集成、监控同类，挂「组织与系统」而不是业务部门组；
    // icon 用 ReadOutlined：BookOutlined 已被运营日志占用。
    key: "p44",
    module: "组织与系统",
    group: "知识平台",
    label: "知识库",
    icon: <ReadOutlined />,
    permission: "knowledge:read",
    desc: "上传制度文档，提问带引用回答",
    render: (_nav, _dept, tab) => <P44Knowledge initialTab={tab} />,
  },
  {
    key: "p30",
    module: "商品与运营",
    group: "运营管理",
    tab: "logs",
    label: "运营日志",
    icon: <BookOutlined />,
    permission: "listing:read",
    desc: "谁在什么时候动了哪个商品",
    render: (_nav, _dept, tab) => <P30OpsCenter initialTab={tab} />,
  },
  {
    key: "p33",
    helpKey: "p13",
    module: "商品与运营",
    group: "运营管理",
    label: "运营计划",
    icon: <CalendarOutlined />,
    permission: "promotion:read",
    desc: "促销方案与清货计划（复用「促销与页面」）",
    render: () => <P13Operations />,
  },
  {
    key: "p30",
    module: "商品与运营",
    group: "运营管理",
    tab: "todos",
    label: "运营待办",
    icon: <CheckSquareOutlined />,
    permission: "listing:read",
    desc: "从异常里长出来的待办",
    render: (_nav, _dept, tab) => <P30OpsCenter initialTab={tab} />,
  },
  {
    key: "p36",
    helpKey: "p13",
    module: "商品与运营",
    group: "促销管理",
    label: "促销活动",
    icon: <ExperimentOutlined />,
    permission: "promotion:read",
    desc: "促销方案与页面健康",
    render: () => <P13Operations />,
  },
  {
    key: "p25",
    module: "商品与运营",
    group: "促销管理",
    tab: "discount",
    label: "商品折扣",
    icon: <PercentageOutlined />,
    permission: "listing:read",
    desc: "折扣设置；低于成本需显式承认",
    render: (_nav, _dept, tab) => <P25Price initialTab={tab} />,
  },
  {
    key: "p34",
    helpKey: "p14",
    module: "商品与运营",
    group: "售后管理",
    label: "售后工单",
    icon: <TeamOutlined />,
    permission: "service:read",
    desc: "工单、SLA 与客户声音",
    render: () => <P14Service />,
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
    // 紧挨 AI 治理：前者回答"这套 AI 判得准不准"，这里回答"它在怎么跑、花在哪"。
    // 两者共用 ai:govern —— 看得到治理报告的人才有必要看中台流水，
    // 反过来单开一个权限点会让"能看成本却看不到评测"变成常态。
    key: "p42",
    module: "组织与系统",
    label: "中台监测",
    icon: <LineChartOutlined />,
    permission: "ai:govern",
    desc: "按模型看调用 / 成本 / 延迟 / 配额，可添加模型",
    render: () => <P42AiMonitor />,
  },
  {
    key: "p37",
    module: "组织与系统",
    group: "数据与集成",
    label: "附件中心",
    icon: <FolderOpenOutlined />,
    permission: "file:read",
    desc: "单据附件台账 / 上传下载 / 清理",
    render: () => <P37Files />,
  },
  {
    key: "p38",
    module: "组织与系统",
    group: "数据与集成",
    label: "数据导入导出",
    icon: <ImportOutlined />,
    permission: "file:read",
    desc: "主数据与期初库存导入 / 单据导出",
    render: () => <P38DataImport />,
  },
  {
    key: "p39",
    module: "组织与系统",
    group: "数据与集成",
    label: "对外接口",
    icon: <ApiOutlined />,
    permission: "observability:read",
    desc: "六个外部系统的契约与故障注入",
    render: () => <P39Integrations />,
  },
  {
    key: "p40",
    module: "组织与系统",
    group: "AI 治理",
    label: "AI 治理闭环",
    icon: <DeploymentUnitOutlined />,
    permission: "ai:govern",
    desc: "运行 → 样本 → 评测 → 发布门禁",
    render: () => <P40AiClosure />,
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
  商品与运营: <AppstoreOutlined />,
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
  // 顶栏店铺范围：切换后页面整体重挂载（见下面 Content 的 key），
  // 让每个页面的 useAsync 重新取数，而不是靠各页自己监听变化。
  const { scopeKey } = useStoreScope();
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
    // 复用页面的菜单项自己不带说明，按 helpKey 指回真正那一条。
    // 解析放在这一个出口，是为了不依赖调用方（顶栏按钮 / AI 助手 / 全局搜索）各自记得转换。
    setHelpPage(PAGE_BY_KEY.get(key as PageKey)?.helpKey ?? key);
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
          <StoreSwitcher />
          <Button className="topbar-search" onClick={() => setSearchOpen(true)} aria-label="全局搜索">
            <SearchOutlined />
            <span className="topbar-search-text">搜索</span>
            <kbd className="topbar-kbd">Ctrl K</kbd>
          </Button>
          <TodoCenter onNavigate={setPage} />
          <AppearanceButton />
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
            <ErrorBoundary key={`${page}-${reloadNonce}-${scopeKey}`} scope={current?.label || "页面"}>
              {/* 页面按需加载：62 个页面全打进一个包时首屏 2.6MB，其中绝大多数
                  这个用户一次都不会打开。Suspense 的 fallback 用骨架而不是"加载中"
                  文字——切页时布局高度不变，不会出现整页跳一下。 */}
              <Suspense fallback={<PageSkeleton />}>
                {current ? current.render(setPage, route.dept, current.tab) : <Alert type="warning" message="当前账号没有可访问的页面" />}
              </Suspense>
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
      <StoreScopeProvider>
        <AppShell />
      </StoreScopeProvider>
    </AuthProvider>
  );
}
