import { useState } from "react";
import { App as AntApp, Card, Empty, Segmented, Space, Table, Tag, Typography } from "antd";
import { api } from "../../api/client";
import { PageTitle } from "../../components/AgentOutput";
import { useAuth } from "../../auth/AuthProvider";
import { KpiCard } from "../../components/ui";
import { BasisNote, FinPage, KpiGrid, MoneyBlockView, MoneyText, StatusTag, fmt, useFin } from "./shared";

const { Text } = Typography;

type Block = {
  by_currency: Record<string, string>;
  usd_total: string;
  unconverted: Record<string, string>;
  fx_date: string | null;
  unconverted_note: string | null;
};

type Item = {
  req_no: string;
  title: string;
  category: string;
  category_label: string;
  partner: { name: string; currency: string; settlement_days?: number };
  dept_code: string;
  amount: { amount: string; currency: string };
  status: string;
  status_label: string;
  applicant: string;
  apply_date: string;
  due_date: string;
  overdue_days: number;
  invoice_status: string;
  linked_no: string | null;
  reason: string | null;
};

type Group = { key: string; label: string; hint: string; count: number; amount: Block; items: Item[] };

type Pool = {
  business_date: string;
  groups: Group[];
  totals: { count: number; amount: Block; draft_amount: Block };
  note: string;
};

const STATUS_MAP = {
  draft: { label: "草稿", color: "default" },
  pending: { label: "待审批", color: "orange" },
  approved: { label: "已批准待付款", color: "blue" },
  paid: { label: "已付款", color: "green" },
  rejected: { label: "已驳回", color: "red" },
};

const INVOICE_MAP: Record<string, { label: string; color: string }> = {
  none: { label: "无需发票", color: "default" },
  pending: { label: "待收票", color: "orange" },
  received: { label: "已收票", color: "green" },
};

