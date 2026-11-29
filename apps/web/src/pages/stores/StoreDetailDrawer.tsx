import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Descriptions,
  Drawer,
  Empty,
  Popconfirm,
  Skeleton,
  Space,
  Table,
  Tag,
  Typography,
  theme,
} from "antd";
import { LinkOutlined, ReloadOutlined, SyncOutlined } from "@ant-design/icons";
import { ApiError, fetchData } from "../../api/client";
import { fmtInt } from "../../calc/format";
import { SyncRunsModal } from "./SyncRunsModal";
import {
  AUTH_STATUS_COLOR,
  DATA_SOURCE_TEXT,
  SOURCE_TEXT,
  TOKEN_TEXT,
  TOKEN_TONE,
  TRIGGER_TEXT,
  intervalText,
  shortTime,
  tokenLeft,
} from "./format";
import type { AuthSession, StoreDetail, StoreRow, SyncRun } from "./types";

const { Text } = Typography;

/**
 * 店铺详情抽屉。
 *
 * 列表回答"有几家店、授权还活着吗"；这一层回答"这家店到底怎么回事"：
 * 授了哪些权、令牌什么时候换的、库里的数是谁写的、上次同步哪一段没成。
 *
 * 三条刻意的取舍：
 *
 * 1. **一个请求画完。** 分成店铺 + 同步记录 + 授权尝试三个请求，会让抽屉里出现三块
 *    各自 loading、各自失败的区域——而它们本来就该一起出现或一起不出现。
 * 2. **顶部提示由服务端给。** `next_action` 里带着"平台凭证配没配、验没验"这两件
 *    前端看不见的事；页面照着 `auth_status` 自己拼按钮，就会出现"「去授权」亮着、
 *    点了必 409"。
 * 3. **错误原文照抄，不翻译。** `last_error` 里的平台原文（`invalid_grant`、
 *    `429 Too Many Requests`）是唯一能拿去搜的东西，改写成"授权失败"等于把线索删了。
 *    只做长度折叠，不替换措辞。
 */

const RESULT_TEXT: Record<string, string> = {
  ok: "成功",
  pending: "未完成",
  denied: "卖家拒绝",
  expired: "链接过期",
  duplicate: "已用过",
  superseded: "被新请求替代",
  error: "失败",
};

const RESULT_TONE: Record<string, string> = {
  ok: "green",
  pending: "blue",
  denied: "gold",
  expired: "gold",
  duplicate: "default",
  superseded: "default",
  error: "red",
};

const ACTION_LABEL: Record<string, string> = {
  authorize: "去授权",
  paste_token: "粘贴令牌",
  sync: "同步",
  refresh: "续期",
  revoke: "撤销",
  credential: "去配置凭证",
};

const STATUS_TONE: Record<string, string> = { ok: "green", partial: "gold", failed: "red", running: "blue" };
const STATUS_TEXT: Record<string, string> = { ok: "成功", partial: "部分成功", failed: "失败", running: "进行中" };

/** 提示条的色调 → antd Alert 的 type。`muted` 不是告警，用灰色块而不是彩色横幅。 */
const ALERT_TYPE: Record<string, "success" | "info" | "warning" | "error"> = {
  success: "success",
  info: "info",
  warning: "warning",
  danger: "error",
};

function Section({ title, extra, children }: { title: string; extra?: React.ReactNode; children: React.ReactNode }) {
  return (
    <div style={{ marginBottom: 18 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 8 }}>
        <Text strong style={{ fontSize: 13 }}>
          {title}
        </Text>
        {extra}
      </div>
      {children}
    </div>
  );
}

