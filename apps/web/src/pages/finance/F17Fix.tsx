import { Alert, Button, Card, Descriptions, Drawer, Input, Segmented, Select, Space, Table, Tag, Typography, message } from "antd";
import { useMemo, useState } from "react";
import { api } from "../../api/client";
import { PageTitle } from "../../components/AgentOutput";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, useFin } from "./shared";

const { Text, Paragraph } = Typography;

/**
 * 补录与修正：数据没录进来、或者录错了，在这里改，而且改得留痕。
 *
 * 这一页和其余 16 个财务页的差别在于**它允许写历史数据**，所以整页的取舍都围绕一件事：
 * 怎么让"改动"既做得成、又赖不掉。
 *
 * 三个刻意的设计：
 * ① **入口是缺口清单，不是"一张空表 + 新建按钮"。** 人说不出"我要改哪张单"，
 *    但看得懂"这张采购单没有请款单"。所以每一行缺口都预填好了要补的内容。
 * ② **改前改后并排显示。** 只写"改过了"的日志在被追问时回答不了任何问题。
 * ③ **修正不是"改完就算"，要过审批。** 补录是从无到有，提交即生效；修正改的是
 *    已经进过报表的数，所以这一页只负责"提交"，真正落库发生在管理层点通过的那一刻。
 *    页面因此必须把"在审"这个中间态显示出来——否则用户会以为没提交成功，重复提交。
 */

type Field = {
  name: string;
  label: string;
  kind: string;
  required: boolean;
  editable_in: string[] | null;
  options: Record<string, string> | string[] | null;
  ref: string | null;
  max_length: number | null;
  min_value: string | null;
  default: string | null;
  hint: string | null;
};

type Entity = {
  entity: string;
  label: string;
  key: string;
  creatable: boolean;
  status_map: Record<string, string>;
  fields: Field[];
};

type Schema = {
  can_fix: boolean;
  min_reason: number;
  partners: { value: string; label: string; type: string }[];
  entities: Entity[];
  locked_notes: string[];
};

type Gap = {
  code: string;
  severity: string;
  entity: string;
  target: string;
  title: string;
  detail: string;
  fix_hint: string;
  action: string;
  prefill: Record<string, string>;
};

type GapPayload = {
  items: Gap[];
  totals: { count: number; shown: number; by_severity: Record<string, number>; by_code: Record<string, number> };
  can_fix: boolean;
  note: string;
};

type Change = { field: string; label?: string; before: unknown; after: unknown };

type HistoryItem = {
  log_no: string;
  decision: string;
  decision_label: string;
  by: string;
  at: string | null;
  entity: string | null;
  entity_label: string | null;
  target: string | null;
  reason: string | null;
  values: Record<string, string | null>;
  changes: Change[];
};

type HistoryPayload = { items: HistoryItem[]; totals: { count: number; patch: number; create: number }; note: string };

type EntityDetail = {
  entity: string;
  entity_label: string;
  key: string;
  status: string;
  status_label: string;
  period: string;
  period_closed: boolean;
  values: Record<string, string | null>;
  editable: string[];
  can_fix: boolean;
};

type PatchResult = {
  entity: string;
  entity_label: string;
  key: string;
  status?: string | null;
  period?: string | null;
  values?: Record<string, string | null>;
  changes: Change[];
  derived: { field: string; before: unknown; after: unknown }[];
  verify: { label: string; ok: boolean; detail: string }[];
  warning: string | null;
  audit_by: string;
  /** 修正走审批：提交只产生申请单 + 审批单，数据在批准那一刻才变。 */
  request_no?: string;
  approval_no?: string;
  approval_id?: string;
  approver_role?: string;
  note?: string;
};

/** 一笔修正申请的现状：提交了、卡在谁那儿、最后生效没有。 */
type FixRequest = {
  request_no: string;
  entity: string;
  entity_label: string;
  key: string;
  status: string;
  status_label: string;
  reason: string;
  changes: Change[];
  warning: string | null;
  approval_no: string | null;
  approval_id: string | null;
  requested_by: string;
  requested_at: string | null;
  applied_by: string | null;
  applied_at: string | null;
  result_note: string | null;
};

