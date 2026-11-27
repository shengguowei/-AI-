import { useCallback, useEffect, useMemo, useState } from "react";
import { Alert, Button, Card, Col, Collapse, Empty, Progress, Row, Select, Space, Table, Tag, Typography } from "antd";
import {
  api,
  type ApprovalRow,
  type DeptInfo,
  type Overview,
  type Profile,
  type RiskRow,
} from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { sumAmountsAsNumber } from "../calc";
import { KpiCard, LevelTag } from "../components/ui";
import { describeError, ErrorState, LoadingState, shortHint } from "../components/StateViews";
import { useAsync } from "../hooks/useAsync";

const { Text, Title, Paragraph } = Typography;

/**
 * 部门工作台。
 *
 * 这是「每个部门专门的工作台」的落点：同一个组件，按当前账号的权限渲染出
 * 不同的 KPI、不同的待办、不同的快捷入口。刻意没有为每个部门写一个独立页面——
 * 那样会有八份几乎相同的代码，改一处口径要改八遍，而且必然慢慢长歪。
 *
 * 这里的分歧全部来自数据：`has(permission)` 决定拉哪些接口、显示哪些块。
 * 所以"给采购加一个看板"这件事，最终落在权限表的一行，而不是前端的一次发版。
 */

type AgingMatrix = {
  as_of: string;
  threshold_days: number;
  totals: {
    on_hand_qty: number;
    available_qty: number;
    unsellable_qty: number;
    amount: { amount: string; currency: string };
    holding_cost_30d: { amount: string; currency: string };
  };
  buckets: { key: string; qty: number; available_qty: number; unsellable_qty: number; amount: string }[];
};

type ReturnCaseRow = {
  case_id: string;
  rma_no: string;
  sku: string;
  qty: number;
  qc_status: string;
  proposed_grading: string | null;
  final_grading: string | null;
};

type DiscrepancyRow = {
  case_id: string;
  case_no: string;
  sku: string;
  warehouse_code: string;
  diff_qty: number;
  status: string;
  duration_days: number | null;
};

type ClusterData = {
  window_days: number;
  clusters: { reason_code: string; theme: string; count: number; qty: number; action: string }[];
};

/** 一条待办。不是"还有几张单"，是"这张单是什么、压了多久、值多少钱、去哪办"。 */
type TodoItem = {
  id: string;
  kind: string;
  title: string;
  reason: string;
  severity: "danger" | "warn" | "info";
  wait: string;
  blocking: boolean;
  amount: string;
  page: string;
  action: string;
};

type TodoGroup = { key: string; title: string; hint: string; items: TodoItem[]; count: number };

type TodosData = {
  as_of: string | null;
  business_time: string;
  total: number;
  groups: TodoGroup[];
  suggestions: { label: string; page: string }[];
  /** 因为没权限而完全看不到的模块。不写出来，用户会以为那边没事。 */
  hidden_modules: string[];
};

/** /auth/permissions：权限点字典，把 `aging:read` 翻成"库龄与处置"。 */
type PermDict = Record<string, { code: string; name: string; description: string }[]>;

type LoadFailure = {
  /** 这一块在页面上叫什么，报错要能对上眼睛看到的地方 */
  label: string;
  error: unknown;
};

type Loaded = {
  overview: Overview;
  /** 局部失败的块。整页不因此崩掉，只在顶部列出来。 */
  failures: LoadFailure[];
  risks: RiskRow[];
  approvals: ApprovalRow[];
  aging: AgingMatrix | null;
  returns: ReturnCaseRow[];
  discrepancies: DiscrepancyRow[];
  clusters: ClusterData | null;
  todos: TodosData | null;
  permDict: PermDict;
};

type KpiKey = "sku" | "stock" | "age90" | "trust" | "approvals" | "returns" | "risks";

