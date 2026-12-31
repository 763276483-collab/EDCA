export interface Evidence {
  message_id: string;
  quote: string;
  session_id?: string;
  agent?: string;
  role?: string;
  recorded_at?: string;
}

export interface Candidate {
  id: string;
  topic: string;
  kind: string;
  memory: string;
  status: string;
  use_when: string;
  tags: string[];
  effective_at: string | null;
  action: string;
  existing_id: string | null;
  evidence: Evidence[];
  question: string | null;
}

export interface CuratorBatch {
  space_id: string;
  handle: string;
  ttl_seconds: number;
  packet: {
    batch_id: string;
    space: string;
    messages: Array<{ id: string; text: string; role: string; recorded_at: string; conversation?: number }>;
    existing_memories: Array<{
      existing_id: string;
      memory: string;
      topic: string;
      kind: string;
      status: string;
      effective_at: string | null;
    }>;
  };
}

export interface Review {
  review_id: string;
  draft: {
    batch_id: string;
    items: Candidate[];
    skipped_counts: Record<string, number>;
    overviews: Array<{ topic: string; summary: string; item_ids: string[] }>;
  };
}

export interface FusionSourceRef {
  memory_id: string;
  summary: string;
  verbatim_quote: string;
  source_agent: string;
  recorded_at: string;
  kind: string;
  space_id: string;
}

export interface FusionMetadata {
  topic: string;
  auto_eligible?: boolean;
  state?: "equivalent" | "complementary" | "review";
  source_groups?: number[];
  source_weights?: number[];
  source_claims?: number[];
  evidence_groups?: number;
  effective_support?: number;
  support_floor?: number;
  strategy: "synthesize" | "merge_keep_sources" | "supersede_sources";
  fused_at: string;
  source_ids: string[];
  sources: FusionSourceRef[];
  shared_clues: string[];
}

export const RECOMMENDED_CATEGORIES = [
  "个人信息",
  "长期偏好",
  "项目约定",
  "项目决策",
  "项目进展",
  "项目经验",
  "重要经历",
  "人际关系",
  "学习目标",
  "其他事实",
] as const;

export const CURATION_STATUS_LABELS: Record<string, string> = {
  llm_curated: "已由大模型整理",
  local_auto: "本地自动提取",
  pending_semantic: "待语义整理",
  user_confirmed: "用户手动确认",
};

export type ComparisonMember = Pick<MemoryItem, "memory_id" | "speaker" | "source_agent" | "recorded_at" |
  "effective_at" | "category" | "curation_status" | "kind" | "modality" | "pinned" | "valid_to" |
  "entities" | "keywords" | "summary" | "verbatim_quote"> & { truncated: boolean };
export interface ConflictPair {
  conflict_id: string;
  version: number;
  space_id: string;
  space_name: string;
  reason: string;
  members: [ComparisonMember, ComparisonMember];
  related: boolean;
  can_select: boolean;
  can_unlink: boolean;
  preview_token: string;
}
export interface ConflictPage { index: number; total: number; pair: ConflictPair | null }
export interface ConflictResolution { ok: true; undo: string | null; seconds: number }

export type ReviewView = "known" | "review" | "current";

export interface MemoryReviewInput {
  space_id: string;
  date: string;
  minute?: string;
  view: ReviewView;
  q?: string;
  focus_tags?: string[];
  changes_only?: boolean;
  page: number;
  revision?: string;
}

export interface MemoryReviewResult {
  space_id: string;
  view: ReviewView;
  through: string;
  now: string;
  local_mirror: boolean;
  total: number;
  page: number;
  page_size: number;
  revision: string;
  counts: Record<ReviewView | "later" | "replaced", number>;
  items: Array<{
    memory_id: string; category: string; speaker: string; modality: string;
    summary: string; labels: string[]; recorded_at: string; effective_at: string;
    shortened: boolean; disputed: boolean; pending: boolean;
    difference: "later" | "replaced" | "";
  }>;
}

export interface MemoryItem {
  revision?: string;
  detail_deferred?: boolean;
  has_unresolved_conflict?: boolean;
  curation?: Pick<Candidate, "topic" | "kind" | "status" | "use_when" | "tags" | "effective_at" | "action" | "evidence">;
  fusion?: FusionMetadata | null;
  is_fused?: boolean;
  match_score?: number;
  match_clues?: string[];
  memory_id: string;
  space_id: string;
  source_agent: string;
  speaker: "user" | "assistant" | string;
  kind: string;
  modality: string;
  summary: string;
  verbatim_quote: string;
  keywords: string[];
  category?: string;
  importance?: number | null;
  confidence?: number | null;
  entities?: string[];
  curation_status?: "llm_curated" | "local_auto" | "pending_semantic" | "user_confirmed";
  curation_status_label?: string;
  recorded_at: string;
  effective_at: string;
  valid_to?: string | null;
  status: "active" | "pending_confirm" | "superseded" | "deleted";
  pinned: boolean;
  search_clues?: string[];
  raw_score?: number;
  deliveries: Array<{
    delivery_id: string;
    agent_type: string;
    query_preview: string;
    delivered_snippet: string;
    delivery_status: string;
    match_clues: string[];
    delivered_at: string;
  }>;
  previous_version?: {
    memory_id: string;
    summary: string;
    verbatim_quote: string;
    recorded_at: string;
    effective_at: string;
    valid_to?: string;
  } | null;
}

export interface RecurationJob {
  job_id: string;
  space_id: string;
  filter_status: string;
  batch_size: number;
  status: "running" | "paused" | "completed";
  cursor_offset: number;
  total_candidates: number;
  processed_count: number;
  applied_count: number;
  authorized_external: boolean;
  created_at: string;
  updated_at: string;
  batches: Array<{
    batch_index: number;
    count: number;
    applied_at: string;
    rolled_back_at: string | null;
  }>;
}

export interface RecurationBatchItem {
  memory_id: string;
  space_id: string;
  recorded_at: string;
  source_agent: string;
  summary: string;
  verbatim_quote: string;
  keywords: string[];
  entities: string[];
  category: string;
  importance: number | null;
  confidence: number | null;
  curation_status: string;
  curation_status_label: string;
  local_suggestion: {
    summary: string;
    keywords: string[];
    entities: string[];
    category: string;
    importance: number;
    confidence: number;
  };
  duplicates: Array<{ memory_id: string; summary: string; similarity: number }>;
  conflicts: Array<{ memory_id: string; summary: string; shared_entities: string[]; shared_keywords: string[]; reason: string }>;
}

export interface RecurationPreviewItem {
  memory_id: string;
  before: {
    summary: string;
    keywords: string[];
    entities: string[];
    category: string;
    importance: number | null;
    confidence: number | null;
    curation_status: string;
  };
  after: {
    summary: string;
    keywords: string[];
    entities: string[];
    category: string;
    importance: number | null;
    confidence: number | null;
    curation_status: string;
  };
  summary_changed: boolean;
  vector_action: "preserve_existing" | "recompute_on_apply";
  duplicates: Array<{ memory_id: string; summary: string; similarity: number }>;
  conflicts: Array<{ memory_id: string; summary: string; reason: string }>;
}

export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  kind: "fusion" | "semantic" | "space" | "cross_agent";
  weight: number;
  shared_terms: string[];
}

export interface FusionAssessment {
  state: "equivalent" | "complementary" | "review" | "blocked";
  allowed: boolean;
  can_supersede: boolean;
  auto_eligible?: boolean;
  reason: string;
  reason_code: string;
  labels: string[];
  source_count: number;
  source_weights: number[];
  source_groups: number[];
  source_claims: number[];
  evidence_groups: number;
  claim_count: number;
  effective_support: number;
  support_floor?: number;
  shared_terms: string[];
  proposed_summary: string;
}

export interface FusionPreview {
  assessment: FusionAssessment;
  preview_token: string;
  topic: string;
  sources: Pick<FusionSourceRef, "memory_id" | "summary" | "source_agent" | "recorded_at">[];
}

export interface FusionSubmission {
  source_ids: string[];
  space_id: string;
  preview_token: string;
  topic: string;
  summary: string;
  strategy: "merge_keep_sources" | "supersede_sources";
  pinned: boolean;
}

export interface FusionSuggestion {
  assessment?: FusionAssessment;
  id: string;
  topic: string;
  space_id: string;
  reason: string;
  shared_terms: string[];
  memory_ids: string[];
  proposed_summary: string;
}

export interface GraphMatch {
  memory_id: string;
  match_score: number;
  match_clues: string[];
}

export interface MemoryGraphPayload {
  nodes: MemoryItem[];
  edges: GraphEdge[];
  suggestions: FusionSuggestion[];
  spaces: Array<{ space_id: string; name: string; kind: string; description?: string; excluded: number }>;
  stats: {
    revision?: string;
    memory_count: number;
    fused_count: number;
    edge_count: number;
    fusion_edge_count: number;
    suggestion_count: number;
  };
}

export interface AgentCatalogSpec {
  agent_type: string;
  display_name: string;
  priority: number;
  category: string;
  docs_url: string;
  integration_modes: string[];
  hook_events: string[];
  config_path_template: string;
  restart_required: string;
  history_retention_warning: string | null;
  default_capabilities: Record<string, string>;
  notes: string;
}

export interface ConnectionRecord {
  connection_id: string;
  agent_type: string;
  display_name: string;
  client_version: string;
  status: string;
  authorized: boolean;
  allowed_spaces: string[];
  perms: Record<string, boolean>;
  capabilities: Record<string, string>;
  last_handshake_at?: string | null;
  last_auto_record_at?: string | null;
}

let _baseUrl = "";
let _token = "";

