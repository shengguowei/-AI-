/** 统一请求层：只解析 {data, meta, error} 这一层封套，页面不关心 HTTP 细节。 */

export type EnvelopeMeta = {
  trace_id: string;
  snapshot_version: string | null;
  as_of: string | null;
  degraded: boolean;
  elapsed_ms: number | null;
  run_id?: string;
  run_status?: string;
  [key: string]: unknown;
};

export type ApiErrorPayload = {
  code: string;
  message: string;
  details?: Record<string, unknown>;
  retryable?: boolean;
};

export type Envelope<T> = { data: T; meta: EnvelopeMeta; error: ApiErrorPayload | null };

const BASE = "/api/v1";

/**
 * 会话令牌。
 *
 * 存 localStorage 而不是内存，是为了刷新页面不掉登录；代价是 XSS 能读到它。
 * 对这个系统（内网部署、无用户生成内容）这个取舍是可接受的，但如果将来要嵌到
 * 公开站点里，应该换成 HttpOnly Cookie + CSRF token——那时这里的读写要整体替换。
 */
const TOKEN_KEY = "wh.token";

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null; // 隐私模式下 localStorage 会抛异常
  }
}

export function setToken(token: string | null): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    // 存不进去就当作"本次会话有效"，刷新后重新登录，不影响当前操作
  }
}

/**
 * 令牌失效时的统一出口。
 *
 * 用回调而不是直接 `location.reload()`：登录页自己也在发请求，重载会打断
 * 用户正在输入的表单。由 AuthProvider 注册一个"清状态并切回登录页"的处理。
 */
let unauthorizedHandler: (() => void) | null = null;

