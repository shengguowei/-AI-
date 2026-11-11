import { useState } from "react";
import { Alert, Button, Card, Col, Input, Modal, Row, Space, Table, Tabs, Tag, Tooltip, Typography, message } from "antd";
import { api, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, MoneyText } from "../components/ui";
import { useAsync } from "../hooks/useAsync";

const { Text } = Typography;

/**
 * NFe 电子发票（巴西）。
 *
 * 与财务的内部发票台账（F7）刻意分开：NFe 是**法定凭证**，有签发号、CFOP 税则编码、
 * 买方税号，作废要留理由并受 24 小时时限约束。内部台账记的是"我们记了这笔票"，
 * 两者对不上时，缺的是税不是账。塞进一张表，对账时无法区分"没开票"与"开了没登记"。
 *
 * 作废权限只给财务主管（`finance:fix`）：运营能看发票状态，但不能作废法定凭证。
 */

type NfeRow = {
  nfe_no: string;
  access_key: string | null;
  order_no: string | null;
  store_name: string;
  buyer_doc: string | null;
  currency: string;
  amount: number;
  tax_amount: number;
  cfop: string | null;
  status: string;
  reject_reason: string | null;
  issued_at: string | null;
  cancelled_at: string | null;
  can_cancel: boolean;
};

type NfeData = {
  items: NfeRow[];
  summary: { total: number; issued: number; cancelled: number; rejected: number; draft: number; amount: number; tax: number };
  cancel_window_hours: number;
};

const NFE_STATUS: Record<string, { color: string; text: string }> = {
  issued: { color: "green", text: "已签发" },
  cancelled: { color: "default", text: "已作废" },
  rejected: { color: "red", text: "被驳回" },
  draft: { color: "processing", text: "待签发" },
};

export default function P29Nfe({ initialTab }: { initialTab?: string }) {
  const [tab, setTab] = useState(initialTab || "all");
  const [cancelTarget, setCancelTarget] = useState<NfeRow | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<string | null>(null);

  const statusQuery = tab === "all" ? "" : `?status=${tab}`;
  const data = useAsync<NfeData>(() => fetchData<NfeData>(`/ops-center/nfe${statusQuery}`), [statusQuery]);

  const cancel = async () => {
    if (!cancelTarget) return;
    if (reason.trim().length < 4) {
      message.error("作废理由至少 4 个字");
      return;
    }
    setBusy(cancelTarget.nfe_no);
    try {
      await api.post(`/ops-center/nfe/${cancelTarget.nfe_no}/cancel`, { reason });
      message.success("已作废");
      setCancelTarget(null);
      setReason("");
      data.reload();
    } catch (error) {
      message.error((error as { message?: string }).message || "作废失败");
    } finally {
      setBusy(null);
    }
  };

  if (data.loading && !data.data) return <LoadingState />;
  if (data.error) return <ErrorState error={data.error} onRetry={data.reload} />;

  const summary = data.data!.summary;

  const table = (
    <Table<NfeRow>
      rowKey="nfe_no"
      size="small"
      dataSource={data.data!.items}
      pagination={{ pageSize: 12, hideOnSinglePage: true }}
      columns={[
        {
          title: "发票号",
          dataIndex: "nfe_no",
          width: 140,
          render: (value: string) => <Text copyable={{ text: value }}>{value}</Text>,
        },
        {
          title: "关联订单",
          dataIndex: "order_no",
          width: 130,
          render: (value: string | null) => value || <Text type="secondary">—</Text>,
        },
        { title: "店铺", dataIndex: "store_name", width: 150 },
        {
          title: "金额",
          dataIndex: "amount",
          width: 120,
          align: "right" as const,
          render: (value: number, row: NfeRow) => <MoneyText value={`${value.toFixed(2)} ${row.currency}`} />,
        },
        {
          title: "税额",
          dataIndex: "tax_amount",
          width: 100,
          align: "right" as const,
          render: (value: number) => value.toFixed(2),
        },
        { title: "CFOP", dataIndex: "cfop", width: 80 },
        {
          title: "状态",
          dataIndex: "status",
          width: 110,
          render: (value: string, row: NfeRow) => (
            <Tooltip title={row.reject_reason || undefined}>
              <Tag color={NFE_STATUS[value]?.color}>{NFE_STATUS[value]?.text || value}</Tag>
            </Tooltip>
          ),
        },
        {
          title: "签发时间",
          dataIndex: "issued_at",
          width: 150,
          render: (value: string | null) => (value ? value.slice(0, 16).replace("T", " ") : "—"),
        },
        {
          title: "",
          width: 90,
          render: (_: unknown, row: NfeRow) =>
            row.can_cancel ? (
              <Button size="small" danger type="link" onClick={() => setCancelTarget(row)}>
                作废
              </Button>
            ) : row.status === "issued" ? (
              <Tooltip title={`超过 ${data.data!.cancel_window_hours} 小时作废时限，只能开红字发票冲销`}>
                <Text type="secondary">已超时</Text>
              </Tooltip>
            ) : null,
        },
      ]}
    />
  );

  return (
    <div>
      <PageTitle title="NFe 电子发票" desc="巴西法定凭证：签发、作废与驳回原因" />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard title="已签发" value={summary.issued} suffix="张" hint={`开票金额 ${summary.amount.toFixed(2)} BRL`} />
        </Col>
        <Col span={4}>
          <KpiCard title="税额合计" value={summary.tax.toFixed(2)} suffix="BRL" hint="按已签发口径" />
        </Col>
        <Col span={4}>
          <KpiCard title="被驳回" value={summary.rejected} suffix="张" hint="税号 / CFOP 类错误" />
        </Col>
        <Col span={4}>
          <KpiCard title="已作废" value={summary.cancelled} suffix="张" hint="作废必须留理由" />
        </Col>
        <Col span={4}>
          <KpiCard title="待签发" value={summary.draft} suffix="张" />
        </Col>
        <Col span={4}>
          <KpiCard title="作废时限" value={data.data!.cancel_window_hours} suffix="小时" hint="超时只能红冲" />
        </Col>
      </Row>

      <Card size="small">
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            { key: "all", label: "全部", children: table },
            { key: "issued", label: "已签发", children: table },
            { key: "draft", label: "待签发", children: table },
            { key: "rejected", label: "被驳回", children: table },
            { key: "cancelled", label: "已作废", children: table },
          ]}
        />
      </Card>

      <Modal
        title={cancelTarget ? `作废 ${cancelTarget.nfe_no}` : ""}
        open={Boolean(cancelTarget)}
        onCancel={() => setCancelTarget(null)}
        onOk={cancel}
        confirmLoading={busy === cancelTarget?.nfe_no}
        okText="确认作废"
        okButtonProps={{ danger: true }}
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="作废是法定动作，不可撤销"
          description={`签发后 ${data.data!.cancel_window_hours} 小时内可作废，超时只能开红字发票冲销。`}
        />
        <Space direction="vertical" style={{ width: "100%" }}>
          <div>
            <Text type="secondary">金额</Text>
            <div>
              {cancelTarget ? `${cancelTarget.amount.toFixed(2)} ${cancelTarget.currency}` : ""}
            </div>
          </div>
          <div>
            <Text type="secondary">作废理由（至少 4 个字）</Text>
            <Input.TextArea rows={3} value={reason} onChange={(event) => setReason(event.target.value)} />
          </div>
        </Space>
      </Modal>
    </div>
  );
}