export async function initEndpoint(): Promise<void> {
  const w = window as unknown as {
    __EDCA_TOKEN__?: string;
    __TAURI_INTERNALS__?: { invoke?: <T>(cmd: string) => Promise<T> };
  };
  if (typeof window === "undefined" || !window.location) return;
  // Unified contract: daemon serves dist/ and injects window.__EDCA_TOKEN__ in memory.
  if (w.__EDCA_TOKEN__) {
    _baseUrl = "";
    _token = w.__EDCA_TOKEN__;
    return;
  }
  const proto = window.location.protocol;
  // On Windows WebView2 serves the embedded Tauri app on a virtual HTTP origin.
  const nativeOrigin = window.location.origin === "http://tauri.localhost" ||
    window.location.origin === "https://tauri.localhost";
  if (proto === "tauri:" || proto === "file:" || nativeOrigin) {
    // Do not fall back to a hardcoded port or plaintext env secret.
    if (typeof w.__TAURI_INTERNALS__?.invoke === "function") {
      const ep = await w.__TAURI_INTERNALS__.invoke<{ url?: string; token_ready?: boolean }>("get_core_endpoint");
      if (ep?.url && /^http:\/\/127\.0\.0\.1:\d+$/.test(ep.url)) {
        window.location.replace(`${ep.url}/`);
        return;
      }
    }
    throw new Error("未检测到由本地 EDCA 后台托管的页面凭据，请通过专用启动入口打开。");
  }
  _baseUrl = "";
}

export interface SessionCandidate {
  internal_session_id: string;
  space_id: string;
  connection_id: string;
}

export interface SessionTarget {
  internal_session_id?: string | null;
  session_id?: string | null;
  space_id?: string | null;
  connection_id?: string | null;
}

export interface SessionRecord {
  internal_session_id?: string;
  session_id: string;
  space_id: string;
  connection_id: string;
  agent_type: string;
  title: string;
  excluded: number;
  message_count?: number;
  preview?: string;
  updated_at: string;
  deleted_at?: string | null;
}

export class EdcaApiError extends Error {
  status: number;
  code?: string;
  candidates?: SessionCandidate[];
  constructor(message: string, status: number, code?: string, candidates?: SessionCandidate[]) {
    super(message);
    this.name = "EdcaApiError";
    this.status = status;
    this.code = code;
    this.candidates = candidates;
  }
}

export function sessionRowKey(target: SessionTarget): string {
  const isid = typeof target.internal_session_id === "string" ? target.internal_session_id.trim() : "";
  if (isid) return isid;
  return `${target.space_id || ""}\u001f${target.connection_id || ""}\u001f${target.session_id || ""}`;
}

export function canSafelyWriteSession(target: SessionTarget | null | undefined): boolean {
  if (!target) return false;
  const isid = typeof target.internal_session_id === "string" ? target.internal_session_id.trim() : "";
  if (isid) {
    return isid === target.internal_session_id && !isid.includes("/") && !isid.includes("\\") && !isid.includes("\u0000");
  }
  const sid = typeof target.session_id === "string" ? target.session_id : "";
  const sp = typeof target.space_id === "string" ? target.space_id.trim() : "";
  const cid = typeof target.connection_id === "string" ? target.connection_id.trim() : "";
  if (!sid || sid !== sid.trim() || sid.includes("/") || sid.includes("\\") || sid.includes("\u0000")) {
    return false;
  }
  return Boolean(sp && cid);
}

function resolveSessionRef(
  target: string | SessionTarget,
  opts: { requireScopeForLegacy?: boolean } = {}
): { ref: string; space_id?: string; connection_id?: string; isInternal: boolean } {
  if (typeof target === "string") {
    const trimmed = target.trim();
    if (!trimmed || target !== trimmed || trimmed.includes("/") || trimmed.includes("\\") || trimmed.includes("\u0000")) {
      throw new EdcaApiError("无效或包含不安全字符的会话编号，已阻止请求。", 400, "invalid_session_route");
    }
    const isInternal = trimmed.startsWith("isess_");
    if (!isInternal && opts.requireScopeForLegacy) {
      throw new EdcaApiError("缺少内部会话编号或完整范围（空间与连接），已禁止写入操作。", 400, "unsafe_legacy_session_ref");
    }
    return { ref: trimmed, isInternal };
  }
  const rawIsid = typeof target.internal_session_id === "string" ? target.internal_session_id : "";
  const space_id = typeof target.space_id === "string" && target.space_id.trim() ? target.space_id.trim() : undefined;
  const connection_id =
    typeof target.connection_id === "string" && target.connection_id.trim() ? target.connection_id.trim() : undefined;
  if (rawIsid.trim()) {
    if (rawIsid !== rawIsid.trim() || rawIsid.includes("/") || rawIsid.includes("\\") || rawIsid.includes("\u0000")) {
      throw new EdcaApiError("无效的内部会话编号，已阻止请求。", 400, "invalid_session_route");
    }
    return { ref: rawIsid, space_id, connection_id, isInternal: true };
  }
  const rawSid = typeof target.session_id === "string" ? target.session_id : "";
  if (!rawSid || rawSid !== rawSid.trim() || rawSid.includes("/") || rawSid.includes("\\") || rawSid.includes("\u0000")) {
    throw new EdcaApiError("旧版会话编号无法安全放入请求路径，请升级后端后重试。", 400, "unsafe_legacy_session_ref");
  }
  if (opts.requireScopeForLegacy && (!space_id || !connection_id)) {
    throw new EdcaApiError("旧版会话缺少空间或连接信息，已禁止写入操作。", 400, "unsafe_legacy_session_ref");
  }
  return { ref: rawSid, space_id, connection_id, isInternal: false };
}

function buildSessionPath(
  ref: string,
  suffix = "",
  scope?: { space_id?: string; connection_id?: string }
): string {
  const base = `/api/sessions/${encodeURIComponent(ref)}${suffix}`;
  const qs = new URLSearchParams();
  if (scope?.space_id) qs.set("space_id", scope.space_id);
  if (scope?.connection_id) qs.set("connection_id", scope.connection_id);
  const s = qs.toString();
  return s ? `${base}?${s}` : base;
}

type PhoneTransport=(method:string,path:string,body?:unknown,signal?:AbortSignal)=>Promise<unknown>;
let phoneTransport:PhoneTransport|undefined;
export function usePhoneTransport(send:PhoneTransport){phoneTransport=send}
async function req<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  if (phoneTransport) return phoneTransport(method,path,body,signal) as Promise<T>;
  const res = await fetch(`${_baseUrl}${path}`, {
    method,
    headers: { "Content-Type": "application/json", "X-EDCA-Token": _token },
    body: body ? JSON.stringify(body) : undefined,
    signal,
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    if (path.startsWith("/api/device-link/") && res.status === 404) {
      throw new EdcaApiError("unknown_device_link_action", res.status, "unknown_device_link_action");
    }
    if (path.startsWith("/api/curation/") && res.status === 404) {
      throw new EdcaApiError("请从设置中退出旧版后台服务，重新启动 EDCA。", res.status, "curation_not_found");
    }
    const candidates: SessionCandidate[] | undefined = Array.isArray(detail?.candidates)
      ? detail.candidates
          .filter(
            (c: any) =>
              c &&
              typeof c.internal_session_id === "string" &&
              typeof c.space_id === "string" &&
              typeof c.connection_id === "string"
          )
          .map((c: any) => ({
            internal_session_id: c.internal_session_id,
            space_id: c.space_id,
            connection_id: c.connection_id,
          }))
      : undefined;
    throw new EdcaApiError(
      detail?.error || `EDCA 核心请求失败 (${res.status})`,
      res.status,
      detail?.code || detail?.error,
      candidates
    );
  }
  return (await res.json()) as T;
}

export type StudyTurn = {
  state: "running" | "complete" | "failed" | "cancelled";
  text: string;
  error: string;
  progress?: {
    phase: "starting" | "waiting" | "responding" | "retrying" | "finishing";
    elapsedSeconds: number;
    idleSeconds: number;
    preview?: string;
  };
};
export type SkydiveMode = "default" | "ptt" | "text";
export interface SkydiveLive {
  active: boolean;
  session_id?: string;
  session_mode?: SkydiveMode;
  bar_visible?: boolean;
  busy?: boolean;
  mic_enabled?: boolean;
  continuous_voice?: boolean;
  stream_active?: boolean;
  decoding?: boolean;
  mic_issue?: boolean;
  hotkey_conflict?: boolean;
  wake_pending?: boolean;
  followup_remaining?: number;
  screen_context?: boolean;
  manual_screen_pause?: boolean;
  screen_context_state?: string;
  sent?: number;
  reused?: number;
  pending?: boolean;
  choices?: number;
  voice_filter?: { ignored: number; local: number; model_requests: number };
  events?: Array<{
    kind: string; source: string; result: string; total_ms: number | null;
    asr_ms: number | null; first_ms: number | null;
  }>;
}
export interface CommandPreview {
  ok: true;
  preview_only: true;
  kind: string;
  title: string;
  detail: string;
  needs_wake: boolean;
  blocked: boolean;
  confirmation: boolean;
}
export interface OverlayTextStyle {
  font_size: number;
  text_color: string;
  bold: boolean;
}

