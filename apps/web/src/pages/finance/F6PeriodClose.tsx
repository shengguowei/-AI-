import { useEffect, useState } from "react";
import { App as AntApp, Card, Col, Descriptions, Popconfirm, Row, Space, Tag, Typography } from "antd";
import { CheckCircleFilled, CloseCircleFilled } from "@ant-design/icons";
import { api } from "../../api/client";
import { PageTitle } from "../../components/AgentOutput";
import { useAuth } from "../../auth/AuthProvider";
import { BasisNote, FinPage, MoneyText, StatusTag, fmt, pct, useFin } from "./shared";

const { Text } = Typography;

type Money = { amount: string; currency: string };
type Check = { key: string; label: string; passed: boolean; detail: string };
type Period = {
  period: string;
  status: string;
  status_label: string;
  closed_at: string | null;
  closed_by: string | null;
  note: string | null;
  checkpoint: Record<string, string> | null;
  trial: {
    revenue: Money;
    cost: Money;
    platform_fee: Money;
    ad_fee: Money;
    expense: Money;
    gross_profit: Money;
    net_profit: Money;
  };
  checks: Check[];
  can_close: boolean;
};
type Payload = { business_date: string; items: Period[]; current_period: string; can_settle: boolean; note: string };

const STATUS_MAP = {
  open: { label: "进行中", color: "blue" },
  checking: { label: "试算中", color: "orange" },
  closed: { label: "已关账", color: "green" },
};

export default function F6PeriodClose() {
  const { has } = useAuth();
  const { message } = AntApp.useApp();
  const { data, error, loading, reload } = useFin<Payload>("/finance/periods");
  const [active, setActive] = useState<string>("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!active && data?.items.length) setActive(data.items[0].period);
  }, [data, active]);

  const current = data?.items.find((item) => item.period === active) || data?.items[0];

  const close = async () => {
    if (!current) return;
    setBusy(true);
    try {
      await api.post(`/finance/periods/${current.period}/close`);
      message.success(`${current.period} 已关账`);
      reload();
    } catch (caught) {
      message.error((caught as { message?: string }).message || "关账失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <FinPage loading={loading} error={error} reload={reload} tip="正在试算各期间…">
      {data ? (
        <div>
          <PageTitle
            title="结账"
            desc={`当前期间 ${data.current_period}。关账前先看右侧四项校验：收入大于 0、成本不高于收入、利润恒等式成立、期间内无未付清请款单。不平就不让关。`}
          />

          <Row gutter={[12, 12]}>
            <Col xs={24} lg={8}>
              <Card size="small" title="会计期间">
                <Space direction="vertical" size={8} style={{ width: "100%" }}>
                  {data.items.map((item) => {
                    const selected = item.period === current?.period;
                    return (
                      <div
                        key={item.period}
                        onClick={() => setActive(item.period)}
                        style={{
                          cursor: "pointer",
                          padding: "10px 12px",
                          borderRadius: 8,
                          border: `1px solid ${selected ? "#1f5fbf" : "rgba(0,0,0,0.06)"}`,
                          background: selected ? "rgba(31,95,191,0.05)" : "transparent",
                        }}
                      >
                        <Space size={8} style={{ justifyContent: "space-between", width: "100%" }}>
                          <Text strong className="mono">
                            {item.period}
                          </Text>
                          <StatusTag value={item.status} map={STATUS_MAP} />
                        </Space>
                        <div style={{ marginTop: 4 }}>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            净利 {fmt(item.trial.net_profit.amount)} {item.trial.net_profit.currency} · 收入{" "}
                            {fmt(item.trial.revenue.amount)}
                          </Text>
                        </div>
                      </div>
                    );
                  })}
                </Space>
              </Card>
            </Col>

            <Col xs={24} lg={16}>
              {current ? (
                <Card
                  size="small"
                  title={
                    <Space size={8}>
                      <span>{current.period} 试算</span>
                      <StatusTag value={current.status} map={STATUS_MAP} />
                      {current.closed_at ? (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {current.closed_by} 于 {current.closed_at.slice(0, 10)} 关账
                        </Text>
                      ) : null}
                    </Space>
                  }
                  extra={
                    current.status === "closed" ? (
                      <Tag bordered={false} color="green">
                        已关账，历史报表不再变动
                      </Tag>
                    ) : has("finance:settle") ? (
                      <Popconfirm
                        title={`确认关闭 ${current.period}？`}
                        description="关账后当期数字固定，补录的单据不回写本期报表。"
                        okText="关账"
                        cancelText="取消"
                        onConfirm={close}
                        disabled={!current.can_close}
                      >
                        <button type="button" className="todo-action" disabled={!current.can_close || busy}>
                          {busy ? "关账中…" : current.can_close ? "关账" : "校验未通过，不能关账"}
                        </button>
                      </Popconfirm>
                    ) : (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        需「结算与关账」权限
                      </Text>
                    )
                  }
                >
                  <Descriptions size="small" column={2} bordered styles={{ label: { width: 110 } }}>
                    <Descriptions.Item label="收入（净）">
                      <MoneyText value={current.trial.revenue} />
                    </Descriptions.Item>
                    <Descriptions.Item label="成本">
                      <MoneyText value={current.trial.cost} />
                    </Descriptions.Item>
                    <Descriptions.Item label="毛利">
                      <Text strong>
                        <MoneyText value={current.trial.gross_profit} />
                      </Text>
                    </Descriptions.Item>
                    <Descriptions.Item label="毛利率">
                      {Number(current.trial.revenue.amount)
                        ? pct(Number(current.trial.gross_profit.amount) / Number(current.trial.revenue.amount))
                        : "—"}
                    </Descriptions.Item>
                    <Descriptions.Item label="平台佣金">
                      <MoneyText value={current.trial.platform_fee} />
                    </Descriptions.Item>
                    <Descriptions.Item label="广告费">
                      <MoneyText value={current.trial.ad_fee} />
                    </Descriptions.Item>
                    <Descriptions.Item label="其他费用">
                      <MoneyText value={current.trial.expense} />
                    </Descriptions.Item>
                    <Descriptions.Item label="净利">
                      <Text strong type={Number(current.trial.net_profit.amount) < 0 ? "danger" : undefined}>
                        <MoneyText value={current.trial.net_profit} />
                      </Text>
                    </Descriptions.Item>
                  </Descriptions>

                  <div style={{ marginTop: 12 }}>
                    <Text strong>关账校验</Text>
                    <div style={{ marginTop: 6 }}>
                      {current.checks.map((check) => (
                        <div key={check.key} className="check-line">
                          {check.passed ? (
                            <CheckCircleFilled style={{ color: "#389e0d" }} />
                          ) : (
                            <CloseCircleFilled style={{ color: "#cf1322" }} />
                          )}
                          <div>
                            <div>{check.label}</div>
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {check.detail}
                            </Text>
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>

                  {current.checkpoint ? (
                    <div style={{ marginTop: 12 }}>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        关账点：{current.checkpoint.gross_sales} {current.checkpoint.currency} ·{" "}
                        {current.checkpoint.snapshot_policy}
                      </Text>
                    </div>
                  ) : null}
                </Card>
              ) : null}
            </Col>
          </Row>

          <BasisNote>{data.note}</BasisNote>
        </div>
      ) : null}
    </FinPage>
  );
}
