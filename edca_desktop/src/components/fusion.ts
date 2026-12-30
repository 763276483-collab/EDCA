import type { FusionAssessment, MemoryItem } from "../api/edcaClient";

export const MAX_FUSION_SOURCES = 32;
export type FusionSpace = { space_id: string; name: string; excluded?: number };

export function fusionSpaces(spaces: FusionSpace[]) {
  return new Map(spaces.filter(s => !s.excluded).map(s => [s.space_id, s.name]));
}

export function isFusionSource(m?: MemoryItem): m is MemoryItem {
  return !!m && !!m.memory_id && !!m.space_id && m.status === "active" &&
    !m.is_fused && m.kind !== "fused" && !m.fusion && m.source_agent !== "edca_fusion" &&
    !m.has_unresolved_conflict;
}

// Never silently drop or reorder a missing source. The preview and submission
// must describe the same selection, even if the graph refreshes in between.
export function fusionSelection(
  ids: string[], nodes: ReadonlyMap<string, MemoryItem>, expectedSpace?: string
): MemoryItem[] {
  if (ids.length < 2 || ids.length > MAX_FUSION_SOURCES || new Set(ids).size !== ids.length) return [];
  const space = expectedSpace ?? nodes.get(ids[0])?.space_id;
  const result: MemoryItem[] = [];
  for (const id of ids) {
    const m = nodes.get(id);
    if (!isFusionSource(m) || m.space_id !== space) return [];
    result.push(m);
  }
  return result;
}

export function assessmentLabel(a?: FusionAssessment) {
  if (!a) return "待预览";
  if (!a.allowed || a.state === "blocked") return "暂不可融合";
  if (a.reason_code === "replay") return "同文复核";
  if (a.state === "equivalent") return "同一事实";
  if (a.state === "complementary") return "分项整理";
  return "逐条核对";
}

const agentNames = new Map([
  ["manual", "手动记录"], ["user_revision", "手动修订"], ["codex", "Codex"],
  ["chatgpt", "ChatGPT"], ["gemini", "Gemini"], ["claude", "Claude"],
]);

export function formatCoverage(n: number) {
  return n > 0 && n < 0.01 ? "<0.01" : n.toFixed(2);
}

export function sourceName(agent: string) {
  return agentNames.get(agent?.toLowerCase()) || agent || "本地记录";
}
