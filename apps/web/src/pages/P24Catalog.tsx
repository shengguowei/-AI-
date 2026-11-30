import { useMemo, useState } from "react";
import { Alert, Button, Card, Col, Input, Modal, Row, Select, Space, Table, Tabs, Tag, Typography, message } from "antd";
import { SyncOutlined } from "@ant-design/icons";
import { api, fetchData } from "../api/client";
import { useAuth } from "../auth/AuthProvider";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard, MoneyText } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import CompetitorPanel from "./CompetitorPanel";
import SalesDiagnosisPanel from "./SalesDiagnosisPanel";

const { Text } = Typography;

/**
 * 商品与刊登（对应商业 ERP 的「商品管理」组）。
 *
 * 五块内容：Listing、刊登看板、A+ 内容、库存同步、FBA 费差异。
 * 放在一页而不是五个页面，是因为它们回答的是同一个问题——**这个品现在能不能卖、
 * 卖得对不对**。拆开会让运营在五个标签页之间来回跳，而每跳一次就丢一次上下文。
 *
 * 两处刻意不按"列表 + 编辑"做：
 * 1. 上下架要给原因，上架要查库存——没有库存还上架，等于让客户下单后发不出货；
 * 2. 库存同步只记录"谁在什么时候采过"，不假装从平台拉了数（本系统没接 SP-API）。
 */

type ListingRow = {
  listing_no: string;
  sku: string;
  store_name: string;
  marketplace: string;
  msku: string | null;
  asin: string | null;
  title: string | null;
  price: number;
  currency: string;
  status: string;
  a_plus_status: string;
  description_status: string;
  sync_status: string;
  synced_at: string | null;
  available_qty: number;
  can_go_live: boolean;
  needs_content?: boolean;
};

type ListingsData = {
  items: ListingRow[];
  summary: { total: number; live: number; paused: number; draft: number; needs_attention: number; stale_sync: number };
};

type PublishData = {
  groups: { ready: ListingRow[]; content_missing: ListingRow[]; paused: ListingRow[]; live: ListingRow[] };
  summary: { ready: number; content_missing: number; paused: number; live: number; needs_content: number };
};

type FeeDiffData = {
  items: {
    shipment_no: string | null;
    sku: string;
    title: string | null;
    qty_shipped: number;
    qty_received: number;
    qty_short: number;
    unit_cost: number;
    loss_usd: number;
    claim_no: string | null;
    claim_status: string;
    window_end: string | null;
    days_left: number | null;
    urgent: boolean;
  }[];
  summary: { line_count: number; total_short_qty: number; total_loss_usd: number; urgent_count: number; no_claim_count: number };
  basis: string;
};

const STATUS_TAG: Record<string, { color: string; text: string }> = {
  live: { color: "green", text: "在售" },
  paused: { color: "orange", text: "已暂停" },
  draft: { color: "default", text: "草稿" },
  delisted: { color: "red", text: "已下架" },
};

const APLUS_TAG: Record<string, { color: string; text: string }> = {
  live: { color: "green", text: "在线" },
  draft: { color: "processing", text: "审核中" },
  rejected: { color: "red", text: "被驳回" },
  none: { color: "default", text: "未创建" },
};

const SYNC_TAG: Record<string, { color: string; text: string }> = {
  idle: { color: "green", text: "正常" },
  syncing: { color: "processing", text: "同步中" },
  stale: { color: "orange", text: "已滞后" },
  failed: { color: "red", text: "失败" },
};

