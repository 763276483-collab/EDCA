import React, { useState } from "react";
import { ArrowUpRight, ChevronRight } from "lucide-react";
import type { FusionSourceRef, MemoryItem } from "../api/edcaClient";
import { formatCoverage, isFusionSource, sourceName } from "./fusion";
import "../styles/fusion-lineage.css";

interface Props {
  memory: MemoryItem;
  nodes: ReadonlyMap<string, MemoryItem>;
  onJump: (id: string) => void;
}

export const FusionLineage: React.FC<Props> = ({ memory, nodes, onJump }) => {
  const [expanded, setExpanded] = useState(false);
  const meta = memory.fusion;
  if (!meta?.sources?.length || !meta.source_ids?.length) {
    return <p className="fus-unverified">旧版融合，来源未核验</p>;
  }
  const ids = meta.source_ids;
  if (ids.length < 2 || new Set(ids).size !== ids.length || ids.length !== meta.sources.length ||
    !meta.sources.every((s, i) => s.memory_id === ids[i] && s.space_id === memory.space_id)) {
    return <p className="fus-unverified">来源信息不完整，暂不展示明细。</p>;
  }
  const folded = meta.strategy === "supersede_sources";
  // Folded sources are omitted from the graph by design. In this case only,
  // attach_sources has verified the entire ordered set in the same snapshot.
  // Never read a quote or infer missing source details from an older summary.
  const inspectFolded = folded && memory.speaker === "assistant" &&
    memory.source_agent === "edca_fusion" && meta.state === "equivalent" && meta.auto_eligible === true;
  const visible: { m: MemoryItem | FusionSourceRef; i: number; jump: boolean }[] = [];
  if (expanded) ids.forEach((id, i) => {
    const m = nodes.get(id);
    if (isFusionSource(m) && m.space_id === memory.space_id) {
      visible.push({ m, i, jump: true });
    } else if (!m && inspectFolded) {
      visible.push({ m: meta.sources[i], i, jump: false });
    }
  });
  return (
    <div className="fus-lineage">
      {meta.auto_eligible === false && <p className="fus-query-only">
        仅供主动查询，摘要不会自动加入对话。
      </p>}
      <details onToggle={e => setExpanded(e.currentTarget.open)}>
        <summary>
          <ChevronRight size={15} aria-hidden />
          查看来源（{ids.length}）
          <span>{folded ? "重复来源已收起" : "保留来源"}</span>
        </summary>
        {expanded && <>
          {meta.evidence_groups != null && meta.effective_support != null && <p>
            出处分组 {meta.evidence_groups} · 有效覆盖量 {formatCoverage(meta.effective_support)}（按出处和内容折算）
          </p>}
          {visible.map(({ m, i, jump }) => {
            const content = <>
              <span>{sourceName(m.source_agent)} · {m.recorded_at.slice(0, 10)} {jump && <ArrowUpRight size={13} />}</span>
              {m.summary}
              {meta.source_groups?.[i] != null && meta.source_weights?.[i] != null && <small>
                出处组 {meta.source_groups[i]}
                {meta.state !== "review" && meta.source_claims?.[i] != null && " · 内容组 " + meta.source_claims[i]}
                {" · 权重 " + formatCoverage(meta.source_weights[i])}
              </small>}
            </>;
            return jump
              ? <button type="button" key={m.memory_id} onClick={() => onJump(m.memory_id)}>{content}</button>
              : <div className="fus-folded" key={m.memory_id}>{content}</div>;
          })}
          {visible.length < ids.length && <p>部分来源当前不可见。</p>}
          {folded && <p>删除摘要后，收起的记录会恢复显示。</p>}
        </>}
      </details>
    </div>
  );
};
