/**
 * 店铺域的对外形状。
 *
 * 单独成文件而不是各组件里重复声明：`StoreRow` 同时被列表、行操作与建店结果使用，
 * 三处各写一份的话，后端加字段时只会改到其中一处，另外两处在类型上仍"合法"，
 * 于是漏渲染不会报错，只会让某个格子在页面上一直是空的。
 */

export type StoreRow = {
  code: string;
  name: string;
  platform: string;
  platform_label: string;
  authable: boolean;
  marketplace: string;
  seller_id: string | null;
  currency: string;
  timezone: string;
  auth_status: string;
  auth_status_label: string;
  data_source: string;
  authorized_at: string | null;
  token_expires_at: string | null;
  /** 凭据来源：oauth 能自动续期 / manual 只能重新粘贴 / none 没令牌 */
  token_source: string;
  /** 有刷新令牌才为 true。页面据此决定显不显示「续期」按钮 */
  auto_refresh: boolean;
  /** 当前这份令牌是什么时候换来的（续期会推进） */
  credential_rotated_at: string | null;
  /** none / valid / expiring / expired / no_expiry，服务端按真实时间判断 */
  token_state: string;
  sync_status: string;
  last_sync_at: string | null;
  /** 是否参与定时同步。服务端已把"跟随全局默认"折算成布尔值 */
  auto_sync: boolean;
  /** 单店同步间隔（分钟）。NULL 跟随全局时，这里给的是折算后的值 */
  sync_interval_minutes: number;
  /** 下一轮计划时间。关闭自动同步或尚未授权时为 null */
  next_sync_at: string | null;
  last_error: string | null;
  note: string | null;
  active: boolean;
  month_orders: number;
  month_gmv: string;
  created_at: string | null;
};

export type StoreData = {
  items: StoreRow[];
  summary: {
    total: number;
    by_platform: Record<string, number>;
    authorized: number;
    pending: number;
    attention: number;
    manual: number;
    last_sync_at: string;
  };
  as_of_date: string;
  month_hint: string;
  /**
   * 当前账号的数据范围。`restricted_stores=true` 时列表是**被过滤过的**——
   * 页面必须把这件事说出来，否则用户会以为公司只剩这几家店。
   */
  scope: {
    warehouses: string[] | null;
    stores: string[] | null;
    source: string;
    restricted: boolean;
    restricted_warehouses: boolean;
    restricted_stores: boolean;
  } | null;
};

export type PlatformRow = {
  code: string;
  label: string;
  authable: boolean;
  marketplaces: string[];
  notes: string;
};

export type PlatformData = { items: PlatformRow[] };

/** 平台凭证状态。**没有 secret 字段**，后端只给末四位——类型上也不留位置。 */
export type CredentialRow = {
  platform: string;
  label: string;
  mode: string;
  authable: boolean;
  configured: boolean;
  verify_status: string;
  client_id: string | null;
  secret_tail: string | null;
  verified_at: string | null;
  verify_error: string | null;
  source: string;
  missing_env: string[];
  editable: boolean;
};

export type CredentialData = {
  mode: string;
  master_key_ready: boolean;
  items: CredentialRow[];
};

export type VerifyResult = {
  status: "ok" | "invalid" | "unreachable";
  detail: string;
  platform_code: string;
  latency_ms: number;
  persisted: boolean;
  source: string;
  credential: CredentialRow;
};

/**
 * 一个同步子步骤的结论。
 *
 * 只留总数的话，"资料成功、订单被来源等级挡住"会显示成一个笼统的"部分成功"，
 * 看不出下一步该去哪里看——所以后端逐段给出结论，页面照原样显示。
 */
export type SyncStep = {
  kind: "token" | "profile" | "listing" | "orders" | string;
  status: "ok" | "partial" | "failed" | string;
  rows_in: number;
  rows_updated: number;
  created: number;
  updated: number;
  unchanged: number;
  skipped: number;
  detail: string;
  error: string;
};