/**
 * 每个部门关心四个数。顺序即优先级——第一张卡是这个部门每天上班第一眼看的东西。
 * 这不是审美问题：财务第一眼看的是资金占用而不是 SKU 数，物流第一眼看的是断货
 * 风险而不是库存金额，选错就把工作台变成了"另一个报表"。
 */
const DEPT_KPI: Record<string, KpiKey[]> = {
  WH: ["sku", "trust", "age90", "returns"],
  PUR: ["sku", "risks", "age90", "returns"],
  OPS: ["sku", "age90", "trust", "returns"],
  CS: ["returns", "sku", "age90", "trust"],
  FIN: ["stock", "age90", "sku", "approvals"],
  LOG: ["risks", "sku", "returns", "age90"],
  EXEC: ["sku", "stock", "age90", "trust"],
  SYS: ["sku", "trust", "approvals", "returns"],
};

const DEPT_GREETING: Record<string, string> = {
  WH: "你今天要盯的是：断货、账实差异、超龄库存、回仓待质检的退货。",
  PUR: "你今天要盯的是：哪些 SKU 快断了、在途什么时候到、采购净需求与 MOQ 是否可行。",
  OPS: "你今天要盯的是：库存健康度、滞销件怎么处置、促销与页面能不能承接。",
  CS: "你今天要盯的是：回仓退货怎么分级、哪些原因在反复出现。",
  FIN: "你今天要盯的是：库存占了多少资金、持有成本多少、哪些审批涉及金额。",
  LOG: "你今天要盯的是：在途批次、入仓时效、断货日会不会被延迟到货推后。",
  EXEC: "你今天要盯的是：全局库存与资金、待你决策的审批、各部门的异常积压。",
  SYS: "你今天要盯的是：账号与权限、运行健康、告警与链路。",
};

/** antd 的语义色名 → 具体色值。用内联样式而不是生成 8 个 CSS 类，
 *  是因为部门是数据（可增删），类名是代码，两者不该互相绑死。 */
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

/**
 * 每个部门的上下游接口。
 *
 * 这块内容不是装饰：它回答的是"我为什么需要另一个部门的数据"。
 * 没有它，部门隔离看起来像一堆权限限制；有了它，隔离才有业务含义——
 * 客服看不到供应商交期，不是系统小气，是交期该由物流部转述。
 */
const DEPT_COLLAB: Record<string, string[]> = {
  WH: [
    "采购部 → 给我：采购净需求与交期，决定补货什么时候到仓",
    "物流部 → 给我：入仓 ETA 与到货异常，决定断货日会不会被推后",
    "我 → 运营部：库存健康度、可售状态、退货分级结论",
  ],
  PUR: [
    "仓储部 → 给我：可售、在途与覆盖天数明细",
    "物流部 → 给我：头程 ETA 与入仓异常",
    "我 → 仓储部：采购单、到货计划与 MOQ 冲突项",
  ],
  OPS: [
    "仓储部 → 给我：库龄结构、滞销件与可售状态",
    "客服部 → 给我：退货原因聚类与高频问题",
    "我 → 采购部 / 物流部：促销节奏与备货要求",
  ],
  CS: [
    "运营部 → 给我：FAQ、卖点口径与升级规则",
    "仓储部 → 给我：回仓质检进度与分级结论",
    "我 → 运营部 / 产品：退货原因、差评与质量反馈",
  ],
  FIN: [
    "仓储部 → 给我：库存金额、库龄与不可售数量",
    "采购部 → 给我：采购成本、MOQ 与在途金额",
    "我 → 管理层：资金占用、持有成本与清货损益",
  ],
  LOG: [
    "采购部 → 给我：发货计划与货量",
    "仓储部 → 给我：入仓收货异常与短收记录",
    "我 → 运营部 / 仓储部：ETA 变更对断货日的影响",
  ],
  EXEC: [
    "各部门 → 给我：异常积压、超期审批与风险清单",
    "我 → 各部门：审批决策、优先级与资源调配",
  ],
  SYS: [
    "各部门 → 给我：账号开通、调岗与权限调整申请",
    "我 → 全公司：权限审计、登录审计与运行保障",
  ],
};