export default function P24Catalog({ initialTab }: { initialTab?: string }) {
  const { has } = useAuth();
  // 入口按权限隐藏而不是点了再 403：没有 competitor:read 的角色看到按钮会反复点，
  // 每次弹一个权限错误，比看不到入口更让人以为系统坏了。
  const canCompetitor = has("competitor:read");
  const [tab, setTab] = useState(initialTab || "listing");
  // 点 SKU 把它带进下方的诊断面板。用 key 强制重挂而不是传 prop：
  // 面板内部用 useState 记住输入框，父层改 prop 不会让已输入的内容跟着变。
  const [diagnoseSku, setDiagnoseSku] = useState<string>("");
  const [competitorSku, setCompetitorSku] = useState<string>("");
  const [keyword, setKeyword] = useState("");
  const [statusFilter, setStatusFilter] = useState<string | undefined>();
  const [busy, setBusy] = useState<string | null>(null);

  // 请求层只接受固定 path，查询串在这里拼：拼错的话参数会被静默丢掉，
  // 页面看起来"筛选没生效"而不是报错，所以统一用 URLSearchParams 而不是手写模板。
  const query = new URLSearchParams();
  if (keyword) query.set("keyword", keyword);
  if (statusFilter) query.set("status", statusFilter);
  const queryString = query.toString();

  const listings = useAsync<ListingsData>(
    () => fetchData<ListingsData>(`/catalog-ops/listings${queryString ? `?${queryString}` : ""}`),
    [queryString],
  );
  const publish = useAsync<PublishData>(() => fetchData<PublishData>("/catalog-ops/publish-board"), []);
  const feeDiff = useAsync<FeeDiffData>(() => fetchData<FeeDiffData>("/catalog-ops/fba-fee-diff"), []);

  // 一次拿全「已确认」的竞品目标，按 own_sku 数出每个 Listing 绑了几个。
  // 逐行请求会变成 N+1 次调用；这里只多一次请求，且没有权限时直接不发。
  const competitors = useAsync<{ items: { id: string; own_sku: string | null }[] }>(
    () =>
      canCompetitor
        ? fetchData<{ items: { id: string; own_sku: string | null }[] }>("/competitors/targets?status=confirmed")
        : Promise.resolve({ items: [] }),
    [canCompetitor],
  );
  const competitorCount = useMemo(() => {
    const counter = new Map<string, number>();
    for (const item of competitors.data?.items || []) {
      if (!item.own_sku) continue;
      counter.set(item.own_sku, (counter.get(item.own_sku) || 0) + 1);
    }
    return counter;
  }, [competitors.data]);

  const refresh = () => {
    listings.reload();
    publish.reload();
  };

  const changeStatus = async (row: ListingRow, next: "live" | "paused") => {
    if (next === "live" && !row.can_go_live) {
      message.error(`${row.sku} 可用库存为 0，不能上架（上架会让客户下单后发不出货）`);
      return;
    }
    if (next === "paused") {
      let reason = "";
      Modal.confirm({
        title: `暂停 ${row.sku} @ ${row.store_name}`,
        content: (
          <Input.TextArea
            rows={3}
            placeholder="下架原因（至少 4 个字），会进审计"
            onChange={(event) => {
              reason = event.target.value;
            }}
          />
        ),
        onOk: async () => {
          setBusy(row.listing_no);
          try {
            await api.post(`/catalog-ops/listings/${row.listing_no}/status`, { status: next, reason });
            message.success("已暂停");
            refresh();
          } catch (error) {
            message.error((error as { message?: string }).message || "操作失败");
          } finally {
            setBusy(null);
          }
        },
      });
      return;
    }
    setBusy(row.listing_no);
    try {
      await api.post(`/catalog-ops/listings/${row.listing_no}/status`, { status: next });
      message.success("已上架");
      refresh();
    } catch (error) {
      message.error((error as { message?: string }).message || "操作失败");
    } finally {
      setBusy(null);
    }
  };

  const submitAPlus = async (row: ListingRow) => {
    setBusy(row.listing_no);
    try {
      const { data: result } = await api.post<{ note: string }>(`/catalog-ops/listings/${row.listing_no}/a-plus`, {
        note: "运营重新提交",
      });
      message.success(result.note);
      refresh();
    } catch (error) {
      message.error((error as { message?: string }).message || "提交失败");
    } finally {
      setBusy(null);
    }
  };

  const triggerSync = async (row: ListingRow) => {
    setBusy(row.listing_no);
    try {
      const { data: result } = await api.post<{ note: string }>(`/catalog-ops/listings/${row.listing_no}/sync`);
      message.success(result.note);
      refresh();
    } catch (error) {
      message.error((error as { message?: string }).message || "同步失败");
    } finally {
      setBusy(null);
    }
  };

  if (listings.loading && !listings.data) return <LoadingState />;
  if (listings.error) return <ErrorState error={listings.error} onRetry={listings.reload} />;

  const summary = listings.data!.summary;

  const baseColumns = [
    {
      title: "SKU",
      dataIndex: "sku",
      width: 130,
      render: (value: string) => (
        <Space size={4}>
          <Text strong>{value}</Text>
          <Button type="link" size="small" style={{ padding: 0 }} onClick={() => setDiagnoseSku(value)}>
            诊断
          </Button>
        </Space>
      ),
    },
    { title: "店铺", dataIndex: "store_name", width: 150 },
    {
      title: "售价",
      dataIndex: "price",
      width: 110,
      align: "right" as const,
      // 币种不能拼进 `MoneyText` 的 value：它内部是 `Number(value)` 再格式化，
      // 传 "48.10 USD" 会得到 NaN，整列售价显示成 "NaN"。金额与币种分两段渲染。
      render: (value: number, row: ListingRow) => (
        <Space size={4}>
          <MoneyText value={Number(value).toFixed(2)} />
          <Text type="secondary" style={{ fontSize: 12 }}>{row.currency}</Text>
        </Space>
      ),
    },
    {
      title: "可用库存",
      dataIndex: "available_qty",
      width: 100,
      align: "right" as const,
      render: (value: number) =>
        value > 0 ? value : <Text type="danger">0</Text>,
    },
  ];

  const listingTable = (
    <Table<ListingRow>
      rowKey="listing_no"
      size="small"
      dataSource={listings.data!.items}
      pagination={{ pageSize: 12, hideOnSinglePage: true }}
      columns={[
        ...baseColumns,
        {
          title: "状态",
          dataIndex: "status",
          width: 100,
          render: (value: string) => <Tag color={STATUS_TAG[value]?.color}>{STATUS_TAG[value]?.text || value}</Tag>,
        },
        {
          title: "A+",
          dataIndex: "a_plus_status",
          width: 100,
          render: (value: string) => <Tag color={APLUS_TAG[value]?.color}>{APLUS_TAG[value]?.text || value}</Tag>,
        },
        {
          title: "库存同步",
          dataIndex: "sync_status",
          width: 150,
          render: (value: string, row: ListingRow) => (
            <Space size={4}>
              <Tag color={SYNC_TAG[value]?.color}>{SYNC_TAG[value]?.text || value}</Tag>
              {row.synced_at ? <Text type="secondary" style={{ fontSize: 12 }}>{row.synced_at.slice(5, 16).replace("T", " ")}</Text> : null}
            </Space>
          ),
        },
        ...(canCompetitor
          ? [
              {
                title: "竞品",
                width: 96,
                render: (_: unknown, row: ListingRow) => {
                  const count = competitorCount.get(row.sku) || 0;
                  // 0 个也保留入口：点开是「怎么绑定竞品」的引导，比一个点不动的灰按钮有用
                  return (
                    <Button
                      size="small"
                      type={count ? "link" : "text"}
                      style={{ padding: 0 }}
                      onClick={() => setCompetitorSku(row.sku)}
                    >
                      {count ? `对标 ${count}` : "对标"}
                    </Button>
                  );
                },
              },
            ]
          : []),
        {
          title: "操作",
          width: 170,
          render: (_: unknown, row: ListingRow) => (
            <Space size={4}>
              {row.status === "live" ? (
                <Button size="small" loading={busy === row.listing_no} onClick={() => changeStatus(row, "paused")}>
                  暂停
                </Button>
              ) : (
                <Button size="small" type="primary" ghost loading={busy === row.listing_no} onClick={() => changeStatus(row, "live")}>
                  上架
                </Button>
              )}
              <Button size="small" icon={<SyncOutlined />} loading={busy === row.listing_no} onClick={() => triggerSync(row)}>
                采集
              </Button>
            </Space>
          ),
        },
      ]}
    />
  );

  const groupBlock = (title: string, rows: ListingRow[], hint: string, color: string) => (
    <Card
      size="small"
      title={
        <Space>
          <Tag color={color}>{rows.length}</Tag>
          <span>{title}</span>
        </Space>
      }
      style={{ marginBottom: 12 }}
    >
      <Text type="secondary">{hint}</Text>
      <Table<ListingRow>
        style={{ marginTop: 8 }}
        rowKey="listing_no"
        size="small"
        pagination={false}
        dataSource={rows}
        columns={[
          { title: "SKU", dataIndex: "sku", width: 110 },
          { title: "店铺", dataIndex: "store_name", width: 150 },
          {
            title: "内容",
            width: 180,
            render: (_: unknown, row: ListingRow) => (
              <Space size={4}>
                <Tag color={APLUS_TAG[row.a_plus_status]?.color}>A+ {APLUS_TAG[row.a_plus_status]?.text}</Tag>
                <Tag color={row.description_status === "live" ? "green" : "default"}>
                  描述 {row.description_status === "live" ? "齐" : "缺"}
                </Tag>
              </Space>
            ),
          },
          {
            title: "",
            width: 110,
            render: (_: unknown, row: ListingRow) =>
              row.status === "live" ? null : (
                <Button size="small" type="link" onClick={() => changeStatus(row, "live")} disabled={!row.can_go_live}>
                  {row.can_go_live ? "上架" : "无库存"}
                </Button>
              ),
          },
        ]}
      />
    </Card>
  );

  const publishTab = publish.data ? (
    <>
      {groupBlock("待补内容", publish.data.groups.content_missing, "草稿或已暂停，且 A+/描述不齐——这些上不了线，卡在内容上", "orange")}
      {groupBlock("可发布", publish.data.groups.ready, "内容齐备的草稿，库存到位就能上架", "blue")}
      {groupBlock("已暂停", publish.data.groups.paused, "缺货或违规下架，恢复前先确认原因", "red")}
      {groupBlock("在售", publish.data.groups.live, "已经在卖；注意其中的内容缺失项（A+ 被驳回是常见组合）", "green")}
    </>
  ) : (
    <LoadingState />
  );

  const aplusTab = (
    <Table<ListingRow>
      rowKey="listing_no"
      size="small"
      dataSource={listings.data!.items.filter((row) => row.a_plus_status !== "live")}
      pagination={false}
      locale={{ emptyText: "所有 Listing 的 A+ 都已在线" }}
      columns={[
        ...baseColumns.slice(0, 3),
        {
          title: "A+ 状态",
          dataIndex: "a_plus_status",
          width: 120,
          render: (value: string) => <Tag color={APLUS_TAG[value]?.color}>{APLUS_TAG[value]?.text || value}</Tag>,
        },
        { title: "五点描述", dataIndex: "description_status", width: 110 },
        {
          title: "",
          width: 110,
          render: (_: unknown, row: ListingRow) =>
            row.a_plus_status === "draft" ? (
              <Text type="secondary">审核中</Text>
            ) : (
              <Button size="small" loading={busy === row.listing_no} onClick={() => submitAPlus(row)}>
                {row.a_plus_status === "rejected" ? "重新提交" : "提交"}
              </Button>
            ),
        },
      ]}
    />
  );

  const syncTab = (
    <>
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="这里的「采集」只记录时间，不会真的从平台拉数"
        description="本系统未接亚马逊 SP-API。点击后把「数据截至」推进到现在，并写一条运营日志；库存数字仍需人工回填。假装同步过比不同步更危险——补货建议会拿着假新鲜的数字去算净需求。"
      />
      <Table<ListingRow>
        rowKey="listing_no"
        size="small"
        dataSource={listings.data!.items}
        pagination={false}
        columns={[
          ...baseColumns.slice(0, 3),
          {
            title: "同步状态",
            dataIndex: "sync_status",
            width: 120,
            render: (value: string) => <Tag color={SYNC_TAG[value]?.color}>{SYNC_TAG[value]?.text || value}</Tag>,
          },
          {
            title: "数据截至",
            dataIndex: "synced_at",
            width: 180,
            render: (value: string | null) => (value ? value.slice(0, 16).replace("T", " ") : <Text type="danger">从未采集</Text>),
          },
          {
            title: "",
            width: 100,
            render: (_: unknown, row: ListingRow) => (
              <Button size="small" loading={busy === row.listing_no} onClick={() => triggerSync(row)}>
                采集
              </Button>
            ),
          },
        ]}
      />
    </>
  );

  const feeTab = feeDiff.data ? (
    <>
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 12 }}
        message={feeDiff.data.basis}
        description="按售价计会把损失放大 2–3 倍：售价里含毛利，而索赔时平台只认货值。"
      />
      <Table
        rowKey={(row) => `${row.shipment_no}-${row.sku}`}
        size="small"
        dataSource={feeDiff.data.items}
        pagination={{ pageSize: 10, hideOnSinglePage: true }}
        columns={[
          { title: "货件", dataIndex: "shipment_no", width: 140 },
          { title: "SKU", dataIndex: "sku", width: 110 },
          { title: "实发", dataIndex: "qty_shipped", width: 80, align: "right" as const },
          { title: "平台接收", dataIndex: "qty_received", width: 100, align: "right" as const },
          {
            title: "短收",
            dataIndex: "qty_short",
            width: 80,
            align: "right" as const,
            render: (value: number) => <Text type="danger">{value}</Text>,
          },
          {
            title: "货值损失",
            dataIndex: "loss_usd",
            width: 110,
            align: "right" as const,
            render: (value: number) => <MoneyText value={`$${value.toFixed(2)}`} />,
          },
          {
            title: "索赔",
            width: 200,
            render: (_: unknown, row: FeeDiffData["items"][number]) =>
              row.claim_no ? (
                <Space size={4}>
                  <Text>{row.claim_no}</Text>
                  <Tag color={row.claim_status === "expired" ? "red" : "blue"}>{row.claim_status}</Tag>
                </Space>
              ) : (
                <Tag color="red">未开索赔</Tag>
              ),
          },
          {
            title: "窗口剩余",
            dataIndex: "days_left",
            width: 110,
            align: "right" as const,
            render: (value: number | null) =>
              value === null ? <Text type="secondary">—</Text> : value <= 30 ? <Text type="danger">{value} 天</Text> : <span>{value} 天</span>,
          },
        ]}
      />
    </>
  ) : (
    <LoadingState />
  );

  return (
    <div>
      <PageTitle title="商品与刊登" desc="Listing、刊登看板、A+ 内容、库存同步与 FBA 接收差异" />
      <Row gutter={12} style={{ marginBottom: 12 }}>
        <Col span={4}>
          <KpiCard title="在售" value={summary.live} suffix="个" hint={`共 ${summary.total} 个 Listing`} />
        </Col>
        <Col span={4}>
          <KpiCard title="已暂停" value={summary.paused} suffix="个" hint="缺货或违规" />
        </Col>
        <Col span={5}>
          <KpiCard title="内容待修" value={summary.needs_attention} suffix="个" hint="A+ 被驳回或描述缺失" />
        </Col>
        <Col span={5}>
          <KpiCard title="同步滞后" value={summary.stale_sync} suffix="个" hint="数字不可用于补货判断" />
        </Col>
        <Col span={6}>
          <KpiCard
            title="FBA 短收货值"
            value={feeDiff.data ? `$${feeDiff.data.summary.total_loss_usd.toFixed(2)}` : "—"}
            hint={feeDiff.data ? `${feeDiff.data.summary.urgent_count} 条需尽快处理` : ""}
          />
        </Col>
      </Row>
      <Card size="small">
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            {
              key: "listing",
              label: `Listing（${summary.total}）`,
              children: (
                <>
                  <Space style={{ marginBottom: 12 }}>
                    <Input.Search placeholder="SKU / ASIN / MSKU / 标题" style={{ width: 260 }} onSearch={setKeyword} allowClear />
                    <Select
                      placeholder="全部状态"
                      allowClear
                      style={{ width: 130 }}
                      value={statusFilter}
                      onChange={setStatusFilter}
                      options={[
                        { value: "live", label: "在售" },
                        { value: "paused", label: "已暂停" },
                        { value: "draft", label: "草稿" },
                      ]}
                    />
                  </Space>
                  {listingTable}
                  <SalesDiagnosisPanel key={diagnoseSku || "auto"} sku={diagnoseSku} />
                  {canCompetitor && competitorSku ? (
                    <CompetitorPanel key={competitorSku} sku={competitorSku} />
                  ) : null}
                </>
              ),
            },
            { key: "publish", label: "刊登看板", children: publishTab },
            { key: "aplus", label: "A+ 内容", children: aplusTab },
            { key: "sync", label: "库存同步", children: syncTab },
            { key: "fba", label: "FBA 费差异", children: feeTab },
          ]}
        />
      </Card>
    </div>
  );
}