export function onUnauthorized(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export function currentRole(): string {
  return localStorage.getItem("wh.role") || "admin";
}

export function setRole(role: string): void {
  localStorage.setItem("wh.role", role);
}

export function currentActor(): string {
  return localStorage.getItem("wh.actor") || "web";
}

export function setActor(actor: string): void {
  localStorage.setItem("wh.actor", actor);
}

export class ApiError extends Error {
  code: string;
  status: number;
  details: Record<string, unknown>;
  /** 这次失败对应的服务端 trace_id，报错时直接展示给用户 */
  traceId: string | null;

  constructor(status: number, payload: ApiErrorPayload, traceId: string | null = null) {
    super(payload.message);
    this.code = payload.code;
    this.status = status;
    this.details = payload.details || {};
    this.traceId = traceId;
  }
}

export type RequestOptions = {
  headers?: Record<string, string>;
  /** 超时毫秒数，默认 20s。请求挂死时页面会一直转圈，这是最常见的"看起来坏了"。 */
  timeoutMs?: number;
  /** 只对幂等请求（GET）生效：网络/超时失败重试一次。 */
  retry?: boolean;
  /**
   * 401 时是否跳过"踢回登录页"。
   * 登录接口必须开这个开关——它自己返回 401 是"密码错了"，不是"登录过期了"，
   * 如果也去触发全局登出，用户会看到登录页闪一下再回到登录页，像卡住了一样。
   */
  skipAuthRedirect?: boolean;
};

const DEFAULT_TIMEOUT_MS = 20000;

/**
 * 顶栏「当前店铺」的落点。
 *
 * 为什么是一个模块变量而不是 React context：请求层不是组件，拿不到 context；
 * 而把 store code 从顶栏一路透传到每个页面的每个 `fetchData` 调用点（一百多个），
 * 漏掉一处就是「顶栏显示 A 店、列表却是全店」的静默错误——不报错，只是数不对。
 * 所以由 Provider 写这里，请求层统一读，页面一行都不用改。
 */
let activeStoreCode: string | null = null;

/** Provider 专用。传 null 表示「全部店铺」。 */
export function setActiveStoreCode(code: string | null): void {
  activeStoreCode = code;
}

/**
 * 认 `store` 参数的接口（逐个列出，不用前缀）。
 *
 * 为什么不用前缀：`/finance/` 这类前缀会顺带命中 `/finance/overview`
 * 这些没有店铺维度的端点——参数被后端忽略，页面看起来"切换了但没变化"，
 * 而用户没有办法分辨这是"没数据"还是"没接"。列全路径只多几行，
 * 换来的是「列在这里就一定生效」这一条可以验证的承诺。
 *
 * 新增接入端点时，这里和后端签名必须一起改——只改一边的症状是静默失效。
 */
const STORE_AWARE_PATHS = [
  "/catalog-ops/listings",
  "/catalog-ops/price-tasks",
  "/orders/channel",
  "/fba/shipments",
  "/finance/settlements",
  "/finance/reports/performance",
  "/finance/reports/receivable",
  "/finance/reports/channel-orders",
];

/** 把当前店铺拼进 GET 路径。写请求一律不动：写操作的对象已经在 body 里指名道姓。 */
export function withStoreScope(method: string, path: string): string {
  if (method !== "GET" || !activeStoreCode) return path;
  // 精确匹配去掉查询串后的路径。用 startsWith 会顺带命中
  // `/catalog-ops/listings/{no}/status`、`/orders/channel/{no}` 这类子端点，
  // 它们不认 store，参数被后端忽略，页面却没有任何提示。
  const pathname = path.split("?")[0];
  if (!STORE_AWARE_PATHS.includes(pathname)) return path;
  // 页面自己传了 store（比如详情页要固定看某个店）就不覆盖
  if (/[?&]store=/.test(path)) return path;
  const separator = path.includes("?") ? "&" : "?";
  return `${path}${separator}store=${encodeURIComponent(activeStoreCode)}`;
}

/**
 * 记住最近一次响应的 trace_id。
 * 作用只有一个：页面崩了（白屏）或用户报「刚才那下报错了」时，有东西可查。
 * 存 localStorage 而不是内存，是因为白屏后整棵 React 树都没了，内存也一起没了。
 */
function rememberTrace(traceId: string | null | undefined): void {
  if (!traceId) return;
  try {
    localStorage.setItem("wh.last_trace", traceId);
  } catch {
    // 隐私模式下 localStorage 会抛异常，忽略即可
  }
}

function timeoutError(ms: number): ApiError {
  return new ApiError(0, {
    code: "WH-CLIENT-TIMEOUT",
    message: `请求超时（${Math.round(ms / 1000)}s），请检查后端是否在运行`,
    retryable: true,
  });
}

function networkError(detail: string): ApiError {
  return new ApiError(0, {
    code: "WH-CLIENT-NETWORK",
    message: `无法连接后端：${detail}`,
    retryable: true,
  });
}

async function once<T>(method: string, path: string, body: unknown, options: RequestOptions): Promise<Envelope<T>> {
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const token = getToken();
  let response: Response;
  try {
    response = await fetch(`${BASE}${withStoreScope(method, path)}`, {
      method,
      headers: {
        "Content-Type": "application/json",
        // 有令牌就带令牌。X-Role / X-Actor-Id 仍然发，是为了兼容 AUTH_MODE=dev
        // 的本地调试；jwt 模式下后端会显式忽略它们，不存在"带头覆盖角色"的绕路。
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        "X-Role": currentRole(),
        "X-Actor-Id": currentActor(),
        ...(options.headers || {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (error) {
    // 统一成 ApiError：页面只处理一种错误类型，不用到处判断 TypeError/AbortError
    if (error instanceof DOMException && error.name === "AbortError") throw timeoutError(timeoutMs);
    throw networkError((error as Error).message || "网络异常");
  } finally {
    clearTimeout(timer);
  }

  const text = await response.text();
  let payload: Envelope<T> | null = null;
  try {
    payload = text ? (JSON.parse(text) as Envelope<T>) : null;
  } catch {
    // 502/504 之类的网关错误返回的是 HTML，直接 JSON.parse 会抛出 "Unexpected token"，
    // 用户完全看不懂。这里给一句能行动的话。
    throw new ApiError(response.status, {
      code: `WH-HTTP-${response.status}`,
      message: `后端返回了非 JSON 响应（HTTP ${response.status}），可能是网关或反向代理错误`,
      retryable: response.status >= 500,
    });
  }

  if (!response.ok || !payload || payload.error) {
    rememberTrace(payload?.meta?.trace_id);
    if (response.status === 401 && !options.skipAuthRedirect) {
      // 令牌过期 / 被撤销 / 账号停用都会走到这里。本地令牌必须当场清掉，
      // 否则下一个请求还会带着它再撞一次 401，页面表现为"一直在转圈"。
      setToken(null);
      unauthorizedHandler?.();
    }
    const fallback: ApiErrorPayload = {
      code: `WH-HTTP-${response.status}`,
      message: `请求失败（HTTP ${response.status}）`,
      retryable: response.status >= 500 || response.status === 429,
    };
    const error = new ApiError(response.status, payload?.error || fallback, payload?.meta?.trace_id ?? null);
    if (response.status === 429) {
      const retryAfter = response.headers.get("Retry-After");
      if (retryAfter) error.details = { ...error.details, retry_after: retryAfter };
    }
    throw error;
  }
  rememberTrace(payload.meta?.trace_id);
  return payload;
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  options: RequestOptions = {},
): Promise<Envelope<T>> {
  // 幂等请求（GET）默认允许一次重试；写请求绝不自动重试，避免重复提交
  const attempts = (options.retry ?? method === "GET") ? 2 : 1;
  let lastError: unknown;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      return await once<T>(method, path, body, options);
    } catch (error) {
      lastError = error;
      const retryable = error instanceof ApiError && (error.status === 0 || error.status >= 500);
      if (!retryable || attempt === attempts - 1) throw error;
      await new Promise((resolve) => setTimeout(resolve, 250 * (attempt + 1)));
    }
  }
  throw lastError;
}

export const api = {
  get: <T>(path: string, options?: RequestOptions) => request<T>("GET", path, undefined, options),
  post: <T>(path: string, body?: unknown, headers?: Record<string, string>, options?: RequestOptions) =>
    request<T>("POST", path, body, { headers, ...options }),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body?: unknown) => request<T>("PATCH", path, body),
  delete: <T>(path: string) => request<T>("DELETE", path),
};

/**
 * 只取 `data` 的读请求语法糖。
 *
 * 为什么需要它：`api.get` 返回的是整信封（`{data, meta, error}`），而页面 99% 的时候
 * 只关心 `data`，剩下的 `meta` 是给「出问题时查 trace_id」用的，跟渲染无关。
 * 每处都写一次 `.then(r => r.data)` 会把请求噪音混进业务代码里，所以单独抽出来。
 * 注意：写请求不要用这个，写请求的 `meta.elapsed_ms` 之类偶尔要在提示里体现。
 */
export const fetchData = <T>(path: string, options?: RequestOptions): Promise<T> =>
  api.get<T>(path, options).then((envelope) => envelope.data);

/**
 * 写请求的 `data` 语法糖，与 `fetchData` 对称。
 *
 * 为什么要它：页面上写 `fetchData(path, { method: "POST" })` 看起来很像，
 * 但 `RequestOptions` 里根本没有 `method`——那会让请求发成 GET，
 * 而后端对 GET 返回的是"列表"，页面拿到一个形状不对的数据后静默渲染成空表。
 * 这类错误在类型检查时才发现已经算幸运，所以宁可多一个函数，也不复用同一个入口。
 */
export const postData = <T>(path: string, body?: unknown): Promise<T> =>
  api.post<T>(path, body).then((envelope) => envelope.data);

// ---------------- 附件上传 / 下载 ----------------
//
// 这两个动作不能走 `request()`：那个函数固定发 `Content-Type: application/json`，
// 而 multipart 的 boundary 必须由浏览器自己生成（手写一个一定对不上），
// 下载要拿的是字节流与 Content-Disposition，不是 JSON 封套。
// 所以单独写两条路径，但**共用同一套错误语义**：失败一律抛 ApiError，
// 页面不用为"这个请求特殊"再写一套 catch。

function authHeaders(): Record<string, string> {
  const token = getToken();
  return {
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    "X-Role": currentRole(),
    "X-Actor-Id": currentActor(),
  };
}

async function toApiError(response: Response): Promise<ApiError> {
  const text = await response.text();
  let payload: Envelope<unknown> | null = null;
  try {
    payload = text ? (JSON.parse(text) as Envelope<unknown>) : null;
  } catch {
    return new ApiError(response.status, {
      code: `WH-HTTP-${response.status}`,
      message: `后端返回了非 JSON 响应（HTTP ${response.status}）`,
      retryable: response.status >= 500,
    });
  }
  rememberTrace(payload?.meta?.trace_id);
  if (response.status === 401) {
    setToken(null);
    unauthorizedHandler?.();
  }
  return new ApiError(
    response.status,
    payload?.error || {
      code: `WH-HTTP-${response.status}`,
      message: `请求失败（HTTP ${response.status}）`,
      retryable: response.status >= 500,
    },
    payload?.meta?.trace_id ?? null,
  );
}

/** 上传一个文件（FormData）。返回封套里的 data。 */
export async function uploadFile<T>(path: string, form: FormData): Promise<T> {
  const controller = new AbortController();
  // 上传比普通请求慢得多：20s 的默认超时会让 15MB 的发票在弱网下必然失败
  const timer = setTimeout(() => controller.abort(), 120000);
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      method: "POST",
      // 刻意不设 Content-Type：设了就没有 boundary，后端会报 "Missing boundary"
      headers: authHeaders(),
      body: form,
      signal: controller.signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw timeoutError(120000);
    throw networkError((error as Error).message || "网络异常");
  } finally {
    clearTimeout(timer);
  }
  if (!response.ok) throw await toApiError(response);
  const payload = (await response.json()) as Envelope<T>;
  rememberTrace(payload.meta?.trace_id);
  // body 已经被 json() 读掉了，不能再走 toApiError（它要再读一次 text）
  if (payload.error) throw new ApiError(response.status, payload.error, payload.meta?.trace_id ?? null);
  return payload.data;
}

/**
 * 下载一个文件并触发浏览器保存。
 *
 * 错误必须读 body：后端在 410（已清理）/ 404 时返回的是 JSON 错误封套，
 * 如果直接 `response.blob()` 存盘，用户会得到一个内容是 JSON 的"发票.pdf"。
 */
export async function downloadFile(path: string, fallbackName = "download"): Promise<void> {
  const response = await fetch(`${BASE}${path}`, { headers: authHeaders() });
  if (!response.ok) throw await toApiError(response);
  const blob = await response.blob();
  const disposition = response.headers.get("Content-Disposition") || "";
  // filename*=UTF-8''xxx 优先（后端给的是原始中文名），退化到 filename="xxx"
  const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  const plain = /filename="?([^";]+)"?/i.exec(disposition);
  let name = fallbackName;
  if (utf8) {
    try {
      name = decodeURIComponent(utf8[1]);
    } catch {
      name = utf8[1];
    }
  } else if (plain) {
    name = plain[1];
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  // 不 revoke 会一直占着内存，直到页面卸载；大文件连下几个就能感觉到
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** 下载后端生成的 CSV（模板、导出）：同一套封套错误处理。 */
export const downloadCsv = (path: string, fallbackName: string) => downloadFile(path, fallbackName);

// ---------------- 身份与组织 ----------------

export type DeptInfo = {
  code: string;
  name: string;
  short_name: string;
  color: string;
  description: string;
};

export type PermissionGroup = { group: string; codes: string[]; count: number };

export type Profile = {
  user_id: string;
  username: string;
  display_name: string;
  email: string | null;
  dept: DeptInfo;
  role: { code: string; name: string; description: string };
  /** 权限点清单，前端菜单与按钮可见性都从它推导，不额外请求 */
  permissions: string[];
  /** 同一批权限点按业务域聚合，用于「登录即告知能做什么」 */
  permission_groups: PermissionGroup[];
  status: string;
  must_change_password: boolean;
  last_login_at: string | null;
};

export type LoginResult = {
  token: string;
  token_type: string;
  expires_at: number;
  profile: Profile;
};

export type DemoAccount = {
  username: string;
  display_name: string;
  password: string;
  dept_code: string;
  dept_name: string;
  dept_color: string;
  role_code: string;
  role_name: string;
  permission_count: number;
};

export type DeptSummary = DeptInfo & { role_count: number; user_count: number };

export type RoleSummary = {
  code: string;
  name: string;
  dept_code: string;
  dept_name: string;
  dept_color: string;
  description: string;
  is_system: boolean;
  permissions: string[];
  user_count: number;
};

export type PermissionSummary = {
  code: string;
  name: string;
  group: string;
  description: string;
  /** 已定义但还没有页面/接口承载的权限点（预留位），前端要标出来 */
  reserved?: boolean;
};

export type UserRow = {
  user_id: string;
  username: string;
  display_name: string;
  email: string | null;
  phone: string | null;
  dept_code: string;
  dept_name: string;
  role_code: string;
  role_name: string;
  status: string;
  must_change_password: boolean;
  failed_attempts: number;
  locked: boolean;
  locked_until: string | null;
  last_login_at: string | null;
  last_login_ip: string | null;
  created_at: string | null;
};

export type LoginAuditRow = {
  username: string;
  user_id: string | null;
  dept_code: string | null;
  success: boolean;
  reason: string;
  ip: string | null;
  user_agent: string | null;
  at: string | null;
};

/** 登录。401 由登录页自己解释成「账号或口令不正确」，不触发全局登出。 */
export function login(username: string, password: string, deptCode?: string) {
  return api.post<LoginResult>(
    "/auth/login",
    { username, password, dept_code: deptCode || null },
    undefined,
    { skipAuthRedirect: true },
  );
}

export function logout() {
  return api.post<{ ok: boolean }>("/auth/logout");
}

export function fetchMe() {
  return api.get<Profile>("/auth/me");
}

export function changePassword(oldPassword: string, newPassword: string) {
  return api.post<{ ok: boolean; relogin_required: boolean }>("/auth/password", {
    old_password: oldPassword,
    new_password: newPassword,
  });
}

export function fetchDepartments() {
  return api.get<DeptSummary[]>("/auth/departments");
}

/** 权限点字典（按组），用于把权限代码翻成中文 */
export type PermissionDict = Record<string, { code: string; name: string; description: string }[]>;

export function fetchPermissionDict() {
  return api.get<PermissionDict>("/auth/permissions");
}

/** 演示账号。带 deptCode 时只返回该部门的账号，登录页不需要先拉全量再过滤。 */
export function fetchDemoAccounts(deptCode?: string) {
  const query = deptCode ? `?dept_code=${encodeURIComponent(deptCode)}` : "";
  return api.get<{ enabled: boolean; accounts: DemoAccount[] }>(`/auth/demo-accounts${query}`);
}

/** 运行 Agent：统一带 options，便于演示降级与时间窗口。 */
export function runAgent(agent: string, input: Record<string, unknown>, options: Record<string, unknown> = {}) {
  return api.post<AgentOutput>(`/agents/${agent}/run`, { input, trigger: "web", options });
}

/**
 * 幂等键：由「同一个业务动作」确定性派生，绝不能掺时间戳或随机数。
 *
 * 原来这里是 `prefix-${Date.now()}-${random}`，等于每次点击都是新键——
 * 幂等机制就白带了：用户双击、网络超时后重试，后端看到的是两个不同的键，
 * 于是走「该动作已执行」的分支，而不是命中幂等返回首次回执；
 * 而真正该防的重复下单，一次也没防住。
 *
 * 现在把业务标识（动作 ID、退货单 ID + 分级内容）喂进来做哈希：
 * 同一件事重复提交 → 同一个键 → 后端能认出这是重试；
 * 内容改了或换了对象 → 新键 → 当成新请求。
 *
 * 注：这是前端侧的去重手段，不是安全边界。真正的唯一性仍由后端
 * idempotency_key 表主键 + request_hash 校验保证。
 */
export function idempotencyKey(prefix: string, ...parts: (string | number)[]): string {
  const raw = [prefix, ...parts.map(String)].join("|");
  // FNV-1a 32 位：够短、无依赖，碰撞概率对「同一业务对象的重复提交」足够低
  let hash = 0x811c9dc5;
  for (let i = 0; i < raw.length; i += 1) {
    hash ^= raw.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return `${prefix}-${hash.toString(16).padStart(8, "0")}`;
}

// ---------------- 业务类型 ----------------
export type Evidence = {
  id?: string;
  claim: string;
  value: number | string | null;
  unit?: string | null;
  source_table: string;
  source_pk: string;
  snapshot_version: string;
  as_of?: string | null;
};

export type Hypothesis = {
  id: string;
  statement: string;
  confidence: number;
  support?: string[];
  falsify_if?: string;
};

export type Collaboration = { role: string; ask: string; due_hint?: string | null };

export type ActionItem = {
  action_id?: string | null;
  priority: number;
  action: string;
  qty?: number | null;
  arrival_date?: string | null;
  cost?: { amount: string; currency: string } | null;
  cash_occupancy?: { amount: string; currency: string } | null;
  needs_approval: boolean;
  status: string;
};

export type HumanConfirm = string;

export type RiskGap = { type: string; detail: string; impact: string };

export type ReviewPlan = { after_days: number; metrics: string[]; owner?: string };

export type AgentOutput = {
  run_id?: string;
  agent?: string;
  conclusion: string;
  evidence: Evidence[];
  hypotheses: Hypothesis[];
  collaboration: Collaboration[];
  actions: ActionItem[];
  human_confirm: HumanConfirm[];
  risks_and_gaps: RiskGap[];
  review_plan: ReviewPlan;
  extra?: Record<string, any>;
  tool_trace?: ToolTraceItem[];
  revision_no?: number;
  revised_by?: string | null;
  revised_at?: string | null;
};

export type ToolTraceItem = {
  seq: number;
  tool_name: string;
  type: string;
  ok: boolean;
  elapsed_ms: number;
  result_digest?: string | null;
  snapshot_version?: string | null;
};

export type RunResult = { body: Envelope<AgentOutput> };

export type OverviewRisk = {
  level: "red" | "yellow" | "green" | string;
  sku: string;
  warehouse_code: string;
  type: string;
  message: string;
  gap_date?: string | null;
  action_hint?: string;
};

export type Overview = {
  as_of: string;
  kpi: {
    sku_in_stock: number;
    stock_value: { amount: string; currency: string };
    age_over_90_ratio: number;
    inventory_trust_score: number;
  };
  risks: OverviewRisk[];
  pending_approvals: number;
  pending_returns: number;
  degraded: boolean;
};

export type PositionRow = {
  batch_id: string;
  batch_no?: string | null;
  sku: string;
  warehouse_code: string;
  available_qty: number;
  reserved_qty: number;
  unsellable_qty: number;
  frozen_qty: number;
  in_transit_qty: number;
  age_days: number;
  age_days_platform: number;
  first_received_at: string;
  amount: string;
  currency: string;
  evidence_pk?: string;
};

export type RiskRow = {
  sku: string;
  warehouse_code: string;
  available_qty: number;
  in_transit_qty: number;
  daily_qty: number;
  coverage_days: number | null;
  gap_date: string | null;
  gap_qty: number;
  level: string;
  snapshot_version: string;
};

export type ApprovalRow = {
  approval_id: string;
  approval_no: string;
  biz_type: string;
  biz_id: string;
  status: string;
  requested_by: string;
  /** 发起人的姓名与部门：跨部门审批要能看出"这张单从哪个部门来" */
  requester?: {
    actor: string;
    display_name: string;
    dept: { code: string; name: string; color: string } | null;
  };
  /** 当前账号能不能批这张单。后端按 ACTION_TYPE_ROLES + 当前级次角色判定，前端只照着渲染按钮 */
  can_decide?: boolean;
  /** 按钮不可点的原因（"等待第 2 级（采购负责人）"等），直接显示给用户，避免以为界面坏了 */
  decide_blocked_by?: string | null;
  /** 能不能执行已批动作（审批权与执行权是两回事：管理层只批不执行） */
  can_execute?: boolean;
  /** 分级审批的级次进度。空数组 = 单级审批（无金额单据 / 历史单据） */
  steps?: {
    level: number;
    role: string;
    label: string;
    status: "pending" | "approved" | "rejected" | "skipped";
    decided_by?: string | null;
    decided_at?: string | null;
    note?: string | null;
  }[];
  current_level?: number | null;
  current_label?: string | null;
  level_total?: number;
  requested_at: string;
  expires_at: string;
  amount?: { amount: string; currency: string } | null;
  snapshot_version: string;
  /** 非 Agent 单据的业务摘要（采购单走这条，它没有 action.payload 可拼） */
  biz?: {
    biz_no?: string;
    supplier?: string;
    warehouse_code?: string;
    status?: string;
    sku_count?: number;
    qty?: number;
    first_sku?: string;
  } | null;
  action?: { action_id: string; action_no: string; status: string; payload: Record<string, any>; risk_level: string } | null;
};

export type ActionLogRow = {
  log_id: string;
  log_no: string;
  run_id: string;
  agent: string;
  action_id?: string | null;
  approval_id?: string | null;
  decision: string;
  decision_by?: string | null;
  snapshot_version?: string | null;
  prompt_version?: string | null;
  model?: string | null;
  created_at: string;
  suggestion?: string | null;
};

// ---------------- 可观测性 ----------------
export type ObservabilitySummary = {
  window_minutes: number;
  as_of: string;
  runs: {
    total: number;
    succeeded: number;
    failed: number;
    degraded: number;
    success_rate: number | null;
    degrade_rate: number | null;
    p50_ms: number;
    p95_ms: number;
    p99_ms: number;
    max_ms: number;
    by_agent: { agent: string; runs: number; failed: number; degraded: number; avg_ms: number }[];
  };
  tools: {
    total: number;
    failed: number;
    fail_rate: number | null;
    p95_ms: number;
    slowest: { tool: string; calls: number; failed: number; avg_ms: number; max_ms: number }[];
  };
  approvals: { pending: number; overdue: number; approved: number; rejected: number };
  alerts: { open: number; acked: number; by_severity: Record<string, number> };
  spans: { total: number; failed: number; degraded?: number; by_kind: Record<string, number> };
  revisions: number;
  saturation: {
    open_alerts: number;
    pending_approvals: number;
    queued_runs: number;
    unactioned_suggestions: number;
    level: string;
  };
  thresholds: {
    slow_run_ms: number;
    slow_tool_ms: number;
    slow_request_ms: number;
    approval_ttl_hours: number;
  };
};

export type AlertItem = {
  alert_no: string;
  code: string;
  severity: "critical" | "warning" | "info" | string;
  title: string;
  detail: string;
  ref_type?: string | null;
  ref_id?: string | null;
  status: string;
  acked_by?: string | null;
  acked_at?: string | null;
  ack_note?: string | null;
  created_at: string;
};

export type TraceSpan = {
  span_id: string;
  parent_span_id?: string | null;
  name: string;
  kind: string;
  status: string;
  error_code?: string | null;
  run_id?: string | null;
  seq: number;
  started_at: string;
  duration_ms: number;
  attributes: Record<string, unknown>;
  children: TraceSpan[];
};

export type TraceTree = {
  trace_id: string;
  spans: TraceSpan[];
  tree: TraceSpan[];
  summary: {
    span_count: number;
    total_duration_ms: number;
    slowest_span: string | null;
    slowest_ms: number;
    failed_count: number;
    degraded_count?: number;
    kinds: string[];
  };
};

export type TimelineEvent = {
  at: string;
  kind: string;
  name: string;
  status: string;
  duration_ms: number;
  detail: Record<string, unknown>;
};

export type RunTimeline = {
  run_id: string;
  agent: string;
  status: string;
  trace_id?: string | null;
  started_at: string;
  duration_ms?: number | null;
  revision_no: number;
  events: TimelineEvent[];
};

export type HealthCheck = { name: string; ok: boolean; detail: string; critical: boolean };
export type HealthReport = { ready: boolean; checks: HealthCheck[]; checked_at: string };

// ---------------- 人工修订 ----------------
export type RevisionOp = { op: string; value: Record<string, unknown> };

export type RevisionItem = {
  run_id: string;
  revision_no: number;
  editor_id: string;
  editor_role: string;
  reason: string;
  ops: RevisionOp[];
  diff_summary: { op: string; target?: unknown; before?: unknown; after?: unknown; note?: string }[];
  validation: Record<string, unknown>;
  affected_actions: Record<string, unknown>[];
  status: string;
  created_at: string;
};

export type RevisionDiff = {
  run_id: string;
  from: number;
  to: number;
  changed: boolean;
  changes: { field: string; before: unknown; after: unknown }[];
};

export function listRevisions(runId: string) {
  return api.get<{ run_id: string; current_revision: number; items: RevisionItem[] }>(`/runs/${runId}/revisions`);
}

export function submitRevision(
  runId: string,
  payload: { reason: string; expected_revision: number; ops: RevisionOp[] },
) {
  return api.post<{ revision: RevisionItem; output: AgentOutput; revision_no: number }>(
    `/runs/${runId}/revisions`,
    payload,
  );
}

export function fetchRevisionDiff(runId: string, fromNo: number, toNo?: number) {
  const query = toNo === undefined ? `from_no=${fromNo}` : `from_no=${fromNo}&to_no=${toNo}`;
  return api.get<RevisionDiff>(`/runs/${runId}/diff?${query}`);
}