function kpiCards(keys: KpiKey[], overview: Overview | undefined) {
  const kpi = overview?.kpi;
  const map: Record<KpiKey, { title: string; value: React.ReactNode; suffix?: string; hint?: string; tone?: "normal" | "warn" | "danger" }> = {
    sku: {
      title: "在场 SKU × 仓",
      value: kpi?.sku_in_stock ?? "—",
      suffix: "个",
      hint: "快照口径，含全部批次",
    },
    stock: {
      title: "库存占用金额",
      value: kpi ? Number(kpi.stock_value.amount).toLocaleString("en-US", { maximumFractionDigits: 0 }) : "—",
      suffix: kpi?.stock_value.currency || "USD",
      hint: "按批次单位成本累加",
    },
    age90: {
      title: "超 90 天占比",
      value: kpi ? `${(kpi.age_over_90_ratio * 100).toFixed(1)}%` : "—",
      hint: "超过 30% 需要处置",
      tone: kpi && kpi.age_over_90_ratio > 0.3 ? "warn" : "normal",
    },
    trust: {
      title: "库存可信度",
      value: kpi ? kpi.inventory_trust_score.toFixed(3) : "—",
      hint: "账实差异越大越低",
      tone: kpi && kpi.inventory_trust_score < 0.95 ? "warn" : "normal",
    },
    approvals: {
      title: "待审批",
      value: overview?.pending_approvals ?? "—",
      suffix: "单",
      hint: "超 24h 自动过期",
      tone: overview && overview.pending_approvals > 0 ? "warn" : "normal",
    },
    returns: {
      title: "待质检退货",
      value: overview?.pending_returns ?? "—",
      suffix: "单",
      hint: "未质检不计可售",
      tone: overview && overview.pending_returns > 3 ? "warn" : "normal",
    },
    risks: {
      title: "断货/异常风险",
      value: overview ? overview.risks.filter((item) => item.level !== "green").length : "—",
      suffix: "项",
      hint: "红色=已进入缺口窗口",
      tone: overview && overview.risks.some((item) => item.level === "red") ? "danger" : "normal",
    },
  };
  return keys.map((key) => ({ key, ...map[key] }));
}