export default function F1PayPool({ onNavigate }: { onNavigate: (key: string) => void }) {
  const { has } = useAuth();
  const { message } = AntApp.useApp();
  const [tab, setTab] = useState<string>("overdue");
  const [busy, setBusy] = useState<string>("");
  const { data, error, loading, reload } = useFin<Pool>("/finance/payables/pool");
  const canSettle = has("finance:settle");
  const canDraft = has("finance:draft");

  const act = async (reqNo: string, action: string, label: string) => {
    setBusy(`${reqNo}-${action}`);
    try {
      await api.post(`/finance/payment-requests/${reqNo}/transition`, { action });
      message.success(`${reqNo} ${label}成功`);
      reload();
    } catch (caught) {
      message.error((caught as { message?: string }).message || `${label}失败`);
    } finally {
      setBusy("");
    }
  };

  const groups = data?.groups || [];
  const active = groups.find((group) => group.key === tab) || groups[0];

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在汇总未付清请款单…">
      {data ? (
        <div>
          <PageTitle
            title="请款池"
            desc={`业务日期 ${data.business_date}（演示时钟）。未付清的单子都在这里，按紧急度分组：先处理逾期，再看本周到期。`}
          />

          <KpiGrid cols={4}>
            {groups.map((group) => (
              <div key={group.key} onClick={() => setTab(group.key)} style={{ cursor: "pointer" }}>
                <KpiCard
                  title={`${group.label}（${group.count} 张）`}
                  value={group.count}
                  suffix="张"
                  tone={group.key === "overdue" && group.count > 0 ? "danger" : group.key === "this_week" ? "warn" : "normal"}
                  hint={group.hint}
                />
              </div>
            ))}
          </KpiGrid>

          <Card
            size="small"
            title={
              <Space size={10}>
                <Segmented
                  size="small"
                  value={active?.key}
                  onChange={(value) => setTab(String(value))}
                  options={groups.map((group) => ({ label: `${group.label} ${group.count}`, value: group.key }))}
                />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {active?.hint}
                </Text>
              </Space>
            }
            extra={
              <Space size={6}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  本组金额
                </Text>
                <MoneyBlockView block={active?.amount} size={14} />
              </Space>
            }
          >
            {!active || active.items.length === 0 ? (
              <Empty description="这一组没有单据" image={Empty.PRESENTED_IMAGE_SIMPLE} />
            ) : (
              <Table<Item>
                size="small"
                rowKey="req_no"
                dataSource={active.items}
                pagination={false}
                scroll={{ x: 1080 }}
                columns={[
                  {
                    title: "请款单",
                    dataIndex: "req_no",
                    width: 150,
                    render: (value: string, row) => (
                      <div>
                        <div className="mono">{value}</div>
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          {row.apply_date} 申请
                        </Text>
                      </div>
                    ),
                  },
                  {
                    title: "事由",
                    dataIndex: "title",
                    render: (value: string, row) => (
                      <div>
                        <div>{value}</div>
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          {row.category_label}
                          {row.linked_no ? ` · 关联 ${row.linked_no}` : ""}
                          {row.reason ? ` · ${row.reason}` : ""}
                        </Text>
                      </div>
                    ),
                  },
                  {
                    title: "往来单位",
                    dataIndex: "partner",
                    width: 200,
                    render: (value: { name: string; settlement_days?: number }) => (
                      <div>
                        <div>{value.name}</div>
                        <Text type="secondary" style={{ fontSize: 11 }}>
                          账期 {value.settlement_days ?? "—"} 天
                        </Text>
                      </div>
                    ),
                  },
                  { title: "金额", dataIndex: "amount", width: 140, align: "right", render: (value) => <MoneyText value={value} /> },
                  {
                    title: "到期日",
                    dataIndex: "due_date",
                    width: 130,
                    render: (value: string, row) => (
                      <div>
                        <div className="mono">{value}</div>
                        {row.overdue_days > 0 ? (
                          <Tag bordered={false} color="red">
                            逾期 {row.overdue_days} 天
                          </Tag>
                        ) : null}
                      </div>
                    ),
                  },
                  { title: "状态", dataIndex: "status", width: 130, render: (value: string) => <StatusTag value={value} map={STATUS_MAP} /> },
                  {
                    title: "发票",
                    dataIndex: "invoice_status",
                    width: 100,
                    render: (value: string) => <StatusTag value={value} map={INVOICE_MAP} />,
                  },
                  {
                    title: "操作",
                    key: "action",
                    width: 150,
                    render: (_value, row) => {
                      const buttons: { key: string; label: string; action: string }[] = [];
                      if (row.status === "draft" && canDraft) buttons.push({ key: "submit", label: "提交审批", action: "submit" });
                      if (row.status === "pending" && canSettle)
                        buttons.push({ key: "approve", label: "批准", action: "approve" }, { key: "reject", label: "驳回", action: "reject" });
                      if (row.status === "approved" && canSettle) buttons.push({ key: "pay", label: "登记付款", action: "pay" });
                      if (buttons.length === 0)
                        return (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {row.status === "approved" && !canSettle ? "需「结算与关账」权限" : "无待办动作"}
                          </Text>
                        );
                      return (
                        <Space size={4} wrap>
                          {buttons.map((button) => (
                            <button
                              key={button.key}
                              type="button"
                              className="todo-action"
                              disabled={busy === `${row.req_no}-${button.action}`}
                              onClick={() => act(row.req_no, button.action, button.label)}
                            >
                              {busy === `${row.req_no}-${button.action}` ? "处理中…" : button.label}
                            </button>
                          ))}
                        </Space>
                      );
                    },
                  },
                ]}
              />
            )}
          </Card>

          <div style={{ marginTop: 10 }}>
            <Space size={16} wrap>
              <Text type="secondary" style={{ fontSize: 12 }}>
                未付合计（不含草稿）
              </Text>
              <MoneyBlockView block={data.totals.amount} size={14} />
              <button type="button" className="todo-action" onClick={() => onNavigate("f2")}>
                看全部请款单台账
              </button>
            </Space>
          </div>

          <BasisNote>{data.note}</BasisNote>
        </div>
      ) : null}
    </FinPage>
  );
}