export function StoreDetailDrawer({
  code,
  open,
  onClose,
  canManage,
  version,
  onAction,
}: {
  code: string | null;
  open: boolean;
  onClose: () => void;
  canManage: boolean;
  /** 外部动作跑完后 +1，抽屉据此重新拉一次详情 */
  version: number;
  onAction: (action: string, row: StoreRow) => Promise<void> | void;
}) {
  // 灰色块的底色取 antd 的主题 token，而不是硬编码 rgba：
  // 深色主题下固定用 rgba(0,0,0,0.03) 等于没有底色，那块提示看起来像漏了样式。
  const { token } = theme.useToken();
  const [detail, setDetail] = useState<StoreDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [runsOpen, setRunsOpen] = useState(false);
  const [tick, setTick] = useState(0);

  const load = useCallback(() => setTick((value) => value + 1), []);

  // 换一家店先把上一家的内容清掉。
  //
  // 抽屉组件是常驻的（`destroyOnClose` 只销毁它内部的内容，不销毁组件本身），
  // `detail` 会留着上一条记录。点另一家店的「详情」时，界面会先闪一屏
  // **别人家的**店名、卖家 ID、错误原文，等新数据回来才换掉——那不是"加载中"，
  // 那是给出了错误的结论，而且看起来完全像真的。
  useEffect(() => {
    setDetail(null);
    setError(null);
  }, [code]);

  useEffect(() => {
    if (!open || !code) return;
    let alive = true;
    setLoading(true);
    setError(null);
    fetchData<StoreDetail>(`/stores/${code}`)
      .then((data) => {
        if (alive) setDetail(data);
      })
      .catch((caught) => {
        if (alive) setError(caught as ApiError);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [open, code, tick, version]);

  // 换了一家店就收起"展开全文"：上一家的长错误留在这家店里，会让人以为这家的错更长
  useEffect(() => {
    setExpanded(false);
  }, [code]);

  const run = async (action: string) => {
    if (!detail) return;
    setBusy(action);
    try {
      await onAction(action, detail.store);
      load();
    } finally {
      setBusy(null);
    }
  };

  const store = detail?.store;
  const action = detail?.next_action;
  const rawError = store?.last_error || "";
  const shownError = expanded || rawError.length <= 200 ? rawError : `${rawError.slice(0, 200)}…`;

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={780}
      destroyOnClose
      title={
        store ? (
          <Space size={8} wrap>
            <span>{store.name}</span>
            <Tag color={AUTH_STATUS_COLOR[store.auth_status] || "default"}>{store.auth_status_label}</Tag>
            <Tag color={store.authable ? "blue" : "default"}>{store.platform_label}</Tag>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {store.code}
            </Text>
          </Space>
        ) : (
          "店铺详情"
        )
      }
      footer={
        // 没有动作时不要留一条空白的底栏：那看起来像按钮没加载出来，
        // 而实际上是"这个平台没有可执行的动作"。
        store && canManage && action && action.actions.length > 0 ? (
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            {action.actions.map((name) =>
              name === "revoke" ? (
                <Popconfirm
                  key={name}
                  title="撤销这家店的授权？"
                  description="将停止同步并删除令牌；店铺与历史单据保留。"
                  okText="撤销"
                  cancelText="取消"
                  onConfirm={() => run(name)}
                >
                  <Button danger size="small" loading={busy === name}>
                    {ACTION_LABEL[name]}
                  </Button>
                </Popconfirm>
              ) : (
                <Button
                  key={name}
                  size="small"
                  type={name === "authorize" || name === "sync" ? "primary" : "default"}
                  icon={
                    name === "authorize" ? <LinkOutlined /> : name === "sync" ? <SyncOutlined /> : undefined
                  }
                  loading={busy === name}
                  onClick={() => run(name)}
                >
                  {ACTION_LABEL[name] || name}
                </Button>
              ),
            )}
          </div>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {canManage ? "该平台没有可执行的动作" : "只读视图：需要 store:manage 才能操作"}
          </Text>
        )
      }
    >
      {loading && !detail ? (
        <Skeleton active paragraph={{ rows: 10 }} />
      ) : error ? (
        <Alert
          type="error"
          showIcon
          message="详情加载失败"
          description={error.message}
          action={
            <Button size="small" icon={<ReloadOutlined />} onClick={load}>
              重试
            </Button>
          }
        />
      ) : detail && store && action ? (
        <div>
          {action.tone === "muted" ? (
            <div
              style={{
                background: token.colorFillQuaternary,
                borderRadius: token.borderRadius,
                padding: "8px 12px",
                marginBottom: 16,
              }}
            >
              <Text strong style={{ fontSize: 13 }}>
                {action.title}
              </Text>
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {action.detail}
                </Text>
              </div>
            </div>
          ) : (
            <Alert
              type={ALERT_TYPE[action.tone] || "info"}
              showIcon
              style={{ marginBottom: 16 }}
              message={action.title}
              description={action.detail}
            />
          )}

          <Section title="基本信息">
            <Descriptions column={2} size="small" colon={false}>
              <Descriptions.Item label="站点">{store.marketplace}</Descriptions.Item>
              <Descriptions.Item label="卖家 ID">{store.seller_id || "—"}</Descriptions.Item>
              <Descriptions.Item label="币种 / 时区">
                {store.currency} · {store.timezone}
              </Descriptions.Item>
              <Descriptions.Item label="数据来源">
                {SOURCE_TEXT[store.data_source] || store.data_source}
              </Descriptions.Item>
              <Descriptions.Item label="授权时间">{shortTime(store.authorized_at)}</Descriptions.Item>
              <Descriptions.Item label="建店时间">{shortTime(store.created_at)}</Descriptions.Item>
              <Descriptions.Item label="本月订单 / GMV">
                {fmtInt(store.month_orders)} · {store.month_gmv} {store.currency}
              </Descriptions.Item>
              <Descriptions.Item label="备注">{store.note || "—"}</Descriptions.Item>
            </Descriptions>
          </Section>

          <Section
            title="授权与令牌"
            extra={
              <Text type="secondary" style={{ fontSize: 12 }}>
                {detail.platform.notes}
              </Text>
            }
          >
            {detail.credential.token_state === "none" ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                还没有令牌。授权成功或粘贴令牌后，这里会显示有效期、来源与授了哪些权。
              </Text>
            ) : (
              <Descriptions column={2} size="small" colon={false}>
                <Descriptions.Item label="令牌状态">
                  <Tag color={TOKEN_TONE[detail.credential.token_state] || "default"}>
                    {TOKEN_TEXT[detail.credential.token_state] || detail.credential.token_state}
                  </Tag>
                  {/* 标签已经说了"已过期"或"无期限"，后面再跟一句同样的字是噪声 */}
                  {["已过期", "平台未给期限"].includes(tokenLeft(detail.credential.expires_at)) ? null : (
                    <Text type="secondary" style={{ fontSize: 12, marginInlineStart: 6 }}>
                      {tokenLeft(detail.credential.expires_at)}
                    </Text>
                  )}
                </Descriptions.Item>
                <Descriptions.Item label="来源">
                  {detail.credential.source === "oauth" ? "平台授权" : "手工粘贴"}
                  {detail.credential.can_refresh ? "（可自动续期）" : "（不会自动续期）"}
                </Descriptions.Item>
                <Descriptions.Item label="本轮换于">{shortTime(detail.credential.rotated_at)}</Descriptions.Item>
                <Descriptions.Item label="密钥版本">v{detail.credential.key_version ?? 1}</Descriptions.Item>
                <Descriptions.Item label="授权范围" span={2}>
                  {detail.credential.scopes.length ? (
                    <Space size={4} wrap>
                      {detail.credential.scopes.map((scope) => (
                        <Tag key={scope} style={{ marginInlineEnd: 0 }}>
                          {scope}
                        </Tag>
                      ))}
                    </Space>
                  ) : (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      平台没有回传作用域
                    </Text>
                  )}
                </Descriptions.Item>
              </Descriptions>
            )}
          </Section>

          <Section title="数据落位">
            <Descriptions column={2} size="small" colon={false}>
              <Descriptions.Item label="Listing">
                {fmtInt(detail.footprint.listings)} 条（在售 {fmtInt(detail.footprint.listings_live)}）
              </Descriptions.Item>
              <Descriptions.Item label="最近同步到 Listing">
                {shortTime(detail.footprint.listings_synced_at)}
              </Descriptions.Item>
              <Descriptions.Item label={`近 ${detail.footprint.window_days} 天渠道日汇总`}>
                {fmtInt(detail.footprint.order_rows)} 行
              </Descriptions.Item>
              <Descriptions.Item label="最新统计日">{detail.footprint.latest_stat_date || "—"}</Descriptions.Item>
              <Descriptions.Item label="这些数是谁写的" span={2}>
                {Object.keys(detail.footprint.order_sources).length ? (
                  <Space size={4} wrap>
                    {Object.entries(detail.footprint.order_sources).map(([source, rows]) => (
                      <Tag key={source} color={source === "sandbox" ? "orange" : undefined}>
                        {DATA_SOURCE_TEXT[source] || source} {fmtInt(rows)} 行
                      </Tag>
                    ))}
                  </Space>
                ) : (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    窗口内还没有日汇总数据
                  </Text>
                )}
              </Descriptions.Item>
            </Descriptions>
          </Section>

          <Section
            title="最近同步"
            extra={
              <Button size="small" type="link" onClick={() => setRunsOpen(true)}>
                查看全部记录
              </Button>
            }
          >
            {/* 定时同步一行放在表格上方：表格只回答"过去发生了什么"，
                而运营更常问的是"它会不会自己跑、下一次什么时候"。 */}
            <Descriptions column={2} size="small" colon={false} style={{ marginBottom: 8 }}>
              <Descriptions.Item label="自动同步">
                {store.auto_sync ? (
                  <Space size={6}>
                    <Tag color="green">已启用</Tag>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {intervalText(store.sync_interval_minutes)} · 下次 {shortTime(store.next_sync_at)}
                    </Text>
                  </Space>
                ) : (
                  <Space size={6}>
                    <Tag>已关闭</Tag>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      只能手动同步或调外部巡检
                    </Text>
                  </Space>
                )}
              </Descriptions.Item>
              <Descriptions.Item label="上次结论">
                <Tag color={STATUS_TONE[store.sync_status] || "default"}>
                  {STATUS_TEXT[store.sync_status] || store.sync_status || "未同步"}
                </Tag>
              </Descriptions.Item>
            </Descriptions>
            <Table<SyncRun>
              rowKey="run_no"
              size="small"
              dataSource={detail.sync_runs}
              pagination={false}
              locale={{ emptyText: <Empty description="还没有同步记录" image={Empty.PRESENTED_IMAGE_SIMPLE} /> }}
              columns={[
                {
                  title: "时间",
                  dataIndex: "started_at",
                  width: 130,
                  render: (value: string | null) => <Text style={{ fontSize: 12 }}>{shortTime(value)}</Text>,
                },
                {
                  title: "触发",
                  dataIndex: "trigger",
                  width: 76,
                  render: (value: string) => TRIGGER_TEXT[value] || value,
                },
                {
                  title: "结论",
                  dataIndex: "status",
                  width: 90,
                  render: (value: string) => <Tag color={STATUS_TONE[value] || "default"}>{STATUS_TEXT[value] || value}</Tag>,
                },
                {
                  title: "写入",
                  dataIndex: "rows_updated",
                  width: 100,
                  render: (value: number, row) => (
                    <Text style={{ fontSize: 12 }} type={row.partial ? "warning" : undefined}>
                      {value}/{row.rows_in}
                    </Text>
                  ),
                },
                {
                  title: "说明",
                  dataIndex: "error",
                  render: (value: string | null, row) => (
                    <Text type={value ? "danger" : "secondary"} style={{ fontSize: 12 }}>
                      {value || (row.token_refreshed ? "令牌已续期" : "—")}
                    </Text>
                  ),
                },
              ]}
            />
          </Section>

          <Section title="最近授权尝试">
            <Table<AuthSession>
              rowKey={(row) => `${row.state_tail}-${row.created_at || ""}`}
              size="small"
              dataSource={detail.auth_sessions}
              pagination={false}
              locale={{ emptyText: <Empty description="没有发起过授权" image={Empty.PRESENTED_IMAGE_SIMPLE} /> }}
              columns={[
                {
                  title: "发起",
                  dataIndex: "created_at",
                  width: 130,
                  render: (value: string | null) => <Text style={{ fontSize: 12 }}>{shortTime(value)}</Text>,
                },
                {
                  title: "结果",
                  dataIndex: "result",
                  width: 110,
                  render: (value: string) => <Tag color={RESULT_TONE[value] || "default"}>{RESULT_TEXT[value] || value}</Tag>,
                },
                { title: "票据尾号", dataIndex: "state_tail", width: 90 },
                {
                  title: "原因",
                  dataIndex: "error_detail",
                  render: (value: string | null) => (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {value || "—"}
                    </Text>
                  ),
                },
              ]}
            />
          </Section>

          <Section title="最近错误">
            {rawError ? (
              <>
                <pre
                  style={{
                    margin: 0,
                    padding: "8px 10px",
                    borderRadius: 6,
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    wordBreak: "break-word",
                    maxHeight: expanded ? 320 : 120,
                    overflow: "auto",
                    background: token.colorFillQuaternary,
                  }}
                >
                  {shownError}
                </pre>
                {rawError.length > 200 ? (
                  <Button size="small" type="link" onClick={() => setExpanded((value) => !value)}>
                    {expanded ? "收起" : `展开全文（${rawError.length} 字）`}
                  </Button>
                ) : null}
              </>
            ) : (
              <Text type="secondary" style={{ fontSize: 12 }}>
                没有错误记录。同步失败或平台拒绝时，这里会原样保留平台返回的原文——
                那是唯一能拿去搜的线索，不做改写。
              </Text>
            )}
          </Section>

          <SyncRunsModal
            store={runsOpen ? store : null}
            open={runsOpen}
            onClose={() => setRunsOpen(false)}
          />
        </div>
      ) : null}
    </Drawer>
  );
}