export default function DeptWorkbench({
  onNavigate,
  deptCode,
}: {
  onNavigate?: (key: string) => void;
  /** 管理员的「以某部门视角查看」。为空时就是本人所在部门。 */
  deptCode?: string;
}) {
  const { profile, has } = useAuth();
  const canCross = has("workbench:cross");
  const [depts, setDepts] = useState<DeptInfo[]>([]);

  // 只有跨部门视角才需要部门清单。普通账号多请求一次只是多一次 403 红字。
  useEffect(() => {
    if (!canCross) return;
    api
      .get<DeptInfo[]>("/auth/departments")
      .then((res) => setDepts(res.data))
      .catch(() => undefined);
  }, [canCross]);

  const load = useCallback(async (): Promise<Loaded> => {
    // 只请求有权限的接口。不是为了省流量，而是"请求了却 403"会在控制台留下
    // 一堆红字，运维看到会以为是故障；干净的网络面板本身就是一种可维护性。
    //
    // 九个请求原来是 Promise.all：任意一个失败（哪怕只是待办接口在你升级后
    // 还没重启服务而 404）整页就只剩一个红框，KPI、待办、库存结构全部消失。
    // 一个边缘块挂掉不该把整页带走，所以按块收集结果，失败只影响它自己。
    const failures: LoadFailure[] = [];

    const pick = async <T,>(label: string, task: Promise<{ data: T }> | null): Promise<T | null> => {
      if (!task) return null;
      try {
        return (await task).data;
      } catch (error) {
        failures.push({ label, error });
        return null;
      }
    };

    // 概览是这页的骨架：它挂了就没有 KPI、没有业务日期，整页没有意义，
    // 仍然交给页面级的错误态处理（不吞进 failures）。
    const overview = await api.get<Overview>("/workbench/overview");
    const [risks, approvals, aging, returns, discrepancies, clusters, todos, permDict] = await Promise.all([
      pick("断货风险", has("replenishment:read") ? api.get<{ items: RiskRow[] }>("/replenishment/risks") : null),
      pick("在途审批", has("approval:read") ? api.get<ApprovalRow[]>("/approvals?status=pending") : null),
      pick("库龄结构", has("aging:read") ? api.get<AgingMatrix>("/aging/matrix") : null),
      pick("退货待质检", has("returns:read") ? api.get<ReturnCaseRow[]>("/returns/cases?limit=8") : null),
      pick("账实差异", has("discrepancy:read") ? api.get<DiscrepancyRow[]>("/discrepancies?limit=6") : null),
      pick("售后原因聚类", has("service:read") ? api.get<ClusterData>("/returns/reasons/clusters?days=30") : null),
      // 待办由后端逐条拼好，前端只负责渲染。放在前端拼会多请求四五个接口，
      // 且"哪条算今天必须做"这种口径会分散到两个语言里，慢慢就不一致。
      pick("我的待办", api.get<TodosData>("/workbench/todos")),
      // 权限字典是全局只读字典，任何登录用户都能取——没有它，权限清单只能显示
      // `aging:read` 这种代码，等于没写。
      pick("权限字典", api.get<PermDict>("/auth/permissions")),
    ]);

    return {
      overview: overview.data,
      failures,
      risks: risks?.items || [],
      approvals: approvals || [],
      aging: aging || null,
      returns: returns || [],
      discrepancies: discrepancies || [],
      clusters: clusters || null,
      todos: todos || null,
      permDict: permDict || {},
    };
  }, [has]);

  const { data, error, loading, reload } = useAsync<Loaded>(load, [profile?.user_id]);

  // 注意：这个 useMemo 必须在所有提前 return 之前。之前它写在 loading 分支
  // 后面，首帧 loading=true 少调一个 hook、数据到位后多调一个，直接触发
  // React error #310（渲染过程中 hook 数量变化）把整个工作台崩掉。
  const dept = useMemo<DeptInfo>(() => {
    if (canCross && deptCode) {
      const found = depts.find((item) => item.code === deptCode);
      if (found) return found;
    }
    return profile?.dept as DeptInfo;
  }, [canCross, deptCode, depts, profile?.dept]);

  const todos = data?.todos || null;
  const todoGroups = todos?.groups?.filter((group) => group.count > 0) || [];
  const todoTotal = todos?.total ?? 0;

  // 权限清单必须翻成中文能力名再显示。`aging:read` 这种代码对使用者等于空白——
  // 他既不知道这能做什么，也不知道缺了哪一项该去找谁开。
  // 注意这个 useMemo 也要在所有提前 return 之前，理由同上面的 dept。
  const permView = useMemo(() => {
    const dict = data?.permDict || {};
    const owned = new Set(profile?.permissions || []);
    const granted: { group: string; items: { code: string; name: string; description: string }[] }[] = [];
    const denied: { group: string; items: { code: string; name: string; description: string }[] }[] = [];
    for (const [group, items] of Object.entries(dict)) {
      const mine = items.filter((item) => owned.has(item.code));
      const rest = items.filter((item) => !owned.has(item.code));
      if (mine.length) granted.push({ group, items: mine });
      if (rest.length) denied.push({ group, items: rest });
    }
    return {
      granted,
      denied,
      grantedCount: owned.size,
      totalCount: Object.values(dict).reduce((sum, items) => sum + items.length, 0),
      deniedCount: denied.reduce((sum, group) => sum + group.items.length, 0),
    };
  }, [data?.permDict, profile?.permissions]);

  if (loading) return <LoadingState tip="正在加载部门工作台…" />;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (!data || !profile) return <Empty description="暂无数据" />;

  const cards = kpiCards(DEPT_KPI[dept.code] || DEPT_KPI.EXEC, data.overview);
  const maxBucket = Math.max(1, ...(data.aging?.buckets || []).map((item) => item.qty));
  // 金额按库龄桶拆开给财务看。右栏那个是件数结构，财务真正要报的是钱：
  // 同一个"1,540 件"在 0-30 天和 90+ 天里，对资金的意义完全相反。
  const agingAmountTotal = sumAmountsAsNumber((data.aging?.buckets || []).map((bucket) => bucket.amount));
  const viewingOther = canCross && dept.code !== profile.dept.code;

  return (
    <div>
      {/* 部门横幅：把"我是谁、我在这里能做什么"放在第一屏最上方，
          而不是藏在右上角的小标签里 */}
      <div className="dept-banner" style={{ borderLeftColor: DEPT_COLORS[dept.color] || DEPT_COLORS.blue }}>
        <div>
          <Space size={8} align="center">
            <span
              className="dept-badge"
              style={{ background: `${DEPT_COLORS[dept.color] || DEPT_COLORS.blue}14`, color: DEPT_COLORS[dept.color] || DEPT_COLORS.blue }}
            >
              {dept.short_name}
            </span>
            <Title level={4} style={{ margin: 0 }}>
              {dept.name} · {viewingOther ? "跨部门视角" : profile.role.name}
            </Title>
            <Tag bordered={false}>{profile.display_name}</Tag>
          </Space>
          <Paragraph style={{ margin: "8px 0 0", color: "#5b6b7f", maxWidth: 780 }}>
            {DEPT_GREETING[dept.code] || dept.description}
          </Paragraph>
        </div>
        <div className="dept-banner-meta">
          {canCross ? (
            <Select
              size="small"
              style={{ width: 168, marginBottom: 6 }}
              value={dept.code}
              onChange={(value) => onNavigate?.(`home/${value}`)}
              options={[{ value: profile.dept.code, label: `我的部门 · ${profile.dept.short_name}` }].concat(
                depts
                  .filter((item) => item.code !== profile.dept.code)
                  .map((item) => ({ value: item.code, label: `${item.short_name} · ${item.name}` })),
              )}
            />
          ) : null}
          <span className="dept-perm-count">{profile.permissions.length}</span>
          <Text type="secondary">项权限</Text>
          <div style={{ marginTop: 2 }}>
            <Text type="secondary" style={{ fontSize: 11.5 }}>
              业务日期 {data.overview.as_of?.slice(0, 10) || "—"}（演示时钟，可在「组织与系统」调整）
            </Text>
          </div>
        </div>
      </div>

      {/* 局部失败不夺走整页：哪一块没加载出来就说哪一块，其余照常看、照常点。
          之前九个请求走 Promise.all，待办接口 404 就把 KPI、库存结构、权限清单一并带走，
          页面只剩一个红框——用户以为自己没有权限，实际是服务没重启。 */}
      {data.failures.length ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={`有 ${data.failures.length} 块数据没加载出来，其余内容照常可用`}
          description={
            <div className="fail-list">
              {data.failures.map((item) => (
                <div key={item.label} className="fail-row">
                  <Text strong style={{ fontSize: 12 }}>
                    {item.label}
                  </Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {shortHint(item.error)}（{describeError(item.error)}）
                  </Text>
                </div>
              ))}
              <Button size="small" onClick={reload} style={{ marginTop: 4 }}>
                重新加载
              </Button>
            </div>
          }
        />
      ) : null}

      <Row gutter={[12, 12]} style={{ marginBottom: 4 }}>
        {cards.map((card) => (
          <Col xs={12} md={6} key={card.key}>
            <KpiCard title={card.title} value={card.value} suffix={card.suffix} hint={card.hint} tone={card.tone} />
          </Col>
        ))}
      </Row>

      <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
        <Col xs={24} lg={15}>
          {/* 待办不是"还有几张单"。每一条都要说清：什么事、值多少钱、压了多久、
              去哪办。只给计数的话，用户点进去之前不知道自己在处理什么。 */}
          <Card
            size="small"
            className="dept-card"
            title={
              <Space size={8}>
                <span>需要我今天处理</span>
                <Tag bordered={false} color={todoTotal ? "red" : "default"}>
                  {todos ? `${todoTotal} 项` : "未取到"}
                </Tag>
              </Space>
            }
            extra={
              <Text type="secondary" style={{ fontSize: 12 }}>
                只统计你有权限的模块
              </Text>
            }
          >
            {todoGroups.map((group) => (
              <div key={group.key} className="todo-block">
                <div className="todo-block-head">
                  <span className={`todo-block-dot todo-block-${group.key}`} />
                  <Text strong style={{ fontSize: 13 }}>
                    {group.title}
                  </Text>
                  <Tag bordered={false} style={{ marginInlineEnd: 0 }}>
                    {group.count}
                  </Tag>
                  <Text type="secondary" style={{ fontSize: 11.5 }}>
                    {group.hint}
                  </Text>
                </div>
                {group.items.map((item) => (
                  <button
                    type="button"
                    key={item.id}
                    className="todo-line"
                    onClick={() => onNavigate?.(item.page)}
                  >
                    <span className={`todo-bar todo-bar-${item.severity}`} />
                    <span className="todo-line-body">
                      <span className="todo-line-title">
                        {item.title}
                        {item.blocking ? (
                          <Tag color="red" bordered={false} style={{ marginInlineStart: 6 }}>
                            阻塞下游
                          </Tag>
                        ) : null}
                      </span>
                      <span className="todo-line-reason">{item.reason}</span>
                    </span>
                    <span className="todo-line-side">
                      {item.wait ? <span className="todo-line-wait">{item.wait}</span> : null}
                      <span className="todo-line-go">{item.action} →</span>
                    </span>
                  </button>
                ))}
              </div>
            ))}

            {todoTotal === 0 ? (
              <div className="todo-empty">
                <Text type="secondary">
                  {todos
                    ? "当前没有到期或阻塞中的待办。"
                    : "待办数据没有取到，原因见上方提示；其余模块不受影响。"}
                </Text>
                {todos?.hidden_modules.length ? (
                  <Text type="secondary" style={{ display: "block", fontSize: 12, marginTop: 4 }}>
                    以下模块不在你的权限范围内，它们的待办不会出现在这里：
                    {todos.hidden_modules.join("、")}。
                  </Text>
                ) : null}
                {todos?.suggestions.length ? (
                  <div className="todo-empty-suggest">
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      可以主动做的事：
                    </Text>
                    {todos.suggestions.map((item) => (
                      <Button
                        key={item.page}
                        size="small"
                        type="link"
                        style={{ paddingInline: 4 }}
                        onClick={() => onNavigate?.(item.page)}
                      >
                        {item.label} →
                      </Button>
                    ))}
                  </div>
                ) : null}
              </div>
            ) : null}
          </Card>

          {has("finance:read") && data.aging ? (
            <Card
              size="small"
              title="资金占用拆解"
              className="dept-card"
              style={{ marginTop: 12 }}
              extra={
                <Text type="secondary" style={{ fontSize: 12 }}>
                  单位 {data.aging.totals.amount.currency}
                </Text>
              }
            >
              <Table
                size="small"
                rowKey="key"
                dataSource={data.aging.buckets}
                pagination={false}
                columns={[
                  { title: "库龄", dataIndex: "key", width: 84 },
                  {
                    title: "件数",
                    dataIndex: "qty",
                    width: 80,
                    align: "right",
                    className: "money-cell",
                    render: (value: number) => value.toLocaleString("en-US"),
                  },
                  {
                    title: "占用金额",
                    dataIndex: "amount",
                    align: "right",
                    className: "money-cell",
                    render: (value: string) =>
                      Number(value || 0).toLocaleString("en-US", { maximumFractionDigits: 0 }),
                  },
                  {
                    title: "占比",
                    dataIndex: "amount",
                    width: 72,
                    align: "right",
                    className: "money-cell",
                    render: (value: string) =>
                      agingAmountTotal
                        ? `${((Number(value || 0) / agingAmountTotal) * 100).toFixed(1)}%`
                        : "—",
                  },
                ]}
                summary={() => (
                  <Table.Summary.Row>
                    <Table.Summary.Cell index={0}>合计</Table.Summary.Cell>
                    <Table.Summary.Cell index={1} align="right">
                      {data.aging?.totals.on_hand_qty.toLocaleString("en-US")}
                    </Table.Summary.Cell>
                    <Table.Summary.Cell index={2} align="right">
                      {agingAmountTotal.toLocaleString("en-US", { maximumFractionDigits: 0 })}
                    </Table.Summary.Cell>
                    <Table.Summary.Cell index={3} align="right">
                      100%
                    </Table.Summary.Cell>
                  </Table.Summary.Row>
                )}
              />
              <Text type="secondary" style={{ display: "block", fontSize: 11.5, marginTop: 6 }}>
                占用金额按批次单位成本累加，不等于采购金额：运费与关税不在批次成本里。
                90 天以上这一档，除了资金还额外产生仓储与清货折价。
              </Text>
            </Card>
          ) : null}

          {has("replenishment:read") || has("discrepancy:read") ? (
            <Card
              size="small"
              title="风险清单"
              className="dept-card"
              style={{ marginTop: 12 }}
              extra={
                <Text type="secondary" style={{ fontSize: 12 }}>
                  按覆盖天数升序
                </Text>
              }
            >
              <Table<RiskRow>
                size="small"
                rowKey={(row) => `${row.sku}-${row.warehouse_code}-${row.level}`}
                dataSource={data.risks}
                pagination={false}
                locale={{ emptyText: "没有红黄灯风险" }}
                columns={[
                  { title: "等级", dataIndex: "level", width: 88, render: (value: string) => <LevelTag level={value} /> },
                  { title: "SKU", dataIndex: "sku", width: 90, className: "mono" },
                  { title: "仓", dataIndex: "warehouse_code", width: 70 },
                  {
                    title: "覆盖天数",
                    dataIndex: "coverage_days",
                    width: 96,
                    render: (value: number | null) => (value === null ? "—" : `${value.toFixed(1)} 天`),
                  },
                  { title: "缺口日", dataIndex: "gap_date", width: 108, render: (value: string | null) => value || "—" },
                  { title: "首日缺口", dataIndex: "gap_qty", width: 92, render: (value: number) => `${value} 件` },
                ]}
              />
            </Card>
          ) : null}

          {has("service:read") && data.clusters ? (
            <Card
              size="small"
              title="退货原因聚类（近 30 天）"
              className="dept-card"
              style={{ marginTop: 12 }}
            >
              <Table
                size="small"
                rowKey="reason_code"
                dataSource={data.clusters.clusters}
                pagination={false}
                columns={[
                  { title: "原因码", dataIndex: "reason_code", width: 110, className: "mono" },
                  { title: "归类", dataIndex: "theme", width: 130 },
                  { title: "单数", dataIndex: "count", width: 70 },
                  { title: "件数", dataIndex: "qty", width: 70 },
                  { title: "建议动作", dataIndex: "action" },
                ]}
              />
            </Card>
          ) : null}
        </Col>

        <Col xs={24} lg={9}>
          {has("aging:read") && data.aging ? (
            <Card size="small" title="库龄分布" className="dept-card">
              {data.aging.buckets.map((bucket) => (
                <div key={bucket.key} className="bucket-row">
                  <div className="bucket-head">
                    <Text>{bucket.key}</Text>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {bucket.qty} 件 · 不可售 {bucket.unsellable_qty}
                    </Text>
                  </div>
                  <Progress
                    percent={(bucket.qty / maxBucket) * 100}
                    showInfo={false}
                    size="small"
                    strokeColor={bucket.key.includes("180") ? "#cf1322" : bucket.key.includes("90") ? "#d46b08" : "#1f5fbf"}
                  />
                </div>
              ))}
              {has("finance:read") ? (
                <Alert
                  type="info"
                  showIcon
                  style={{ marginTop: 10 }}
                  message={`30 天持有成本 ${Number(
                    data.aging.totals.holding_cost_30d.amount,
                  ).toLocaleString("en-US", { maximumFractionDigits: 0 })} ${data.aging.totals.holding_cost_30d.currency}`}
                  description="按占用金额 × 年化 28% × 天数 ÷ 365 计算"
                />
              ) : null}
            </Card>
          ) : null}

          <Card
            size="small"
            title="我能做什么"
            className="dept-card"
            style={{ marginTop: 12 }}
            extra={
              <Text type="secondary" style={{ fontSize: 12 }}>
                {permView.grantedCount} / {permView.totalCount} 项
              </Text>
            }
          >
            <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 8 }}>
              {profile.role.name}·{dept.name}
              {canCross ? "·可跨部门查看" : "·仅本部门数据"}。以下是这个角色被授予的能力，
              没有列出的就是做不了——不是按钮藏起来了，是接口会拒绝。
            </Paragraph>

            {permView.granted.map((group) => (
              <div key={group.group} className="perm-group">
                <div className="perm-group-title">{group.group}</div>
                {group.items.map((item) => (
                  <div key={item.code} className="perm-item">
                    <span className="perm-item-name">{item.name}</span>
                    <span className="perm-item-desc">{item.description}</span>
                  </div>
                ))}
              </div>
            ))}

            {permView.deniedCount ? (
              <Collapse
                ghost
                size="small"
                style={{ marginTop: 6 }}
                items={[
                  {
                    key: "denied",
                    label: (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        另外 {permView.deniedCount} 项能力不在你的范围（点开看缺什么）
                      </Text>
                    ),
                    children: (
                      <div>
                        {permView.denied.map((group) => (
                          <div key={group.group} className="perm-group perm-group-denied">
                            <div className="perm-group-title">{group.group}</div>
                            <div className="perm-denied-list">
                              {group.items.map((item) => (
                                <span key={item.code} className="perm-denied-chip" title={item.description}>
                                  {item.name}
                                </span>
                              ))}
                            </div>
                          </div>
                        ))}
                        <Text type="secondary" style={{ fontSize: 11.5 }}>
                          需要其中某项能力，请联系系统管理员调整角色；调岗或临时授权都会记入审计。
                        </Text>
                      </div>
                    ),
                  },
                ]}
              />
            ) : null}

            <Text type="secondary" style={{ display: "block", fontSize: 11.5, marginTop: 8 }}>
              越权调用会返回 403，并记入登录与操作审计。
            </Text>
          </Card>

          {(DEPT_COLLAB[dept.code] || []).length ? (
            <Card size="small" title="上下游接口" className="dept-card" style={{ marginTop: 12 }}>
              {DEPT_COLLAB[dept.code].map((line) => (
                <div key={line} className="collab-line">
                  {line}
                </div>
              ))}
              <Text type="secondary" style={{ fontSize: 11.5 }}>
                看不到相邻部门的数据是设计结果而不是缺陷：该由对方转述的信息，走接口而不是走权限。
              </Text>
            </Card>
          ) : null}
        </Col>
      </Row>
    </div>
  );
}
