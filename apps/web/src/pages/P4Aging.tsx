import { useEffect, useMemo, useState } from "react";
import { Alert, Button, Card, Col, Empty, Row, Select, Space, Table, Tag, Typography, message } from "antd";
import { api, runAgent, type AgentOutput, type Envelope, type Evidence, type PositionRow } from "../api/client";
import { AgentOutputView, PageTitle } from "../components/AgentOutput";
import { ErrorState } from "../components/StateViews";
import { useRevision } from "../components/useRevision";
import { EChart, KpiCard } from "../components/ui";

const { Text } = Typography;

const OPTION_LABELS: Record<string, string> = {
  keep: "维持现状",
  transfer: "调拨至 WH-B",
  discount: "站内 8 折",
  bundle: "捆绑销售",
  refurbish: "返修",
  remove: "移除至海外仓",
};

export default function P4Aging() {
  const [matrix, setMatrix] = useState<any>(null);
  const [batches, setBatches] = useState<PositionRow[]>([]);
  const [selectedBatches, setSelectedBatches] = useState<string[]>([]);
  const [options, setOptions] = useState<string[]>(["keep", "transfer", "discount", "remove"]);
  const [simulate, setSimulate] = useState<any>(null);
  const [result, setResult] = useState<Envelope<AgentOutput> | null>(null);
  const revision = useRevision(result, setResult);
  const [loading, setLoading] = useState(false);

  const loadMatrix = () => {
    Promise.all([api.get<any>("/aging/matrix?warehouse_code=WH-A"), api.get<any[]>("/aging/batches?warehouse_code=WH-A")])
      .then(([matrixRes, batchRes]) => {
        setMatrix(matrixRes.data);
        setBatches(batchRes.data);
      })
      .catch((error) => message.error(error.message));
  };

  useEffect(loadMatrix, []);

  const [runError, setRunError] = useState<unknown | null>(null);
  const [simError, setSimError] = useState<unknown | null>(null);

  // A3 的分析对象不能写死：真正压仓的往往不是 SKU-A。
  // 取「超龄件数最多」的 SKU，保证点开页面跑出来的是最该处置的那一批货。
  const focusSku = useMemo(() => {
    const tally: Record<string, number> = {};
    for (const item of batches) {
      if (item.age_days <= 90) continue;
      const qty = item.available_qty + item.reserved_qty + item.unsellable_qty + item.frozen_qty;
      tally[item.sku] = (tally[item.sku] || 0) + qty;
    }
    const ranked = Object.entries(tally).sort((a, b) => b[1] - a[1]);
    return ranked[0]?.[0] || "SKU-A";
  }, [batches]);

  // 默认只勾选该 SKU 的超龄批次：试算与 A3 分析必须是同一批货，
  // 否则「跑 SKU-D 的分析、算 4 个 SKU 的回收」两处口径对不上。
  useEffect(() => {
    if (!batches.length) return;
    setSelectedBatches(
      batches.filter((item) => item.sku === focusSku && item.age_days > 90).map((item) => item.batch_id),
    );
  }, [batches, focusSku]);

  const run = async () => {
    setLoading(true);
    setRunError(null);
    try {
      const res = await runAgent("aging_disposition", { sku: focusSku, warehouse_code: "WH-A", age_threshold_days: 90 });
      setResult(res);
      message.success(`库龄诊断完成（分析对象 ${focusSku}）`);
    } catch (error: any) {
      setRunError(error);
      message.error(`${error.code || ""} ${error.message}`);
    } finally {
      setLoading(false);
    }
  };

  const doSimulate = async () => {
    try {
      const res = await api.post<any>("/aging/disposition/simulate", {
        batch_ids: selectedBatches,
        options,
        warehouse_code: "WH-A",
      });
      setSimError(null);
      setSimulate(res.data);
      message.success("净回收对比已生成");
    } catch (error: any) {
      // 不可售禁入促销是硬规则：接口层直接 422。
      // 原来只弹一个 toast，3 秒后就没影了，用户再点一次还是不懂为什么被拒——
      // 现在把完整原因留在卡片里，直到下一次模拟成功才清掉。
      setSimulate(null);
      setSimError(error);
      message.error(`${error.code}：${error.message}`);
    }
  };

  const chartOption = useMemo(() => {
    const buckets = matrix?.buckets || [];
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 48, right: 18, top: 24, bottom: 30 },
      xAxis: { type: "category", data: buckets.map((item: any) => item.key) },
      yAxis: { type: "value", name: "件" },
      series: [
        {
          type: "bar",
          name: "在库数量",
          data: buckets.map((item: any) => item.qty),
          itemStyle: { color: "#1f5fbf" },
          label: { show: true, position: "top", fontSize: 11 },
        },
        {
          type: "bar",
          name: "其中不可售",
          data: buckets.map((item: any) => item.unsellable_qty),
          itemStyle: { color: "#fa8c16" },
        },
      ],
    };
  }, [matrix]);

  return (
    <div>
      <PageTitle
        title="P4 库龄与处置（A3）"
        desc="库龄按批次首次入库日计算，调拨与退货都不重置计龄。不可售库存禁止进入促销池，只能返修或移除。"
      />

      <Row gutter={[12, 12]}>
        <Col xs={12} md={5}>
          <KpiCard title="在库总量" value={matrix?.totals?.on_hand_qty ?? "—"} suffix="件" />
        </Col>
        <Col xs={12} md={5}>
          <KpiCard title="占用资金" value={matrix ? Number(matrix.totals.amount.amount).toLocaleString() : "—"} suffix="USD" />
        </Col>
        <Col xs={12} md={5}>
          <KpiCard title="超 90 天" value={matrix?.buckets?.[3]?.qty ?? 0} suffix="件" tone="warn" hint="全仓合计，跨 SKU" />
        </Col>
        <Col xs={12} md={5}>
          <KpiCard
            title="30 天持有成本"
            value={matrix ? Number(matrix.totals.holding_cost_30d.amount).toLocaleString() : "—"}
            suffix="USD"
            hint="金额 × 28% × 30/365，向下取整到 10"
          />
        </Col>
        <Col xs={12} md={4}>
          <KpiCard title="口径" value="双口径" hint="平台库龄 / 全链路库龄分列" />
        </Col>
      </Row>

      <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
        <Col xs={24} lg={11}>
          <Card size="small" title="库龄分桶">
            <EChart option={chartOption as any} height={240} />
          </Card>
        </Col>
        <Col xs={24} lg={13}>
          <Card
            size="small"
            title="处置方案净回收对比"
            extra={
              <Space>
                <Select
                  mode="multiple"
                  size="small"
                  style={{ minWidth: 220 }}
                  value={options}
                  onChange={setOptions}
                  options={Object.entries(OPTION_LABELS).map(([value, label]) => ({ value, label }))}
                />
                <Button size="small" type="primary" onClick={doSimulate}>
                  试算
                </Button>
              </Space>
            }
            styles={{ body: { padding: simulate ? 0 : 12 } }}
          >
            {simError ? <ErrorState error={simError} compact onRetry={doSimulate} /> : null}
            {simulate ? (
              <>
                <Table
                  size="small"
                  rowKey="code"
                  dataSource={simulate.options}
                  pagination={false}
                  columns={[
                    { title: "#", dataIndex: "rank", width: 46 },
                    { title: "方案", dataIndex: "label" },
                    { title: "数量", dataIndex: "qty", width: 76 },
                    {
                      title: "净回收",
                      dataIndex: "net_recovery",
                      width: 110,
                      render: (value: string) => Number(value).toLocaleString(),
                    },
                    { title: "完成天数", dataIndex: "days", width: 86 },
                    {
                      title: "结论",
                      dataIndex: "feasible",
                      width: 90,
                      render: (value: boolean) => (value ? <Tag color="green">可行</Tag> : <Tag color="red">不可行</Tag>),
                    },
                  ]}
                />
                {simulate.excluded?.length ? (
                  <Alert
                    style={{ margin: 12 }}
                    type="warning"
                    showIcon
                    message={`已排除不可售 ${simulate.excluded.reduce((sum: number, item: any) => sum + item.qty, 0)} 件：不可售库存禁止进入促销池`}
                    description={simulate.excluded.map((item: any) => `${item.batch_no || item.batch_id}（${item.qty} 件）`).join("、")}
                  />
                ) : null}
              </>
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择处置方式后点「试算」：净回收 = 数量 × 单价 × 折价 − 处置成本" />
            )}
          </Card>
        </Col>
      </Row>

      <Card size="small" title="批次明细（勾选后参与试算）" style={{ marginTop: 12 }} styles={{ body: { padding: 0 } }}>
        <Table
          size="small"
          rowKey="batch_id"
          dataSource={batches}
          pagination={false}
          scroll={{ x: 900 }}
          rowSelection={{ selectedRowKeys: selectedBatches, onChange: (keys) => setSelectedBatches(keys as string[]) }}
          columns={[
            { title: "批次", dataIndex: "batch_no", width: 150, render: (value: string, row: any) => value || row.batch_id.slice(-6) },
            { title: "可售", dataIndex: "available_qty", width: 80 },
            { title: "预留", dataIndex: "reserved_qty", width: 80 },
            { title: "不可售", dataIndex: "unsellable_qty", width: 90 },
            {
              title: "库龄（天）",
              dataIndex: "age_days",
              width: 110,
              render: (value: number) => <Text type={value > 90 ? "danger" : undefined}>{value}</Text>,
            },
            { title: "平台口径", dataIndex: "age_days_platform", width: 100 },
            { title: "首次入库", dataIndex: "first_received_at", width: 120, render: (value: string) => value.slice(0, 10) },
            {
              title: "金额",
              dataIndex: "amount",
              width: 110,
              render: (value: string) => Number(value).toLocaleString(),
            },
          ]}
        />
      </Card>

      <div style={{ marginTop: 12 }}>
        {runError ? <ErrorState error={runError} onRetry={run} /> : null}
        <Button type="primary" loading={loading} onClick={run} style={{ marginBottom: 12 }}>
          运行 A3（生成处置建议与审批草稿）
        </Button>
        <AgentOutputView
          output={result?.data || null}
          onEvidence={(row: Evidence) => {
            api
              .get<any>(`/evidence/${encodeURIComponent(row.id || row.source_pk)}`)
              .then((res) => message.info(`证据来源：${res.data.source.table}`))
              .catch((error) => message.error(error.message));
          }}
        />
      </div>
      {revision.revisionPanel}
    </div>
  );
}
