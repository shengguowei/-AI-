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
};

const DEFAULT_TIMEOUT_MS = 20000;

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
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      method,
      headers: {
        "Content-Type": "application/json",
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
  post: <T>(path: string, body?: unknown, headers?: Record<string, string>) =>
    request<T>("POST", path, body, { headers }),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body?: unknown) => request<T>("PATCH", path, body),
};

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
  requested_at: string;
  expires_at: string;
  amount?: { amount: string; currency: string } | null;
  snapshot_version: string;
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