export type SyncRun = {
  run_no: string;
  kind: string;
  trigger: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  rows_in: number;
  rows_updated: number;
  error: string | null;
  partial: boolean;
  steps: SyncStep[];
  /** 本次是否发生过续期（401 后自动续 / 到期前主动续） */
  token_refreshed: boolean;
};

export const MODE_TEXT: Record<string, string> = {
  sandbox: "仿真",
  live: "正式",
};

export const SOURCE_TEXT: Record<string, string> = {
  db: "页面配置",
  env: "环境变量",
  none: "未配置",
};

/** 验证结论的三档文案。`unreachable` 必须独立成档：并进 invalid，
 *  用户会去重置一份其实没问题的 secret，然后发现问题依旧。 */
export const VERIFY_TEXT: Record<string, string> = {
  ok: "凭证有效",
  invalid: "平台拒绝",
  unreachable: "无法连接",
};

/**
 * 发起跳转授权的结果。
 *
 * `auth_url` 是**服务端拼的**：前端不能自己拼参数，否则 client_id 与回调地址
 * 会变成前端可控的输入，等于把"授权给谁"交给页面。
 */
export type AuthorizeStart = {
  store: string;
  platform: string;
  mode: string;
  state: string;
  auth_url: string;
  redirect_uri: string;
  expires_at: string;
  ttl_minutes: number;
};

/** 回调带回前端的四种结果。`duplicate` 不常见但必须能解释，否则刷新一下就像失败。 */
export type OauthResult = "ok" | "denied" | "expired" | "duplicate" | "error";

/**
 * 详情抽屉要的几块数据。
 *
 * 分成五个类型而不是一个大对象：抽屉里五个区块各自独立渲染，
 * 一个字段写错时，报错会落在具体那一段，而不是"整个详情渲染不出来"。
 */

/** 平台能力：能不能授权、支持哪些站点、这个平台有什么坑（`notes` 原文）。 */
export type StorePlatformInfo = {
  code: string;
  label: string;
  authable: boolean;
  marketplaces: string[];
  channel: string;
  notes: string;
};

/** 凭据元信息。**没有密文、没有指纹**——类型上也不留位置。 */
export type StoreCredentialMeta = {
  source: string;
  scopes: string[];
  expires_at: string | null;
  rotated_at: string | null;
  created_at: string | null;
  key_version: number | null;
  has_refresh_token: boolean;
  can_refresh: boolean;
  token_state: string;
};

/** 数据落位：这家店在库里留下了什么。`order_sources` 用来分辨"哪几行是仿真写的"。 */
export type StoreFootprint = {
  listings: number;
  listings_live: number;
  listings_synced_at: string | null;
  order_rows: number;
  latest_stat_date: string | null;
  order_sources: Record<string, number>;
  window_days: number;
};

/** 一次授权尝试。`result=superseded` 表示"又发起了一次，上一张票作废"。 */
export type AuthSession = {
  state_tail: string;
  platform: string;
  result: string;
  created_at: string | null;
  consumed_at: string | null;
  expires_at: string | null;
  error_detail: string | null;
};

/**
 * 下一步该做什么。**由服务端算**，前端只负责画。
 *
 * `actions` 是能力清单，不是界面状态：只读用户拿到同一份清单，由页面按权限隐藏。
 * 权限判断也塞进这里，会让"为什么这个按钮没有"变成两个地方都能决定的事。
 */
export type NextAction = {
  code: string;
  tone: "success" | "info" | "warning" | "danger" | "muted" | string;
  title: string;
  detail: string;
  actions: string[];
};

export type StoreDetail = {
  store: StoreRow;
  platform: StorePlatformInfo;
  credential: StoreCredentialMeta;
  footprint: StoreFootprint;
  sync_runs: SyncRun[];
  auth_sessions: AuthSession[];
  next_action: NextAction;
};