type FixRequestPayload = {
  items: FixRequest[];
  totals: { count: number; by_status: Record<string, number> };
  approver_role: string;
  note: string;
};

const REQUEST_COLOR: Record<string, string> = {
  pending: "gold",
  applied: "green",
  rejected: "red",
  expired: "default",
};

/** 缺口 code → 人话。缺口的 code 是给程序看的，页面上要给人看的话。 */
const GAP_LABEL: Record<string, string> = {
  PO_WITHOUT_REQUEST: "采购单无应付",
  REQUEST_WITHOUT_PO: "请款挂空单",
  REQUEST_OVER_PO: "请款超采购",
  PAID_WITHOUT_LEDGER: "付款无流水",
  RECEIPT_UNMATCHED: "收款未匹配",
  SETTLEMENT_DIFF_NO_REASON: "差额无原因",
  INVOICE_MISSING: "已付未收票",
  BATCH_WITHOUT_PO: "批次无源单",
  CLOSED_PERIOD_PENDING: "关账后未决",
};

const SEVERITY: Record<string, { label: string; color: string }> = {
  high: { label: "高危", color: "red" },
  medium: { label: "中", color: "orange" },
  low: { label: "低", color: "default" },
};

const DECISION_COLOR: Record<string, string> = {
  finance_data_corrected: "orange",
  finance_data_backfilled: "blue",
};

/** 状态 code → 中文。缺省时原样返回，而不是硬编一个"草稿"——
 *  界面上给出的结论必须与单据一致，哪怕是补录这种"肯定是什么"的场景。 */
function statusLabelOf(entity: Entity | null, status?: string | null): string {
  if (!status) return "—";
  return entity?.status_map?.[status] || status;
}

