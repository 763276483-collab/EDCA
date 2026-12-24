import React, { useEffect, useRef, useState } from "react";
import "../styles/pages-sessions.css";
import {
  canSafelyWriteSession,
  edcaApi,
  EdcaApiError,
  SessionCandidate,
  SessionRecord,
  sessionRowKey,
} from "../api/edcaClient";

function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === "AbortError";
}

export const SessionsPage: React.FC<{ space: string; onCurate: (space: string, id?: string) => void }> = ({
  space,
  onCurate,
}) => {
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [activeKey, setActiveKey] = useState<string | null>(null);
  const [activeTarget, setActiveTarget] = useState<SessionRecord | null>(null);
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [messages, setMessages] = useState<any[]>([]);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [candidates, setCandidates] = useState<SessionCandidate[]>([]);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [q, setQ] = useState("");

  const listSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const activeKeyRef = useRef<string | null>(null);
  const spaceRef = useRef(space);
  const listAbortRef = useRef<AbortController | null>(null);
  const detailAbortRef = useRef<AbortController | null>(null);

  activeKeyRef.current = activeKey;
  spaceRef.current = space;

  const clearSelection = () => {
    detailSeqRef.current += 1;
    detailAbortRef.current?.abort();
    detailAbortRef.current = null;
    activeKeyRef.current = null;
    setActiveKey(null);
    setActiveTarget(null);
    setLoadedKey(null);
    setMessages([]);
    setDetailLoading(false);
    setDetailError("");
    setCandidates([]);
    setActionError("");
    setConfirmingDelete(false);
  };

  const loadList = async (search: string, sp: string) => {
    const seq = ++listSeqRef.current;
    listAbortRef.current?.abort();
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    listAbortRef.current = ctrl;
    try {
      const data = await edcaApi.listSessions(search, sp, ctrl?.signal);
      if (seq !== listSeqRef.current || spaceRef.current !== sp) return;
      setSessions(data.sessions);
    } catch (err) {
      if (isAbortError(err) || seq !== listSeqRef.current) return;
      setActionError(err instanceof Error ? err.message : "会话列表加载失败。");
    }
  };

  // Clear stale details immediately when switching space or filter.
  useEffect(() => {
    clearSelection();
    void loadList(q, space);
    return () => {
      listAbortRef.current?.abort();
      detailAbortRef.current?.abort();
    };
  }, [q, space]);

  const selectSession = async (target: SessionRecord) => {
    const key = sessionRowKey(target);
    const reqSpace = spaceRef.current;
    const seq = ++detailSeqRef.current;
    detailAbortRef.current?.abort();
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    detailAbortRef.current = ctrl;

    activeKeyRef.current = key;
    setActiveKey(key);
    setActiveTarget(target);
    setLoadedKey(null);
    setMessages([]);
    setDetailLoading(true);
    setDetailError("");
    setCandidates([]);
    setActionError("");
    setConfirmingDelete(false);

    try {
      const res = await edcaApi.getSessionMessages(target, ctrl?.signal);
      if (seq !== detailSeqRef.current || activeKeyRef.current !== key || spaceRef.current !== reqSpace) {
        return;
      }
      setMessages(res.messages);
      setLoadedKey(key);
      setDetailLoading(false);
    } catch (err) {
      if (isAbortError(err)) return;
      if (seq !== detailSeqRef.current || activeKeyRef.current !== key || spaceRef.current !== reqSpace) {
        return;
      }
      setMessages([]);
      setLoadedKey(null);
      setDetailLoading(false);
      if (err instanceof EdcaApiError && err.status === 409) {
        setDetailError("发现多个同名会话，请明确选择其中一个目标后再查看或操作。");
        setCandidates(err.candidates || []);
      } else {
        setDetailError(err instanceof Error ? err.message : "读取会话详情失败。");
      }
    }
  };

  const selectCandidate = async (cand: SessionCandidate) => {
    const matched = sessions.find((s) => s.internal_session_id === cand.internal_session_id);
    const next: SessionRecord = matched || {
      internal_session_id: cand.internal_session_id,
      session_id: activeTarget?.session_id || cand.internal_session_id,
      space_id: cand.space_id,
      connection_id: cand.connection_id,
      agent_type: activeTarget?.agent_type || "unknown",
      title: activeTarget?.title || activeTarget?.session_id || cand.internal_session_id,
      excluded: 0,
      updated_at: activeTarget?.updated_at || "",
    };
    await selectSession(next);
  };

  const isCurrentSpaceTarget = Boolean(activeTarget && (space === "all" || activeTarget.space_id === space));
  const canOperate = Boolean(
    isCurrentSpaceTarget &&
      activeTarget &&
      activeKey &&
      loadedKey === activeKey &&
      !detailLoading &&
      !detailError &&
      !actionBusy &&
      canSafelyWriteSession(activeTarget)
  );

  const handleExclude = async () => {
    if (!canOperate || !activeTarget || !activeKey) return;
    const target = activeTarget;
    const targetKey = activeKey;
    setActionBusy(true);
    setActionError("");
    setCandidates([]);
    try {
      await edcaApi.excludeSession(target, !target.excluded);
      if (activeKeyRef.current === targetKey) {
        setActiveTarget({ ...target, excluded: target.excluded ? 0 : 1 });
      }
      await loadList(q, spaceRef.current);
    } catch (err) {
      if (err instanceof EdcaApiError && err.status === 409) {
        setActionError("操作被拒绝：同名会话存在歧义，请明确选择目标后重试。");
        setCandidates(err.candidates || []);
        setLoadedKey(null);
      } else {
        setActionError(err instanceof Error ? err.message : "排除操作失败。");
      }
    } finally {
      setActionBusy(false);
    }
  };

  const handleDeleteConfirmed = async () => {
    if (!canOperate || !activeTarget || !activeKey) return;
    const target = activeTarget;
    const targetKey = activeKey;
    setActionBusy(true);
    setActionError("");
    setCandidates([]);
    try {
      await edcaApi.deleteSession(target);
      if (activeKeyRef.current === targetKey) {
        clearSelection();
      }
      await loadList(q, spaceRef.current);
    } catch (err) {
      if (err instanceof EdcaApiError && err.status === 409) {
        setActionError("删除被拒绝：同名会话存在歧义，未修改任何数据，请明确选择目标。");
        setCandidates(err.candidates || []);
        setLoadedKey(null);
        setConfirmingDelete(false);
      } else {
        setActionError(err instanceof Error ? err.message : "删除操作失败。");
        setConfirmingDelete(false);
      }
    } finally {
      setActionBusy(false);
    }
  };

  const curateRef = activeTarget ? activeTarget.internal_session_id || activeTarget.session_id : undefined;

  return (
    <div className="edca-main ses-page">
      <div className="edca-topbar">
        <div className="search-row">
          <input
            className="search-input"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="按原话关键词搜索已归档的原始对话底稿..."
          />
          <button
            className="btn btn-primary"
            disabled={Boolean(activeTarget && !activeTarget.excluded && !canOperate)}
            onClick={() =>
              canOperate && activeTarget && !activeTarget.excluded
                ? onCurate(activeTarget.space_id, curateRef)
                : onCurate(space)
            }
          >
            大模型离线整理{canOperate && activeTarget && !activeTarget.excluded ? "此会话" : ""}
          </button>
        </div>
      </div>
      <div className="ses-layout">
        <div className="ses-list">
          {sessions.length === 0 ? (
            <div className="empty">
              <div className="empty-title">暂无已归档会话</div>
            </div>
          ) : (
            sessions.map((s) => {
              const key = sessionRowKey(s);
              return (
                <div
                  key={key}
                  className={`memory-row ${activeKey === key ? "selected" : ""}`}
                  onClick={() => {
                    void selectSession(s);
                  }}
                >
                  <div className="ses-row-title">
                    {s.excluded ? "已排除 · " : ""}
                    {s.title}
                  </div>
                  {s.session_id && s.session_id !== s.title && (
                    <div className="mono ses-row-id">
                      {s.session_id}
                    </div>
                  )}
                  <div className="memory-meta">
                    <span>
                      {s.agent_type} · {s.connection_id} · {s.space_id}
                    </span>
                    <span className="mono">{(s.updated_at || "").slice(0, 16).replace("T", " ")}</span>
                  </div>
                </div>
              );
            })
          )}
        </div>
        <div className="ses-detail">
          {isCurrentSpaceTarget && activeTarget && (
            <div className="ses-target">
              <div className="ses-target-info">
                目标：{activeTarget.title || activeTarget.session_id} · 空间 {activeTarget.space_id} · 连接{" "}
                {activeTarget.connection_id} · 标识{" "}
                <span className="mono">{activeTarget.internal_session_id || activeTarget.session_id}</span>
              </div>
              <div className="ses-target-actions">
                <button className="btn" disabled={!canOperate} onClick={() => void handleExclude()}>
                  {activeTarget.excluded ? "恢复此会话" : "排除本次会话"}
                </button>
                <button
                  className="btn btn-danger"
                  disabled={!canOperate}
                  onClick={() => setConfirmingDelete(true)}
                >
                  删除会话及关联记忆
                </button>
                {activeTarget && !canSafelyWriteSession(activeTarget) && (
                  <span className="ses-warn">
                    该旧版会话缺少完整标识或含不安全字符，已禁用写入操作。
                  </span>
                )}
              </div>
              {confirmingDelete && canOperate && (
                <div role="alertdialog" className="ses-confirm">
                  <div>
                    确认永久删除会话「{activeTarget.title || activeTarget.session_id}」？
                    <br />
                    <small>
                      空间：{activeTarget.space_id} ｜ 连接：{activeTarget.connection_id} ｜ 会话名：
                      {activeTarget.session_id}
                      {activeTarget.internal_session_id ? ` ｜ 内部ID：${activeTarget.internal_session_id}` : ""}
                    </small>
                  </div>
                  <div className="ses-target-actions">
                    <button
                      className="btn btn-danger confirm-delete-btn"
                      disabled={!canOperate}
                      onClick={() => void handleDeleteConfirmed()}
                    >
                      确认删除
                    </button>
                    <button className="btn" disabled={actionBusy} onClick={() => setConfirmingDelete(false)}>
                      取消
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
          {detailLoading && <div className="ses-muted">正在加载会话内容…</div>}
          {(detailError || actionError) && (
            <div role="alert" className="ses-error">
              {detailError || actionError}
            </div>
          )}
          {candidates.length > 0 && (
            <div className="ses-candidates">
              <div className="ses-target-info">请选择具体会话：</div>
              {candidates.map((c) => (
                <button
                  key={c.internal_session_id}
                  className="btn candidate-btn"
                  onClick={() => void selectCandidate(c)}
                >
                  空间 {c.space_id} · 连接 {c.connection_id} · {c.internal_session_id}
                </button>
              ))}
            </div>
          )}
          {isCurrentSpaceTarget && loadedKey === activeKey &&
            messages.map((m) => (
              <div key={m.message_id} className={`ses-msg ${m.role === "user" ? "user" : "agent"}`}>
                <div className="ses-msg-meta">
                  <strong>{m.role === "user" ? "你" : m.agent_type}</strong>
                  <span className="mono">{(m.recorded_at || "").slice(11, 19)}</span>
                </div>
                <div className="ses-msg-text">{m.text}</div>
                <button
                  className="btn btn-sm"
                  onClick={() => edcaApi.addMemory(m.space_id, m.text)}
                >
                  存为一条记忆
                </button>
              </div>
            ))}
        </div>
      </div>
    </div>
  );
};
