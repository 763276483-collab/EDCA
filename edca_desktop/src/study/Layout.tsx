import { useState, useRef, useEffect } from "react";
import type { StudyStatus } from "./useStudy";
const defaults = { left: 19, right: 32, hideLeft: false, hideRight: false };
export function useColumns(reading: boolean) {
  const grid = useRef<HTMLDivElement>(null);
  const [state, set] = useState(() => {
    try {
      return {
        ...defaults,
        ...JSON.parse(localStorage.studyColumns || "{}"),
      } as typeof defaults;
    } catch {
      return defaults;
    }
  });
  useEffect(() => {
    localStorage.studyColumns = JSON.stringify(state);
  }, [state]);
  const { left, right, hideLeft, hideRight } = state;
  const showRight = reading && !hideRight;
  function divider(side: "left" | "right") {
    const l = side === "left";
    const resize = (v: number) =>
      set((s) => ({
        ...s,
        [side]: Math.round(Math.max(l ? 14 : 20, Math.min(l ? 42 : 70, v))),
      }));
    return (
      <div
        role="separator"
        aria-label={l ? "调整左栏" : "调整右栏"}
        aria-orientation="vertical"
        aria-valuenow={state[side]}
        tabIndex={0}
        className={"columnGrip " + side}
        onPointerDown={(e) => {
          e.preventDefault();
          e.currentTarget.setPointerCapture(e.pointerId);
        }}
        onPointerMove={(e) => {
          if (!grid.current || !e.currentTarget.hasPointerCapture(e.pointerId))
            return;
          const r = grid.current.getBoundingClientRect();
          const f = ((e.clientX - r.left) * 100) / r.width;
          resize(l ? f : 100 - f);
        }}
        onDoubleClick={() => resize(defaults[side])}
        onKeyDown={(e) => {
          if (["ArrowLeft", "ArrowRight"].includes(e.key)) {
            e.preventDefault();
            resize(state[side] + ((e.key === "ArrowRight") === l ? 2 : -2));
          }
        }}
      />
    );
  }
  const L = hideLeft ? "0px" : "max(170px," + left + "%)";
  const R = showRight
    ? "max(296px, min(" + right + "%, 100% - " + L + " - 304px))"
    : "0px";
  return {
    grid,
    style: { gridTemplateColumns: L + " minmax(300px,1fr) " + R },
    cls:
      (hideLeft ? " hideLeft" : "") +
      (reading && hideRight ? " hideRight" : ""),
    openChat: () => set((s) => ({ ...s, hideRight: false })),
    handles: (
      <>
        {!hideLeft && divider("left")}
        {showRight && divider("right")}
      </>
    ),
    controls: (
      <>
        <button
          aria-expanded={!hideLeft}
          onClick={() => set({ ...state, hideLeft: !hideLeft })}
        >
          {hideLeft ? "展开左栏" : "收起左栏"}
        </button>
        {reading && (
          <button
            aria-expanded={showRight}
            onClick={() => set({ ...state, hideRight: !hideRight })}
          >
            {hideRight ? "展开右栏" : "收起右栏"}
          </button>
        )}
        <button onClick={() => set(defaults)}>重置布局</button>
      </>
    ),
  };
}
const phases = {
  starting: "正在启动助手",
  waiting: "等待回答",
  responding: "正在生成回答",
  retrying: "助手正在重试",
  finishing: "正在整理回答",
};
export function Waiting({ started, turn, statuses }: {
  started?: number;
  turn: string;
  statuses: ReadonlyMap<string, StudyStatus>;
}) {
  // Sample the current turn here, without re-rendering the PDF or past answers.
  const snapshot = () => ({ now: Date.now(), status: statuses.get(turn) });
  const [{ now, status }, update] = useState(snapshot);
  useEffect(() => {
    const id = setInterval(() => update(snapshot()), 1000);
    return () => clearInterval(id);
  }, [turn, statuses]);
  const progress = status?.progress;
  const sec = Math.max(progress?.elapsedSeconds ?? 0, Math.floor((now - (started || now)) / 1000));
  const quiet = !status?.stopping && !status?.disconnected && progress && progress.idleSeconds >= 120;
  const label = status?.stopping
    ? status.disconnected ? "尚未确认停止，正在重新连接并重试" : "正在停止回答"
    : status?.disconnected ? "连接中断，正在重新连接"
    : progress ? phases[progress.phase] : "等待回答";
  return (
    <div className="studyWaiting">
      {progress?.preview && <div className="studyPreview">{progress.preview}</div>}
      <small>
        <span role="status">{label}</span>
        {" · "}{sec >= 60 && Math.floor(sec / 60) + " 分 "}{sec % 60} 秒
      </small>
      {quiet && <small role="status">已连续 {Math.floor(progress.idleSeconds / 60)} 分钟没有新进度，仍在等待。你可以随时停止回答。</small>}
    </div>
  );
}
