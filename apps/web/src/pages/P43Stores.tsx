import { useEffect, useState } from "react";
import { Alert, Button, Card, Col, Input, Modal, Popconfirm, Row, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import { LinkOutlined, PlusOutlined, ShopOutlined, SyncOutlined } from "@ant-design/icons";
import { api, ApiError, fetchData } from "../api/client";
import { PageTitle } from "../components/AgentOutput";
import { ErrorState, LoadingState } from "../components/StateViews";
import { KpiCard } from "../components/ui";
import { fmtAmount, fmtInt } from "../calc/format";
import { useAuth } from "../auth/AuthProvider";
import { useAsync } from "../hooks/useAsync";
import { AddStoreModal } from "./stores/AddStoreModal";
import { CredentialPanel } from "./stores/CredentialPanel";
import { StoreDetailDrawer } from "./stores/StoreDetailDrawer";
import { SyncRunsModal } from "./stores/SyncRunsModal";
import {
  AUTH_STATUS_COLOR,
  SOURCE_TEXT,
  TOKEN_TEXT,
  TOKEN_TONE,
  shortTime,
  tokenLeft,
} from "./stores/format";
import { AuthorizeStart, CredentialData, PlatformData, StoreData, StoreRow, SyncRun } from "./stores/types";

const { Text } = Typography;

/**
 * 店铺管理（多店铺的入口页）。
 *
 * 这个页面回答的是财务页回答不了的一个问题：**"这些数是怎么进来的、还准不准"**。
 * 财务的渠道订单按店可查，但看不出那家店是自动同步的还是人工录的、令牌什么时候过期、
 * 上次同步失败了没有。店铺管理把这些"数据管道状态"摆在明面上。
 *
 * 三条刻意的设计：
 *
 * 1. **`manual` 不挂红点。** Walmart 与独立站当前没有对接通道，用灰色「人工维护」
 *    而不是红色「未授权」。给不可授权的平台挂红点，等于让运营每天看到两个永远
 *    消不掉的告警——真正过期的那家就淹在里面了。
 * 2. **数据来源单独一列。** `data_source` 与 `auth_status` 是两件事：前者说数从哪来
 *    （none / sandbox / live），后者说授权还有没有效。合成一个字段的结果是
 *    "沙箱同步的店显示成未授权"，或者更糟——"真实店铺被当成演示数据"。
 * 3. **本月 GMV 来自 `fin_channel_order`，不另算一套。** 页面上的数与财务报表同源，
 *    对不上时只需要查一处；如果这里自己按 listing×售价估算，两个数会长期打架。
 *
 * 顶部「待处理」只数 expired / revoked / error，不含 pending：pending 里有一部分是
 * 运营刚建、正要走授权流程的店，算进告警会让这个数字长期不降。
 */

export default function P43Stores() {
  const { has } = useAuth();
  // 只读用户（如 exec / 运营主管）只有 store:read：页面照常展示状态，
  // 但添加、同步、粘贴令牌、撤销全部关掉。后端本来就会 403，
  // 让按钮可点再弹一个"无权限"是把错误当交互——用户会反复点。
  const canManage = has("store:manage");
  const data = useAsync<StoreData>(() => fetchData<StoreData>("/stores"), []);
  const platforms = useAsync<PlatformData>(() => fetchData<PlatformData>("/stores/platforms"), []);
  const credentials = useAsync<CredentialData>(() => fetchData<CredentialData>("/stores/credentials"), []);

  const [adding, setAdding] = useState(false);
  const [tokenTarget, setTokenTarget] = useState<StoreRow | null>(null);
  const [tokenValue, setTokenValue] = useState("");
  const [runsTarget, setRunsTarget] = useState<StoreRow | null>(null);
  const [detailCode, setDetailCode] = useState<string | null>(null);
  // 外部动作（同步 / 续期 / 撤销）跑完后 +1，详情抽屉据此重新拉一次。
  // 让抽屉自己监听列表变化是不行的：列表的引用每次 reload 都会变，
  // 那会让抽屉在它自己触发的动作里也跟着闪一次白。
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);
  const [dueBusy, setDueBusy] = useState(false);

  // 授权回调把结果放在 query 里带回来（不是 hash：hash 路由是 split("/")，
  // `#p43?oauth=ok` 会解析成未知页面并静默回首页，提示也一起消失）。
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const result = params.get("oauth");
    if (!result) return;
    const store = params.get("store");
    const detail = params.get("detail");
    if (result === "ok") message.success(`${store || "店铺"} 授权完成，已触发首次同步`);
    else if (result === "duplicate") message.info("这个授权链接已经用过，店铺状态未变化");
    else if (result === "denied") message.warning("卖家在平台侧取消了授权，店铺仍是待授权");
    else if (result === "expired") message.warning("授权链接已过期，请重新发起");
    else message.error(`授权失败：${detail || params.get("reason") || "未知原因"}`);
    // 清掉 query，否则刷新页面会重复提示；保留 hash 让用户停在当前页
    window.history.replaceState({}, "", `${window.location.pathname}#p43`);
  }, []);

  const reloadAll = () => {
    data.reload();
    credentials.reload();
    setVersion((value) => value + 1);
  };

  const authorize = async (row: StoreRow) => {
    setBusy(row.code);
    try {
      const started = await api
        .post<AuthorizeStart>("/stores/authorize", { platform: row.platform, store_code: row.code })
        .then((envelope) => envelope.data);
      // 整页跳转，不用 iframe：两个平台都禁掉了被嵌（frame-ancestors），
      // 塞进 iframe 只会得到一片空白。
      window.location.href = started.auth_url;
    } catch (caught) {
      message.error((caught as ApiError).message || "发起授权失败");
      setBusy(null);
    }
  };

  const sync = async (row: StoreRow) => {
    setBusy(row.code);
    try {
      const result = await api
        .post<{ run: SyncRun }>(`/stores/${row.code}/sync`)
        .then((envelope) => envelope.data);
      const run = result.run;
      // 提示里带上写入行数与续期：只看"同步完成"这四个字，运营没法判断
      // 这次到底拉回了什么，也不会注意到令牌刚被续过一次。
      const refreshed = run.token_refreshed ? "，令牌已续期" : "";
      if (run.status === "ok") {
        message.success(`${row.name} 同步完成：${run.rows_updated} 行${refreshed}`);
      } else if (run.status === "partial") {
        message.warning(
          `${row.name} 部分成功：${run.rows_updated}/${run.rows_in} 行${refreshed}（点「记录」看是哪一段）`,
        );
      } else {
        message.error(`${row.name} 同步失败：${run.error || "平台未返回原因"}`);
      }
      reloadAll();
    } catch (caught) {
      message.error((caught as ApiError).message || "同步失败");
    } finally {
      setBusy(null);
    }
  };

  const refreshToken = async (row: StoreRow) => {
    setBusy(row.code);
    try {
      await api.post(`/stores/${row.code}/refresh`);
      message.success(`${row.name} 令牌已续期`);
      reloadAll();
    } catch (caught) {
      message.error((caught as ApiError).message || "续期失败");
    } finally {
      setBusy(null);
    }
  };

  const revoke = async (row: StoreRow) => {
    try {
      await api.post(`/stores/${row.code}/revoke`);
      message.success(`${row.name} 已撤销授权，历史数据保留`);
      reloadAll();
    } catch (caught) {
      message.error((caught as ApiError).message || "撤销失败");
    }
  };

  /**
   * 手动跑一轮"到期同步"。
   *
   * 定时线程是进程内的，本地开发与演示时通常不起它（或刚启动还没到第一个 tick），
   * 于是"自动同步到底有没有在跑"变成一个只能等的问题。这个按钮把它变成当场可验证：
   * 返回里逐店给结论，没到期的一律不动。
   */
  const runDue = async () => {
    setDueBusy(true);
    try {
      const result = await api
        .post<{ attempted: number; synced: number; failed: number; skipped: number }>("/stores/sync-due")
        .then((envelope) => envelope.data);
      if (!result.attempted) {
        message.info("这一轮没有到期的店铺：都在各自的同步间隔内");
      } else if (result.failed) {
        message.warning(
          `巡检完成：成功 ${result.synced} 家、失败 ${result.failed} 家、跳过 ${result.skipped} 家（点「记录」看原因）`,
        );
      } else {
        message.success(`巡检完成：${result.synced} 家已同步、跳过 ${result.skipped} 家`);
      }
      reloadAll();
    } catch (caught) {
      message.error((caught as ApiError).message || "巡检失败");
    } finally {
      setDueBusy(false);
    }
  };

  /**
   * 抽屉底部的按钮统一走这里。
   *
   * 为什么不让抽屉自己调接口：同步、续期、撤销都要刷新列表与凭证面板，
   * 逻辑已经在页面上；抽屉再实现一份，两处的提示语与刷新时机迟早会不一致。
   * 「去配置凭证」不是接口动作，是一次页面内的跳转——所以在这里关掉抽屉并滚过去。
   */
  const handleAction = async (action: string, row: StoreRow) => {
    if (action === "authorize") await authorize(row);
    else if (action === "paste_token") setTokenTarget(row);
    else if (action === "sync") await sync(row);
    else if (action === "refresh") await refreshToken(row);
    else if (action === "revoke") await revoke(row);
    else if (action === "credential") {
      setDetailCode(null);
      document.getElementById("store-credentials")?.scrollIntoView({ behavior: "smooth", block: "start" });
      message.info("在「平台接入凭证」里填入并验证；一个平台配一次，所有店铺共用");
    }
  };

  const attachToken = async () => {
    if (!tokenTarget) return;
    if (tokenValue.trim().length < 8) {
      message.error("令牌至少 8 位");
      return;
    }
    setBusy(tokenTarget.code);
    try {
      await api.post(`/stores/${tokenTarget.code}/token`, { access_token: tokenValue.trim() });
      message.success(`${tokenTarget.name} 令牌已绑定并同步`);
      setTokenTarget(null);
      setTokenValue("");
      reloadAll();
    } catch (caught) {
      message.error((caught as ApiError).message || "绑定失败");
    } finally {
      setBusy(null);
    }
  };

  if (data.loading && !data.data) return <LoadingState />;
  if (data.error) return <ErrorState error={data.error} onRetry={data.reload} />;

  const { items, summary, scope } = data.data!;
  const platformItems = platforms.data?.items ?? [];

  const columns = [
    {
      title: "店铺",
      dataIndex: "name",
      render: (_: string, row: StoreRow) => (
        <Space direction="vertical" size={0}>
          <Text strong>{row.name}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {row.code}
            {row.seller_id ? ` · 卖家 ID ${row.seller_id}` : ""}
          </Text>
        </Space>
      ),
    },
    {
      title: "平台",
      dataIndex: "platform_label",
      width: 120,
      render: (value: string, row: StoreRow) => (
        <Space size={4}>
          <Tag color={row.authable ? "blue" : "default"}>{value}</Tag>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {row.marketplace}
          </Text>
        </Space>
      ),
    },
    {
      title: "授权状态",
      dataIndex: "auth_status",
      width: 130,
      render: (value: string, row: StoreRow) => (
        <Tooltip
          title={
            row.auth_status === "manual"
              ? "该平台当前没有对接通道，数据由人工维护"
              : value === "pending"
                ? "尚未授权：授权后店铺数据可自动同步"
                : value === "authorized"
                  ? `授权于 ${shortTime(row.authorized_at)}`
                  : row.last_error || "需要重新授权"
          }
        >
          <Tag color={AUTH_STATUS_COLOR[value] || "default"}>{row.auth_status_label}</Tag>
        </Tooltip>
      ),
    },
    {
      title: "数据来源",
      dataIndex: "data_source",
      width: 110,
      render: (value: string) => (
        <Text type={value === "live" ? undefined : "secondary"}>{SOURCE_TEXT[value] || value}</Text>
      ),
    },
    {
      title: "令牌",
      dataIndex: "token_expires_at",
      width: 150,
      render: (_: string | null, row: StoreRow) => {
        const state = row.token_state || "none";
        if (state === "none") {
          return (
            <Text type="secondary" style={{ fontSize: 12 }}>
              未绑定
            </Text>
          );
        }
        return (
          <Tooltip
            title={
              row.auto_refresh
                ? `到期前自动续期 · 本轮令牌换于 ${shortTime(row.credential_rotated_at)}`
                : "手工令牌不会自动续期，到期需要重新粘贴或走授权"
            }
          >
            <Space direction="vertical" size={0}>
              <Tag color={TOKEN_TONE[state] || "default"}>{TOKEN_TEXT[state] || state}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {tokenLeft(row.token_expires_at)}
              </Text>
            </Space>
          </Tooltip>
        );
      },
    },
    {
      title: "最近同步",
      dataIndex: "last_sync_at",
      width: 160,
      render: (value: string | null, row: StoreRow) => (
        <Space direction="vertical" size={0}>
          <Text style={{ fontSize: 12 }}>{shortTime(value)}</Text>
          {row.sync_status && row.sync_status !== "idle" ? (
            <Text
              type={row.sync_status === "failed" ? "danger" : "secondary"}
              style={{ fontSize: 12 }}
            >
              {row.sync_status === "ok"
                ? "成功"
                : row.sync_status === "partial"
                  ? "部分成功"
                  : row.sync_status === "running"
                    ? "同步中"
                    : "失败"}
            </Text>
          ) : null}
          {/* 下一轮计划时间：没有它，"自动同步开着"只是一个说法，
              看不出它究竟什么时候会动。 */}
          {row.auto_sync && row.next_sync_at ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              下次 {shortTime(row.next_sync_at)}
            </Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "本月订单",
      dataIndex: "month_orders",
      width: 100,
      align: "right" as const,
      render: (value: number) => fmtInt(value),
    },
    {
      title: "本月 GMV",
      dataIndex: "month_gmv",
      width: 120,
      align: "right" as const,
      render: (value: string, row: StoreRow) => (
        <Text>{`${fmtAmount(value)} ${row.currency}`}</Text>
      ),
    },
    {
      title: "备注",
      dataIndex: "note",
      render: (value: string | null) => (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {value || "—"}
        </Text>
      ),
    },
    {
      title: "操作",
      width: 320,
      render: (_: unknown, row: StoreRow) =>
        !canManage ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            只读
          </Text>
        ) : (
        <Space size={2}>
          <Button size="small" type="link" onClick={() => setDetailCode(row.code)}>
            详情
          </Button>
          {row.authable && row.auth_status !== "authorized" ? (
            <Button
              size="small"
              type="link"
              icon={<LinkOutlined />}
              loading={busy === row.code}
              onClick={() => authorize(row)}
            >
              去授权
            </Button>
          ) : null}
          {row.authable && row.auth_status !== "authorized" ? (
            <Button size="small" type="link" onClick={() => setTokenTarget(row)}>
              粘贴令牌
            </Button>
          ) : null}
          {row.auth_status === "authorized" ? (
            <Button
              size="small"
              type="link"
              icon={<SyncOutlined />}
              loading={busy === row.code}
              onClick={() => sync(row)}
            >
              同步
            </Button>
          ) : null}
          {row.auth_status === "authorized" && row.auto_refresh ? (
            <Tooltip title="用刷新令牌换一份新的访问令牌，不需要卖家重新授权">
              <Button
                size="small"
                type="link"
                loading={busy === row.code}
                onClick={() => refreshToken(row)}
              >
                续期
              </Button>
            </Tooltip>
          ) : null}
          {row.auth_status !== "manual" ? (
            <Button size="small" type="link" onClick={() => setRunsTarget(row)}>
              记录
            </Button>
          ) : null}
          {row.auth_status === "authorized" || row.auth_status === "expired" || row.auth_status === "error" ? (
            <Popconfirm
              title="撤销这家店的授权？"
              description="将停止同步并删除令牌；店铺与历史单据保留。"
              okText="撤销"
              cancelText="取消"
              onConfirm={() => revoke(row)}
            >
              <Button size="small" type="link" danger>
                撤销
              </Button>
            </Popconfirm>
          ) : null}
        </Space>
        ),
    },
  ];

  return (
    <div>
      <PageTitle
        title="店铺管理"
        desc="多店铺的授权状态与数据管道；店铺维度汇总与财务同源，不另算一套"
      />

      {scope?.restricted_stores ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="已按店铺数据范围过滤"
          description={`你只能看到 ${items.length} 家店（范围来自${scope.source === "user" ? "个人配置" : scope.source === "role" ? "角色配置" : "角色与个人配置"}）。${
            scope.stores?.length ? `可见编号：${scope.stores.join("、")}` : "当前范围为空，因此一家都看不到"
          }`}
        />
      ) : null}

      <Card
        size="small"
        title={
          <Space>
            <ShopOutlined />
            <span>店铺概览</span>
          </Space>
        }
        extra={
          <Space size={12}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              统计日期 {data.data!.as_of_date}
            </Text>
            <Tooltip
              title={
                canManage
                  ? "按每家店的同步间隔，跑一轮已到期的店铺；未到期的不会被改动"
                  : "需要「店铺授权与同步」(store:manage) 权限"
              }
            >
              <Button
                size="small"
                icon={<SyncOutlined />}
                disabled={!canManage}
                loading={dueBusy}
                onClick={runDue}
              >
                巡检一轮
              </Button>
            </Tooltip>
            <Tooltip title={canManage ? "" : "需要「店铺授权与同步」(store:manage) 权限"}>
              <Button
                type="primary"
                size="small"
                icon={<PlusOutlined />}
                disabled={!canManage}
                onClick={() => setAdding(true)}
              >
                添加店铺
              </Button>
            </Tooltip>
          </Space>
        }
        style={{ marginBottom: 12 }}
      >
        <Row gutter={12}>
          <Col span={6}>
            <KpiCard
              title="店铺数"
              value={summary.total}
              hint={Object.entries(summary.by_platform)
                .map(([code, count]) => {
                  const label = platformItems.find((item) => item.code === code)?.label || code;
                  return `${label} ${count}`;
                })
                .join(" · ")}
            />
          </Col>
          <Col span={6}>
            <KpiCard
              title="已授权"
              value={summary.authorized}
              hint={summary.authorized ? "数据可自动同步" : "尚无店铺完成授权"}
            />
          </Col>
          <Col span={6}>
            <KpiCard
              title="待授权"
              value={summary.pending}
              tone={summary.pending ? "warn" : "normal"}
              hint={`人工维护 ${summary.manual} 家`}
            />
          </Col>
          <Col span={6}>
            <KpiCard
              title="待处理"
              value={summary.attention}
              tone={summary.attention ? "danger" : "normal"}
              hint="过期 / 撤销 / 授权异常"
            />
          </Col>
        </Row>
      </Card>

      <CredentialPanel data={credentials.data} canManage={canManage} onChanged={reloadAll} />

      <Card
        size="small"
        title="店铺清单"
        extra={
          <Text type="secondary" style={{ fontSize: 12 }}>
            {data.data!.month_hint}
          </Text>
        }
      >
        <Table<StoreRow>
          rowKey="code"
          size="small"
          dataSource={items}
          columns={columns}
          pagination={{ pageSize: 12, hideOnSinglePage: true }}
          scroll={{ x: 1340 }}
        />
      </Card>

      <SyncRunsModal store={runsTarget} open={Boolean(runsTarget)} onClose={() => setRunsTarget(null)} />

      <StoreDetailDrawer
        code={detailCode}
        open={Boolean(detailCode)}
        onClose={() => setDetailCode(null)}
        canManage={canManage}
        version={version}
        onAction={handleAction}
      />

      <AddStoreModal
        open={adding}
        onClose={() => setAdding(false)}
        onDone={reloadAll}
        platforms={platformItems}
        credentials={credentials.data?.items ?? []}
      />

      <Modal
        title={tokenTarget ? `为 ${tokenTarget.name} 绑定令牌` : ""}
        open={Boolean(tokenTarget)}
        onCancel={() => {
          setTokenTarget(null);
          setTokenValue("");
        }}
        onOk={attachToken}
        okText="验证并绑定"
        confirmLoading={busy === tokenTarget?.code}
        destroyOnClose
      >
        <Space direction="vertical" size={8} style={{ width: "100%" }}>
          <Text type="secondary" style={{ fontSize: 12 }}>
            令牌会先拿去读一次店铺资料，读得到才落库。沙箱环境用 sbx_ 开头的令牌。
          </Text>
          <Input.Password
            value={tokenValue}
            onChange={(event) => setTokenValue(event.target.value)}
            placeholder="sbx_demo1234"
          />
          <Text type="secondary" style={{ fontSize: 12 }}>
            手工令牌不会自动续期，到期前需要重新粘贴。
          </Text>
        </Space>
      </Modal>
    </div>
  );
}