export const edcaApi = {
  workflow: <T,>(method: string, suffix = "", body?: unknown) =>
    req<T>(method, "/api/workflows" + suffix, body),
  studyAgents: () => req<{agents: {agent_type: string; display_name: string}[]}>("GET", "/api/study/agents"),
  studyMic: async (id: string, action: "start" | "renew" | "end") => {
    if (phoneTransport || !["127.0.0.1", "localhost"].includes(window.location.hostname))
      throw Error("语音输入仅支持本机桌面端。");
    return req<{ok: boolean}>("POST", "/api/study/dictation", {id, action}, AbortSignal.timeout(4000));
  },
  studyTranscribe: async (pcm16: string, signal: AbortSignal) => {
    if (phoneTransport || !["127.0.0.1", "localhost"].includes(window.location.hostname))
      throw Error("语音输入仅支持本机桌面端。");
    return req<{text: string}>("POST", "/api/study/transcribe", {pcm16}, signal);
  },
  studyModels: (agent: string) => req<GroupModelsResponse>("GET", "/api/study/models?agent_type=" + encodeURIComponent(agent)),
  studyTurn: (
    key: string, method: "GET" | "POST" | "DELETE",
    body?: {agent:string; model:string; prompt:string; purpose?: "study" | "summary" | "workflow"},
    signal?: AbortSignal,
  ) => req<StudyTurn>(method, "/api/study/turns/" + encodeURIComponent(key), body, signal),
  getMemoryGraph: (params: { space?: string; q?: string } = {}, signal?: AbortSignal) => {
    const qs = new URLSearchParams();
    if (params.space) qs.set("space", params.space);
    if (params.q) qs.set("q", params.q);
    return req<MemoryGraphPayload>("GET", `/api/memories/graph?${qs.toString()}`, undefined, signal);
  },
  refreshMemoryGraph: (params: { space: string; q: string }, known: string, signal: AbortSignal) => {
    const qs = new URLSearchParams({ ...params, view: "stars" });
    if (known) qs.set("known", known);
    return req<MemoryGraphPayload | { revision: string; matches: GraphMatch[] }>(
      "GET", `/api/memories/graph?${qs}`, undefined, signal);
  },
  memoryDetail: (id: string, signal: AbortSignal) =>
    req<{ memories: MemoryItem[] }>("POST", "/api/memories/batch", { ids: [id] }, signal),
  compareConflict: (space_id: string, memory_id: string, index: number, signal: AbortSignal) =>
    req<ConflictPage>("POST", "/api/local/conflict-review", { space_id, memory_id, index }, signal),
  decideConflict: (pair: ConflictPair, winner?: string) =>
    req<ConflictResolution>("POST", "/api/local/conflict-review", {
      conflict_id: pair.conflict_id, version: pair.version, preview_token: pair.preview_token,
      action: winner ? "select" : "unlink", winner_memory_id: winner,
    }),
  undoConflict: (undo: string) => req<{ ok: true }>("POST", "/api/local/conflict-review", { undo }),
  reviewMemories: (payload: MemoryReviewInput, signal?: AbortSignal) =>
    req<MemoryReviewResult>("POST", "/api/local/memory-review", payload, signal),
  previewFusion: (payload: { source_ids: string[]; space_id?: string }, signal?: AbortSignal) =>
    req<FusionPreview>("POST", "/api/memories/fuse/preview", payload, signal),
  fuseMemories: (payload: FusionSubmission) =>
    req<{ memory: MemoryItem }>("POST", "/api/memories/fuse", payload),
  prepare: (payload: { space_id: string; session_ids: string[]; text: string; existing_ids: string[] }) =>
    req<CuratorBatch>("POST", "/api/curation/prepare", payload),
  getPrompt: (handle: string) => req<{ prompt: string }>("POST", "/api/curation/prompt", { handle }),
  localModels: (port: number) => req<{ models: string[] }>("POST", "/api/curation/models", { port }),
  runCurator: (handle: string, port: number, model: string) =>
    req<{ result: string }>("POST", "/api/curation/run", { handle, port, model }),
  review: (handle: string, result: string) => req<Review>("POST", "/api/curation/review", { handle, result }),
  saveReview: (handle: string, review_id: string, item_ids: string[], expected_space_id: string) =>
    req<{ memory_ids: string[]; skipped: string[]; space_id: string; space_name: string }>("POST", "/api/curation/save", {
      expected_space_id,
      handle,
      review_id,
      item_ids,
      confirmed: true,
    }),
  discard: (handle: string) => req("POST", "/api/curation/discard", { handle }),
  health: () => req<any>("GET", "/api/health"),
  enterDemo: () => req<any>("POST", "/api/demo/enter", {}),
  clearDemo: () => req<any>("POST", "/api/demo/clear", {}),
  listSpaces: () =>
    req<{ spaces: Array<{ space_id: string; name: string; kind: string; description?: string; excluded: number }> }>(
      "GET",
      "/api/spaces"
    ),
  createSpace: (name: string, description = "") => req<any>("POST", "/api/spaces", { name, description }),
  listMemories: (params: { space?: string; tab?: string; agent?: string; q?: string }) => {
    const qs = new URLSearchParams();
    if (params.space) qs.set("space", params.space);
    if (params.tab) qs.set("tab", params.tab);
    if (params.agent) qs.set("agent", params.agent);
    if (params.q) qs.set("q", params.q);
    return req<{ memories: MemoryItem[]; retrieval_mode: string; elapsed_ms?: number }>(
      "GET",
      `/api/memories?${qs.toString()}`
    );
  },
  addMemory: (
    space_id: string,
    text: string,
    kind = "fact",
    keywords?: string[],
    extra?: { category?: string; importance?: number; entities?: string[] }
  ) => req<{ memory: MemoryItem }>("POST", "/api/memories", { space_id, text, kind, keywords, ...extra }),
  updateMemoryMetadata: (
    memory_id: string,
    patch: {
      summary?: string;
      keywords?: string[];
      category?: string;
      importance?: number | null;
      confidence?: number | null;
      entities?: string[];
      curation_status?: string;
    }
  ) => req<{ memory: MemoryItem }>("PATCH", `/api/memories/${memory_id}/metadata`, patch),
  reviseMemory: (memory_id: string, summary: string, expected_revision?: string) =>
    req<{ memory: MemoryItem }>("POST", `/api/memories/${memory_id}/revise`, { summary, verbatim_quote: summary, expected_revision }),
  pinMemory: (memory_id: string, pinned: boolean | undefined, confirm = false, expected_revision?: string) =>
    req<{ memory: MemoryItem }>("POST", `/api/memories/${memory_id}/pin`, { pinned, confirm, expected_revision }),
  deleteMemory: (memory_id: string, mode: "memory_only" | "memory_and_source") =>
    req<any>("DELETE", `/api/memories/${memory_id}?mode=${mode}`, { mode }),
  listRecurationJobs: () => req<{ jobs: RecurationJob[] }>("GET", "/api/recuration/jobs"),
  createRecurationJob: (payload: {
    space_id?: string;
    filter_status?: string;
    batch_size?: number;
    authorized_external?: boolean;
  }) => req<{ job: RecurationJob }>("POST", "/api/recuration/jobs", payload),
  pauseRecurationJob: (job_id: string) => req<{ job: RecurationJob }>("POST", `/api/recuration/jobs/${job_id}/pause`, {}),
  resumeRecurationJob: (job_id: string) => req<{ job: RecurationJob }>("POST", `/api/recuration/jobs/${job_id}/resume`, {}),
  nextRecurationBatch: (job_id: string, authorized_external?: boolean) =>
    req<{
      job: RecurationJob;
      batch_index: number;
      offset: number;
      count: number;
      remaining: number;
      items: RecurationBatchItem[];
      authorization_required: boolean;
      export_prompt: string | null;
    }>("POST", `/api/recuration/jobs/${job_id}/next-batch`, authorized_external !== undefined ? { authorized_external } : {}),
  previewRecurationBatch: (job_id: string, proposals: Array<Record<string, unknown>>) =>
    req<{ job_id: string; count: number; previews: RecurationPreviewItem[] }>("POST", `/api/recuration/jobs/${job_id}/preview`, { proposals }),
  applyRecurationBatch: (job_id: string, proposals: Array<Record<string, unknown>>, confirmed = true) =>
    req<{
      ok: boolean;
      job: RecurationJob;
      batch_index: number;
      applied_count: number;
      applied_ids: string[];
      vectors_preserved: number;
      vectors_recomputed: number;
    }>("POST", `/api/recuration/jobs/${job_id}/apply`, { proposals, confirmed }),
  rollbackRecurationBatch: (job_id: string, batch_index?: number) =>
    req<{ ok: boolean; job: RecurationJob; batch_index: number; restored_count: number; restored_ids: string[] }>(
      "POST",
      `/api/recuration/jobs/${job_id}/rollback`,
      batch_index !== undefined ? { batch_index } : {}
    ),
  listSessions: (q = "", space = "all", signal?: AbortSignal) =>
    req<{ sessions: SessionRecord[] }>(
      "GET",
      `/api/sessions?q=${encodeURIComponent(q)}${space === "all" ? "" : "&space=" + encodeURIComponent(space)}`,
      undefined,
      signal
    ),
  getSessionMessages: async (target: string | SessionTarget, signal?: AbortSignal) => {
    const r = resolveSessionRef(target, { requireScopeForLegacy: false });
    return req<{ messages: any[] }>(
      "GET",
      buildSessionPath(r.ref, "/messages", { space_id: r.space_id, connection_id: r.connection_id }),
      undefined,
      signal
    );
  },
  excludeSession: async (target: string | SessionTarget, excluded: boolean) => {
    const r = resolveSessionRef(target, { requireScopeForLegacy: true });
    return req<any>("POST", buildSessionPath(r.ref, "/exclude"), {
      excluded,
      ...(r.space_id ? { space_id: r.space_id } : {}),
      ...(r.connection_id ? { connection_id: r.connection_id } : {}),
    });
  },
  deleteSession: async (target: string | SessionTarget) => {
    const r = resolveSessionRef(target, { requireScopeForLegacy: true });
    return req<any>(
      "DELETE",
      buildSessionPath(r.ref, "", { space_id: r.space_id, connection_id: r.connection_id })
    );
  },
  catalog: () => req<{ catalog: AgentCatalogSpec[]; connections: ConnectionRecord[] }>("GET", "/api/connections/catalog"),
  saveConnection: (payload: any) => req<any>("POST", "/api/connections", payload),
  pairingPrompt: (payload: any) =>
    req<{ pairing_code: string; copy_prompt: string }>("POST", "/api/connections/pairing-prompt", payload),
  configPreview: (payload: any) => req<{ diff: string; target_path: string }>("POST", "/api/connections/config-preview", payload),
  configApply: (payload: any) => req<any>("POST", "/api/connections/config-apply", payload),
  disconnect: (payload: any) => req<any>("POST", "/api/connections/disconnect", payload),
  scanAgentHistory: (payload: { agent_type: string; custom_path?: string; max_files?: number; max_turns?: number }) =>
    req<{
      agent_type: string;
      checked_paths: string[];
      matched_files: string[];
      file_count: number;
      total_turns_found: number;
      extractable_memories_estimate: number;
      sample_items: Array<{
        turn_key: string;
        source_name: string;
        role: string;
        text: string;
        recorded_at: string;
        will_extract_memory: boolean;
        extract_kind?: string | null;
      }>;
      sync_prompt: string;
      elapsed_ms: number;
    }>("POST", "/api/connections/history/scan", payload),
  importAgentHistory: (payload: {
    agent_type: string;
    connection_id?: string;
    space_id?: string;
    custom_path?: string;
    max_files?: number;
    max_turns?: number;
    only_extractable?: boolean;
    archive_only?: boolean;
  }) => req<any>("POST", "/api/connections/history/import", payload),
  importAllConnectedHistory: (payload: { space_id?: string; max_files?: number; max_turns?: number } = {}) =>
    req<any>("POST", "/api/connections/history/import-all", payload),
  scanLocalAgents: () =>
    req<{
      ok: boolean;
      agents: Array<{
        agent_type: string;
        display_name: string;
        category: string;
        detected: boolean;
        detect_reason: string;
        auto_connect_supported: boolean;
        config_path: string | null;
        config_format: string;
        config_has_edca: boolean;
        rule_path: string | null;
        rule_has_edca: boolean;
        is_connected: boolean;
        connection_id: string;
      }>;
      detected_count: number;
      auto_ready_count: number;
      connected_count: number;
      scanned_at: string;
    }>("POST", "/api/connections/scan-local", {}),
  oneClickConnect: (payload: { agent_type: string; allowed_spaces?: string[]; write_rules?: boolean }) =>
    req<any>("POST", "/api/connections/one-click-connect", payload),
  connectAllDetected: (payload: { allowed_spaces?: string[]; write_rules?: boolean } = {}) =>
    req<any>("POST", "/api/connections/connect-all-detected", payload),
  oneClickDisconnect: (payload: { agent_type: string; connection_id: string; remove_config?: boolean }) =>
    req<any>("POST", "/api/connections/one-click-disconnect", payload),
  remoteMcpStatus: () => req<any>("GET", "/api/remote-mcp/status"),
  remoteMcpStart: (payload: { port?: number; public_url?: string } = {}) => req<any>("POST", "/api/remote-mcp/start", payload),
  remoteMcpStop: () => req<any>("POST", "/api/remote-mcp/stop", {}),
  remoteMcpConfig: (public_url: string) => req<any>("POST", "/api/remote-mcp/config", { public_url }),
  remoteMcpRevoke: () => req<any>("POST", "/api/remote-mcp/revoke", {}),
  remoteMcpTunnelStart: () => req<any>("POST", "/api/remote-mcp/tunnel/start", {}),
  remoteMcpTunnelStop: () => req<any>("POST", "/api/remote-mcp/tunnel/stop", {}),
  getSettings: () => req<{ settings: any; bge: any; uie?: any }>("GET", "/api/settings"),
  warmLocalModels: () => req<{ bge: any; uie: any }>("POST", "/api/models/warmup", {}),
  patchSettings: (patch: Record<string, unknown>) => req<any>("PATCH", "/api/settings", patch),
  showDesktopAssistant: () => req<{ok: boolean}>("POST", "/api/desktop-assistant/show", {}),
  getDesktopAssistantStatus: () => req<{
    live?: SkydiveLive;
    enabled: boolean;
    remote_enabled: boolean;
    engine?: "legacy_note" | "skydive_voice";
    ptt_hotkey?: string;
    wake_word?: string;
    followup?: boolean;
    ball_position?: { x: number; y: number } | null;
    card_position?: { x: number; y: number } | null;
    card_style?: OverlayTextStyle;
    bar_style?: OverlayTextStyle;
    continuous_voice?: boolean;
    external_vision?: boolean;
    screen_on_request?: boolean;
    screen_context?: boolean;
    foreground_control?: boolean;
    continuous_watch?: boolean;
    allowed_apps?: string[];
    bar_layout?: { x: number; y: number; width: number } | null;
    model?: {
      provider: string;
      provider_label: string;
      short_label: string;
      kind: string;
      model: string;
      effort?: string;
      service_tier?: string;
      effective_service_tier?: string;
      effective_model: string;
      base_url: string;
      effective_base_url: string;
      vision_model: string;
      display_label: string;
      supports_vision?: boolean;
      supports_streaming?: boolean;
      supports_service_tier?: boolean;
      vision_note?: string;
      verified_model?: string;
      verified_service_tier?: string;
      api_key_configured: boolean;
      api_key_hint: string;
      api_key_source: string;
    };
    skydive?: {
      active: boolean;
      session_id?: string;
      session_mode?: SkydiveMode;
      stop_hotkey?: string;
      executor_running: boolean;
      executor_binary_available?: boolean;
      hotkey_conflict?: boolean;
      allowed_apps?: string[];
      screen_on_request?: boolean;
      screen_context?: boolean;
      manual_screen_pause?: boolean;
      screen_context_state?: string;
      screen_context_stats?: { sent?: number; reused?: number; samples?: number; reason?: string };
      stopped_reason?: string;
      foreground_control?: boolean;
      continuous_watch?: boolean;
      bar_visible?: boolean;
      card_style?: OverlayTextStyle;
      bar_style?: OverlayTextStyle;
      last_diagnosis?: {
        error_code: string;
        user_message: string;
        resolution?: {
          id: string;
          kind: string;
          label: string;
          app_name?: string;
        } | null;
      } | null;
      mic_enabled?: boolean;
      continuous_voice?: boolean;
      wake_word?: string;
      wake_pending?: boolean;
      followup?: boolean;
      followup_remaining?: number;
      followup_chat?: boolean;
      busy?: boolean;
      voice_filter?: { ignored: number; local: number; model_requests: number };
      voice?: { stream_active?: boolean; decoding?: boolean; mic_error?: string;
        asr?: { available: boolean; loaded?: boolean; error?: string; reason?: string; model_dir?: string } };
      model?: {
        provider: string;
        provider_label: string;
        model: string;
        display_label: string;
      };
      metrics?: Record<string, { count: number; median_ms: number | null; p95_ms: number | null }>;
      recent_traces?: Array<{
        trace_id: string;
        source: string;
        action_category: string;
        blocked_reason?: string | null;
        result: string;
        stage_timings_ms: Record<string, number>;
      }>;
    };
  }>("GET", "/api/desktop-assistant/status?view=panel"),
  skydiveLive: () => req<SkydiveLive>("GET", "/api/desktop-assistant/skydive/live"),
  skydiveScreenPause: (paused: boolean, session_id: string) =>
    req<{ok: boolean; paused: boolean; waiting: boolean}>("POST", "/api/desktop-assistant/skydive/screen-pause", {paused, session_id}),
  skydiveQuickStart: (mode: Exclude<SkydiveMode, "default">) =>
    req<{ok: boolean; active: boolean; status: SkydiveLive}>("POST", "/api/desktop-assistant/skydive/quick-start", {mode}),
  skydivePreviewCommand: (text: string, signal?: AbortSignal) =>
    req<CommandPreview>("POST", "/api/desktop-assistant/skydive/preview-command", {text}, signal),
  patchDesktopAssistantConfig: (patch: Record<string, unknown>) => req<any>("PATCH", "/api/desktop-assistant/config", patch),
  stopDesktopAssistant: (reason = "ui_stop") => req<any>("POST", "/api/desktop-assistant/stop", { reason }),
  skydiveStatus: () => req<any>("GET", "/api/desktop-assistant/skydive/status"),
  skydiveGetModel: (refresh = false) =>
    req<any>("GET", `/api/desktop-assistant/skydive/model${refresh ? "?refresh=1" : ""}`),
  skydiveSaveModel: (payload: {
    provider?: string;
    model?: string;
    effort?: string;
    service_tier?: string;
    base_url?: string;
    vision_model?: string;
    api_key?: string;
    clear_api_key?: boolean;
  }) => req<any>("POST", "/api/desktop-assistant/skydive/model", payload),
  skydiveTestModel: (payload?: {
    provider?: string;
    model?: string;
    effort?: string;
    service_tier?: string;
    base_url?: string;
    vision_model?: string;
    api_key?: string;
  }) => req<any>("POST", "/api/desktop-assistant/skydive/model/test", payload || {}),
  skydiveToggle: (enabled: boolean) =>
    req<any>("POST", "/api/desktop-assistant/skydive/toggle", { enabled }),
  skydivePreviewEffect: (text = "", require_active = false) =>
    req<{ok: boolean}>("POST", "/api/desktop-assistant/skydive/preview-effect", { text, require_active }),
  skydiveInputBar: (opts: { visible?: boolean; focus?: boolean; require_active?: boolean } = {}) =>
    req<any>("POST", "/api/desktop-assistant/skydive/input-bar", opts),
  skydiveAuthorizeApp: (app_name: string) =>
    req<any>("POST", "/api/desktop-assistant/skydive/authorize-app", { app_name }),
  skydiveCapabilities: (refresh = false) =>
    req<any>("GET", `/api/desktop-assistant/skydive/capabilities${refresh ? "?refresh=1" : ""}`),
  skydiveMetrics: () => req<any>("GET", "/api/desktop-assistant/skydive/metrics"),
  skydiveStart: (opts: { sim_mode?: boolean; start_mic?: boolean } = {}) =>
    req<any>("POST", "/api/desktop-assistant/skydive/start", opts),
  skydiveStop: (reason = "ui_stop", close_process = false) =>
    req<any>("POST", "/api/desktop-assistant/skydive/stop", { reason, close_process }),
  skydiveCommand: (text: string, opts?: { source?: string; target_hwnd?: number }) =>
    req<any>("POST", "/api/desktop-assistant/skydive/command", { text, ...(opts || {}) }),
  skydiveConfirm: (confirm_id: string) =>
    req<any>("POST", "/api/desktop-assistant/skydive/confirm", { confirm_id }),
  skydiveReject: (confirm_id: string) =>
    req<any>("POST", "/api/desktop-assistant/skydive/reject", { confirm_id }),
  setPause: (mode: "15m" | "manual" | "private" | "resume") => req<any>("POST", "/api/pause", { mode }),
  exportData: () => req<any>("GET", "/api/export"),
  shutdown: () => req<any>("POST", "/api/system/shutdown", {}),
  // Voice Assistant API
  voiceStatus: (powercfg = false) => req<any>("GET", `/api/voice/status${powercfg ? "?powercfg=1" : ""}`),
  voicePatchSettings: (patch: Record<string, unknown>) => req<any>("PATCH", "/api/voice/settings", patch),
  voiceValidateWake: (wake_word: string) => req<any>("POST", "/api/voice/wake/validate", { wake_word }),
  voiceTestWakeStart: (wake_word: string) => req<any>("POST", "/api/voice/wake/test-start", { wake_word }),
  voiceTestWakeStop: () => req<any>("POST", "/api/voice/wake/test-stop", {}),
  voiceListenStart: () => req<any>("POST", "/api/voice/listen/start", {}),
  voiceListenStop: () => req<any>("POST", "/api/voice/listen/stop", {}),
  voiceTrigger: () => req<any>("POST", "/api/voice/trigger", {}),
  voiceCommand: (text: string, speak_result = true) => req<any>("POST", "/api/voice/command", { text, source: "ui", speak_result }),
  voiceConfirm: (task_id: string, approve: boolean) => req<any>("POST", "/api/voice/confirm", { task_id, approve }),
  voiceCancelTask: () => req<any>("POST", "/api/voice/task/cancel", {}),
  voiceProbeAgents: () => req<any>("POST", "/api/voice/agents/probe", {}),
  voiceTtsVoices: (refresh = false) => req<any>("GET", `/api/voice/tts/voices${refresh ? "?refresh=1" : ""}`),
  voiceTtsTest: (text = "") => req<any>("POST", "/api/voice/tts/test", { text }),
  voiceTtsStop: () => req<any>("POST", "/api/voice/tts/stop", {}),
  voiceChatKey: (key?: string) => key === undefined ? req<any>("DELETE", "/api/voice/chat/secret") : req<any>("POST", "/api/voice/chat/secret", {api_key:key}),
  voiceSaveMinimaxSecret: (api_key: string, group_id = "") => req<any>("POST", "/api/voice/tts/secret", { api_key, group_id }),
  voiceDeleteMinimaxSecret: () => req<any>("DELETE", "/api/voice/tts/secret"),
  // Multi-Agent Group Chat API
  groupProbeAgents: (refresh = false) =>
    req<{ agents: GroupAgentSpec[] }>("GET", `/api/groups/agents${refresh ? "?refresh=1" : ""}`),
  groupListModels: (agent_type: string, refresh = false) =>
    req<GroupModelsResponse>(
      "GET",
      `/api/groups/models?agent_type=${encodeURIComponent(agent_type)}${refresh ? "&refresh=1" : ""}`
    ),
  groupListLocalSessions: (agent_type: string, limit = 40) =>
    req<{ agent_type: string; sessions: LocalAgentSession[] }>(
      "GET",
      `/api/groups/sessions?agent_type=${encodeURIComponent(agent_type)}&limit=${limit}`
    ),
  groupList: () => req<{ groups: AgentGroupSummary[] }>("GET", "/api/groups"),
  groupDetail: (group_id: string, after_message_id?: string) =>
    req<AgentGroupDetail>(
      "GET",
      `/api/groups/${group_id}${after_message_id ? `?after_message_id=${encodeURIComponent(after_message_id)}` : ""}`
    ),
  groupCreate: (payload: {
    name: string;
    description?: string;
    workspace_dir?: string;
    space_id?: string;
    access_mode?: "workspace_write" | "read_only";
    max_rounds?: number;
    auto_save_memory?: boolean;
    members?: Array<{
      agent_type: "codex" | "antigravity" | "dsh";
      display_name?: string;
      role?: "lead" | "worker";
      specialty?: string;
      session_id?: string;
      session_title?: string;
      model_override?: string;
    }>;
  }) => req<AgentGroupDetail & { ok: boolean }>("POST", "/api/groups", payload),
  groupUpdate: (group_id: string, patch: Record<string, unknown>) =>
    req<{ ok: boolean; group: AgentGroupSummary }>("PATCH", `/api/groups/${group_id}`, patch),
  groupDelete: (group_id: string) => req<{ ok: boolean }>("DELETE", `/api/groups/${group_id}`),
  groupAddMember: (
    group_id: string,
    payload: {
      agent_type: "codex" | "antigravity" | "dsh";
      display_name?: string;
      role?: "lead" | "worker";
      specialty?: string;
      session_id?: string;
      session_title?: string;
      model_override?: string;
    }
  ) => req<{ ok: boolean; member: GroupMember; members: GroupMember[] }>("POST", `/api/groups/${group_id}/members`, payload),
  groupUpdateMember: (group_id: string, member_id: string, patch: Record<string, unknown>) =>
    req<{ ok: boolean; member: GroupMember; members: GroupMember[] }>(
      "PATCH",
      `/api/groups/${group_id}/members/${member_id}`,
      patch
    ),
  groupRemoveMember: (group_id: string, member_id: string) =>
    req<{ ok: boolean; members: GroupMember[] }>("DELETE", `/api/groups/${group_id}/members/${member_id}`),
  groupUploadAttachment: (
    group_id: string,
    payload: { filename: string; mime_type: string; data_base64: string }
  ) => req<{ ok: boolean; attachment: GroupAttachment }>("POST", `/api/groups/${group_id}/attachments`, payload),
  groupGetAttachment: (group_id: string, att_id: string) =>
    req<{ ok: boolean; id: string; name: string; mime_type: string; size: number; data_base64: string }>(
      "GET",
      `/api/groups/${group_id}/attachments/${att_id}`
    ),
  groupSendMessage: (
    group_id: string,
    content: string,
    target_member_id?: string,
    attachments?: GroupAttachment[],
    opts?: {
      mode?: "dev" | "council" | "goal";
      council_rounds?: number;
      max_steps?: number;
      budget_minutes?: number;
      delivery_mode?: "queue" | "interject";
      effort_mode?: "follow_group" | "auto" | "manual";
      manual_effort?: string;
      budget?: GroupTaskBudgetSpec;
    }
  ) =>
    req<{
      ok: boolean;
      run_id?: string;
      mission_id?: string;
      mission?: GroupMission;
      message?: GroupMessage;
      queued?: boolean;
      priority_queued?: boolean;
      queued_followup?: boolean;
      delivery_mode?: string;
      queue_length?: number;
      queued_messages?: QueuedGroupMessage[];
      error?: string;
    }>("POST", `/api/groups/${group_id}/messages`, {
      content,
      ...(target_member_id ? { target_member_id } : {}),
      ...(attachments && attachments.length > 0 ? { attachments } : {}),
      ...(opts?.mode ? { mode: opts.mode } : {}),
      ...(opts?.council_rounds ? { council_rounds: opts.council_rounds } : {}),
      ...(opts?.max_steps ? { max_steps: opts.max_steps } : {}),
      ...(opts?.budget_minutes ? { budget_minutes: opts.budget_minutes } : {}),
      ...(opts?.delivery_mode ? { delivery_mode: opts.delivery_mode } : {}),
      ...(opts?.effort_mode ? { effort_mode: opts.effort_mode } : {}),
      ...(opts?.manual_effort ? { manual_effort: opts.manual_effort } : {}),
      ...(opts?.budget ? { budget: opts.budget } : {}),
    }),
  groupListMissions: (group_id: string) =>
    req<{ ok: boolean; missions: GroupMission[] }>("GET", `/api/groups/${group_id}/missions`),
  groupTopupMission: (
    group_id: string,
    mission_id: string,
    payload: {
      add_calls?: number;
      add_window_pct?: Record<string, number>;
      rebase_windows?: boolean;
      auto_resume?: boolean;
      note?: string;
    }
  ) =>
    req<{ ok: boolean; mission?: GroupMission; resumed?: boolean; run_id?: string; resume_error?: string; error?: string }>(
      "POST",
      `/api/groups/${group_id}/missions/${mission_id}/topup`,
      payload
    ),
  groupResumeMission: (group_id: string, mission_id: string) =>
    req<{ ok: boolean; run_id?: string; mission_id?: string; error?: string }>(
      "POST",
      `/api/groups/${group_id}/missions/${mission_id}/resume`,
      {}
    ),
  groupCancelMission: (group_id: string, mission_id: string) =>
    req<{ ok: boolean; mission?: GroupMission; error?: string }>(
      "POST",
      `/api/groups/${group_id}/missions/${mission_id}/cancel`,
      {}
    ),
  groupDeleteQueuedMessage: (group_id: string, queue_id: string) =>
    req<{ ok: boolean; queued_messages?: QueuedGroupMessage[]; error?: string }>(
      "DELETE",
      `/api/groups/${group_id}/queue/${queue_id}`
    ),
  groupPromoteQueuedMessage: (group_id: string, queue_id: string) =>
    req<{ ok: boolean; run_id?: string; message?: GroupMessage; error?: string }>(
      "POST",
      `/api/groups/${group_id}/queue/${queue_id}/promote`,
      {}
    ),
  groupClearQueuedMessages: (group_id: string) =>
    req<{ ok: boolean; removed: number; queued_messages: QueuedGroupMessage[] }>(
      "POST",
      `/api/groups/${group_id}/queue/clear`,
      {}
    ),
  fsOpen: (path: string, reveal = false) =>
    req<{ ok: boolean; path?: string; error?: string }>("POST", "/api/fs/open", { path, reveal }),
  groupCancelRun: (group_id: string) => req<{ ok: boolean; cancelled: boolean }>("POST", `/api/groups/${group_id}/cancel`, {}),
  groupQuotas: (refresh = false) =>
    req<{ quotas: AgentQuotaInfo[]; updated_at: string }>("GET", `/api/groups/quotas${refresh ? "?refresh=1" : ""}`),
  usageReport: (params?: { year?: number; source?: UsageSourceKey; refresh?: boolean }) => {
    const qs = new URLSearchParams();
    if (params?.year) qs.set("year", String(params.year));
    if (params?.source) qs.set("source", params.source);
    if (params?.refresh) qs.set("refresh", "1");
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return req<UsageReport>("GET", `/api/usage/report${suffix}`);
  },
  usageRefresh: (payload?: { year?: number; source?: UsageSourceKey; rebuild?: boolean }) =>
    req<UsageReport>("POST", "/api/usage/refresh", payload || {}),
  groupUpdatePolicy: (group_id: string, patch: Partial<GroupPolicy>) =>
    req<{ ok: boolean; policy: GroupPolicy }>("PATCH", `/api/groups/${group_id}/policy`, patch),
  groupCompactMember: (group_id: string, member_id: string) =>
    req<{ ok: boolean; digest?: string; old_session_id?: string }>(
      "POST",
      `/api/groups/${group_id}/members/${member_id}/compact`,
      {}
    ),
  groupResetMemberSession: (group_id: string, member_id: string) =>
    req<{ ok: boolean; member?: GroupMember; old_session_id?: string }>(
      "POST",
      `/api/groups/${group_id}/members/${member_id}/reset-session`,
      {}
    ),
  groupSummarizeHandoff: (
    group_id: string,
    payload: { member_id: string; new_lead_member_id?: string }
  ) => req<{ ok: boolean; run_id?: string; error?: string }>("POST", `/api/groups/${group_id}/summarize-handoff`, payload),
  groupSaveMessageMemory: (group_id: string, message_id: string) =>
    req<{ ok: boolean; memory: MemoryItem }>("POST", `/api/groups/${group_id}/messages/${message_id}/save-memory`, {}),
  groupListSchedules: (group_id: string) =>
    req<{ ok: boolean; schedules: GroupSchedule[] }>("GET", `/api/groups/${group_id}/schedules`),
  groupCreateSchedule: (
    group_id: string,
    payload: {
      title?: string;
      prompt: string;
      schedule_type: "daily" | "interval" | "once";
      daily_time?: string;
      interval_minutes?: number;
      next_run_at?: string;
      target_member_id?: string;
      enabled?: boolean;
      advance_goals?: boolean;
    }
  ) => req<{ ok: boolean; schedule?: GroupSchedule; error?: string }>("POST", `/api/groups/${group_id}/schedules`, payload),
  groupUpdateSchedule: (
    group_id: string,
    schedule_id: string,
    patch: Partial<Pick<GroupSchedule, "title" | "prompt" | "schedule_type" | "daily_time" | "interval_minutes" | "next_run_at" | "target_member_id" | "enabled" | "advance_goals">>
  ) => req<{ ok: boolean; schedule?: GroupSchedule; error?: string }>("PATCH", `/api/groups/${group_id}/schedules/${schedule_id}`, patch),
  groupDeleteSchedule: (group_id: string, schedule_id: string) =>
    req<{ ok: boolean; schedule_id: string }>("DELETE", `/api/groups/${group_id}/schedules/${schedule_id}`),
  groupRunScheduleNow: (group_id: string, schedule_id: string) =>
    req<{ ok: boolean; run_id?: string; skipped?: boolean; error?: string; schedule?: GroupSchedule }>(
      "POST",
      `/api/groups/${group_id}/schedules/${schedule_id}/run`,
      {}
    ),
  groupListGoals: (group_id: string) =>
    req<{ ok: boolean; goals: GroupGoal[] }>("GET", `/api/groups/${group_id}/goals`),
  groupCreateGoal: (
    group_id: string,
    payload:
      | { title: string; acceptance?: string; assignee_member_id?: string; status?: GroupGoal["status"] }
      | { items: Array<string | { title: string; acceptance?: string; assignee_member_id?: string }> }
  ) => req<{ ok: boolean; goal?: GroupGoal; goals?: GroupGoal[]; error?: string }>("POST", `/api/groups/${group_id}/goals`, payload),
  groupUpdateGoal: (
    group_id: string,
    goal_id: string,
    patch: Partial<Pick<GroupGoal, "title" | "acceptance" | "status" | "progress_note" | "assignee_member_id">>
  ) => req<{ ok: boolean; goal?: GroupGoal; error?: string }>("PATCH", `/api/groups/${group_id}/goals/${goal_id}`, patch),
  groupDeleteGoal: (group_id: string, goal_id: string) =>
    req<{ ok: boolean; goal_id: string }>("DELETE", `/api/groups/${group_id}/goals/${goal_id}`),
  // Desktop Device Link (Embedded Tailscale) API
  deviceLinkStatus: () => req<DeviceLinkStatus>("GET", "/api/device-link/status"),
  deviceLinkStart: () => req<DeviceLinkStatus>("POST", "/api/device-link/start", {}),
  deviceLinkStop: () => req<DeviceLinkStatus>("POST", "/api/device-link/stop", {}),
  deviceLinkLogin: () => req<DeviceLinkStatus>("POST", "/api/device-link/login", {}),
  deviceLinkGrant: (peer_id: string, scopes: string[]) =>
    req<DeviceLinkStatus>("POST", "/api/device-link/grant", { peer_id, scopes }),
  deviceLinkConfig: (auto_start: boolean) =>
    req<DeviceLinkStatus>("POST", "/api/device-link/config", { auto_start }),
  deviceLinkSetRole: (payload: {
    role?: "host" | "client";
    client_transport?: "tsnet" | "direct";
    target_host?: string;
    target_hostname?: string;
    target_port?: number;
    local_hostname?: string;
  }) => req<DeviceLinkStatus>("POST", "/api/device-link/role", payload),
  deviceLinkProbeHost: () => req<DeviceLinkStatus>("POST", "/api/device-link/probe-host", {}),
  deviceLinkSyncNow: () => req<DeviceLinkStatus>("POST", "/api/device-link/sync-now", {}),
  deviceLinkExportClientKit: () =>
    req<DeviceLinkClientKitResult>("POST", "/api/device-link/export-client-kit", {}),
  // Cross-Project Experience Distillation API
  dailyBrief: () => req<DailyBrief>("GET","/api/experience/brief"),
  experienceOverview: () => req<ExperienceOverview>("GET", "/api/experience/overview"),
  experienceUpdateConfig: (patch: Partial<ExperienceConfig>) =>
    req<{ ok: boolean; config: ExperienceConfig }>("PATCH", "/api/experience/config", patch),
  experienceListSources: (params?: { lookback_hours?: number; limit?: number; sources?: string[] }) => {
    const q = new URLSearchParams();
    if (params?.lookback_hours) q.set("lookback_hours", String(params.lookback_hours));
    if (params?.limit) q.set("limit", String(params.limit));
    if (params?.sources && params.sources.length > 0) q.set("sources", params.sources.join(","));
    const qs = q.toString();
    return req<{ ok: boolean; items: ExperienceSourceItem[] }>("GET", `/api/experience/sources${qs ? `?${qs}` : ""}`);
  },
  experienceListMemories: (params?: { space?: string; q?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (params?.space) q.set("space", params.space);
    if (params?.q) q.set("q", params.q);
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return req<{ ok: boolean; items: ExperienceMemoryItem[] }>("GET", `/api/experience/memories${qs ? `?${qs}` : ""}`);
  },
  experienceStartRun: (payload?: {
    agent_type?: string;
    model_override?: string;
    space_id?: string;
    sources?: string[];
    lookback_hours?: number;
    incremental_only?: boolean;
    save_mode?: "preview" | "auto_save";
    selected_item_ids?: string[];
    custom_focus?: string;
  }) => req<{ ok: boolean; run?: ExperienceRun; error?: string }>("POST", "/api/experience/run", payload || {}),
  experienceCancelRun: () => req<{ ok: boolean }>("POST", "/api/experience/cancel", {}),
  experienceApplyDrafts: (run_id: string, items?: ExperienceDraftCard[]) =>
    req<{ ok: boolean; saved_count: number; saved_memory_ids: string[]; run?: ExperienceRun; error?: string }>(
      "POST",
      `/api/experience/runs/${run_id}/apply`,
      items ? { items } : {}
    ),
  experienceDiscardDrafts: (run_id: string) =>
    req<{ ok: boolean; run?: ExperienceRun; error?: string }>("POST", `/api/experience/runs/${run_id}/discard`, {}),
  experienceDeleteRun: (run_id: string) =>
    req<{ ok: boolean; run_id: string }>("DELETE", `/api/experience/runs/${run_id}`),
  // EDCA x Harness² Experience Learning API
  testSummary: (patch:Partial<LearnConfigData>) => req<{ok:boolean;message:string}>("POST","/api/learn/summary-test",patch),
  learnOverview: () => req<LearnOverview>("GET", "/api/learn/overview"),
  learnUpdateConfig: (patch: Partial<LearnConfigData>) =>
    req<{ ok: boolean; config: LearnConfigData }>("PATCH", "/api/learn/config", patch),
  learnCollect: (payload?: { offline_fixture?: boolean; trigger_slot?: string; resume_from_run_id?: string }) =>
    req<any>("POST", "/api/learn/collect", payload || {}),
  learnRunTrial: (payload?: {
    task_type?: "rank_snapshots" | "rank_downloads" | "cross_task_probe" | "upstream_demo";
    mode?: "parallel" | "sequential";
    k?: number;
    seed?: number;
    evidence_ids?: string[];
    context?: string;
    lesson_id?: string;
  }) => req<any>("POST", "/api/learn/trials/run", payload || {}),
  learnApproveLesson: (lesson_id: string, trial_id: string) =>
    req<any>("POST", `/api/learn/lessons/${encodeURIComponent(lesson_id)}/approve`, { trial_id }),
  learnRevokeLesson: (lesson_id: string, reason?: string) =>
    req<any>("POST", `/api/learn/lessons/${encodeURIComponent(lesson_id)}/revoke`, { reason: reason || "user_revoked" }),
  learnRetrieve: (payload: { query: string; scope: string; branch?: "production" | "experiment" }) =>
    req<any>("POST", "/api/learn/retrieve", payload),
  learnRunFourArmEval: (payload?: { seeds?: number[]; n_bootstrap?: number }) =>
    req<{ ok: boolean; report: any }>("POST", "/api/learn/eval/four-arm", payload || {}),
};

export interface DeviceLinkPeer {
  recent_request?: boolean;
  id?: string;
  hostname?: string;
  dns_name?: string;
  tailscale_ips?: string[];
  online?: boolean;
  os?: string;
}

export interface DeviceLinkProbeResult {
  ok: boolean;
  status_code?: number;
  mcp_ready: boolean;
  memory_ready: boolean;
  connected_needs_mcp: boolean;
  scopes: string[];
  allowed_spaces: string[];
  retrieval_mode: string;
  latency_ms: number;
  error: string;
  checked_at: string;
}

export interface DeviceLinkMirrorSync {
  enabled: boolean;
  host_online: boolean | null;
  failover_active: boolean;
  failover_blocked?: boolean;
  quarantine_count?: number;
  last_error_code?: string;
  last_sync_at: string;
  last_host_seen_at: string;
  synced_count: number;
  local_count?: number;
  pending_push_count: number;
  last_error: string;
}

export interface DeviceLinkStatus {
  ok: boolean;
  available: boolean;
  auto_start: boolean;
  role?: "host" | "client";
  client_transport?: "tsnet" | "direct";
  target_host?: string;
  target_hostname?: string;
  target_port?: number;
  local_hostname?: string;
  last_probe?: DeviceLinkProbeResult | null;
  mirror_sync?: DeviceLinkMirrorSync | null;
  sync_result?: Record<string, any>;
  state: "stopped" | "starting" | "needs_login" | "running" | "error" | string;
  mode: string;
  hostname: string;
  proto_port: number;
  tailscale_ips: string[];
  peers: DeviceLinkPeer[];
  grants?: Record<string, string[]>;
  can_login: boolean;
  business_connected: boolean;
}

export interface DeviceLinkClientKitResult {
  ok: boolean;
  zip_path: string;
  folder_path: string;
  host_hostname: string;
  host_ips: string[];
  target_host: string;
  proto_port: number;
  size_bytes: number;
}

export interface GroupPolicy {
  extra_workspaces: string[];
  allow_network: boolean;
  confirm_tool_install: boolean;
  agent_timeout_minutes: number;
  watchdog_check_minutes?: number;
  full_access_confirmed: boolean;
  member_digests?: Record<string, string>;
  auto_effort_enabled?: boolean;
  quota_auto_wakeup?: boolean;
  quota_wakeup_buffer_minutes?: number;
  quota_fallback_wait_minutes?: number;
  quota_max_retries?: number;
}

export type UsageSourceKey = "all" | "codex" | "antigravity" | "dsh";

export interface UsageTotals {
  total_tokens: number;
  input_tokens: number;
  cached_input_tokens: number;
  cache_write_input_tokens: number;
  output_tokens: number;
  reasoning_output_tokens: number;
  unsplit_tokens: number;
  event_count: number;
  active_days: number;
  cost_usd: number;
  cost_cny: number;
  priced_tokens_ratio: number;
}

export interface UsageDailyPoint {
  day: string;
  tokens: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  reasoning_tokens: number;
  events: number;
  cost_usd: number;
  cost_cny: number;
}

export interface UsageModelVariant {
  raw_model: string;
  effort?: string | null;
  tokens: number;
  events: number;
}

export interface UsageModelRow {
  model: string;
  source: "codex" | "antigravity" | "dsh" | string;
  source_label: string;
  tokens: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  reasoning_tokens: number;
  events: number;
  cost_usd: number;
  cost_cny: number;
  variants?: UsageModelVariant[];
}

export interface UsageSourceSummary {
  source: "codex" | "antigravity" | "dsh";
  label: string;
  tokens: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  reasoning_tokens: number;
  events: number;
  active_days: number;
  cost_usd: number;
  cost_cny: number;
  file_count: number;
  available: boolean;
}

export interface UsageReport {
  ok: boolean;
  updated_at: string;
  scan_stats: {
    files_scanned?: number;
    files_removed?: number;
    files_total?: number;
    scan_ms?: number;
    by_source_files?: Record<string, number>;
  };
  available_years: number[];
  year: number;
  source: UsageSourceKey;
  totals: UsageTotals;
  daily: UsageDailyPoint[];
  models: UsageModelRow[];
  sources: UsageSourceSummary[];
  dsh_account: {
    available: boolean;
    balance_cny?: number | null;
    today_usage_cny?: number | null;
    day_start_cny?: number | null;
    date?: string;
  };
  dsh_split: {
    available: boolean;
    sessions?: number;
    uncached_input_tokens?: number;
    cache_read_tokens?: number;
    cache_write_tokens?: number;
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
    cache_hit_ratio?: number;
  };
  pricing_info: {
    date: string;
    note: string;
  };
}

export interface AgentQuotaInfo {
  agent_type: "codex" | "antigravity" | "dsh";
  display_name: string;
  installed: boolean;
  version: string;
  local_session_count: number;
  quota_available: boolean;
  quota_status: string;
  quota_source?: string;
  quota_stale?: boolean;
  plan_type?: string;
  quota_rows?: Array<{
    label: string;
    remaining: string;
    reset_at?: string;
    agent_type?: string;
    pool?: string;
    pool_label?: string;
    window_key?: string;
    window_minutes?: number | null;
    remaining_pct?: number | null;
    used_pct?: number | null;
    reset_ts?: number | null;
    reset_iso?: string;
    exhausted?: boolean;
  }>;
}

export interface GroupTaskWindowBudget {
  budget_key?: string;
  agent_type: "codex" | "antigravity";
  pool: string;
  window_key: string;
  label?: string;
  max_pct_points: number;
}

export interface GroupTaskBudgetSpec {
  enabled?: boolean;
  max_calls?: number | null;
  window_budgets?: GroupTaskWindowBudget[];
}

export interface GroupTaskBudgetWindowState {
  budget_key: string;
  agent_type: string;
  pool: string;
  window_key: string;
  label: string;
  max_pct_points: number;
  carried_used_pct_points?: number;
  used_pct_points: number;
  baseline_remaining_pct: number | null;
  baseline_reset_ts: number | null;
  last_remaining_pct: number | null;
  last_checked_at: string;
  status: string;
  status_reason: string;
}

export interface GroupMission {
  mission_id: string;
  group_id: string;
  source_message_id: string;
  mode: string;
  target_member_id: string;
  user_prompt: string;
  prompt_preview?: string;
  effort_mode: "follow_group" | "auto" | "manual" | string;
  manual_effort: string;
  difficulty: {
    level?: string;
    suggested_effort?: string;
    reason?: string;
    signals?: string[];
  };
  budget_spec: GroupTaskBudgetSpec;
  budget_state: {
    windows?: Record<string, GroupTaskBudgetWindowState>;
    topup_history?: Array<Record<string, any>>;
  };
  max_calls: number | null;
  calls_used: number;
  calls_reserved: number;
  status:
    | "running"
    | "queued"
    | "paused_budget"
    | "paused_quota"
    | "paused_untrackable"
    | "paused_ready"
    | "completed"
    | "cancelled"
    | "failed"
    | string;
  pause_kind: string;
  pause_reason: string;
  checkpoint: Record<string, any>;
  wakeup_schedule_id: string;
  wakeup_retries_used: number;
  wakeup_max_retries: number;
  created_at: string;
  updated_at: string;
}

export interface MemberContextStats {
  turns: number;
  chars: number;
  est_tokens: number;
  window_tokens: number;
  percent: number;
  has_digest: boolean;
  digest_chars: number;
}

export interface GroupAttachment {
  id: string;
  name: string;
  stored_name?: string;
  path: string;
  mime_type: string;
  size: number;
  is_image: boolean;
}

export interface GroupAgentSpec {
  agent_type: "codex" | "antigravity" | "dsh";
  display_name: string;
  cli_label: string;
  session_flag: string;
  installed: boolean;
  path: string;
  version: string;
  session_resume_supported: boolean;
  read_write_supported: boolean;
}

export interface GroupModelOption {
  id: string;
  label: string;
  source: string;
  efforts?: string[];
}

export interface GroupModelsResponse {
  agent_type: string;
  models: GroupModelOption[];
  default_model?: string;
  default_effort?: string;
  supports_reasoning_effort: boolean;
  effort_options: Array<{ id: string; label: string }>;
  sources?: string[];
  error?: string;
}

export interface LocalAgentSession {
  agent_type: "codex" | "antigravity" | "dsh";
  session_id: string;
  title: string;
  cwd: string;
  updated_at: string;
  file_path: string;
}

export interface GroupMember {
  member_id: string;
  group_id: string;
  agent_type: "codex" | "antigravity" | "dsh";
  display_name: string;
  role: "lead" | "worker";
  specialty: string;
  session_id: string;
  session_title: string;
  model_override: string;
  enabled: boolean;
  sort_order: number;
  created_at: string;
  updated_at: string;
  context_stats?: MemberContextStats;
}

export interface GroupMessage {
  message_id: string;
  group_id: string;
  run_id: string;
  sender_type: "user" | "agent" | "system";
  member_id: string;
  sender_name: string;
  agent_type: string;
  role_badge: string;
  content: string;
  meta: Record<string, any>;
  created_at: string;
}

export interface GroupTask {
  task_id: string;
  group_id: string;
  run_id: string;
  round_index: number;
  title: string;
  instruction: string;
  assignee_member_id: string;
  assignee_name: string;
  created_by_member_id: string;
  status: "pending" | "running" | "done" | "failed" | "cancelled";
  result_text: string;
  error_text: string;
  created_at: string;
  updated_at: string;
  context_stats?: MemberContextStats;
}

export interface GroupActiveRun {
  run_id: string;
  mission_id?: string;
  phase: string;
  active_members: string[];
  round_index: number;
  cancelled: boolean;
  quota_paused?: boolean;
  budget_paused?: boolean;
  pause_kind?: string;
  pause_reason?: string;
  elapsed_sec?: number;
  followup_count?: number;
  pending_followups?: number;
  logs?: Array<{ time: string; text: string }>;
}

export interface AgentGroupSummary {
  group_id: string;
  name: string;
  description: string;
  workspace_dir: string;
  space_id: string;
  access_mode: "workspace_write" | "read_only" | "full_access";
  max_rounds: number;
  auto_save_memory: boolean;
  status: "idle" | "running";
  created_at: string;
  updated_at: string;
  policy?: GroupPolicy;
  members?: Array<{
    member_id: string;
    agent_type: string;
    display_name: string;
    role: string;
    session_id: string;
    session_title: string;
    enabled: number | boolean;
  }>;
  member_count?: number;
  message_count?: number;
  active_run?: GroupActiveRun | null;
}

export interface GroupSchedule {
  schedule_id: string;
  group_id: string;
  title: string;
  prompt: string;
  target_member_id: string;
  schedule_type: "daily" | "interval" | "once";
  daily_time: string;
  interval_minutes: number;
  enabled: boolean;
  advance_goals?: boolean;
  next_run_at: string;
  last_run_at: string;
  last_status: string;
  last_error: string;
  run_count: number;
  mission_id?: string;
  step_key?: string;
  schedule_kind?: "manual" | "quota_wakeup" | string;
  retry_count?: number;
  max_retries?: number;
  wakeup_meta?: Record<string, any>;
  created_at: string;
  updated_at: string;
}

export interface GroupGoal {
  goal_id: string;
  group_id: string;
  title: string;
  acceptance: string;
  status: "todo" | "in_progress" | "blocked" | "done";
  progress_note: string;
  assignee_member_id: string;
  sort_order: number;
  created_at: string;
  updated_at: string;
}

export interface AgentGroupDetail {
  group: AgentGroupSummary;
  members: GroupMember[];
  messages: GroupMessage[];
  tasks: GroupTask[];
  schedules?: GroupSchedule[];
  goals?: GroupGoal[];
  missions?: GroupMission[];
  active_run: GroupActiveRun | null;
  queued_messages?: QueuedGroupMessage[];
  incremental?: boolean;
}

export interface QueuedGroupMessage {
  queue_id: string;
  content: string;
  target_member_id?: string;
  attachments?: GroupAttachment[];
  mode?: "dev" | "council" | "goal" | string;
  council_rounds?: number;
  max_steps?: number;
  budget_minutes?: number;
  created_at: string;
}

export interface ExperienceSourceCatalogItem {
  id: string;
  label: string;
  desc: string;
}

export interface ExperienceConfig {
  agent_type: string;
  model_override: string;
  space_id: string;
  sources: string[];
  lookback_hours: number;
  incremental_only: boolean;
  manual_save_mode: "preview" | "auto_save";
  schedule_save_mode: "preview" | "auto_save";
  schedule_enabled: boolean;
  schedule_type: "daily" | "interval";
  daily_time: string;
  interval_hours: number;
  next_run_at: string;
  last_run_at: string;
  last_watermark: string;
  last_status: string;
  last_error: string;
  run_count: number;
  max_cards_per_run: number;
  custom_focus: string;
}

export interface ExperienceSourceItem {
  item_id: string;
  kind: "session_file" | "group_chat";
  source_type: string;
  source_label: string;
  title: string;
  path: string;
  size_kb: number;
  updated_at: string;
  is_new: boolean;
}

export interface ExperienceDraftCard {
  card_id: string;
  title: string;
  scenario: string;
  root_cause: string;
  solution: string;
  summary: string;
  keywords: string[];
  entities: string[];
  importance: number;
  source_hint: string;
  selected?: boolean;
}

export interface ExperienceRun {
  run_id: string;
  trigger_type: "manual" | "schedule" | string;
  agent_type: string;
  model_override: string;
  space_id: string;
  save_mode: "preview" | "auto_save" | string;
  status: "running" | "pending_review" | "completed" | "skipped_no_changes" | "discarded" | "failed" | string;
  sources: string[];
  scanned_sessions: number;
  scanned_messages: number;
  draft_items: ExperienceDraftCard[];
  saved_memory_ids: string[];
  summary_note: string;
  error_text: string;
  watermark_to: string;
  elapsed_ms: number;
  created_at: string;
  updated_at: string;
}

export interface ExperienceMemoryItem {
  memory_id: string;
  space_id: string;
  summary: string;
  verbatim_quote: string;
  keywords: string[];
  entities: string[];
  importance: number | null;
  category: string;
  source_agent: string;
  recorded_at: string;
  curation_status: string;
}

export interface DailyBrief {
  automatic:boolean; personal:boolean; external:boolean;
  days:Array<{date:string;saved:number;read:number;personal:string[];public:string[];note:string;pending:boolean;ready:boolean}>;
}
export interface ExperienceOverview {
  ok: boolean;
  config: ExperienceConfig;
  source_catalog: ExperienceSourceCatalogItem[];
  running: boolean;
  active_run_id: string | null;
  runs: ExperienceRun[];
  experience_count: number;
  experiences: ExperienceMemoryItem[];
}

export interface LearnConfigData {
  summary_provider: string;
  summary_backup: string;
  summary_model: string;
  summary_port: number;
  summary_cloud_consent: boolean;
  enabled: boolean;
  allow_paid_model_calls: boolean;
  daily_time_local: string;
  local_tz_offset_hours: number;
  schedule_enabled: boolean;
  topics: string[];
  watchlist: string[];
  top_leaderboard_n: number;
  max_deep_read_per_day: number;
  evidence_budget_chars: number;
  max_concurrency: number;
  max_candidates_k: number;
  max_total_calls: number;
  max_job_timeout_s: number;
  max_cost_usd: number;
}

export interface LearnOverview {
  readings: {repo:string; sha:string; model:string; message:string; url?:string; date:string}[];
  ok: boolean;
  config: LearnConfigData;
  next_scheduled_utc: string;
  environment: {
    available: boolean;
    isolation_mode: string;
    sandbox_verified: boolean;
    python_version?: string;
    upstream_commit?: string;
    reason?: string;
  };
  budget: {
    calls_used: number;
    calls_limit: number;
    cost_usd_used: number;
    cost_usd_limit: number;
    allow_paid_model_calls: boolean;
    max_concurrency: number;
    max_candidates_k: number;
  };
  state_pointers: {
    production: { snapshot_id: string; active_lesson_ids: string[]; updated_at: string };
    experiment: { snapshot_id: string; active_lesson_ids: string[]; updated_at: string };
    invalidation_generation: number;
  };
  collector_runs: any[];
  leaderboard: {
    board_title: string;
    coverage_disclaimer: string;
    ranked_total: number;
    insufficient_total: number;
    is_first_run_cold_start: boolean;
    top_leaderboard: any[];
    insufficient_history: any[];
    first_run_trial_reads: any[];
  };
  deep_read_candidates: any[];
  evidence: any[];
  lessons: any[];
  trials: any[];
  adoptions: any[];
  weekly_commonality: { warning: string; total_patterns: number; patterns: any[] };
  daily_report_markdown: string;
  audit_logs: any[];
  four_arm_eval: any | null;
}
