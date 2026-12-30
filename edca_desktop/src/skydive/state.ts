import { useEffect, useSyncExternalStore } from "react";
import { edcaApi, type SkydiveLive } from "../api/edcaClient";

export type AssistantStatus = Awaited<ReturnType<typeof edcaApi.getDesktopAssistantStatus>>;
export type PanelTab = "control" | "practice";
export type SettingsTarget = "skydive-settings" | "skydive-model-config" | "skydive-permissions" | "skydive-appearance" | "skydive-keys";
type Snapshot = { assistant: AssistantStatus | null; live: SkydiveLive | null; stale: boolean };

let current: Snapshot = { assistant: null, live: null, stale: false };
let generation = 0;
let pending: Promise<void> | undefined;
const subscribers = new Set<() => void>();

function publish(value: Snapshot) {
  current = value;
  subscribers.forEach(fn => fn());
}
function subscribe(listener: () => void) {
  subscribers.add(listener);
  return () => { subscribers.delete(listener); };
}
export const useSkydive = () => useSyncExternalStore(subscribe, () => current);

function fromStatus(a: AssistantStatus): SkydiveLive {
  const s = a.skydive;
  return a.live ?? {
    active: !!s?.active, bar_visible: s?.bar_visible, session_id: s?.session_id, session_mode: s?.session_mode, busy: s?.busy,
    mic_enabled: s?.mic_enabled, continuous_voice: s?.continuous_voice, stream_active: s?.voice?.stream_active,
    mic_issue: !!(s?.voice?.mic_error || s?.voice?.asr?.error), decoding: s?.voice?.decoding,
    hotkey_conflict: s?.hotkey_conflict, screen_context: s?.screen_context,
    manual_screen_pause: s?.manual_screen_pause, screen_context_state: s?.screen_context_state, voice_filter: s?.voice_filter,
  };
}

// A confirmed mutation supersedes any in-flight read. Never let an old poll
// revive a session, undo a permission change or overwrite a settings draft.
export function acceptAssistant(assistant: AssistantStatus) {
  generation++;
  pending = undefined;
  publish({ assistant, live: fromStatus(assistant), stale: false });
}

export function reloadAssistant(force = true): Promise<void> {
  if (pending && !force) return pending;
  const ticket = ++generation;
  pending = edcaApi.getDesktopAssistantStatus().then(assistant => {
    if (ticket === generation) acceptAssistant(assistant);
  }).catch(() => {
    if (ticket === generation) publish({ ...current, stale: true });
  }).finally(() => {
    if (ticket === generation) pending = undefined;
  });
  return pending;
}

async function pollLive() {
  if (pending) return pending;
  const ticket = generation;
  try {
    const live = await edcaApi.skydiveLive();
    if (ticket !== generation) return;
    if (!live.active || live.session_id !== current.live?.session_id) return reloadAssistant();
    if (current.stale || JSON.stringify(live) !== JSON.stringify(current.live)) {
      publish({ ...current, live, stale: false });
    }
  } catch {
    // Older daemons only have /status.
    if (ticket === generation) await reloadAssistant(false);
  }
}

// Only the header owns the refresh loop. Settings and the drawer subscribe
// to one snapshot, and no voice timer runs while off or hidden.
export function useSkydiveSync(connected: boolean, open: boolean, settings: boolean) {
  const { live } = useSkydive();
  useEffect(() => {
    if (!connected) return;
    const focus = () => { if (!document.hidden) void reloadAssistant(false); };
    const change = () => { void reloadAssistant(); };
    focus();
    window.addEventListener("focus", focus);
    document.addEventListener("visibilitychange", focus);
    window.addEventListener("edca:skydive-change", change);
    return () => {
      window.removeEventListener("focus", focus);
      document.removeEventListener("visibilitychange", focus);
      window.removeEventListener("edca:skydive-change", change);
    };
  }, [connected]);

  useEffect(() => {
    if (!connected || !live?.active) return;
    let disposed = false;
    let timer = 0;
    const delay = open ? 1100 : settings ? 2200 : 4800;
    const schedule = () => {
      window.clearTimeout(timer);
      if (!document.hidden && !disposed) timer = window.setTimeout(tick, delay);
    };
    async function tick() {
      if (disposed || document.hidden) return;
      if (settings && !open) await reloadAssistant(false);
      else await pollLive();
      schedule();
    }
    document.addEventListener("visibilitychange", schedule);
    schedule();
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", schedule);
    };
  }, [connected, live?.active, settings, open]);
}

export const hotkeyLabel = (key?: string) =>
  key === "right_ctrl" ? "右 Ctrl" : key === "ctrl+alt" ? "Ctrl+Alt" : key || "F8";

export function openSkydive(tab: PanelTab = "control") {
  window.dispatchEvent(new CustomEvent("edca:skydive-open", { detail: tab }));
}
