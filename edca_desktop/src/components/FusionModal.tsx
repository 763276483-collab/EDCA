import React, { useMemo, useState } from "react";
import { GitMerge, Layers } from "lucide-react";
import { MemoryItem } from "../api/edcaClient";
import { getKindLabel } from "./MemoryStarfield";

interface FusionModalProps {
  sourceMemories: MemoryItem[];
  spaces: Array<{ space_id: string; name: string }>;
  initialTopic?: string;
  initialSummary?: string;
  onClose: () => void;
  onConfirm: (payload: {
    source_ids: string[];
    topic: string;
    summary: string;
    space_id: string;
    strategy: "merge_keep_sources" | "supersede_sources";
  }) => Promise<void>;
}

export const FusionModal: React.FC<FusionModalProps> = ({
  sourceMemories,
  spaces,
  initialTopic,
  initialSummary,
  onClose,
  onConfirm,
}) => {
  const sharedClues = useMemo(() => {
    const counts = new Map<string, number>();
    for (const m of sourceMemories) {
      for (const k of m.keywords) {
        counts.set(k, (counts.get(k) || 0) + 1);
      }
    }
    return Array.from(counts.entries())
      .filter(([, c]) => c >= 2)
      .map(([k]) => k);
  }, [sourceMemories]);

  const defaultTopic = initialTopic || sharedClues[0] || "多源记忆融合脉络";
  const defaultSummary =
    initialSummary ||
    `【融合】${defaultTopic}：${sourceMemories
      .map((m) => m.summary.replace(/^【融合】/, "").replace(/[。！!]+$/, ""))
      .join("；")}。`;

  const [topic, setTopic] = useState(defaultTopic);
  const [summary, setSummary] = useState(defaultSummary);
  const [spaceId, setSpaceId] = useState(sourceMemories[0]?.space_id || "personal");
  const [strategy, setStrategy] = useState<"merge_keep_sources" | "supersede_sources">("merge_keep_sources");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const handleSubmit = async () => {
    if (!summary.trim()) {
      setError("请填写融合后的核心结论。");
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      await onConfirm({
        source_ids: sourceMemories.map((m) => m.memory_id),
        topic: topic.trim() || defaultTopic,
        summary: summary.trim(),
        space_id: spaceId,
        strategy,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "融合失败，请重试。");
      setSubmitting(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-dialog" onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="执行记忆融合">
        <div className="modal-header">
          <div>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <GitMerge size={18} color="var(--accent)" />
              <strong style={{ fontSize: 17 }}>记忆融合与谱系生成</strong>
            </div>
            <div style={{ fontSize: 12.5, color: "var(--ink-secondary)", marginTop: 4 }}>
              将 {sourceMemories.length} 条记忆综合为一条高密度节点，完整保留全部原话出处与跨 Agent 脉络。
            </div>
          </div>
          <button className="modal-close-btn" aria-label="关闭" onClick={onClose}>
            ×
          </button>
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          <div>
            <div className="obs-section-title" style={{ marginBottom: 8 }}>
              <span>参与融合的源记忆（{sourceMemories.length}）</span>
              {sharedClues.length > 0 && (
                <span style={{ color: "var(--accent)", fontWeight: 500 }}>
                  共享线索：{sharedClues.join(" · ")}
                </span>
              )}
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 8, maxHeight: 200, overflowY: "auto" }}>
              {sourceMemories.map((m) => (
                <div key={m.memory_id} className="quote-box" style={{ padding: "10px 12px" }}>
                  <div className="meta-line" style={{ marginBottom: 4 }}>
                    <span>{getKindLabel(m)}</span>
                    <span className="meta-sep">·</span>
                    <span>{m.source_agent}</span>
                    <span className="meta-sep">·</span>
                    <span className="mono">{m.recorded_at.slice(0, 10)}</span>
                  </div>
                  <div style={{ fontSize: 13, fontWeight: 500 }}>{m.summary}</div>
                </div>
              ))}
            </div>
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "1fr 180px", gap: 10 }}>
            <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5, color: "var(--ink-secondary)" }}>
              融合主题名称
              <input
                className="search-input"
                value={topic}
                onChange={(e) => setTopic(e.target.value)}
                placeholder="例如：页声 V1 核心规格"
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5, color: "var(--ink-secondary)" }}>
              归属空间
              <select className="space-select" style={{ height: 38 }} value={spaceId} onChange={(e) => setSpaceId(e.target.value)}>
                {spaces.map((s) => (
                  <option key={s.space_id} value={s.space_id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <label style={{ display: "flex", flexDirection: "column", gap: 5, fontSize: 12.5, color: "var(--ink-secondary)" }}>
            融合结论（可编辑，将作为新星海主节点摘要）
            <textarea
              rows={3}
              value={summary}
              onChange={(e) => setSummary(e.target.value)}
              style={{
                width: "100%",
                padding: "10px 12px",
                borderRadius: 8,
                border: "1px solid var(--border-hairline)",
                background: "var(--bg-app)",
                color: "var(--ink-primary)",
                fontSize: 13.5,
                lineHeight: 1.65,
                resize: "vertical",
              }}
            />
          </label>

          <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
            <label
              style={{
                flex: 1,
                minWidth: 220,
                display: "flex",
                gap: 10,
                alignItems: "flex-start",
                padding: "10px 12px",
                borderRadius: 8,
                border: `1px solid ${strategy === "merge_keep_sources" ? "var(--accent)" : "var(--border-hairline)"}`,
                background: strategy === "merge_keep_sources" ? "var(--bg-selected)" : "var(--bg-app)",
                cursor: "pointer",
              }}
            >
              <input
                type="radio"
                name="fusion-strategy"
                checked={strategy === "merge_keep_sources"}
                onChange={() => setStrategy("merge_keep_sources")}
                style={{ marginTop: 3 }}
              />
              <div>
                <div style={{ fontSize: 13, fontWeight: 600 }}>保留源星辰并建立融合连线（推荐）</div>
                <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>在星海图谱中清晰呈现多源汇聚脉络</div>
              </div>
            </label>

            <label
              style={{
                flex: 1,
                minWidth: 220,
                display: "flex",
                gap: 10,
                alignItems: "flex-start",
                padding: "10px 12px",
                borderRadius: 8,
                border: `1px solid ${strategy === "supersede_sources" ? "var(--accent)" : "var(--border-hairline)"}`,
                background: strategy === "supersede_sources" ? "var(--bg-selected)" : "var(--bg-app)",
                cursor: "pointer",
              }}
            >
              <input
                type="radio"
                name="fusion-strategy"
                checked={strategy === "supersede_sources"}
                onChange={() => setStrategy("supersede_sources")}
                style={{ marginTop: 3 }}
              />
              <div>
                <div style={{ fontSize: 13, fontWeight: 600 }}>合并并折叠旧碎片</div>
                <div style={{ fontSize: 12, color: "var(--ink-muted)" }}>将源碎片归档为历史版本，仅保留融合主星</div>
              </div>
            </label>
          </div>

          {error && <div style={{ fontSize: 12.5, color: "var(--status-err)" }}>{error}</div>}

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", paddingTop: 6 }}>
            <span className="meta-line">
              <Layers size={13} />
              <span>所有源记忆原文均完整保存在融合谱系中，随时可核对</span>
            </span>
            <div style={{ display: "flex", gap: 8 }}>
              <button className="btn" onClick={onClose} disabled={submitting}>
                取消
              </button>
              <button className="btn btn-primary" onClick={handleSubmit} disabled={submitting}>
                {submitting ? "正在生成融合节点..." : "确认融合"}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