export default function F17Fix() {
  const [severity, setSeverity] = useState("");
  const query = severity ? `?severity=${severity}` : "";
  const gaps = useFin<GapPayload>(`/finance/fix/gaps${query}`, [severity]);
  const schema = useFin<Schema>("/finance/fix/schema", []);
  const history = useFin<HistoryPayload>("/finance/fix/history?limit=30", []);
  // 在审的修正单独一份数据：留痕表只记"已经发生的改动"，而审批中那笔
  // 既没改库、也不在留痕里，没有这张表它就从页面上消失了。
  const requests = useFin<FixRequestPayload>("/finance/fix/requests?limit=20", []);

  const [active, setActive] = useState<{ gap: Gap; mode: "patch" | "create" } | null>(null);
  const [detail, setDetail] = useState<EntityDetail | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<PatchResult | null>(null);
  // 手动入口：缺口清单只能覆盖"系统发现的问题"，而财务经常是先知道某张单错了，
  // 再去系统里找它。没有这个入口，那类修正就只能靠改数据库。
  const [manualEntity, setManualEntity] = useState<string>("payment_request");
  const [manualKey, setManualKey] = useState("");

  const entities = useMemo(() => {
    const map: Record<string, Entity> = {};
    (schema.data?.entities || []).forEach((item) => {
      map[item.entity] = item;
    });
    return map;
  }, [schema.data]);

  const canFix = Boolean(schema.data?.can_fix);

  /** 打开抽屉：修正先取当前值做"改前"对照，补录用「缺口预填 + 字段默认值」起手。
   *
   *  默认值必须在这里填进 state，而不能只放在后端：后端有默认值是"提交时不报必填"，
   *  但用户看到的还是一个空格子——他会以为这个字段必须自己填，或者以为漏了。
   *  状态、税率、付款方式这类字段空着提交，后端虽然会补默认值，但界面上先空一下
   *  就是在逼人多点一次。 */
  async function open(gap: Gap) {
    const entity = entities[gap.entity];
    if (!entity) {
      message.info("这类缺口要在「货源与资金链路」里处理，属于批次与采购单的关联，不在财务单据的修改范围");
      return;
    }
    const mode: "patch" | "create" = gap.action === "create" ? "create" : "patch";
    setActive({ gap, mode });
    setResult(null);
    setReason("");
    setDetail(null);

    const initial: Record<string, string> = {};
    entity.fields.forEach((field) => {
      if (field.name === entity.key) return;
      initial[field.name] = gap.prefill[field.name] ?? field.default ?? "";
    });
    setValues(initial);

    if (mode === "patch") {
      try {
        const res = await api.get<EntityDetail>(`/finance/fix/entity/${gap.entity}/${gap.target}`);
        setDetail(res.data);
        setValues((prev) => {
          const merged: Record<string, string> = {};
          entity.fields.forEach((field) => {
            if (field.name === entity.key) return;
            const current = res.data.values[field.name];
            // 缺口预填优先于库里的现值（"补上关联单号"这类修补，预填的就是要写进去的值）
            merged[field.name] = prev[field.name] || (current ?? "");
          });
          return merged;
        });
      } catch (caught: any) {
        message.error(caught.message || "取单据失败");
        setActive(null);
      }
    }
  }

  /** 只有用户真的改过的字段才提交。前端也做一次 diff，是为了让"改了 3 个字段"
   *  这句提示与实际提交的字段数一致——多提交没变的字段会让审计里塞满噪声。 */
  function diff(): Record<string, string> {
    if (!detail) return {};
    const changed: Record<string, string> = {};
    Object.entries(values).forEach(([key, value]) => {
      const before = detail.values[key] ?? "";
      if (String(value ?? "") !== String(before ?? "")) changed[key] = String(value ?? "");
    });
    return changed;
  }

  async function submit() {
    if (!active || !schema.data) return;
    if (reason.trim().length < schema.data.min_reason) {
      message.warning(`原因至少 ${schema.data.min_reason} 个字：要能回答「原来是什么、为什么错了、按什么改的」`);
      return;
    }
    const payload: Record<string, unknown> = { reason: reason.trim() };
    if (active.mode === "patch") {
      const changed = diff();
      if (!Object.keys(changed).length) {
        message.warning("没有改动任何字段");
        return;
      }
      payload.patch = changed;
    } else {
      payload.values = values;
    }

    setBusy(true);
    try {
      if (active.mode === "patch") {
        const res = await api.patch<PatchResult>(`/finance/fix/${active.gap.entity}/${active.gap.target}`, payload);
        setResult(res.data);
        // 提交≠生效：这句提示必须把"还没写库"说出来，否则用户关掉抽屉就走了，
        // 三天后回来看见单据没变，会以为系统吞了他的操作。
        message.success(
          `修正已提交审批（${res.data.request_no} / ${res.data.approval_no}），管理层批准后才写入，单据现在仍是原值`,
        );
      } else {
        const res = await api.post<PatchResult>(`/finance/fix/${active.gap.entity}`, payload);
        setResult(res.data);
        // 状态不写死：补录发票是「已收票」，补录请款单才是「草稿」。
        // 文案里硬编一个"草稿"，等于在界面上给出一个与单据不符的结论。
        const statusLabel = activeEntity?.status_map?.[res.data.status || ""] || res.data.status || "";
        message.success(`已补录 ${res.data.entity_label} ${res.data.key}${statusLabel ? `（${statusLabel}）` : ""}，已写入审计`);
      }
      gaps.reload();
      history.reload();
      requests.reload();
    } catch (caught: any) {
      // 后端拒绝的理由本身就是给人看的（"已关账""超过采购金额"），原样显示比"保存失败"有用得多
      message.error(caught.message || "提交失败");
    } finally {
      setBusy(false);
    }
  }

  const activeEntity = active ? entities[active.gap.entity] : null;

  /** 把字段的原始值翻成人能读的形式。
   *  往来单位存的是 id，直接显示会是一串 ULID；枚举存的是 code，直接显示是 received。
   *  「原值」这一栏的意义就是让人一眼认出改前是什么，翻不出来等于没显示。 */
  function readValue(field: Field, raw: unknown): string {
    if (raw === null || raw === undefined || raw === "") return "—";
    const text = String(raw);
    if (field.kind === "ref") {
      return schema.data?.partners.find((item) => item.value === text)?.label || text;
    }
    if (field.kind === "enum" && !Array.isArray(field.options)) {
      return field.options?.[text] || text;
    }
    return text;
  }

  /** 抽屉里渲染哪些字段：
   *  修正 → 后端告诉你 editable 有哪些（状态/关账都可能收窄）；
   *  补录 → 除单号外的全部字段，有默认值的先填上默认值。 */
  const drawerFields: Field[] = useMemo(() => {
    if (!activeEntity) return [];
    if (active.mode === "patch") {
      const editable = new Set(detail?.editable || []);
      return activeEntity.fields.filter((field) => field.name !== activeEntity.key && editable.has(field.name));
    }
    return activeEntity.fields.filter((field) => field.name !== activeEntity.key);
  }, [active, activeEntity, detail]);

  function renderInput(field: Field) {
    const value = values[field.name] ?? "";
    const onChange = (next: string) => setValues((prev) => ({ ...prev, [field.name]: next }));

    if (field.kind === "enum") {
      const options = Array.isArray(field.options)
        ? field.options.map((item) => ({ value: item, label: item }))
        : Object.entries(field.options || {}).map(([key, label]) => ({ value: key, label: `${label}（${key}）` }));
      return <Select style={{ width: "100%" }} value={value || undefined} options={options} onChange={onChange} allowClear />;
    }
    if (field.kind === "ref") {
      return (
        <Select
          style={{ width: "100%" }}
          value={value || undefined}
          showSearch
          optionFilterProp="label"
          options={(schema.data?.partners || []).map((item) => ({ value: item.value, label: `${item.label}（${item.type}）` }))}
          onChange={onChange}
        />
      );
    }
    if (field.name === "reason" || field.name === "diff_reason" || field.name === "remark") {
      return <Input.TextArea rows={2} value={value} onChange={(event) => onChange(event.target.value)} />;
    }
    const placeholder = field.kind === "date" ? "YYYY-MM-DD" : field.kind === "period" ? "YYYY-MM" : field.kind === "decimal" ? "0.00" : "";
    return <Input value={value} placeholder={placeholder} onChange={(event) => onChange(event.target.value)} />;
  }

  /** 手动入口：缺口清单是"系统告诉你去改什么"，这里是"我已经知道要改什么"。
   *  两条路都得有——财务打电话过来讲"那张单的供应商填错了"，不会先等你跑一遍巡检。 */
  function openManual() {
    const key = manualKey.trim();
    if (!key) {
      message.warning("先填单号，例如 PR-0017");
      return;
    }
    const entity = entities[manualEntity];
    if (!entity) return;
    open({
      code: "MANUAL",
      severity: "low",
      entity: manualEntity,
      target: key,
      title: `手工指定：${entity.label} ${key}`,
      detail: "这张单不是巡检出来的缺口，是你自己发现要改的。同样必须写原因、同样留改前改后。",
      fix_hint: "修正",
      action: "patch",
      prefill: {},
    });
  }

  function manualBar() {
    return (
      <Space style={{ marginBottom: 10 }} wrap>
        <Text type="secondary" style={{ fontSize: 12 }}>
          按单号直接处理：
        </Text>
        <Select
          size="small"
          style={{ width: 110 }}
          value={manualEntity}
          onChange={setManualEntity}
          options={(schema.data?.entities || []).map((item) => ({ value: item.entity, label: item.label }))}
        />
        <Input
          size="small"
          style={{ width: 150 }}
          placeholder="如 PR-0017"
          value={manualKey}
          onChange={(event) => setManualKey(event.target.value)}
          onPressEnter={openManual}
        />
        <Button size="small" onClick={openManual}>
          打开
        </Button>
      </Space>
    );
  }

  function gapTable() {
    const columns = [
      {
        title: "级别",
        dataIndex: "severity",
        width: 72,
        render: (value: string) => <Tag color={SEVERITY[value]?.color}>{SEVERITY[value]?.label || value}</Tag>,
      },
      {
        title: "类型",
        dataIndex: "code",
        width: 116,
        render: (value: string) => <Text style={{ fontSize: 12 }}>{GAP_LABEL[value] || value}</Text>,
      },
      {
        title: "单据",
        dataIndex: "target",
        width: 150,
        render: (value: string) => <Text code>{value}</Text>,
      },
      {
        title: "问题",
        dataIndex: "title",
        render: (value: string, row: Gap) => (
          <div>
            <div style={{ fontWeight: 500 }}>{value}</div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {row.detail}
            </Text>
          </div>
        ),
      },
      {
        title: "怎么处理",
        dataIndex: "fix_hint",
        width: 150,
        render: (value: string) => <Text type="secondary" style={{ fontSize: 12 }}>{value}</Text>,
      },
      {
        title: "",
        width: 92,
        render: (_: unknown, row: Gap) => {
          const supported = Boolean(entities[row.entity]);
          const creatable = row.action !== "create" || entities[row.entity]?.creatable;
          const disabled = !canFix || !supported || !creatable;
          return (
            <Button
              size="small"
              type={row.severity === "high" ? "primary" : "default"}
              disabled={disabled}
              onClick={() => open(row)}
              title={
                !canFix
                  ? "当前账号没有 finance:fix 权限，需要财务主管"
                  : !supported
                    ? "这类缺口要在货源与资金链路里处理"
                    : "打开处理表单"
              }
            >
              {row.action === "create" ? "补录" : "修正"}
            </Button>
          );
        },
      },
    ];
    return (
      <Table
        rowKey={(row) => `${row.code}-${row.target}`}
        size="small"
        dataSource={gaps.data?.items || []}
        columns={columns}
        pagination={{ pageSize: 20, showSizeChanger: false, hideOnSinglePage: true }}
        locale={{ emptyText: "没有缺口：该补的都补了，该对上的都对上了" }}
      />
    );
  }

  return (
    <FinPage loading={gaps.loading || schema.loading} error={gaps.error || schema.error} reload={gaps.reload} tip="正在巡检财务数据缺口…">
      {gaps.data && schema.data ? (
        <div>
          <PageTitle
            title="补录与修正"
            desc="数据没录进来、或者录错了，在这里改。每笔都必填原因、留改前改后，已关账的月份与已付款的金额仍然锁死。"
          />

          {!canFix ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="当前账号只能看缺口，不能改"
              description="「数据修正」是独立权限（finance:fix），只授予财务主管。录单和改单分成两个人，是为了让报表出错时能指出是谁在什么时候改的。"
            />
          ) : null}

          <KpiGrid cols={4}>
            <KpiCard title="待处理缺口" value={gaps.data.totals.count} suffix="项" hint="每条都指向一个具体单号" />
            <KpiCard
              title="高危缺口"
              value={gaps.data.totals.by_severity.high || 0}
              suffix="项"
              tone={(gaps.data.totals.by_severity.high || 0) > 0 ? "danger" : "normal"}
              hint="请款超采购 / 差额无原因 / 关账后未决"
            />
            <KpiCard
              title="待审批修正"
              value={requests.data?.totals.by_status.pending || 0}
              suffix="笔"
              tone={(requests.data?.totals.by_status.pending || 0) > 0 ? "warn" : "normal"}
              hint="批准前数据不动，仍显示原值"
            />
            <KpiCard
              title="累计改动"
              value={(history.data?.totals.patch || 0) + (history.data?.totals.create || 0)}
              suffix="笔"
              hint={`修正 ${history.data?.totals.patch || 0} + 补录 ${history.data?.totals.create || 0}`}
            />
          </KpiGrid>

          <Card
            size="small"
            title="缺口清单"
            extra={
              <Segmented
                size="small"
                value={severity}
                onChange={(value) => setSeverity(String(value))}
                options={[
                  { label: `全部 ${gaps.data.totals.count}`, value: "" },
                  { label: `高危 ${gaps.data.totals.by_severity.high || 0}`, value: "high" },
                  { label: `中 ${gaps.data.totals.by_severity.medium || 0}`, value: "medium" },
                  { label: `低 ${gaps.data.totals.by_severity.low || 0}`, value: "low" },
                ]}
              />
            }
          >
            {manualBar()}
            {gapTable()}
          </Card>

          <Card
            size="small"
            title="修正申请"
            style={{ marginTop: 12 }}
            extra={<Text type="secondary" style={{ fontSize: 12 }}>提交后由管理层（exec）批准，批准那一刻才写库</Text>}
          >
            <Table
              rowKey="request_no"
              size="small"
              dataSource={requests.data?.items || []}
              pagination={{ pageSize: 6, showSizeChanger: false, hideOnSinglePage: true }}
              locale={{ emptyText: "还没有修正申请：这里只放「等审批」和「批过/驳回过」的单" }}
              columns={[
                {
                  title: "申请号",
                  width: 190,
                  render: (_: unknown, row: FixRequest) => (
                    <Space direction="vertical" size={0}>
                      <Text code>{row.request_no}</Text>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.approval_no || "—"}
                      </Text>
                    </Space>
                  ),
                },
                {
                  title: "单据",
                  width: 170,
                  render: (_: unknown, row: FixRequest) => (
                    <Text>
                      {row.entity_label} <Text code>{row.key}</Text>
                    </Text>
                  ),
                },
                {
                  title: "要改成什么",
                  render: (_: unknown, row: FixRequest) => (
                    <Space size={4} wrap>
                      {row.changes.map((change) => (
                        <Text key={change.field} style={{ fontSize: 12 }}>
                          <Text type="secondary">{change.label || change.field}</Text> {String(change.before ?? "—")} →{" "}
                          {String(change.after ?? "—")}
                        </Text>
                      ))}
                    </Space>
                  ),
                },
                {
                  title: "状态",
                  dataIndex: "status",
                  width: 96,
                  render: (value: string, row: FixRequest) => <Tag color={REQUEST_COLOR[value]}>{row.status_label}</Tag>,
                },
                {
                  title: "谁提的 / 结果",
                  width: 220,
                  render: (_: unknown, row: FixRequest) => (
                    <Space direction="vertical" size={0}>
                      <Text style={{ fontSize: 12 }}>
                        {row.requested_by} · {row.requested_at ? row.requested_at.slice(0, 16).replace("T", " ") : "—"}
                      </Text>
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        {row.status === "applied"
                          ? `${row.applied_by || ""} 批准，已生效`
                          : row.result_note || "等管理层批复"}
                      </Text>
                    </Space>
                  ),
                },
              ]}
            />
          </Card>

          <Card size="small" title="修正留痕" style={{ marginTop: 12 }} extra={<Text type="secondary" style={{ fontSize: 12 }}>与审计页（P6）读同一份 action_log</Text>}>
            <Table
              rowKey="log_no"
              size="small"
              dataSource={history.data?.items || []}
              pagination={{ pageSize: 8, showSizeChanger: false, hideOnSinglePage: true }}
              locale={{ emptyText: "还没有人工改动记录" }}
              columns={[
                {
                  title: "动作",
                  dataIndex: "decision",
                  width: 100,
                  render: (value: string, row: HistoryItem) => <Tag color={DECISION_COLOR[value]}>{row.decision_label}</Tag>,
                },
                {
                  title: "对象",
                  width: 180,
                  render: (_: unknown, row: HistoryItem) => (
                    <Text>
                      {row.entity_label} <Text code>{row.target}</Text>
                    </Text>
                  ),
                },
                {
                  title: "改了什么",
                  render: (_: unknown, row: HistoryItem) =>
                    row.changes.length ? (
                      <Space size={4} wrap>
                        {row.changes.map((change) => (
                          <Text key={change.field} style={{ fontSize: 12 }}>
                            <Text type="secondary">{change.label || change.field}</Text> {String(change.before ?? "—")} → {String(change.after ?? "—")}
                          </Text>
                        ))}
                      </Space>
                    ) : (
                      // 补录没有"改前"，所以这里列补进去的关键内容，而不是把原因再抄一遍——
                      // 右边已经有原因列了，抄一遍等于这一列没有信息。
                      <Text style={{ fontSize: 12 }}>
                        {row.values?.title || "新增单据"}
                        {row.values?.amount ? ` · ${row.values.amount} ${row.values.currency || ""}` : ""}
                      </Text>
                    ),
                },
                { title: "原因", dataIndex: "reason", width: 260, render: (value: string) => <Text style={{ fontSize: 12 }}>{value}</Text> },
                { title: "谁 / 何时", width: 170, render: (_: unknown, row: HistoryItem) => <Text style={{ fontSize: 12 }}>{row.by} · {row.at ? row.at.slice(0, 16).replace("T", " ") : "—"}</Text> },
              ]}
            />
          </Card>

          <BasisNote>
            <Space direction="vertical" size={2}>
              {(schema.data.locked_notes || []).map((note) => (
                <span key={note}>· {note}</span>
              ))}
            </Space>
          </BasisNote>

          <Drawer
            open={Boolean(active)}
            width={680}
            onClose={() => setActive(null)}
            title={
              active ? (
                <Space>
                  <Tag color={active.mode === "create" ? "blue" : "orange"}>{active.mode === "create" ? "补录" : "修正"}</Tag>
                  <span>
                    {activeEntity?.label} <Text code>{active.gap.target}</Text>
                  </span>
                </Space>
              ) : null
            }
            destroyOnClose
          >
            {active ? (
              <div>
                <Alert
                  type="info"
                  showIcon
                  style={{ marginBottom: 12 }}
                  message={active.gap.title}
                  description={active.gap.detail}
                />

                {detail?.period_closed ? (
                  <Alert
                    type="error"
                    showIcon
                    style={{ marginBottom: 12 }}
                    message={`${detail.period} 已关账，这张单不能改`}
                    description="关账期间的利润是一个「数过的话」。要调整请做到当前开放期间，或先取消关账。"
                  />
                ) : null}

                {active.mode === "patch" && detail ? (
                  <Descriptions size="small" column={2} style={{ marginBottom: 12 }}>
                    <Descriptions.Item label="当前状态">{detail.status_label}</Descriptions.Item>
                    <Descriptions.Item label="归属期间">{detail.period}</Descriptions.Item>
                    <Descriptions.Item label="可改字段" span={2}>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {detail.editable.length ? detail.editable.join(" / ") : "当前状态下没有可改字段"}
                      </Text>
                    </Descriptions.Item>
                  </Descriptions>
                ) : null}

                <Space direction="vertical" size={12} style={{ width: "100%" }}>
                  {drawerFields.map((field) => {
                    const before = detail?.values[field.name];
                    const changed = active.mode === "patch" && detail && String(values[field.name] ?? "") !== String(before ?? "");
                    return (
                      // data-field 是给自动化断言用的锚点：这一页有十几个动态字段，
                      // 靠"第几个输入框"定位会在字段顺序变化时静默指错地方。
                      <div key={field.name} data-field={field.name}>
                        <div style={{ marginBottom: 4, display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 12 }}>
                          <Text strong style={{ fontSize: 13, flexShrink: 0 }}>
                            {field.label}
                            {field.required ? <Text type="danger"> *</Text> : null}
                          </Text>
                          {active.mode === "patch" ? (
                            // 原值可能很长（往来单位全名），限宽 + 省略号，靠 title 悬浮看全。
                            // 不限宽的话它会被抽屉边缘直接裁掉，看起来像"没显示"。
                            <Text
                              type="secondary"
                              style={{ fontSize: 12, maxWidth: 300, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                              title={`原值：${readValue(field, before)}`}
                            >
                              原值：{readValue(field, before)}
                            </Text>
                          ) : null}
                        </div>
                        {renderInput(field)}
                        {field.hint ? (
                          <Text type="secondary" style={{ fontSize: 11 }}>
                            {field.hint}
                          </Text>
                        ) : null}
                        {changed ? (
                          <Text style={{ fontSize: 11, color: "#d46b08" }}>
                            ← 将改为 {readValue(field, values[field.name]) || "（空）"}
                          </Text>
                        ) : null}
                      </div>
                    );
                  })}

                  <div data-field="__reason__">
                    <div style={{ marginBottom: 4 }}>
                      <Text strong style={{ fontSize: 13 }}>
                        原因
                        <Text type="danger"> *</Text>
                      </Text>
                      <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
                        至少 {schema.data.min_reason} 个字，会写进审计
                      </Text>
                    </div>
                    <Input.TextArea
                      rows={3}
                      value={reason}
                      onChange={(event) => setReason(event.target.value)}
                      placeholder="原来是什么、为什么错了、按什么改成现在这样"
                    />
                  </div>
                </Space>

                <Space style={{ marginTop: 16 }} wrap>
                  <Button type="primary" loading={busy} disabled={!canFix || Boolean(detail?.period_closed)} onClick={submit}>
                    {active.mode === "patch" ? "提交审批" : "提交"}
                  </Button>
                  <Button onClick={() => setActive(null)}>取消</Button>
                  {active.mode === "patch" ? (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      将提交 {Object.keys(diff()).length} 个字段，经管理层批准后生效
                    </Text>
                  ) : (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      补录是新增单据，提交即写入
                    </Text>
                  )}
                </Space>

                {result ? (
                  <Card size="small" title={active.mode === "patch" ? "已提交审批（数据尚未变更）" : "已写入"} style={{ marginTop: 16 }}>
                    {result.request_no ? (
                      <Descriptions size="small" column={2} style={{ marginBottom: 8 }}>
                        <Descriptions.Item label="申请号">{result.request_no}</Descriptions.Item>
                        <Descriptions.Item label="审批单">{result.approval_no || "—"}</Descriptions.Item>
                        <Descriptions.Item label="单据">
                          {result.entity_label} <Text code>{result.key}</Text>
                        </Descriptions.Item>
                        <Descriptions.Item label="状态">
                          <Tag color="gold">待审批</Tag>
                        </Descriptions.Item>
                        <Descriptions.Item label="接下来" span={2}>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {result.note || "管理层批准后才会真正写入，审批期间单据保持原值。可在审批页（P6）按单号查进度。"}
                          </Text>
                        </Descriptions.Item>
                      </Descriptions>
                    ) : null}
                    {result.values ? (
                      <Descriptions size="small" column={2} style={{ marginBottom: 8 }}>
                        <Descriptions.Item label="单号">{result.key}</Descriptions.Item>
                        <Descriptions.Item label="状态">{statusLabelOf(activeEntity, result.status)}</Descriptions.Item>
                        <Descriptions.Item label="归属期间">{result.period || "—"}</Descriptions.Item>
                        <Descriptions.Item label="操作人">{result.audit_by}</Descriptions.Item>
                        <Descriptions.Item label="已进审计" span={2}>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            改前改后与原因都写进了 action_log，审计页按「财务数据补录」可筛到
                          </Text>
                        </Descriptions.Item>
                      </Descriptions>
                    ) : null}
                    {result.changes?.length ? (
                      <Descriptions size="small" column={1} style={{ marginBottom: 8 }}>
                        {result.changes.map((change) => (
                          <Descriptions.Item key={change.field} label={change.label || change.field}>
                            <Text delete type="secondary">{String(change.before ?? "—")}</Text>
                            <Text> → </Text>
                            <Text strong>{String(change.after ?? "—")}</Text>
                          </Descriptions.Item>
                        ))}
                      </Descriptions>
                    ) : null}
                    {result.derived?.length ? (
                      <Paragraph style={{ marginBottom: 8 }}>
                        <Text type="secondary" style={{ fontSize: 12 }}>连带重算：</Text>
                        {result.derived.map((item) => (
                          <Tag key={item.field}>
                            {item.field} {item.before === null ? "" : `${String(item.before)} → `}
                            {String(item.after)}
                          </Tag>
                        ))}
                      </Paragraph>
                    ) : null}
                    {result.verify?.length ? (
                      <Space direction="vertical" size={2} style={{ width: "100%" }}>
                        {result.verify.map((check) => (
                          <Text key={check.label} style={{ fontSize: 12 }}>
                            {check.ok ? "✓" : "✗"} {check.label}
                            <Text type="secondary"> · {check.detail}</Text>
                          </Text>
                        ))}
                      </Space>
                    ) : null}
                    {result.warning ? (
                      <Alert type="warning" showIcon style={{ marginTop: 8 }} message={result.warning} />
                    ) : null}
                  </Card>
                ) : null}
              </div>
            ) : null}
          </Drawer>
        </div>
      ) : null}
    </FinPage>
  );
}
