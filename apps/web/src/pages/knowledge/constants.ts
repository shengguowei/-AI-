import type { UploadFile } from "antd";

/**
 * 知识库（P44）的类型与文案常量。
 *
 * 类型逐字段对齐后端 G4 白名单（routers/knowledge.py `_doc_public` / `_job_public`），
 * **不造字段**：发现响应与这里的类型不一致时改后端或改文档，不写兼容性猜测。
 * 文案映射表与接口文档 §5 对齐；后端加 error_code 时这张表必须跟上，
 * 否则会把未知错误显示成原始 code（下有兜底，但兜底是给人排查用的，不是给用户看的）。
 */

// ---------------- 响应类型（G4 白名单） ----------------

export type KbDocStatus = "pending" | "parsing" | "chunking" | "embedding" | "ready" | "failed" | "superseded";

export type KbDocument = {
  id: string;
  tenant_id: string;
  title: string;
  source: string;
  store_key: string | null;
  status: KbDocStatus;
  version: number;
  chunk_count: number;
  error_code: string | null;
  byte_size: number;
  ext: string;
  created_by: string;
  created_at: string;
  updated_at: string | null;
  deleted_at: string | null;
};

export type KbJob = {
  id: string;
  document_id: string;
  stage: string;
  attempts: number;
  error_code: string | null;
  error_message: string | null;
  started_at: string | null;
  finished_at: string | null;
};

export type KbChunkPreview = {
  seq: number;
  heading_path: string;
  token_count: number;
  text: string;
};

export type KbDocList = { items: KbDocument[]; total: number; limit: number; offset: number };

export type KbDocDetail = { document: KbDocument; jobs: KbJob[]; chunk_preview: KbChunkPreview[] };

export type KbUploadResult = { document: KbDocument; job: KbJob | null; deduplicated: boolean };

export type KbDeleteResult = { document_id: string; chunks_removed: number; deleted: boolean };

export type KbCitation = {
  document_id: string;
  chunk_id: string;
  title: string;
  heading_path: string;
  seq: number;
  score: number;
};

export type KbQueryResult = {
  question: string;
  insufficient_context: boolean;
  citations: KbCitation[];
  answer: string | null;
  answer_model: string | null;
  generated: boolean;
  truncated: boolean;
  latency_ms: number;
};

export type KbTenantRow = { code: string; name: string; isolation: string; status: string; created_at: string };

/** GET /meta/knowledge：租户 Tab 显隐与检索模式提示的依据 */
export type KbMeta = { rag_embed_mode: "hub" | "hashing"; rag_multi_tenant: boolean };

// ---------------- 文案映射 ----------------

/** 上传扩展名预检：与后端 `_UPLOAD_EXTS` 同表。前端先拦一道只为省一次请求，
 * 后端仍是唯一权威——前端改这张表不代表后端接受。 */
export const KB_UPLOAD_EXTS = [".txt", ".md", ".markdown", ".pdf", ".docx"] as const;

export const KB_PROCESSING: ReadonlySet<string> = new Set(["pending", "parsing", "chunking", "embedding"]);

export const KB_STAGE_TEXT: Record<string, string> = {
  pending: "排队中",
  parsing: "解析原文",
  chunking: "切分语块",
  embedding: "生成向量",
  ready: "就绪",
  failed: "失败",
};

export const KB_ERROR_TEXT: Record<string, string> = {
  parse_unsupported: "格式不支持（支持 txt / md / pdf / docx）",
  parse_encoding: "文本编码无法识别（既非 UTF-8 也非 GB 系）",
  parse_encrypted: "PDF 已加密，无法解析",
  parse_empty: "没有可提取的文本内容（扫描件需 OCR，当前不支持）",
  parse_dependency: "服务器缺少解析组件（pypdf / python-docx），联系管理员",
  parse_failed: "解析失败，文件可能损坏，请重新导出后上传",
  scale_exceeded: "超出知识库规模上限（当前租户切块总量达到上限）",
  ingest_failed: "入库过程出现异常，详情见任务历史",
};

export function kbErrorText(code: string | null | undefined): string {
  if (!code) return "未知错误";
  return KB_ERROR_TEXT[code] ?? `未知错误（${code}）`;
}

/** 大小人文化：切块 byte_size 的 KB/MB 自适应。 */
export function kbBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}

/** 上传前的前端预检：扩展名不在白名单即拒。返回错误文案或 null。 */
export function kbUploadRejectReason(file: UploadFile): string | null {
  const name = file.name || "";
  const dot = name.lastIndexOf(".");
  const ext = dot >= 0 ? name.slice(dot).toLowerCase() : "";
  if (!(KB_UPLOAD_EXTS as readonly string[]).includes(ext)) {
    return `不支持的语料格式：${ext || "(无扩展名)"}，仅支持 ${KB_UPLOAD_EXTS.join(" / ")}`;
  }
  return null;
}
