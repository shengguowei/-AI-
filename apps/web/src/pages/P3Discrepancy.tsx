import { useEffect, useState } from "react";
import { Alert, Button, Card, Col, Descriptions, InputNumber, Row, Select, Space, Table, Tag, Typography, message } from "antd";
import { api, runAgent, type AgentOutput, type Envelope, type Evidence } from "../api/client";
import { AgentOutputView, PageTitle } from "../components/AgentOutput";
import { useRevision } from "../components/useRevision";
import { ErrorState } from "../components/StateViews";
import { JsonBlock, KpiCard } from "../components/ui";

const { Text } = Typography;

export default function P3Discrepancy() {
  const [cases, setCases] = useState<any[]>([]);
  const [skus, setSkus] = useState<string[]>([]);
  const [sku, setSku] = useState("SKU-A");
  const [warehouse, setWarehouse] = useState("WH-A");
  const [windowDays, setWindowDays] = useState(7);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<Envelope<AgentOutput> | null>(null);
  const revision = useRevision(result, setResult);
  const [timeline, setTimeline] = useState<any[] | null>(null);

  const loadCases = () => {
    api
      .get<any[]>("/discrepancies")
      .then((res) => setCases(res.data))
      .catch(() => undefined);
    // SKU 下拉从实时库存扫描结果里取，不再硬编码 SKU-A/SKU-B：
    // 数据集扩到 8 个 SKU 后，硬编码会让新增 SKU 在差异页选不到。
    api
      .get<{ items: { sku: string }[] }>("/replenishment/risks")
      .then((res) => setSkus([...new Set(res.data.items.map((item) => item.sku))].sort()))
      .catch(() => undefined);
  };

  useEffect(loadCases, []);

  const [runError, setRunError] = useState<unknown | null>(null);

  const run = async () => {
    setLoading(true);
    setRunError(null);
    try {
      const res = await runAgent("discrepancy", { sku, warehouse_code: warehouse, window_days: windowDays });
      setResult(res);
      loadCases();
      message.success("差异诊断完成：只给差异与假设，不给结论性定性");
    } catch (error: any) {
      setRunError(error);
      message.error(`${error.code || ""} ${error.message}`);
    } finally {
      setLoading(false);
    }
  };

  const extra = result?.data.extra || {};

  return (
    <div>
      <PageTitle
        title="P3 账实差异排查（A2）"
        desc="差异未复核前只能称差异。系统只给出归因假设与反证条件，调账走审批，任何情况下不由 Agent 直接改账。"
      />

      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap size={10}>
          <span>SKU</span>
          <Select
            style={{ width: 120 }}
            value={sku}
            onChange={setSku}
            options={(skus.length ? skus : ["SKU-A", "SKU-B"]).map((item) => ({ value: item, label: item }))}
          />
          <span>仓库</span>
          <Select
            style={{ width: 100 }}
            value={warehouse}
            onChange={setWarehouse}
            options={[
              { value: "WH-A", label: "WH-A" },
              { value: "WH-B", label: "WH-B" },
            ]}
          />
          <span>排查窗口</span>
          <InputNumber min={1} max={30} value={windowDays} onChange={(value) => setWindowDays(Number(value || 7))} />
          <Button type="primary" loading={loading} onClick={run}>
            运行 A2
          </Button>
          <Button onClick={loadCases}>刷新差异单</Button>
        </Space>
      </Card>

      {runError ? <ErrorState error={runError} onRetry={run} /> : null}

      {result ? (
        <>
          <Row gutter={[12, 12]}>
            <Col xs={12} md={5}>
              <KpiCard title="账面数量" value={extra.book_qty} suffix="件" />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard title="实盘数量" value={extra.actual_qty} suffix="件" />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard
                title="差异"
                value={extra.diff_qty}
                suffix="件"
                tone={extra.diff_qty ? "danger" : "normal"}
                hint="未复核，不定性"
              />
            </Col>
            <Col xs={12} md={5}>
              <KpiCard title="差异金额" value={extra.diff_amount} suffix="USD" tone="warn" />
            </Col>
            <Col xs={12} md={4}>
              <KpiCard title="账实可信度" value={extra.trust_score} tone={extra.trust_score < 0.8 ? "danger" : "normal"} />
            </Col>
          </Row>

          <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
            <Col xs={24} lg={10}>
              <Card size="small" title="口径说明（为什么账面 120 与快照可售 100 不同）">
                <JsonBlock value={extra.calibers} maxHeight={200} />
              </Card>
            </Col>
            <Col xs={24} lg={14}>
              <Card size="small" title="已生成的复核工单" styles={{ body: { padding: 0 } }}>
                <Table
                  size="small"
                  rowKey={(row) => row.case_id || row.case_no || String(Math.random())}
                  dataSource={cases}
                  pagination={false}
                  locale={{ emptyText: "暂无差异单" }}
                  columns={[
                    { title: "差异单", dataIndex: "case_no", width: 150 },
                    { title: "SKU", dataIndex: "sku", width: 90 },
                    { title: "差异", dataIndex: "diff_qty", width: 80 },
                    { title: "状态", dataIndex: "status", width: 100, render: (value: string) => <Tag>{value}</Tag> },
                    {
                      title: "时间线",
                      width: 90,
                      render: (_: unknown, row: any) => (
                        <a
                          onClick={() =>
                            api
                              .get<any[]>(`/discrepancies/${row.case_id}/timeline`)
                              .then((res) => setTimeline(res.data))
                              .catch((error) => message.error(error.message))
                          }
                        >
                          查看
                        </a>
                      ),
                    },
                  ]}
                />
                {timeline ? (
                  <div style={{ padding: 12 }}>
                    <Descriptions size="small" column={1} title="处理时间线">
                      {timeline.map((item: any, index: number) => (
                        <Descriptions.Item key={index} label={item.at || item.time || `#${index + 1}`}>
                          {item.event || item.note || JSON.stringify(item)}
                        </Descriptions.Item>
                      ))}
                    </Descriptions>
                  </div>
                ) : null}
              </Card>
            </Col>
          </Row>

          <div style={{ marginTop: 12 }}>
            <AgentOutputView
              output={result.data}
              runId={revision.canRevise ? result.meta.run_id : null}
              onRevise={revision.canRevise ? revision.openRevision : undefined}
              onEvidence={(row: Evidence) => {
                api
                  .get<any>(`/evidence/${encodeURIComponent(row.id || row.source_pk)}`)
                  .then((res) => message.info(`${res.data.source.table} 行已反查到，见控制台`))
                  .catch((error) => message.error(error.message));
              }}
            />
          </div>
        </>
      ) : (
        <Alert
          type="info"
          showIcon
          message="点「运行 A2」：会用盘点事件 + 6 类候选假设（预留未释放 / 收货少记 / 扫码缺失 / 跨系统回执缺失 / 重复扣减 / 移库未同步）打分排序"
        />
      )}

      {cases.length === 0 && result ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          提示：差异单在当前快照下为空，说明本次差异已被闭环，或尚未生成。
        </Text>
      ) : null}
      {revision.revisionPanel}
    </div>
  );
}
