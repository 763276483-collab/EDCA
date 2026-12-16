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
  strategy: "synthesize" | "merge_keep_sources" | "supersede_sources";
  fused_at: string;
  source_ids: string[];
  sources: FusionSourceRef[];
  shared_clues: string[];
}

export interface MemoryItem {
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

export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  kind: "fusion" | "semantic" | "space" | "cross_agent";
  weight: number;
  shared_terms: string[];
}

export interface FusionSuggestion {
  id: string;
  topic: string;
  space_id: string;
  reason: string;
  shared_terms: string[];
  memory_ids: string[];
  proposed_summary: string;
}

export interface MemoryGraphPayload {
  nodes: MemoryItem[];
  edges: GraphEdge[];
  suggestions: FusionSuggestion[];
  spaces: Array<{ space_id: string; name: string; kind: string; description?: string; excluded: number }>;
  stats: {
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
  const w = window as unknown as { __TAURI_INTERNALS__?: unknown; __EDCA_TOKEN__?: string };
  if (w.__TAURI_INTERNALS__) {
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      const ep = await invoke<{ url: string; token: string }>("get_core_endpoint");
      _baseUrl = ep.url;
      _token = ep.token;
      return;
    } catch {}
  }
  if (typeof window !== "undefined" && window.location) {
    _baseUrl = "";
    if (w.__EDCA_TOKEN__) {
      _token = w.__EDCA_TOKEN__;
    }
  }
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${_baseUrl}${path}`, {
    method,
    headers: { "Content-Type": "application/json", "X-EDCA-Token": _token },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    if (path.startsWith("/api/curation/") && res.status === 404) {
      throw new Error("请从设置中退出旧版后台服务，重新启动 EDCA。");
    }
    throw new Error(detail?.error || `EDCA 核心请求失败 (${res.status})`);
  }
  return (await res.json()) as T;
}

export const edcaApi = {
  getMemoryGraph: (params: { space?: string; q?: string } = {}) => {
    const qs = new URLSearchParams();
    if (params.space) qs.set("space", params.space);
    if (params.q) qs.set("q", params.q);
    return req<MemoryGraphPayload>("GET", `/api/memories/graph?${qs.toString()}`);
  },
  fuseMemories: (payload: {
    source_ids: string[];
    summary?: string;
    topic?: string;
    space_id?: string;
    strategy?: "merge_keep_sources" | "supersede_sources";
    pinned?: boolean;
  }) => req<{ memory: MemoryItem }>("POST", "/api/memories/fuse", payload),
  prepare: (payload: { space_id: string; session_ids: string[]; text: string; existing_ids: string[] }) =>
    req<CuratorBatch>("POST", "/api/curation/prepare", payload),
  getPrompt: (handle: string) => req<{ prompt: string }>("POST", "/api/curation/prompt", { handle }),
  localModels: (port: number) => req<{ models: string[] }>("POST", "/api/curation/models", { port }),
  runCurator: (handle: string, port: number, model: string) =>
    req<{ result: string }>("POST", "/api/curation/run", { handle, port, model }),
  review: (handle: string, result: string) => req<Review>("POST", "/api/curation/review", { handle, result }),
  saveReview: (handle: string, review_id: string, item_ids: string[]) =>
    req<{ memory_ids: string[]; skipped: string[] }>("POST", "/api/curation/save", {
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
  addMemory: (space_id: string, text: string, kind = "fact", keywords?: string[]) =>
    req<{ memory: MemoryItem }>("POST", "/api/memories", { space_id, text, kind, keywords }),
  reviseMemory: (memory_id: string, summary: string) =>
    req<{ memory: MemoryItem }>("POST", `/api/memories/${memory_id}/revise`, { summary, verbatim_quote: summary }),
  pinMemory: (memory_id: string, pinned: boolean, confirm = false) =>
    req<{ memory: MemoryItem }>("POST", `/api/memories/${memory_id}/pin`, { pinned, confirm }),
  deleteMemory: (memory_id: string, mode: "memory_only" | "memory_and_source") =>
    req<any>("DELETE", `/api/memories/${memory_id}?mode=${mode}`, { mode }),
  listSessions: (q = "", space = "all") =>
    req<{ sessions: any[] }>(
      "GET",
      `/api/sessions?q=${encodeURIComponent(q)}${space === "all" ? "" : "&space=" + encodeURIComponent(space)}`
    ),
  getSessionMessages: (session_id: string) => req<{ messages: any[] }>("GET", `/api/sessions/${session_id}/messages`),
  excludeSession: (session_id: string, excluded: boolean) =>
    req<any>("POST", `/api/sessions/${session_id}/exclude`, { excluded }),
  deleteSession: (session_id: string) => req<any>("DELETE", `/api/sessions/${session_id}`),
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
  remoteMcpStatus: () => req<any>("GET", "/api/remote-mcp/status"),
  remoteMcpStart: (payload: { port?: number; public_url?: string } = {}) => req<any>("POST", "/api/remote-mcp/start", payload),
  remoteMcpStop: () => req<any>("POST", "/api/remote-mcp/stop", {}),
  remoteMcpConfig: (public_url: string) => req<any>("POST", "/api/remote-mcp/config", { public_url }),
  remoteMcpRevoke: () => req<any>("POST", "/api/remote-mcp/revoke", {}),
  remoteMcpTunnelStart: () => req<any>("POST", "/api/remote-mcp/tunnel/start", {}),
  remoteMcpTunnelStop: () => req<any>("POST", "/api/remote-mcp/tunnel/stop", {}),
  getSettings: () => req<{ settings: any; bge: any; uie?: any }>("GET", "/api/settings"),
  patchSettings: (patch: Record<string, unknown>) => req<any>("PATCH", "/api/settings", patch),
  setPause: (mode: "15m" | "manual" | "private" | "resume") => req<any>("POST", "/api/pause", { mode }),
  exportData: () => req<any>("GET", "/api/export"),
  shutdown: () => req<any>("POST", "/api/system/shutdown", {}),
};
