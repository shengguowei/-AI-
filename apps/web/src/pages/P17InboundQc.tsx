import { useCallback, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Drawer,
  Empty,
  Input,
  Modal,
  Progress,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { api } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { useAsync } from "../hooks/useAsync";
import { useAuth } from "../auth/AuthProvider";

const { Text, Paragraph } = Typography;

/**
 * 入库质检卡点（八关 + 三条回流）。
 *
 * 这一页回答两个问题，而且只回答这两个：
 * ① 这批货走到第几关了，卡在谁那里；
 * ② 为什么要卡它（哪一关、什么原因、走哪条回流）。
 *
 * 因此表格里不放"金额""供应商"这类别处能看的信息，只放进度与卡点；
 * 而抽屉里必须把每一关的判定口径原文写出来——判不合格的人要对着口径点，
 * 而不是凭印象点。
 */

type GateRow = {
  code: string;
  phase: "pre_ship" | "receiving";
  phase_label: string;
  seq: number;
  name: string;
  requirement: string;
  default_route: string;
  allowed_routes: string[];
  result: "pass" | "fail" | "na" | "pending";
  attempt_no: number;
  checked_by: string | null;
  checked_at: string | null;
  note: string | null;
  evidence: Record<string, unknown>;
  blocking: boolean;
};

type QcCase = {
  case_no: string;
  gate_code: string;
  gate_name: string;
  phase: string;
  route: "rework" | "investigation" | "rejection";
  route_label: string;
  route_description: string;
  reason_code: string;
  reason_label: string;
  detail: string;
  reopen_gate: string;
  status: string;
  resolution: string | null;
  opened_by: string;
  opened_at: string | null;
  closed_by: string | null;
  closed_at: string | null;
};

type LineRow = {
  line_id: string;
  po_no: string;
  sku: string;
  warehouse_code: string;
  qty_ordered: number;
  qty_shipped: number;
  qty_received: number;
  expected_arrival_date: string | null;
  qc_state: string;
  qc_state_label: string;
  qc_cycle: number;
  passed_count: number;
  total_count: number;
  blocking_gate: string | null;
  blocking_gate_name: string | null;
  case: QcCase | null;
  can_release: boolean;
};

type LineDetail = LineRow & {
  gates: GateRow[];
  case: QcCase | null;
};

type LineList = {
  items: LineRow[];
  summary: {
    total: number;
    blocked: number;
    by_state: { code: string; label: string; count: number }[];
  };
};

type GateDef = {
  phases: { phase: string; label: string; gates: GateRow[] }[];
  routes: { code: string; label: string; description: string }[];
  reasons: { code: string; label: string }[];
  states: { code: string; label: string }[];
  rule: string;
};

const STATE_COLOR: Record<string, string> = {
  pre_ship_qc: "blue",
  ready_to_ship: "geekblue",
  in_transit: "cyan",
  receiving_qc: "geekblue",
  ready_for_listing: "gold",
  sellable: "green",
  rework: "orange",
  investigating: "volcano",
  rejected: "red",
};

const RESULT_TAG: Record<GateRow["result"], { color: string; text: string }> = {
  pass: { color: "green", text: "通过" },
  fail: { color: "red", text: "不合格" },
  na: { color: "default", text: "不适用" },
  pending: { color: "default", text: "待检" },
};

/** 当前状态下，允许执行的是哪一关。状态机在服务端也拦，这里只是把按钮点亮。 */
const ACTIVE_STATE: Record<string, string> = {
  pre_ship_qc: "pre_ship",
  receiving_qc: "receiving",
};

export default function P17InboundQc() {
  const { has } = useAuth();
  const canAct = has("inbound:qc");
  const [stateFilter, setStateFilter] = useState<string | undefined>(undefined);
  const [openId, setOpenId] = useState<string | null>(null);
  const [detail, setDetail] = useState<LineDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [busy, setBusy] = useState(false);

  // 不合格弹窗
  const [failGate, setFailGate] = useState<GateRow | null>(null);
  const [failReason, setFailReason] = useState<string>("");
  const [failRoute, setFailRoute] = useState<string>("");
  const [failDetail, setFailDetail] = useState("");

  // 关闭异常弹窗
  const [resolving, setResolving] = useState<QcCase | null>(null);
  const [resolution, setResolution] = useState("");

  const load = useCallback(async (): Promise<LineList> => {
    const res = await api.get<LineList>(`/inbound-qc/lines?limit=200${stateFilter ? `&state=${stateFilter}` : ""}`);
    return res.data;
  }, [stateFilter]);
  const { data, error, loading, reload } = useAsync<LineList>(load, [stateFilter]);

  const defs = useAsync<GateDef>(
    useCallback(async () => (await api.get<GateDef>("/inbound-qc/gates")).data, []),
    [],
  );

  const openLine = useCallback(async (lineId: string) => {
    setOpenId(lineId);
    setDetailLoading(true);
    try {
      const res = await api.get<LineDetail>(`/inbound-qc/lines/${lineId}`);
      setDetail(res.data);
    } catch (err) {
      message.error((err as Error).message || "加载卡点明细失败");
    } finally {
      setDetailLoading(false);
    }
  }, []);

  const refresh = useCallback(async () => {
    await reload();
    if (openId) await openLine(openId);
  }, [openId, openLine, reload]);

  const act = useCallback(
    async (fn: () => Promise<unknown>, okText: string) => {
      setBusy(true);
      try {
        await fn();
        message.success(okText);
        await refresh();
      } catch (err) {
        // 服务端的 409 带着具体原因（卡在哪一关、缺哪一级），原样展示比"操作失败"有用
        message.error((err as Error).message || "操作失败");
      } finally {
        setBusy(false);
      }
    },
    [refresh],
  );

  const check = (gate: GateRow, result: "pass" | "na") =>
    act(
      () =>
        api.post(`/inbound-qc/lines/${openId}/check`, {
          gate_code: gate.code,
          result,
          evidence: result === "na" ? { reason: "本批不适用" } : {},
          note: result === "na" ? "整批同款，无外箱标" : null,
        }),
      `「${gate.name}」已登记为${result === "pass" ? "通过" : "不适用"}`,
    );

  const submitFail = () =>
    act(async () => {
      if (!failGate) return;
      if (!failReason) throw new Error("请选择不合格原因：它决定回流路径与统计口径");
      await api.post(`/inbound-qc/lines/${openId}/check`, {
        gate_code: failGate.code,
        result: "fail",
        reason_code: failReason,
        route: failRoute || failGate.default_route,
        detail: failDetail || undefined,
      });
      setFailGate(null);
      setFailReason("");
      setFailRoute("");
      setFailDetail("");
    }, "已判不合格，异常单已建立");

  const submitResolve = () =>
    act(async () => {
      if (!resolving) return;
      if (resolution.trim().length < 2) throw new Error("请写明处置结论");
      await api.post(`/inbound-qc/cases/${resolving.case_no}/resolve`, { resolution: resolution.trim() });
      setResolving(null);
      setResolution("");
    }, "异常单已关闭");

  const summary = data?.summary;
  const rows = data?.items || [];

  const activePhase = detail ? ACTIVE_STATE[detail.qc_state] : undefined;
  const currentGate = useMemo(() => {
    if (!detail || !activePhase) return null;
    return detail.gates.find((gate) => gate.phase === activePhase && gate.result === "pending") || null;
  }, [detail, activePhase]);

  const columns = [
    { title: "采购单", dataIndex: "po_no", width: 138, className: "mono" },
    { title: "SKU", dataIndex: "sku", width: 84, className: "mono" },
    { title: "仓", dataIndex: "warehouse_code", width: 62 },
    {
      title: "质检进度",
      width: 168,
      render: (_: unknown, row: LineRow) => (
        <Space size={8}>
          <Progress
            percent={(row.passed_count / row.total_count) * 100}
            size="small"
            showInfo={false}
            style={{ width: 82, margin: 0 }}
            strokeColor={row.case ? "#cf1322" : row.passed_count === row.total_count ? "#389e0d" : "#1f5fbf"}
          />
          <Text style={{ fontSize: 12 }}>{`${row.passed_count}/${row.total_count}`}</Text>
        </Space>
      ),
    },
    {
      title: "状态",
      dataIndex: "qc_state",
      width: 108,
      render: (value: string, row: LineRow) => <Tag color={STATE_COLOR[value] || "default"}>{row.qc_state_label}</Tag>,
    },
    {
      title: "卡在",
      width: 132,
      render: (_: unknown, row: LineRow) =>
        row.blocking_gate_name ? (
          <Text type={row.case ? "danger" : undefined} style={{ fontSize: 12 }}>
            {row.blocking_gate_name}
          </Text>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    {
      title: "异常单",
      width: 156,
      render: (_: unknown, row: LineRow) =>
        row.case ? (
          <Tooltip title={row.case.detail}>
            <Tag color={row.case.route === "rejection" ? "red" : row.case.route === "investigation" ? "volcano" : "orange"}>
              {row.case.route_label}
            </Tag>
            <Text style={{ fontSize: 11.5 }} className="mono">
              {row.case.case_no.slice(-4)}
            </Text>
          </Tooltip>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    {
      title: "量（订 / 发 / 收）",
      width: 132,
      render: (_: unknown, row: LineRow) => (
        <Text style={{ fontSize: 12 }}>
          {row.qty_ordered} / {row.qty_shipped} / {row.qty_received}
        </Text>
      ),
    },
    {
      title: "操作",
      width: 96,
      render: (_: unknown, row: LineRow) => (
        <Button size="small" type="link" onClick={() => openLine(row.line_id)}>
          卡点明细
        </Button>
      ),
    },
  ];

  return (
    <div>
      <PageTitle
        title="入库质检"
        desc="八道卡点：发货前四关、到仓四关；任一关不合格进入返工 / 调查 / 拒收转运，八关全过才能转可售"
      />

      <Row gutter={[12, 12]}>
        <Col xs={12} md={6}>
          <KpiCard title="在检入库行" value={summary?.total ?? "—"} suffix="行" hint="含在途与已可售" />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="卡点异常未关闭"
            value={summary?.blocked ?? "—"}
            suffix="单"
            tone={(summary?.blocked ?? 0) > 0 ? "danger" : "normal"}
            hint="异常单未关，该行不能继续检"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="待上架"
            value={summary?.by_state.find((item) => item.code === "ready_for_listing")?.count ?? 0}
            suffix="行"
            tone="warn"
            hint="八关全过，等人工转可售"
          />
        </Col>
        <Col xs={12} md={6}>
          <KpiCard
            title="已可售"
            value={summary?.by_state.find((item) => item.code === "sellable")?.count ?? 0}
            suffix="行"
            hint="已生成批次与可售分段"
          />
        </Col>
      </Row>

      {defs.data ? (
        <Alert
          style={{ marginTop: 12 }}
          type="info"
          showIcon
          message="卡点规则"
          description={
            <Space direction="vertical" size={2}>
              <Text style={{ fontSize: 12.5 }}>{defs.data.rule}</Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                三条回流：{defs.data.routes.map((route) => `${route.label}（${route.description}）`).join("；")}
              </Text>
            </Space>
          }
        />
      ) : null}

      <Card size="small" style={{ marginTop: 12 }} title="入库行">
        {loading ? (
          <LoadingState tip="正在加载入库行…" />
        ) : error ? (
          <ErrorState error={error} onRetry={reload} />
        ) : (
          <>
            <Space style={{ marginBottom: 10 }} wrap>
              <Select
                allowClear
                placeholder="按质检状态过滤"
                style={{ width: 200 }}
                value={stateFilter}
                onChange={setStateFilter}
                options={(summary?.by_state || []).map((item) => ({
                  value: item.code,
                  label: `${item.label}（${item.count}）`,
                }))}
              />
              <Text type="secondary" style={{ fontSize: 12 }}>
                进度按八关计算；红色进度条表示该行有未关闭的异常单
              </Text>
            </Space>
            <Table<LineRow>
              size="small"
              rowKey="line_id"
              dataSource={rows}
              columns={columns}
              pagination={{ pageSize: 12, size: "small" }}
              scroll={{ x: 1120 }}
              locale={{ emptyText: <Empty description="没有符合条件的入库行" /> }}
            />
          </>
        )}
      </Card>

      <Drawer
        width={860}
        open={openId !== null}
        onClose={() => {
          setOpenId(null);
          setDetail(null);
        }}
        title={
          detail ? (
            <Space size={8} wrap>
              <Text strong>{detail.po_no}</Text>
              <Tag bordered={false}>{detail.sku}</Tag>
              <Tag color={STATE_COLOR[detail.qc_state] || "default"}>{detail.qc_state_label}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>
                第 {detail.qc_cycle} 轮 · {detail.passed_count}/8 关
              </Text>
            </Space>
          ) : (
            "卡点明细"
          )
        }
        extra={
          detail ? (
            <Space>
              {detail.qc_state === "ready_to_ship" ? (
                <Button
                  type="primary"
                  size="small"
                  loading={busy}
                  disabled={!canAct}
                  onClick={() => act(() => api.post(`/inbound-qc/lines/${detail.line_id}/ship`, {}), "已建货件，等待送仓")}
                >
                  建货件 / 预约送仓
                </Button>
              ) : null}
              {detail.qc_state === "in_transit" ? (
                <Button
                  type="primary"
                  size="small"
                  loading={busy}
                  disabled={!canAct}
                  onClick={() => act(() => api.post(`/inbound-qc/lines/${detail.line_id}/receive`, {}), "已签收，进入到仓质检")}
                >
                  到仓签收
                </Button>
              ) : null}
              {detail.qc_state === "ready_for_listing" ? (
                <Tooltip title="八关全过；这一步会把数量写入批次并生成可售分段">
                  <Button
                    type="primary"
                    size="small"
                    loading={busy}
                    disabled={!canAct}
                    onClick={() => act(() => api.post(`/inbound-qc/lines/${detail.line_id}/release`, {}), "已转可售，批次已生成")}
                  >
                    转可售
                  </Button>
                </Tooltip>
              ) : null}
            </Space>
          ) : null
        }
      >
        {detailLoading || !detail ? (
          <LoadingState tip="正在加载卡点明细…" />
        ) : (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Descriptions size="small" column={4} bordered>
              <Descriptions.Item label="采购单">{detail.po_no}</Descriptions.Item>
              <Descriptions.Item label="SKU">{detail.sku}</Descriptions.Item>
              <Descriptions.Item label="仓">{detail.warehouse_code}</Descriptions.Item>
              <Descriptions.Item label="订 / 发 / 收">
                {detail.qty_ordered} / {detail.qty_shipped} / {detail.qty_received}
              </Descriptions.Item>
            </Descriptions>

            {detail.case ? (
              <Alert
                type={detail.case.route === "rejection" ? "error" : "warning"}
                showIcon
                message={
                  <Space size={8} wrap>
                    <Text strong>{detail.case.case_no}</Text>
                    <Tag color={detail.case.route === "rejection" ? "red" : "orange"}>{detail.case.route_label}</Tag>
                    <Text style={{ fontSize: 12.5 }}>{detail.case.reason_label}</Text>
                  </Space>
                }
                description={
                  <Space direction="vertical" size={4} style={{ width: "100%" }}>
                    <Text style={{ fontSize: 12.5 }}>{detail.case.detail}</Text>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {detail.case.route_description} · 由 {detail.case.opened_by} 于{" "}
                      {detail.case.opened_at?.slice(0, 16).replace("T", " ")} 开单
                    </Text>
                    {canAct ? (
                      <Button size="small" type="primary" ghost onClick={() => setResolving(detail.case)}>
                        关闭异常单
                      </Button>
                    ) : (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        你的账号只能查看，处理异常需要 inbound:qc 权限
                      </Text>
                    )}
                  </Space>
                }
              />
            ) : null}

            {!canAct ? (
              <Alert type="info" showIcon message="只读视角：可以看卡点进度，不能签字或转可售" />
            ) : null}

            {(defs.data?.phases || []).map((phase) => (
              <Card
                key={phase.phase}
                size="small"
                title={`${phase.label}卡点`}
                extra={
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    按顺序检，不能跳关
                  </Text>
                }
              >
                <Table<GateRow>
                  size="small"
                  rowKey="code"
                  pagination={false}
                  dataSource={detail.gates.filter((gate) => gate.phase === phase.phase)}
                  rowClassName={(gate) => (gate.blocking ? "qc-row-blocking" : "")}
                  columns={[
                    { title: "#", dataIndex: "seq", width: 42 },
                    {
                      title: "卡点",
                      dataIndex: "name",
                      width: 158,
                      render: (value: string, gate) => (
                        <Tooltip title={gate.requirement}>
                          <Text strong={gate.blocking} type={gate.blocking ? "danger" : undefined} style={{ fontSize: 12.5 }}>
                            {value}
                          </Text>
                        </Tooltip>
                      ),
                    },
                    {
                      title: "判定口径",
                      dataIndex: "requirement",
                      render: (value: string) => (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {value}
                        </Text>
                      ),
                    },
                    {
                      title: "结论",
                      dataIndex: "result",
                      width: 84,
                      render: (value: GateRow["result"]) => (
                        <Tag color={RESULT_TAG[value].color}>{RESULT_TAG[value].text}</Tag>
                      ),
                    },
                    {
                      title: "签字",
                      width: 118,
                      render: (_: unknown, gate) =>
                        gate.checked_by ? (
                          <Tooltip title={gate.note || `第 ${gate.attempt_no} 次检查`}>
                            <div style={{ fontSize: 11.5, lineHeight: "15px" }}>
                              <div>{gate.checked_by}</div>
                              <Text type="secondary" style={{ fontSize: 11 }}>
                                {gate.checked_at?.slice(5, 16).replace("T", " ")}
                              </Text>
                            </div>
                          </Tooltip>
                        ) : (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            —
                          </Text>
                        ),
                    },
                    {
                      title: "操作",
                      width: 168,
                      render: (_: unknown, gate) => {
                        // 只有"当前这一关"能点：状态机在服务端也拦，这里提前把按钮关掉，
                        // 避免用户点了才收到 409——能点与不能点必须一眼看出来
                        const clickable = canAct && !detail.case && currentGate?.code === gate.code;
                        if (!canAct) return <Text type="secondary" style={{ fontSize: 12 }}>只读</Text>;
                        return (
                          <Space size={4}>
                            <Button size="small" type="primary" disabled={!clickable} loading={busy} onClick={() => check(gate, "pass")}>
                              通过
                            </Button>
                            <Button
                              size="small"
                              disabled={!clickable}
                              danger
                              onClick={() => {
                                setFailGate(gate);
                                setFailReason("");
                                setFailRoute(gate.default_route);
                                setFailDetail("");
                              }}
                            >
                              不合格
                            </Button>
                            <Button size="small" disabled={!clickable} onClick={() => check(gate, "na")}>
                              不适用
                            </Button>
                          </Space>
                        );
                      },
                    },
                  ]}
                />
              </Card>
            ))}

            <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 0 }}>
              不合格必须选原因码：原因码决定回流路径（返工 / 调查 / 拒收），也决定月度统计里"最常出问题的是哪一关"。
              转可售是唯一把货写进可用库存的动作，八关全过之前它不会成功。
            </Paragraph>
          </Space>
        )}
      </Drawer>

      <Modal
        open={failGate !== null}
        title={failGate ? `判不合格 · ${failGate.name}` : ""}
        okText="建立异常单"
        okButtonProps={{ danger: true, loading: busy }}
        onOk={submitFail}
        onCancel={() => setFailGate(null)}
        destroyOnClose
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <Text style={{ fontSize: 12.5 }} type="secondary">
            判定口径：{failGate?.requirement}
          </Text>
          <div>
            <Text style={{ fontSize: 12.5 }}>不合格原因（必填）</Text>
            <Select
              style={{ width: "100%", marginTop: 4 }}
              placeholder="选一个原因码"
              value={failReason || undefined}
              onChange={setFailReason}
              options={(defs.data?.reasons || []).map((reason) => ({ value: reason.code, label: reason.label }))}
            />
          </div>
          <div>
            <Text style={{ fontSize: 12.5 }}>回流路径</Text>
            <Select
              style={{ width: "100%", marginTop: 4 }}
              value={failRoute || failGate?.default_route}
              onChange={setFailRoute}
              options={(failGate?.allowed_routes || []).map((code) => {
                const route = defs.data?.routes.find((item) => item.code === code);
                return { value: code, label: `${route?.label || code} · ${route?.description || ""}` };
              })}
            />
          </div>
          <div>
            <Text style={{ fontSize: 12.5 }}>现场说明</Text>
            <Input.TextArea
              style={{ marginTop: 4 }}
              rows={3}
              value={failDetail}
              onChange={(event) => setFailDetail(event.target.value)}
              placeholder="例如：3 箱共 120 件覆膜起泡，扫码枪连续 5 次识别失败"
            />
          </div>
        </Space>
      </Modal>

      <Modal
        open={resolving !== null}
        title={resolving ? `关闭异常单 · ${resolving.case_no}` : ""}
        okText="关闭并回到重检"
        okButtonProps={{ loading: busy }}
        onOk={submitResolve}
        onCancel={() => setResolving(null)}
        destroyOnClose
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <Text style={{ fontSize: 12.5 }}>
            路径：{resolving?.route_label} —— {resolving?.route_description}
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {resolving?.route === "rejection"
              ? "拒收关闭后这一轮检查作废，轮次 +1，从发货前第一关重新开始。"
              : `关闭后回到「${resolving?.gate_name || ""}」重检，之前的通过记录保留为第 1 次尝试。`}
          </Text>
          <Input.TextArea
            rows={3}
            value={resolution}
            onChange={(event) => setResolution(event.target.value)}
            placeholder="处置结论：返工做了什么 / 调查结论 / 转运去向。这句话是后续追责与复盘的唯一依据"
          />
        </Space>
      </Modal>
    </div>
  );
}
