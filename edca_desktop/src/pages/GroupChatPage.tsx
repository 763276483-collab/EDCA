import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUp,
  BookmarkPlus,
  Check,
  Clock,
  Code2,
  Copy,
  Crown,
  Download,
  ExternalLink,
  FileText,
  FolderOpen,
  Gauge,
  Image as ImageIcon,
  MessageSquarePlus,
  Minimize2,
  Paperclip,
  PanelLeftOpen,
  PanelRightOpen,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Settings2,
  Shield,
  ShieldAlert,
  Square,
  Trash2,
  UserPlus,
  Users,
  X,
} from "lucide-react";
import {
  AgentGroupDetail,
  AgentGroupSummary,
  AgentQuotaInfo,
  edcaApi,
  GroupAgentSpec,
  GroupAttachment,
  GroupGoal,
  GroupMember,
  GroupModelsResponse,
  GroupSchedule,
  GroupTask,
  LocalAgentSession,
} from "../api/edcaClient";

interface GroupChatPageProps {
  spaces: Array<{ space_id: string; name: string }>;
}

const AGENT_LABELS: Record<string, { name: string; color: string }> = {
  codex: { name: "Codex", color: "#38BDF8" },
  antigravity: { name: "Antigravity", color: "#A78BFA" },
  dsh: { name: "DeepSeek Harness", color: "#5EEAD4" },
};

const PHASE_LABELS: Record<string, string> = {
  starting: "正在启动协作…",
  lead_planning: "主 Agent 正在分析并拆分任务…",
  workers_running: "子 Agent 正在执行分工任务…",
  lead_reviewing: "主 Agent 正在验收并汇总…",
  lead_synthesizing: "主参谋正在综合各方观点生成裁决书…",
  council_blind: "多模型参谋讨论 · 第 1 阶段独立盲评中…",
  council_critique: "多模型参谋讨论 · 第 2 阶段交叉挑刺中…",
  direct_member: "定向成员正在回复…",
  summarizing: "正在总结群聊并存入记忆库…",
};

const GOAL_STATUS_META: Record<GroupGoal["status"], { label: string; color: string; bg: string }> = {
  todo: { label: "待办", color: "var(--ink-secondary)", bg: "var(--bg-subtle)" },
  in_progress: { label: "进行中", color: "var(--accent)", bg: "var(--accent-soft)" },
  blocked: { label: "待你拍板", color: "var(--status-warn)", bg: "var(--status-warn-bg)" },
  done: { label: "已完成", color: "var(--status-ok)", bg: "var(--status-ok-bg)" },
};

const TASK_STATUS_META: Record<GroupTask["status"], { label: string; color: string; bg: string }> = {
  pending: { label: "待执行", color: "var(--ink-secondary)", bg: "var(--bg-subtle)" },
  running: { label: "执行中", color: "var(--status-warn)", bg: "var(--status-warn-bg)" },
  done: { label: "已完成", color: "var(--status-ok)", bg: "var(--status-ok-bg)" },
  failed: { label: "失败", color: "var(--status-err)", bg: "var(--status-err-bg)" },
  cancelled: { label: "已取消", color: "var(--ink-muted)", bg: "var(--bg-subtle)" },
};

interface PendingAttachment extends GroupAttachment {
  previewUrl?: string;
}

function formatBytes(n: number): string {
  if (!n || n < 1024) return `${n || 0} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const res = String(reader.result || "");
      const idx = res.indexOf(",");
      resolve(idx >= 0 ? res.slice(idx + 1) : res);
    };
    reader.onerror = () => reject(new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
}

const GroupAttachmentChip: React.FC<{
  groupId: string;
  att: GroupAttachment;
  onCopyPath: (path: string) => void;
}> = ({ groupId, att, onCopyPath }) => {
  const [thumbUrl, setThumbUrl] = useState<string>("");

  useEffect(() => {
    if (!att.is_image || !att.id) return;
    let alive = true;
    edcaApi
      .groupGetAttachment(groupId, att.id)
      .then((res) => {
        if (alive && res.ok && res.data_base64) {
          setThumbUrl(`data:${res.mime_type || att.mime_type};base64,${res.data_base64}`);
        }
      })
      .catch(() => {
        // ignore preview load failure
      });
    return () => {
      alive = false;
    };
  }, [groupId, att.id, att.is_image, att.mime_type]);

  return (
    <button
      type="button"
      onClick={() => att.path && onCopyPath(att.path)}
      title={att.path ? `点击复制本地路径：\n${att.path}` : att.name}
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 7,
        padding: att.is_image && thumbUrl ? 4 : "5px 9px",
        borderRadius: 8,
        border: "1px solid var(--border-strong)",
        background: "var(--bg-elevated)",
        color: "var(--ink-primary)",
        fontSize: 11.5,
        cursor: "pointer",
        maxWidth: 260,
        textAlign: "left",
      }}
    >
      {att.is_image && thumbUrl ? (
        <img
          src={thumbUrl}
          alt={att.name}
          style={{ width: 64, height: 64, objectFit: "cover", borderRadius: 6, flexShrink: 0 }}
        />
      ) : att.is_image ? (
        <ImageIcon size={14} style={{ color: "var(--accent)", flexShrink: 0 }} />
      ) : (
        <FileText size={14} style={{ color: "var(--accent)", flexShrink: 0 }} />
      )}
      <span style={{ display: "flex", flexDirection: "column", minWidth: 0, paddingRight: att.is_image && thumbUrl ? 4 : 0 }}>
        <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", fontWeight: 500 }}>
          {att.name}
        </span>
        <span style={{ fontSize: 10.5, color: "var(--ink-muted)" }}>{formatBytes(att.size)}</span>
      </span>
    </button>
  );
};

const WIN_PATH_RE = /((?:file:\/\/\/[A-Za-z]:\/[^\s"'`<>)\]]+)|(?:[A-Za-z]:\\[^\s"'`<>|*?()\]]+))/g;

const RichMessageContent: React.FC<{
  content: string;
  onOpenPath: (path: string, reveal: boolean) => void;
  onCopy: (text: string, label: string) => void;
}> = ({ content, onOpenPath, onCopy }) => {
  const parts = content.split(/(```[\s\S]*?```)/g);

  const renderTextWithLinks = (text: string, keyPrefix: string) => {
    const out: React.ReactNode[] = [];
    let lastIdx = 0;
    let m: RegExpExecArray | null;
    WIN_PATH_RE.lastIndex = 0;
    while ((m = WIN_PATH_RE.exec(text)) !== null) {
      if (m.index > lastIdx) {
        out.push(<React.Fragment key={`${keyPrefix}-t-${lastIdx}`}>{text.slice(lastIdx, m.index)}</React.Fragment>);
      }
      const raw = m[0].replace(/[.,;，。；：、]+$/, "");
      const trailing = m[0].slice(raw.length);
      const displayName = raw.replace(/^file:\/\/\//i, "").split(/[\\/]/).filter(Boolean).pop() || raw;
      out.push(
        <span
          key={`${keyPrefix}-p-${m.index}`}
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 4,
            padding: "1px 6px",
            margin: "1px 2px",
            borderRadius: 6,
            background: "var(--bg-elevated)",
            border: "1px solid var(--border-strong)",
            fontSize: "0.9em",
            verticalAlign: "middle",
          }}
        >
          <button
            type="button"
            onClick={() => onOpenPath(raw, false)}
            title={`打开：${raw}`}
            style={{
              border: "none",
              background: "transparent",
              color: "var(--accent)",
              padding: 0,
              cursor: "pointer",
              display: "inline-flex",
              alignItems: "center",
              gap: 3,
              fontFamily: "var(--font-mono)",
              fontSize: "inherit",
            }}
          >
            <ExternalLink size={11} />
            <span>{displayName}</span>
          </button>
          <button
            type="button"
            onClick={() => onOpenPath(raw, true)}
            title={`在资源管理器中定位：${raw}`}
            style={{
              border: "none",
              borderLeft: "1px solid var(--border-hairline)",
              background: "transparent",
              color: "var(--ink-secondary)",
              padding: "0 0 0 4px",
              cursor: "pointer",
              display: "inline-flex",
              alignItems: "center",
              fontSize: "0.88em",
            }}
          >
            <FolderOpen size={11} />
          </button>
        </span>
      );
      if (trailing) {
        out.push(<React.Fragment key={`${keyPrefix}-tr-${m.index}`}>{trailing}</React.Fragment>);
      }
      lastIdx = m.index + m[0].length;
    }
    if (lastIdx < text.length) {
      out.push(<React.Fragment key={`${keyPrefix}-end`}>{text.slice(lastIdx)}</React.Fragment>);
    }
    return out;
  };

  return (
    <>
      {parts.map((seg, idx) => {
        if (seg.startsWith("```") && seg.endsWith("```") && seg.length >= 6) {
          const inner = seg.slice(3, -3);
          const nl = inner.indexOf("\n");
          const lang = nl > -1 ? inner.slice(0, nl).trim() : "";
          const code = nl > -1 ? inner.slice(nl + 1) : inner;
          return (
            <div
              key={`cb-${idx}`}
              style={{
                margin: "8px 0",
                borderRadius: 10,
                border: "1px solid var(--border-strong)",
                background: "var(--bg-app)",
                overflow: "hidden",
              }}
            >
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  padding: "4px 10px",
                  borderBottom: "1px solid var(--border-hairline)",
                  fontSize: 11,
                  color: "var(--ink-muted)",
                }}
              >
                <span style={{ fontFamily: "var(--font-mono)" }}>{lang || "code"}</span>
                <button
                  type="button"
                  className="btn btn-ghost"
                  style={{ height: 20, padding: "0 6px", fontSize: 10.5 }}
                  onClick={() => onCopy(code, "已复制代码")}
                >
                  <Copy size={10} /> 复制
                </button>
              </div>
              <pre
                style={{
                  margin: 0,
                  padding: "10px 12px",
                  overflowX: "auto",
                  fontFamily: "var(--font-mono)",
                  fontSize: "0.9em",
                  lineHeight: 1.5,
                  whiteSpace: "pre",
                }}
              >
                {code}
              </pre>
            </div>
          );
        }
        return <React.Fragment key={`tx-${idx}`}>{renderTextWithLinks(seg, `tx-${idx}`)}</React.Fragment>;
      })}
    </>
  );
};

export const GroupChatPage: React.FC<GroupChatPageProps> = ({ spaces }) => {
  const [agents, setAgents] = useState<GroupAgentSpec[]>([]);
  const [groups, setGroups] = useState<AgentGroupSummary[]>([]);
  const [activeGroupId, setActiveGroupId] = useState<string>("");
  const [detail, setDetail] = useState<AgentGroupDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState("");
  const [toast, setToast] = useState("");

  // Composer state
  const [draft, setDraft] = useState("");
  const [targetMemberId, setTargetMemberId] = useState<string>("");
  const [sending, setSending] = useState(false);
  const [savedMsgIds, setSavedMsgIds] = useState<Record<string, boolean>>({});
  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  // Responsive layout state (prevents center column overflow on narrow windows)
  const [winWidth, setWinWidth] = useState<number>(() => (typeof window !== "undefined" ? window.innerWidth : 1280));
  const [rightDrawerOpen, setRightDrawerOpen] = useState(false);
  const [leftDrawerOpen, setLeftDrawerOpen] = useState(false);
  const isCompactRight = winWidth < 1140;
  const isCompactLeft = winWidth < 860;

  useEffect(() => {
    const onResize = () => setWinWidth(window.innerWidth);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // Adjustable group chat font size (8px ~ 22px, persisted)
  const [chatFontSize, setChatFontSize] = useState<number>(() => {
    try {
      const saved = Number(localStorage.getItem("edca_group_font_size") || "12");
      if (Number.isFinite(saved) && saved >= 8 && saved <= 22) return saved;
    } catch {
      // ignore
    }
    return 12;
  });

  const adjustFontSize = useCallback((delta: number) => {
    setChatFontSize((prev) => {
      const next = Math.max(8, Math.min(22, prev + delta));
      try {
        localStorage.setItem("edca_group_font_size", String(next));
      } catch {
        // ignore
      }
      return next;
    });
  }, []);

  // Drag & Drop / Paste / File Picker attachments
  const [pendingAttachments, setPendingAttachments] = useState<PendingAttachment[]>([]);
  const [uploadingFiles, setUploadingFiles] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const dragDepthRef = useRef(0);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // Create Group modal
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [newName, setNewName] = useState("");
  const [newWorkspace, setNewWorkspace] = useState("");
  const [newDesc, setNewDesc] = useState("");
  const [newSpaceId, setNewSpaceId] = useState(spaces[0]?.space_id || "personal");
  const [newAccessMode, setNewAccessMode] = useState<"workspace_write" | "read_only">("workspace_write");
  const [newMaxRounds, setNewMaxRounds] = useState(3);
  const [newAutoSave, setNewAutoSave] = useState(false);

  // Edit Group settings modal
  const [showGroupSettings, setShowGroupSettings] = useState(false);
  const [editGroupName, setEditGroupName] = useState("");
  const [editGroupWorkspace, setEditGroupWorkspace] = useState("");
  const [editGroupAccess, setEditGroupAccess] = useState<"workspace_write" | "read_only" | "full_access">("workspace_write");
  const [editGroupRounds, setEditGroupRounds] = useState(3);
  const [editGroupAutoSave, setEditGroupAutoSave] = useState(false);
  const [editExtraWorkspaces, setEditExtraWorkspaces] = useState("");
  const [editAllowNetwork, setEditAllowNetwork] = useState(false);
  const [editConfirmToolInstall, setEditConfirmToolInstall] = useState(true);
  const [editTimeoutMinutes, setEditTimeoutMinutes] = useState(240);

  // DSH-style permission dropdown & explicit full-access authorization modal
  const [showPermMenu, setShowPermMenu] = useState(false);
  const [showFullAccessConfirm, setShowFullAccessConfirm] = useState(false);
  const [showHandoffModal, setShowHandoffModal] = useState(false);
  const [handoffMemberId, setHandoffMemberId] = useState("");
  const [handoffNewLeadId, setHandoffNewLeadId] = useState("");
  const [showRunLogs, setShowRunLogs] = useState(false);
  const [quotas, setQuotas] = useState<AgentQuotaInfo[]>([]);
  const [busyMemberAction, setBusyMemberAction] = useState<string>("");

  // Add / Edit Member + Local Session Picker modal
  const [showMemberModal, setShowMemberModal] = useState(false);
  const [editingMember, setEditingMember] = useState<GroupMember | null>(null);
  const [pickAgentType, setPickAgentType] = useState<"codex" | "antigravity" | "dsh">("codex");
  const [pickDisplayName, setPickDisplayName] = useState("");
  const [pickRole, setPickRole] = useState<"lead" | "worker">("worker");
  const [pickSpecialty, setPickSpecialty] = useState("");
  const [pickSessionId, setPickSessionId] = useState("");
  const [pickSessionTitle, setPickSessionTitle] = useState("");
  const [pickModel, setPickModel] = useState("");
  const [pickEffort, setPickEffort] = useState("");
  const [customModelMode, setCustomModelMode] = useState(false);
  const [modelCatalog, setModelCatalog] = useState<GroupModelsResponse | null>(null);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [localSessions, setLocalSessions] = useState<LocalAgentSession[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [sessionFilter, setSessionFilter] = useState("");

  // Right panel tab & expanded task
  const [rightTab, setRightTab] = useState<"members" | "tasks" | "schedules">("members");
  const [expandedTaskId, setExpandedTaskId] = useState<string | null>(null);

  // Scheduled task modal & actions
  const [showScheduleModal, setShowScheduleModal] = useState(false);
  const [editingSchedule, setEditingSchedule] = useState<GroupSchedule | null>(null);
  const [schedTitle, setSchedTitle] = useState("");
  const [schedPrompt, setSchedPrompt] = useState("");
  const [schedType, setSchedType] = useState<"daily" | "interval">("daily");
  const [schedDailyTime, setSchedDailyTime] = useState("09:00");
  const [schedIntervalMins, setSchedIntervalMins] = useState(180);
  const [schedTargetMemberId, setSchedTargetMemberId] = useState("");
  const [schedEnabled, setSchedEnabled] = useState(true);
  const [schedAdvanceGoals, setSchedAdvanceGoals] = useState(false);
  const [schedSaving, setSchedSaving] = useState(false);
  const [schedRunningId, setSchedRunningId] = useState<string | null>(null);

  // 3-Mode Workbench (A: dev | C: council | B: goal) & Persistent Goals bar
  const [workMode, setWorkMode] = useState<"dev" | "council" | "goal">("dev");
  const [councilRounds, setCouncilRounds] = useState<1 | 2>(2);
  const [goalMaxSteps, setGoalMaxSteps] = useState<number>(5);
  const [goalBudgetMins, setGoalBudgetMins] = useState<number>(40);
  const [goalsExpanded, setGoalsExpanded] = useState(false);
  const [newGoalTitle, setNewGoalTitle] = useState("");
  const [newGoalAcceptance, setNewGoalAcceptance] = useState("");
  const [addingGoal, setAddingGoal] = useState(false);
  const [completionReport, setCompletionReport] = useState<{
    groupName: string;
    durationText: string;
    summary: string;
  } | null>(null);
  const prevRunInfoRef = useRef<{ groupId: string; runId: string; startedElapsed: number } | null>(null);

  const flashToast = useCallback((msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast((prev) => (prev === msg ? "" : prev)), 2800);
  }, []);

  // Detect run completion and show bottom-right completion report card
  useEffect(() => {
    const curRun = detail?.active_run;
    const gid = detail?.group?.group_id || "";
    const prev = prevRunInfoRef.current;
    if (curRun && gid) {
      prevRunInfoRef.current = {
        groupId: gid,
        runId: curRun.run_id,
        startedElapsed: curRun.elapsed_sec || 0,
      };
      return;
    }
    if (!curRun && prev && prev.groupId === gid && detail) {
      prevRunInfoRef.current = null;
      const latest = [...(detail.messages || [])]
        .reverse()
        .find((m) => m.run_id === prev.runId && m.sender_type !== "user");
      const sec = Math.max(1, prev.startedElapsed);
      const durationText = sec >= 60 ? `${Math.floor(sec / 60)}分${sec % 60}秒` : `${sec}秒`;
      const summary = (latest?.content || "本轮群聊协作已结束，请查看最新回复。").replace(/\s+/g, " ").trim().slice(0, 140);
      setCompletionReport({
        groupName: detail.group.name,
        durationText,
        summary,
      });
      const timer = window.setTimeout(() => setCompletionReport(null), 10000);
      return () => window.clearTimeout(timer);
    }
  }, [detail]);

  const openNewScheduleModal = () => {
    setEditingSchedule(null);
    setSchedTitle("");
    setSchedPrompt("");
    setSchedType("daily");
    setSchedDailyTime("09:00");
    setSchedIntervalMins(180);
    setSchedTargetMemberId("");
    setSchedEnabled(true);
    setSchedAdvanceGoals(false);
    setShowScheduleModal(true);
  };

  const openEditScheduleModal = (s: GroupSchedule) => {
    setEditingSchedule(s);
    setSchedTitle(s.title);
    setSchedPrompt(s.prompt);
    setSchedType(s.schedule_type === "daily" ? "daily" : "interval");
    setSchedDailyTime(s.daily_time || "09:00");
    setSchedIntervalMins(s.interval_minutes || 180);
    setSchedTargetMemberId(s.target_member_id || "");
    setSchedEnabled(Boolean(s.enabled));
    setSchedAdvanceGoals(Boolean(s.advance_goals));
    setShowScheduleModal(true);
  };

  const handleSaveSchedule = async () => {
    if (!activeGroupId || (!schedPrompt.trim() && !schedAdvanceGoals) || schedSaving) return;
    setSchedSaving(true);
    setErrorMsg("");
    try {
      const effectivePrompt = schedPrompt.trim() || "自动推进未完成的长期目标清单并汇报进展";
      const payload = {
        title: schedTitle.trim() || effectivePrompt.slice(0, 24),
        prompt: effectivePrompt,
        schedule_type: schedType,
        daily_time: schedDailyTime || "09:00",
        interval_minutes: Math.max(5, Math.min(10080, Number(schedIntervalMins) || 180)),
        target_member_id: schedTargetMemberId,
        enabled: schedEnabled,
        advance_goals: schedAdvanceGoals,
      };
      const res = editingSchedule
        ? await edcaApi.groupUpdateSchedule(activeGroupId, editingSchedule.schedule_id, payload)
        : await edcaApi.groupCreateSchedule(activeGroupId, payload);
      if (!res.ok) {
        setErrorMsg(res.error || "保存定时任务失败");
      } else {
        setShowScheduleModal(false);
        flashToast(editingSchedule ? "已更新定时任务" : "已创建定时任务");
        await loadDetail(activeGroupId);
      }
    } catch (e: any) {
      setErrorMsg(e?.message || "保存定时任务失败");
    } finally {
      setSchedSaving(false);
    }
  };

  const handleToggleSchedule = async (s: GroupSchedule) => {
    if (!activeGroupId) return;
    try {
      const res = await edcaApi.groupUpdateSchedule(activeGroupId, s.schedule_id, { enabled: !s.enabled });
      if (res.ok) {
        flashToast(s.enabled ? "已暂停定时任务" : "已启用定时任务");
        await loadDetail(activeGroupId);
      }
    } catch (e: any) {
      setErrorMsg(e?.message || "更新定时任务状态失败");
    }
  };

  const handleDeleteSchedule = async (s: GroupSchedule) => {
    if (!activeGroupId || !window.confirm(`确定删除定时任务「${s.title}」吗？`)) return;
    try {
      await edcaApi.groupDeleteSchedule(activeGroupId, s.schedule_id);
      flashToast("已删除定时任务");
      await loadDetail(activeGroupId);
    } catch (e: any) {
      setErrorMsg(e?.message || "删除定时任务失败");
    }
  };

  const handleRunScheduleNow = async (s: GroupSchedule) => {
    if (!activeGroupId || schedRunningId) return;
    setSchedRunningId(s.schedule_id);
    setErrorMsg("");
    try {
      const res = await edcaApi.groupRunScheduleNow(activeGroupId, s.schedule_id);
      if (!res.ok) {
        setErrorMsg(res.error || "立即触发失败");
      } else {
        flashToast(`已触发定时任务：${s.title}`);
        await loadDetail(activeGroupId);
      }
    } catch (e: any) {
      setErrorMsg(e?.message || "立即触发失败");
    } finally {
      setSchedRunningId(null);
    }
  };

  const handleAddGoal = async () => {
    if (!activeGroupId || !newGoalTitle.trim() || addingGoal) return;
    setAddingGoal(true);
    try {
      const res = await edcaApi.groupCreateGoal(activeGroupId, {
        title: newGoalTitle.trim(),
        acceptance: newGoalAcceptance.trim(),
      });
      if (res.ok) {
        setNewGoalTitle("");
        setNewGoalAcceptance("");
        flashToast("已添加长期目标");
        await loadDetail(activeGroupId);
      } else {
        setErrorMsg(res.error || "添加目标失败");
      }
    } catch (e: any) {
      setErrorMsg(e?.message || "添加目标失败");
    } finally {
      setAddingGoal(false);
    }
  };

  const handleCycleGoalStatus = async (g: GroupGoal) => {
    if (!activeGroupId) return;
    const order: GroupGoal["status"][] = ["todo", "in_progress", "done", "blocked"];
    const next = order[(order.indexOf(g.status) + 1) % order.length];
    try {
      await edcaApi.groupUpdateGoal(activeGroupId, g.goal_id, { status: next });
      await loadDetail(activeGroupId);
    } catch (e: any) {
      setErrorMsg(e?.message || "更新目标状态失败");
    }
  };

  const handleDeleteGoal = async (g: GroupGoal) => {
    if (!activeGroupId) return;
    try {
      await edcaApi.groupDeleteGoal(activeGroupId, g.goal_id);
      await loadDetail(activeGroupId);
    } catch (e: any) {
      setErrorMsg(e?.message || "删除目标失败");
    }
  };

  const handleExtractGoalsFromVerdict = async (content: string) => {
    if (!activeGroupId) return;
    const lines = content.split(/\r?\n/);
    const extracted: string[] = [];
    for (const raw of lines) {
      const m = raw.match(/^\s*(?:[-*]\s*\[\s*[xX ]?\s*\]\s*|[-*]\s+|\d+[.)、]\s+)(.+)$/);
      if (m) {
        const clean = m[1].replace(/\*\*/g, "").trim();
        if (clean.length >= 4 && clean.length <= 140) extracted.push(clean);
      }
    }
    const items = (extracted.length > 0 ? extracted.slice(0, 8) : [content.slice(0, 80).trim()]).filter(Boolean);
    if (items.length === 0) return;
    try {
      const res = await edcaApi.groupCreateGoal(activeGroupId, { items });
      if (res.ok) {
        setGoalsExpanded(true);
        setWorkMode("goal");
        flashToast(`已从裁决书提取 ${items.length} 项长期目标，并切换至「持久推进」模式`);
        await loadDetail(activeGroupId);
      }
    } catch (e: any) {
      setErrorMsg(e?.message || "提取目标失败");
    }
  };

  const loadGroups = useCallback(async (keepSelection = true) => {
    const res = await edcaApi.groupList();
    setGroups(res.groups || []);
    setActiveGroupId((prev) => {
      if (keepSelection && prev && res.groups.some((g) => g.group_id === prev)) return prev;
      return res.groups[0]?.group_id || "";
    });
  }, []);

  const loadDetail = useCallback(async (gid: string) => {
    if (!gid) {
      setDetail(null);
      return;
    }
    try {
      const d = await edcaApi.groupDetail(gid);
      setDetail(d);
    } catch (e: any) {
      setErrorMsg(e?.message || "加载群聊详情失败");
    }
  }, []);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const [aRes, qRes] = await Promise.all([
          edcaApi.groupProbeAgents(false),
          edcaApi.groupQuotas().catch(() => ({ quotas: [], updated_at: "" })),
          loadGroups(false),
        ]);
        if (alive) {
          setAgents(aRes.agents || []);
          setQuotas(qRes.quotas || []);
        }
      } catch (e: any) {
        if (alive) setErrorMsg(e?.message || "初始化群聊服务失败");
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, [loadGroups]);

  useEffect(() => {
    if (activeGroupId) {
      void loadDetail(activeGroupId);
      setTargetMemberId("");
    } else {
      setDetail(null);
    }
  }, [activeGroupId, loadDetail]);

  // Poll while a group run is active
  const isRunning = Boolean(detail?.active_run || detail?.group?.status === "running");
  useEffect(() => {
    if (!activeGroupId || !isRunning) return;
    const timer = window.setInterval(() => {
      void loadDetail(activeGroupId);
      void loadGroups(true);
    }, 1200);
    return () => window.clearInterval(timer);
  }, [activeGroupId, isRunning, loadDetail, loadGroups]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [detail?.messages?.length]);

  const fetchSessionsForAgent = useCallback(async (atype: "codex" | "antigravity" | "dsh") => {
    setSessionsLoading(true);
    try {
      const res = await edcaApi.groupListLocalSessions(atype, 50);
      setLocalSessions(res.sessions || []);
    } catch {
      setLocalSessions([]);
    } finally {
      setSessionsLoading(false);
    }
  }, []);

  const fetchModelsForAgent = useCallback(async (atype: "codex" | "antigravity" | "dsh", refresh = false) => {
    setModelsLoading(true);
    try {
      const res = await edcaApi.groupListModels(atype, refresh);
      setModelCatalog(res);
    } catch {
      setModelCatalog(null);
    } finally {
      setModelsLoading(false);
    }
  }, []);

  const openAddMemberModal = () => {
    setEditingMember(null);
    const hasLead = Boolean(detail?.members?.some((m) => m.role === "lead"));
    const defaultType: "codex" | "antigravity" | "dsh" =
      (agents.find((a) => a.installed)?.agent_type as any) || "codex";
    setPickAgentType(defaultType);
    setPickDisplayName("");
    setPickRole(hasLead ? "worker" : "lead");
    setPickSpecialty(hasLead ? "" : "任务拆解、分工协调、代码审查与最终汇总");
    setPickSessionId("");
    setPickSessionTitle("");
    setPickModel("");
    setPickEffort("");
    setCustomModelMode(false);
    setSessionFilter("");
    setShowMemberModal(true);
    void fetchSessionsForAgent(defaultType);
    void fetchModelsForAgent(defaultType, false);
  };

  const openEditMemberModal = (m: GroupMember) => {
    setEditingMember(m);
    setPickAgentType(m.agent_type);
    setPickDisplayName(m.display_name);
    setPickRole(m.role);
    setPickSpecialty(m.specialty);
    setPickSessionId(m.session_id);
    setPickSessionTitle(m.session_title);
    const rawModel = (m.model_override || "").trim();
    if (m.agent_type === "codex" && rawModel.includes("@")) {
      const [base, eff] = rawModel.split("@", 2);
      setPickModel((base || "").trim());
      setPickEffort((eff || "").trim().toLowerCase());
    } else {
      setPickModel(rawModel);
      setPickEffort("");
    }
    setCustomModelMode(false);
    setSessionFilter("");
    setShowMemberModal(true);
    void fetchSessionsForAgent(m.agent_type);
    void fetchModelsForAgent(m.agent_type, false);
  };

  const handleCreateGroup = async () => {
    if (!newName.trim()) {
      setErrorMsg("请先输入群聊名称");
      return;
    }
    setErrorMsg("");
    try {
      const res = await edcaApi.groupCreate({
        name: newName.trim(),
        description: newDesc.trim(),
        workspace_dir: newWorkspace.trim(),
        space_id: newSpaceId,
        access_mode: newAccessMode,
        max_rounds: newMaxRounds,
        auto_save_memory: newAutoSave,
      });
      setShowCreateModal(false);
      setNewName("");
      setNewDesc("");
      await loadGroups(false);
      if (res.group?.group_id) {
        setActiveGroupId(res.group.group_id);
        setDetail(res);
      }
      flashToast("已创建协作群聊");
    } catch (e: any) {
      setErrorMsg(e?.message || "创建群聊失败");
    }
  };

  const handleSaveGroupSettings = async () => {
    if (!detail) return;
    if (editGroupAccess === "full_access" && detail.group.access_mode !== "full_access") {
      setShowFullAccessConfirm(true);
      return;
    }
    try {
      await edcaApi.groupUpdate(detail.group.group_id, {
        name: editGroupName.trim() || detail.group.name,
        workspace_dir: editGroupWorkspace.trim(),
        access_mode: editGroupAccess,
        max_rounds: editGroupRounds,
        auto_save_memory: editGroupAutoSave,
      });
      await edcaApi.groupUpdatePolicy(detail.group.group_id, {
        extra_workspaces: editExtraWorkspaces
          .split(/\r?\n/)
          .map((s) => s.trim())
          .filter(Boolean),
        allow_network: editAllowNetwork,
        confirm_tool_install: editConfirmToolInstall,
        agent_timeout_minutes: Math.max(1, Math.min(120, Number(editTimeoutMinutes) || 30)),
        full_access_confirmed: editGroupAccess === "full_access",
      });
      setShowGroupSettings(false);
      await loadDetail(detail.group.group_id);
      await loadGroups(true);
      flashToast("群聊设置与权限策略已更新");
    } catch (e: any) {
      setErrorMsg(e?.message || "保存设置失败");
    }
  };

  const applyAccessMode = async (mode: "read_only" | "workspace_write" | "full_access") => {
    if (!detail) return;
    setShowPermMenu(false);
    if (mode === "full_access" && detail.group.access_mode !== "full_access") {
      setShowFullAccessConfirm(true);
      return;
    }
    try {
      await edcaApi.groupUpdate(detail.group.group_id, { access_mode: mode });
      if (mode !== "full_access") {
        await edcaApi.groupUpdatePolicy(detail.group.group_id, { full_access_confirmed: false });
      }
      await loadDetail(detail.group.group_id);
      await loadGroups(true);
      flashToast(
        mode === "read_only" ? "已切换为只读模式" : mode === "workspace_write" ? "已切换为工作区读写模式" : "已授权完全权限"
      );
    } catch (e: any) {
      setErrorMsg(e?.message || "切换权限失败");
    }
  };

  const confirmGrantFullAccess = async () => {
    if (!detail) return;
    try {
      await edcaApi.groupUpdate(detail.group.group_id, { access_mode: "full_access" });
      await edcaApi.groupUpdatePolicy(detail.group.group_id, { full_access_confirmed: true });
      setEditGroupAccess("full_access");
      setShowFullAccessConfirm(false);
      await loadDetail(detail.group.group_id);
      await loadGroups(true);
      flashToast("已授权本群「完全权限」");
    } catch (e: any) {
      setErrorMsg(e?.message || "授权失败");
    }
  };

  const handleSaveMember = async () => {
    if (!detail) return;
    const gid = detail.group.group_id;
    const fallbackName =
      pickDisplayName.trim() ||
      (pickSessionTitle
        ? `${AGENT_LABELS[pickAgentType]?.name || pickAgentType} · ${pickSessionTitle.slice(0, 14)}`
        : AGENT_LABELS[pickAgentType]?.name || pickAgentType);
    const cleanModel = pickModel.trim();
    const cleanEffort = pickAgentType === "codex" ? pickEffort.trim() : "";
    const combinedModel =
      cleanModel && cleanEffort
        ? `${cleanModel}@${cleanEffort}`
        : cleanEffort
          ? `@${cleanEffort}`
          : cleanModel;
    try {
      if (editingMember) {
        await edcaApi.groupUpdateMember(gid, editingMember.member_id, {
          display_name: fallbackName,
          role: pickRole,
          specialty: pickSpecialty.trim(),
          session_id: pickSessionId.trim(),
          session_title: pickSessionTitle.trim(),
          model_override: combinedModel,
        });
        flashToast("已更新群成员配置");
      } else {
        await edcaApi.groupAddMember(gid, {
          agent_type: pickAgentType,
          display_name: fallbackName,
          role: pickRole,
          specialty: pickSpecialty.trim(),
          session_id: pickSessionId.trim(),
          session_title: pickSessionTitle.trim(),
          model_override: combinedModel,
        });
        flashToast("已拉入 Agent 聊天");
      }
      setShowMemberModal(false);
      await loadDetail(gid);
      await loadGroups(true);
    } catch (e: any) {
      setErrorMsg(e?.message || "保存成员失败");
    }
  };

  const uploadFilesToGroup = useCallback(
    async (files: File[]) => {
      if (!detail || files.length === 0) return;
      setUploadingFiles(true);
      setErrorMsg("");
      try {
        const added: PendingAttachment[] = [];
        for (const f of files) {
          if (f.size > 15 * 1024 * 1024) {
            setErrorMsg(`文件「${f.name}」超过 15 MB 上限，已跳过。`);
            continue;
          }
          const b64 = await fileToBase64(f);
          const res = await edcaApi.groupUploadAttachment(detail.group.group_id, {
            filename: f.name || `image_${Date.now()}.png`,
            mime_type: f.type || "application/octet-stream",
            data_base64: b64,
          });
          if (res.ok && res.attachment) {
            const previewUrl = res.attachment.is_image ? URL.createObjectURL(f) : undefined;
            added.push({ ...res.attachment, previewUrl });
          }
        }
        if (added.length > 0) {
          setPendingAttachments((prev) => [...prev, ...added]);
          flashToast(`已添加 ${added.length} 个附件`);
        }
      } catch (e: any) {
        setErrorMsg(e?.message || "上传附件失败");
      } finally {
        setUploadingFiles(false);
      }
    },
    [detail, flashToast]
  );

  const removePendingAttachment = useCallback((id: string) => {
    setPendingAttachments((prev) => {
      const target = prev.find((a) => a.id === id);
      if (target?.previewUrl) {
        try {
          URL.revokeObjectURL(target.previewUrl);
        } catch {
          // ignore
        }
      }
      return prev.filter((a) => a.id !== id);
    });
  }, []);

  const handleSend = async () => {
    if (!detail || (!draft.trim() && pendingAttachments.length === 0) || sending || uploadingFiles) return;
    const text = draft.trim();
    const attsToSend: GroupAttachment[] = pendingAttachments.map(({ previewUrl: _p, ...rest }) => rest);
    const midRun = isRunning;
    setSending(true);
    setErrorMsg("");
    try {
      await edcaApi.groupSendMessage(
        detail.group.group_id,
        text,
        targetMemberId || undefined,
        attsToSend.length > 0 ? attsToSend : undefined,
        {
          mode: workMode,
          council_rounds: councilRounds,
          max_steps: goalMaxSteps,
          budget_minutes: goalBudgetMins,
        }
      );
      pendingAttachments.forEach((a) => {
        if (a.previewUrl) {
          try {
            URL.revokeObjectURL(a.previewUrl);
          } catch {
            // ignore
          }
        }
      });
      setDraft("");
      setPendingAttachments([]);
      if (midRun) flashToast("已追加到当前协作，Agent 将在下一步优先处理");
      await loadDetail(detail.group.group_id);
      await loadGroups(true);
    } catch (e: any) {
      setErrorMsg(e?.message || "发送失败");
    } finally {
      setSending(false);
    }
  };

  const handleCancel = async () => {
    if (!detail) return;
    try {
      await edcaApi.groupCancelRun(detail.group.group_id);
      flashToast("正在停止当前协作…");
      await loadDetail(detail.group.group_id);
    } catch (e: any) {
      setErrorMsg(e?.message || "停止失败");
    }
  };

  const filteredSessions = useMemo(() => {
    const q = sessionFilter.trim().toLowerCase();
    if (!q) return localSessions;
    return localSessions.filter(
      (s) =>
        s.title.toLowerCase().includes(q) ||
        s.session_id.toLowerCase().includes(q) ||
        (s.cwd || "").toLowerCase().includes(q)
    );
  }, [localSessions, sessionFilter]);

  const installedCount = agents.filter((a) => a.installed).length;

  return (
    <div style={{ flex: 1, display: "flex", minHeight: 0, overflow: "hidden", background: "var(--bg-app)", position: "relative" }}>
      {/* Backdrop for overlay drawers on narrow windows */}
      {((isCompactLeft && leftDrawerOpen) || (isCompactRight && rightDrawerOpen)) && (
        <div
          onClick={() => {
            setLeftDrawerOpen(false);
            setRightDrawerOpen(false);
          }}
          style={{
            position: "absolute",
            inset: 0,
            background: "rgba(0, 0, 0, 0.45)",
            zIndex: 35,
          }}
        />
      )}

      {/* LEFT COLUMN: Group List */}
      <aside
        style={{
          width: isCompactRight ? 236 : 256,
          flexShrink: 0,
          borderRight: "1px solid var(--border-hairline)",
          background: "var(--bg-panel)",
          display: isCompactLeft && !leftDrawerOpen ? "none" : "flex",
          flexDirection: "column",
          minHeight: 0,
          ...(isCompactLeft && leftDrawerOpen
            ? {
                position: "absolute" as const,
                top: 0,
                left: 0,
                bottom: 0,
                zIndex: 40,
                boxShadow: "8px 0 28px rgba(0, 0, 0, 0.45)",
              }
            : {}),
        }}
      >
        <div
          style={{
            padding: "14px 14px 12px",
            borderBottom: "1px solid var(--border-hairline)",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 8,
          }}
        >
          <div>
            <div style={{ fontSize: 14, fontWeight: 650, display: "flex", alignItems: "center", gap: 6 }}>
              <Users size={15} style={{ color: "var(--accent)" }} />
              Agent 协作群聊
            </div>
            <div style={{ fontSize: 11.5, color: "var(--ink-muted)", marginTop: 2 }}>
              本机已检测到 {installedCount}/3 款可调度 CLI
            </div>
          </div>
          <button
            className="btn btn-primary"
            style={{ height: 30, padding: "0 10px", fontSize: 12 }}
            onClick={() => {
              setNewSpaceId(spaces[0]?.space_id || "personal");
              setShowCreateModal(true);
            }}
          >
            <Plus size={14} />
            建群
          </button>
        </div>

        <div style={{ flex: 1, overflowY: "auto", padding: 10, display: "flex", flexDirection: "column", gap: 6 }}>
          {loading ? (
            <div style={{ padding: 14, fontSize: 12.5, color: "var(--ink-muted)" }}>加载群聊列表…</div>
          ) : groups.length === 0 ? (
            <div
              style={{
                padding: 16,
                borderRadius: "var(--radius-md)",
                border: "1px dashed var(--border-strong)",
                fontSize: 12.5,
                color: "var(--ink-secondary)",
                lineHeight: 1.6,
              }}
            >
              还没有协作群聊。点击右上角「建群」，即可把 Codex、Antigravity、DeepSeek Harness 的特定聊天拉进同一个群分工写代码。
            </div>
          ) : (
            groups.map((g) => {
              const active = g.group_id === activeGroupId;
              const running = Boolean(g.active_run || g.status === "running");
              return (
                <button
                  key={g.group_id}
                  onClick={() => setActiveGroupId(g.group_id)}
                  style={{
                    textAlign: "left",
                    padding: "10px 11px",
                    borderRadius: "var(--radius-md)",
                    border: `1px solid ${active ? "var(--accent)" : "var(--border-hairline)"}`,
                    background: active ? "var(--bg-selected)" : "var(--bg-elevated)",
                    color: "var(--ink-primary)",
                    cursor: "pointer",
                    display: "flex",
                    flexDirection: "column",
                    gap: 4,
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                    <span
                      style={{
                        fontSize: 13,
                        fontWeight: 600,
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {g.name}
                    </span>
                    {running && (
                      <span
                        style={{
                          width: 8,
                          height: 8,
                          borderRadius: "50%",
                          background: "var(--status-warn)",
                          flexShrink: 0,
                        }}
                        title="正在协作执行中"
                      />
                    )}
                  </div>
                  <div style={{ fontSize: 11.5, color: "var(--ink-muted)", display: "flex", gap: 8 }}>
                    <span>{g.member_count || 0} 成员</span>
                    <span>·</span>
                    <span>{g.access_mode === "read_only" ? "只读" : "读写代码"}</span>
                  </div>
                </button>
              );
            })
          )}
        </div>

        {/* Agent CLI status footer */}
        <div
          style={{
            padding: "10px 12px",
            borderTop: "1px solid var(--border-hairline)",
            display: "flex",
            flexDirection: "column",
            gap: 5,
            fontSize: 11.5,
          }}
        >
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", color: "var(--ink-muted)" }}>
            <span>可拉入的本机 Agent</span>
            <button
              className="btn btn-ghost"
              style={{ height: 22, padding: "0 5px", fontSize: 11 }}
              onClick={async () => {
                const [res, qRes] = await Promise.all([
                  edcaApi.groupProbeAgents(true),
                  edcaApi.groupQuotas().catch(() => ({ quotas: [], updated_at: "" })),
                ]);
                setAgents(res.agents || []);
                setQuotas(qRes.quotas || []);
                flashToast("已刷新本机 Agent 与订阅额度");
              }}
              title="重新检测本机 CLI"
            >
              <RefreshCw size={11} />
            </button>
          </div>
          {agents.map((a) => {
            const q = quotas.find((x) => x.agent_type === a.agent_type);
            return (
              <div key={a.agent_type} style={{ display: "flex", flexDirection: "column", gap: 1 }}>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                  <span style={{ color: "var(--ink-secondary)" }}>{a.display_name}</span>
                  <span style={{ color: a.installed ? "var(--status-ok)" : "var(--ink-muted)", fontSize: 11 }}>
                    {a.installed ? "已就绪" : "未检测到 CLI"}
                  </span>
                </div>
                {a.installed && q && (
                  q.quota_available && q.quota_rows && q.quota_rows.length > 0 ? (
                    <div
                      style={{
                        display: "grid",
                        gridTemplateColumns: "1fr 1fr",
                        gap: 4,
                        marginTop: 3,
                        marginBottom: 4,
                      }}
                    >
                      {q.quota_rows.map((row, idx) => {
                        const pct = parseInt(row.remaining, 10);
                        const color =
                          Number.isFinite(pct) && pct <= 20
                            ? "var(--status-err)"
                            : Number.isFinite(pct) && pct <= 50
                            ? "var(--status-warn)"
                            : "var(--accent)";
                        return (
                          <div
                            key={idx}
                            title={row.reset_at ? `重置时间：${row.reset_at}` : row.label}
                            style={{
                              padding: "2px 6px",
                              borderRadius: 6,
                              background: "var(--bg-app)",
                              border: "1px solid var(--border-hairline)",
                              fontSize: 10,
                              display: "flex",
                              justifyContent: "space-between",
                              alignItems: "center",
                              gap: 4,
                            }}
                          >
                            <span style={{ color: "var(--ink-muted)", whiteSpace: "nowrap" }}>{row.label}</span>
                            <strong style={{ color, fontWeight: 600 }}>{row.remaining}</strong>
                          </div>
                        );
                      })}
                    </div>
                  ) : (
                    <div
                      style={{ fontSize: 10.5, color: "var(--ink-muted)", display: "flex", alignItems: "center", gap: 4 }}
                      title={q.quota_status}
                    >
                      <Gauge size={10} />
                      <span>会话 {q.local_session_count} · 暂无本机额度接口</span>
                    </div>
                  )
                )}
              </div>
            );
          })}
        </div>
      </aside>

      {/* CENTER COLUMN: Chat Stream & Composer */}
      <main
        style={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          minWidth: 0,
          minHeight: 0,
          overflow: "hidden",
          position: "relative",
        }}
        onDragEnter={(e) => {
          if (!detail) return;
          e.preventDefault();
          dragDepthRef.current += 1;
          if (e.dataTransfer?.types?.includes("Files")) {
            setDragActive(true);
          }
        }}
        onDragOver={(e) => {
          if (!detail) return;
          e.preventDefault();
          if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
        }}
        onDragLeave={(e) => {
          if (!detail) return;
          e.preventDefault();
          dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
          if (dragDepthRef.current === 0) setDragActive(false);
        }}
        onDrop={(e) => {
          if (!detail) return;
          e.preventDefault();
          dragDepthRef.current = 0;
          setDragActive(false);
          const files = Array.from(e.dataTransfer?.files || []);
          if (files.length > 0) {
            void uploadFilesToGroup(files);
          }
        }}
      >
        {/* Drag-and-drop overlay */}
        {dragActive && detail && (
          <div
            style={{
              position: "absolute",
              inset: 10,
              zIndex: 30,
              borderRadius: 14,
              border: "2px dashed var(--accent)",
              background: "rgba(7, 16, 24, 0.82)",
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              gap: 10,
              color: "var(--accent)",
              pointerEvents: "none",
            }}
          >
            <Paperclip size={32} />
            <div style={{ fontSize: 15, fontWeight: 600 }}>松开即可添加图片或文件到本条群聊消息</div>
            <div style={{ fontSize: 12, color: "var(--ink-secondary)" }}>支持多选图片、代码、文档（单个最大 15 MB）</div>
          </div>
        )}
        {errorMsg && (
          <div
            style={{
              padding: "8px 14px",
              background: "var(--status-err-bg)",
              color: "var(--status-err)",
              fontSize: 12.5,
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
            }}
          >
            <span>{errorMsg}</span>
            <button className="btn btn-ghost" style={{ height: 22, padding: "0 6px" }} onClick={() => setErrorMsg("")}>
              <X size={13} />
            </button>
          </div>
        )}
        {toast && (
          <div
            style={{
              padding: "7px 14px",
              background: "var(--accent-soft)",
              color: "var(--accent)",
              fontSize: 12.5,
              fontWeight: 500,
            }}
          >
            {toast}
          </div>
        )}

        {!detail ? (
          <div
            style={{
              flex: 1,
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              gap: 12,
              padding: 32,
              textAlign: "center",
            }}
          >
            <Users size={38} style={{ color: "var(--accent)", opacity: 0.85 }} />
            <div style={{ fontSize: 17, fontWeight: 650 }}>把多个 Agent 的具体聊天拉进同一个群协作</div>
            <div style={{ fontSize: 13, color: "var(--ink-secondary)", maxWidth: 460, lineHeight: 1.65 }}>
              支持从 <strong>Codex</strong>、<strong>Antigravity</strong>、<strong>DeepSeek Harness</strong> 中挑选某个已有聊天（或新建会话），指定 1 个<strong>主 Agent</strong> 负责拆解任务与验收，其余作为<strong>子 Agent</strong> 并行分工读写代码。
            </div>
            <button
              className="btn btn-primary"
              style={{ height: 36, padding: "0 16px", fontSize: 13 }}
              onClick={() => setShowCreateModal(true)}
            >
              <MessageSquarePlus size={15} />
              新建第一个协作群聊
            </button>
          </div>
        ) : (
          <>
            {/* Group Header */}
            <div
              style={{
                padding: "10px 14px",
                borderBottom: "1px solid var(--border-hairline)",
                background: "var(--bg-panel)",
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                flexWrap: "wrap",
                gap: 8,
                minWidth: 0,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0, flex: "1 1 220px" }}>
                {isCompactLeft && (
                  <button
                    className="btn btn-ghost"
                    style={{ height: 28, padding: "0 7px", flexShrink: 0 }}
                    title="展开群聊列表"
                    onClick={() => setLeftDrawerOpen(true)}
                  >
                    <PanelLeftOpen size={14} />
                  </button>
                )}
                <div style={{ minWidth: 0, flex: 1 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 7, flexWrap: "wrap" }}>
                    <strong
                      style={{
                        fontSize: 15,
                        whiteSpace: "nowrap",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        maxWidth: "100%",
                      }}
                    >
                      {detail.group.name}
                    </strong>
                    <span
                      style={{
                        fontSize: 11,
                        padding: "2px 7px",
                        borderRadius: 99,
                        whiteSpace: "nowrap",
                        flexShrink: 0,
                        background:
                          detail.group.access_mode === "read_only"
                            ? "var(--bg-subtle)"
                            : detail.group.access_mode === "full_access"
                            ? "var(--status-err-bg)"
                            : "var(--status-ok-bg)",
                        color:
                          detail.group.access_mode === "read_only"
                            ? "var(--ink-secondary)"
                            : detail.group.access_mode === "full_access"
                            ? "var(--status-err)"
                            : "var(--status-ok)",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 4,
                      }}
                    >
                      {detail.group.access_mode === "read_only" ? (
                        <Shield size={11} />
                      ) : detail.group.access_mode === "full_access" ? (
                        <ShieldAlert size={11} />
                      ) : (
                        <Code2 size={11} />
                      )}
                      {detail.group.access_mode === "read_only"
                        ? "只读模式"
                        : detail.group.access_mode === "full_access"
                        ? "完全权限"
                        : "工作区读写"}
                    </span>
                    <span style={{ fontSize: 11.5, color: "var(--ink-muted)", whiteSpace: "nowrap", flexShrink: 0 }}>
                      最多 {detail.group.max_rounds} 轮分工
                    </span>
                  </div>
                  <div
                    style={{
                      fontSize: 11.5,
                      color: "var(--ink-muted)",
                      marginTop: 2,
                      display: "flex",
                      alignItems: "center",
                      gap: 5,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    }}
                    title={detail.group.workspace_dir}
                  >
                    <FolderOpen size={12} style={{ flexShrink: 0 }} />
                    <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
                      {detail.group.workspace_dir || "默认工作目录"}
                    </span>
                  </div>
                </div>
              </div>

              <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap", flexShrink: 0 }}>
                {/* Adjustable Font Size Control */}
                <div
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    border: "1px solid var(--border-hairline)",
                    borderRadius: 8,
                    background: "var(--bg-elevated)",
                    height: 30,
                    overflow: "hidden",
                  }}
                  title="调节群聊字体大小"
                >
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ height: 28, padding: "0 7px", fontSize: 11.5, border: "none", borderRadius: 0 }}
                    onClick={() => adjustFontSize(-1)}
                    disabled={chatFontSize <= 8}
                    title="缩小字体"
                  >
                    A-
                  </button>
                  <span
                    style={{
                      fontSize: 11,
                      color: "var(--ink-secondary)",
                      padding: "0 4px",
                      minWidth: 32,
                      textAlign: "center",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {chatFontSize}px
                  </span>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    style={{ height: 28, padding: "0 7px", fontSize: 11.5, border: "none", borderRadius: 0 }}
                    onClick={() => adjustFontSize(1)}
                    disabled={chatFontSize >= 22}
                    title="放大字体"
                  >
                    A+
                  </button>
                </div>

                {isRunning && (
                  <button
                    className="btn btn-danger"
                    style={{ height: 30, fontSize: 12, padding: "0 10px", whiteSpace: "nowrap" }}
                    onClick={handleCancel}
                  >
                    <Square size={12} />
                    停止协作
                  </button>
                )}
                {!isRunning && detail.members.length > 0 && (
                  <button
                    className="btn"
                    style={{ height: 30, fontSize: 12, padding: "0 10px", whiteSpace: "nowrap" }}
                    title="选一个 Agent 总结群聊内容到记忆库，并可同时切换其他 AI 当新领导"
                    onClick={() => {
                      const lead = detail.members.find((m) => m.role === "lead") || detail.members[0];
                      setHandoffMemberId(lead?.member_id || "");
                      setHandoffNewLeadId("");
                      setShowHandoffModal(true);
                    }}
                  >
                    <BookmarkPlus size={13} />
                    总结交接
                  </button>
                )}
                <button
                  className="btn"
                  style={{ height: 30, fontSize: 12, padding: "0 10px", whiteSpace: "nowrap" }}
                  onClick={() => {
                    const p = detail.group.policy;
                    setEditGroupName(detail.group.name);
                    setEditGroupWorkspace(detail.group.workspace_dir);
                    setEditGroupAccess(detail.group.access_mode);
                    setEditGroupRounds(detail.group.max_rounds);
                    setEditGroupAutoSave(detail.group.auto_save_memory);
                    setEditExtraWorkspaces((p?.extra_workspaces || []).join("\n"));
                    setEditAllowNetwork(Boolean(p?.allow_network));
                    setEditConfirmToolInstall(p?.confirm_tool_install !== false);
                    setEditTimeoutMinutes(Number(p?.agent_timeout_minutes || 240));
                    setShowGroupSettings(true);
                  }}
                >
                  <Settings2 size={13} />
                  群设置
                </button>
                <button
                  className="btn btn-ghost"
                  style={{ height: 30, padding: "0 8px" }}
                  title="导出本群聊天记录为 Markdown"
                  onClick={() => {
                    const mdLines = [
                      `# ${detail.group.name}`,
                      "",
                      `工作目录：\`${detail.group.workspace_dir}\``,
                      "",
                      "## 对话记录",
                      "",
                    ];
                    for (const msg of detail.messages) {
                      mdLines.push(`### ${msg.sender_name} (${msg.created_at.slice(0, 19).replace("T", " ")})`);
                      mdLines.push("");
                      mdLines.push(msg.content);
                      mdLines.push("");
                    }
                    const blob = new Blob([mdLines.join("\n")], { type: "text/markdown;charset=utf-8" });
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement("a");
                    a.href = url;
                    a.download = `${detail.group.name.replace(/[\\/:*?"<>|]/g, "_")}.md`;
                    a.click();
                    URL.revokeObjectURL(url);
                    flashToast("已导出 Markdown 聊天记录");
                  }}
                >
                  <Download size={14} />
                </button>
                {isCompactRight && (
                  <button
                    className="btn"
                    style={{ height: 30, fontSize: 12, padding: "0 10px", whiteSpace: "nowrap" }}
                    onClick={() => setRightDrawerOpen(true)}
                  >
                    <PanelRightOpen size={13} />
                    成员({detail.members.length})
                  </button>
                )}
                <button
                  className="btn btn-ghost"
                  style={{ height: 30, padding: "0 8px", color: "var(--status-err)" }}
                  title="删除该群聊"
                  onClick={async () => {
                    if (!window.confirm(`确定删除群聊「${detail.group.name}」及其聊天记录吗？`)) return;
                    await edcaApi.groupDelete(detail.group.group_id);
                    await loadGroups(false);
                    flashToast("已删除群聊");
                  }}
                >
                  <Trash2 size={14} />
                </button>
              </div>
            </div>

            {/* Slim Collapsible Persistent Goals Bar (Mode B) */}
            {(() => {
              const goals = detail.goals || [];
              const doneCount = goals.filter((g) => g.status === "done").length;
              const blockedCount = goals.filter((g) => g.status === "blocked").length;
              const currentGoal = goals.find((g) => g.status === "in_progress") || goals.find((g) => g.status === "todo");
              const pct = goals.length > 0 ? Math.round((doneCount / goals.length) * 100) : 0;
              if (goals.length === 0 && !goalsExpanded && workMode !== "goal") return null;
              return (
                <div
                  style={{
                    borderBottom: "1px solid var(--border-hairline)",
                    background: "linear-gradient(180deg, rgba(14, 20, 32, 0.96), rgba(10, 14, 23, 0.92))",
                    width: "100%",
                    boxSizing: "border-box",
                  }}
                >
                  <div
                    style={{
                      padding: "8px 16px",
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 10,
                      fontSize: 12,
                      minWidth: 0,
                    }}
                  >
                    <button
                      type="button"
                      onClick={() => setGoalsExpanded((v) => !v)}
                      style={{
                        border: "none",
                        background: "transparent",
                        color: "var(--ink-primary)",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 8,
                        cursor: "pointer",
                        padding: 0,
                        minWidth: 0,
                        flex: 1,
                        textAlign: "left",
                      }}
                    >
                      <span
                        className="mono"
                        style={{
                          padding: "2px 8px",
                          borderRadius: 999,
                          background: "var(--accent-soft)",
                          border: "1px solid rgba(94, 234, 212, 0.28)",
                          color: "var(--accent)",
                          fontWeight: 600,
                          fontSize: 11,
                          flexShrink: 0,
                        }}
                      >
                        长期目标 {doneCount}/{goals.length}
                      </span>
                      {goals.length > 0 && (
                        <span
                          style={{
                            width: 48,
                            height: 5,
                            borderRadius: 999,
                            background: "var(--bg-subtle)",
                            overflow: "hidden",
                            flexShrink: 0,
                            display: "inline-block",
                          }}
                        >
                          <span
                            style={{
                              display: "block",
                              height: "100%",
                              width: `${pct}%`,
                              background: "var(--accent)",
                              borderRadius: 999,
                              transition: "width 0.25s ease",
                            }}
                          />
                        </span>
                      )}
                      {blockedCount > 0 && (
                        <span style={{ color: "var(--status-warn)", fontSize: 11, flexShrink: 0 }}>
                          · {blockedCount} 项待拍板
                        </span>
                      )}
                      <span style={{ color: "var(--ink-secondary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", minWidth: 0 }}>
                        {currentGoal ? `当前：${currentGoal.title}` : goals.length > 0 ? "全部目标已完成" : "添加跨轮次持久化目标，支持定时自动接力"}
                      </span>
                    </button>
                    <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
                      {goals.some((g) => g.status === "todo" || g.status === "in_progress") && !detail.active_run && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          style={{ height: 26, padding: "0 10px", fontSize: 11.5 }}
                          onClick={async () => {
                            setWorkMode("goal");
                            await edcaApi.groupSendMessage(
                              detail.group.group_id,
                              "请按当前长期目标清单继续自动推进未完成项。",
                              undefined,
                              undefined,
                              { mode: "goal", max_steps: goalMaxSteps, budget_minutes: goalBudgetMins }
                            );
                            await loadDetail(detail.group.group_id);
                          }}
                        >
                          <Play size={11} /> 推进目标
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn-ghost"
                        style={{ height: 26, padding: "0 9px", fontSize: 11.5 }}
                        onClick={() => setGoalsExpanded((v) => !v)}
                      >
                        {goalsExpanded ? "收起清单" : "展开清单"}
                      </button>
                    </div>
                  </div>
                  {goalsExpanded && (
                    <div
                      style={{
                        padding: "10px 16px 12px",
                        borderTop: "1px solid var(--border-hairline)",
                        display: "flex",
                        flexDirection: "column",
                        gap: 10,
                        background: "rgba(7, 10, 17, 0.55)",
                      }}
                    >
                      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", minWidth: 0 }}>
                        <input
                          className="search-input"
                          style={{ flex: "2 1 200px", minWidth: 0, height: 32, fontSize: 12.5, padding: "0 11px" }}
                          placeholder="新增长期目标（如：补齐回归测试并修复边界问题）"
                          value={newGoalTitle}
                          onChange={(e) => setNewGoalTitle(e.target.value)}
                          onKeyDown={(e) => { if (e.key === "Enter") void handleAddGoal(); }}
                        />
                        <input
                          className="search-input"
                          style={{ flex: "1 1 150px", minWidth: 0, height: 32, fontSize: 12.5, padding: "0 11px" }}
                          placeholder="可选：验收标准"
                          value={newGoalAcceptance}
                          onChange={(e) => setNewGoalAcceptance(e.target.value)}
                          onKeyDown={(e) => { if (e.key === "Enter") void handleAddGoal(); }}
                        />
                        <button
                          type="button"
                          className="btn btn-primary"
                          style={{ height: 32, padding: "0 12px", fontSize: 12, flexShrink: 0 }}
                          disabled={addingGoal || !newGoalTitle.trim()}
                          onClick={() => void handleAddGoal()}
                        >
                          <Plus size={13} /> 添加
                        </button>
                      </div>
                      {goals.length > 0 && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 6, maxHeight: 200, overflowY: "auto" }}>
                          {goals.map((g, idx) => {
                            const gm = GOAL_STATUS_META[g.status] || GOAL_STATUS_META.todo;
                            return (
                              <div
                                key={g.goal_id}
                                style={{
                                  display: "flex",
                                  alignItems: "flex-start",
                                  justifyContent: "space-between",
                                  gap: 8,
                                  padding: "8px 11px",
                                  borderRadius: 10,
                                  background: "var(--bg-panel)",
                                  border: `1px solid ${g.status === "in_progress" ? "rgba(94, 234, 212, 0.3)" : g.status === "blocked" ? "rgba(251, 191, 36, 0.35)" : "var(--border-hairline)"}`,
                                }}
                              >
                                <div style={{ minWidth: 0, flex: 1 }}>
                                  <div style={{ display: "flex", alignItems: "center", gap: 7, flexWrap: "wrap" }}>
                                    <span className="mono" style={{ fontSize: 11, color: "var(--ink-muted)" }}>#{idx + 1}</span>
                                    <button
                                      type="button"
                                      onClick={() => void handleCycleGoalStatus(g)}
                                      title="点击切换状态（待办 → 进行中 → 已完成 → 待拍板）"
                                      style={{
                                        border: "none",
                                        borderRadius: 999,
                                        padding: "2px 8px",
                                        fontSize: 10.5,
                                        fontWeight: 600,
                                        color: gm.color,
                                        background: gm.bg,
                                        cursor: "pointer",
                                      }}
                                    >
                                      {gm.label}
                                    </button>
                                    <span
                                      style={{
                                        fontSize: 12.5,
                                        fontWeight: 500,
                                        textDecoration: g.status === "done" ? "line-through" : "none",
                                        color: g.status === "done" ? "var(--ink-muted)" : "var(--ink-primary)",
                                      }}
                                    >
                                      {g.title}
                                    </span>
                                  </div>
                                  {g.acceptance && (
                                    <div style={{ fontSize: 11, color: "var(--ink-muted)", marginTop: 3 }}>验收：{g.acceptance}</div>
                                  )}
                                  {g.progress_note && (
                                    <div style={{ fontSize: 11, color: "var(--ink-secondary)", marginTop: 3 }}>{g.progress_note.slice(0, 140)}</div>
                                  )}
                                </div>
                                <button
                                  type="button"
                                  className="btn btn-ghost"
                                  style={{ height: 24, padding: "0 6px", color: "var(--status-err)", flexShrink: 0 }}
                                  onClick={() => void handleDeleteGoal(g)}
                                  title="删除目标"
                                >
                                  <Trash2 size={12} />
                                </button>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })()}

            {/* Active run live banner with elapsed time, follow-ups & collapsible logs */}
            {detail.active_run && (
              <div
                style={{
                  background: "var(--status-warn-bg)",
                  borderBottom: "1px solid var(--border-hairline)",
                  color: "var(--status-warn)",
                  fontSize: 12,
                }}
              >
                <div
                  style={{
                    padding: "8px 14px",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                    flexWrap: "wrap",
                  }}
                >
                  <span>
                    第 {detail.active_run.round_index} 轮 · {PHASE_LABELS[detail.active_run.phase] || "协作执行中…"}
                    {detail.active_run.active_members.length > 0 &&
                      `（当前：${detail.active_run.active_members.join("、")}）`}
                    {typeof detail.active_run.elapsed_sec === "number" &&
                      ` · ${Math.floor(detail.active_run.elapsed_sec / 60)}m${String(detail.active_run.elapsed_sec % 60).padStart(2, "0")}s`}
                    {(detail.active_run.followup_count || 0) > 0 &&
                      ` · 已追加 ${detail.active_run.followup_count} 条`}
                  </span>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      style={{ height: 22, padding: "0 7px", fontSize: 11, color: "var(--status-warn)" }}
                      onClick={() => setShowRunLogs((v) => !v)}
                    >
                      {showRunLogs ? "收起日志" : `执行日志 (${detail.active_run.logs?.length || 0})`}
                    </button>
                  </div>
                </div>
                {showRunLogs && (detail.active_run.logs?.length || 0) > 0 && (
                  <div
                    style={{
                      padding: "6px 14px 10px",
                      borderTop: "1px dashed rgba(251, 191, 36, 0.25)",
                      maxHeight: 130,
                      overflowY: "auto",
                      fontFamily: "var(--font-mono)",
                      fontSize: 11,
                      color: "var(--ink-secondary)",
                      display: "flex",
                      flexDirection: "column",
                      gap: 2,
                    }}
                  >
                    {detail.active_run.logs!.map((lg, idx) => (
                      <div key={idx}>
                        <span style={{ color: "var(--ink-muted)" }}>[{lg.time}]</span> {lg.text}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}

            {/* Message Feed */}
            <div
              style={{
                flex: 1,
                overflowY: "auto",
                padding: "16px 18px",
                display: "flex",
                flexDirection: "column",
                gap: 14,
              }}
            >
              {detail.messages.length === 0 ? (
                <div
                  style={{
                    margin: "auto",
                    maxWidth: 480,
                    textAlign: "center",
                    color: "var(--ink-secondary)",
                    fontSize: 13,
                    lineHeight: 1.7,
                  }}
                >
                  {detail.members.length === 0 ? (
                    <>
                      群里还没有成员。先点击右侧的 <strong>「拉入 Agent 聊天」</strong>，从 Codex、Antigravity 或 DeepSeek Harness 里挑选已有聊天加入群聊。
                    </>
                  ) : (
                    <>
                      已拉入 <strong>{detail.members.length}</strong> 个 Agent 聊天。在下方输入你的需求，<strong>主 Agent</strong> 会自动结合 EDCA 记忆拆解子任务并分配给子 Agent 协同完成。
                    </>
                  )}
                </div>
              ) : (
                detail.messages.map((m) => {
                  if (m.sender_type === "system") {
                    return (
                      <div
                        key={m.message_id}
                        style={{
                          alignSelf: "center",
                          fontSize: 12,
                          color: "var(--ink-muted)",
                          background: "var(--bg-subtle)",
                          padding: "4px 12px",
                          borderRadius: 99,
                        }}
                      >
                        <RichMessageContent
                          content={m.content}
                          onOpenPath={async (path, reveal) => {
                            try {
                              await edcaApi.fsOpen(path, reveal);
                            } catch (e: any) {
                              setErrorMsg(e?.message || `无法打开路径：${path}`);
                            }
                          }}
                          onCopy={(txt, label) => {
                            navigator.clipboard?.writeText(txt).catch(() => {});
                            flashToast(label);
                          }}
                        />
                      </div>
                    );
                  }
                  const isUser = m.sender_type === "user";
                  const isLead = m.role_badge === "主 Agent";
                  const agentMeta = AGENT_LABELS[m.agent_type];
                  const saved = Boolean(savedMsgIds[m.message_id]);

                  return (
                    <div
                      key={m.message_id}
                      style={{
                        alignSelf: isUser ? "flex-end" : "flex-start",
                        maxWidth: isUser ? "76%" : "88%",
                        display: "flex",
                        flexDirection: "column",
                        gap: 5,
                      }}
                    >
                      <div
                        style={{
                          display: "flex",
                          alignItems: "center",
                          gap: 6,
                          justifyContent: isUser ? "flex-end" : "flex-start",
                          fontSize: 12,
                          flexWrap: "wrap",
                        }}
                      >
                        <strong style={{ color: "var(--ink-primary)" }}>{m.sender_name}</strong>
                        {m.role_badge && (
                          <span
                            style={{
                              fontSize: 10.5,
                              padding: "1px 6px",
                              borderRadius: 99,
                              background: isLead ? "rgba(251, 191, 36, 0.16)" : "var(--bg-subtle)",
                              color: isLead ? "var(--status-warn)" : "var(--ink-secondary)",
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 3,
                            }}
                          >
                            {isLead && <Crown size={10} />}
                            {m.role_badge}
                          </span>
                        )}
                        {agentMeta && (
                          <span
                            style={{
                              fontSize: 10.5,
                              padding: "1px 6px",
                              borderRadius: 4,
                              border: `1px solid ${agentMeta.color}44`,
                              color: agentMeta.color,
                            }}
                          >
                            {agentMeta.name}
                          </span>
                        )}
                        {m.meta?.task_title && (
                          <span style={{ fontSize: 11, color: "var(--accent)" }}>任务：{m.meta.task_title}</span>
                        )}
                        {m.meta?.session_id && (
                          <span style={{ fontSize: 10.5, fontFamily: "var(--font-mono)", color: "var(--ink-muted)" }}>
                            #{String(m.meta.session_id).slice(0, 8)}
                          </span>
                        )}
                        <span style={{ fontSize: 11, color: "var(--ink-muted)" }}>{m.created_at.slice(11, 19)}</span>
                      </div>

                      <div
                        style={{
                          padding: "10px 13px",
                          borderRadius: "var(--radius-md)",
                          background: isUser ? "var(--accent-soft)" : "var(--bg-panel)",
                          border: `1px solid ${isUser ? "var(--accent)" : isLead ? "rgba(251, 191, 36, 0.3)" : "var(--border-hairline)"}`,
                          whiteSpace: "pre-wrap",
                          wordBreak: "break-word",
                          fontSize: chatFontSize,
                          lineHeight: 1.65,
                        }}
                      >
                        <RichMessageContent
                          content={m.content}
                          onOpenPath={async (path, reveal) => {
                            try {
                              await edcaApi.fsOpen(path, reveal);
                            } catch (e: any) {
                              setErrorMsg(e?.message || `无法打开路径：${path}`);
                            }
                          }}
                          onCopy={(txt, label) => {
                            navigator.clipboard?.writeText(txt).catch(() => {});
                            flashToast(label);
                          }}
                        />
                        {Array.isArray(m.meta?.attachments) && m.meta.attachments.length > 0 && (
                          <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 10 }}>
                            {(m.meta.attachments as GroupAttachment[]).map((att) => (
                              <GroupAttachmentChip
                                key={att.id || att.path || att.name}
                                groupId={detail.group.group_id}
                                att={att}
                                onCopyPath={(p) => {
                                  navigator.clipboard?.writeText(p).catch(() => {});
                                  flashToast("已复制附件本地路径");
                                }}
                              />
                            ))}
                          </div>
                        )}
                      </div>

                      {!isUser && (
                        <div style={{ display: "flex", alignItems: "center", gap: 10, paddingLeft: 2 }}>
                          {m.meta?.dispatched_count > 0 && (
                            <span style={{ fontSize: 11.5, color: "var(--accent)" }}>
                              已自动派发 {m.meta.dispatched_count} 项子任务 → 见右侧「分工任务板」
                            </span>
                          )}
                          <button
                            className="btn btn-ghost"
                            style={{ height: 22, padding: "0 6px", fontSize: 11, color: "var(--ink-muted)" }}
                            onClick={() => {
                              navigator.clipboard?.writeText(m.content).catch(() => {});
                              flashToast("已复制该条回复");
                            }}
                          >
                            <Copy size={11} />
                            复制
                          </button>
                          <button
                            className="btn btn-ghost"
                            style={{ height: 22, padding: "0 6px", fontSize: 11, color: saved ? "var(--status-ok)" : "var(--ink-muted)" }}
                            disabled={saved}
                            onClick={async () => {
                              await edcaApi.groupSaveMessageMemory(detail.group.group_id, m.message_id);
                              setSavedMsgIds((prev) => ({ ...prev, [m.message_id]: true }));
                              flashToast("已将该条群聊结论存入 EDCA 长期记忆");
                            }}
                          >
                            {saved ? <Check size={11} /> : <BookmarkPlus size={11} />}
                            {saved ? "已存记忆" : "存入 EDCA 记忆"}
                          </button>
                          {m.meta?.is_verdict && (
                            <button
                              className="btn btn-ghost"
                              style={{ height: 22, padding: "0 7px", fontSize: 11, color: "var(--accent)" }}
                              onClick={() => void handleExtractGoalsFromVerdict(m.content)}
                            >
                              <Plus size={11} />
                              提取为长期目标清单
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })
              )}
              <div ref={messagesEndRef} />
            </div>

            {/* Bottom Composer (Antigravity-inspired unified card) */}
            <div
              style={{
                padding: "8px 16px 14px",
                background: "var(--bg-app)",
              }}
            >
              {/* 3-Mode Workbench Switcher (A: Dev | C: Council | B: Long-Running Goal) */}
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 8,
                  flexWrap: "wrap",
                  marginBottom: 8,
                }}
              >
                <div className="tab-group" style={{ display: "inline-flex" }}>
                  {(
                    [
                      ["dev", "研发分工"],
                      ["council", "参谋讨论"],
                      ["goal", "持久推进"],
                    ] as const
                  ).map(([mk, label]) => (
                    <button
                      key={mk}
                      type="button"
                      className={`tab-btn ${workMode === mk ? "active" : ""}`}
                      style={{ height: 28, padding: "0 11px", fontSize: 12 }}
                      onClick={() => {
                        setWorkMode(mk);
                        setGoalsExpanded(mk === "goal");
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                {workMode === "council" && (
                  <div style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                    <span>只读讨论：</span>
                    <button
                      type="button"
                      className={`btn ${councilRounds === 1 ? "btn-primary" : "btn-ghost"}`}
                      style={{ height: 24, padding: "0 8px", fontSize: 11 }}
                      onClick={() => setCouncilRounds(1)}
                    >
                      1轮速评
                    </button>
                    <button
                      type="button"
                      className={`btn ${councilRounds === 2 ? "btn-primary" : "btn-ghost"}`}
                      style={{ height: 24, padding: "0 8px", fontSize: 11 }}
                      onClick={() => setCouncilRounds(2)}
                    >
                      2轮深辩（盲评+互评+主裁）
                    </button>
                  </div>
                )}

                {workMode === "goal" && (
                  <div style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                    <span>单次最多</span>
                    {[3, 5, 8].map((n) => (
                      <button
                        key={n}
                        type="button"
                        className={`btn ${goalMaxSteps === n ? "btn-primary" : "btn-ghost"}`}
                        style={{ height: 24, padding: "0 8px", fontSize: 11 }}
                        onClick={() => setGoalMaxSteps(n)}
                      >
                        {n}步
                      </button>
                    ))}
                    <span style={{ color: "var(--accent)" }}>· 上下文 ≥60% 自动压缩</span>
                  </div>
                )}
              </div>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                style={{ display: "none" }}
                onChange={(e) => {
                  const files = Array.from(e.target.files || []);
                  e.target.value = "";
                  if (files.length > 0) void uploadFilesToGroup(files);
                }}
              />
              <div
                style={{
                  borderRadius: 16,
                  border: `1px solid ${dragActive ? "var(--accent)" : "var(--border-strong)"}`,
                  background: "var(--bg-panel)",
                  boxShadow: "0 4px 20px rgba(0, 0, 0, 0.22)",
                  display: "flex",
                  flexDirection: "column",
                  overflow: "visible",
                  transition: "border-color 0.16s ease, box-shadow 0.16s ease",
                }}
              >
                {/* Top Attachment Tray inside card (Antigravity thumbnail style) */}
                {pendingAttachments.length > 0 && (
                  <div
                    style={{
                      display: "flex",
                      flexWrap: "wrap",
                      gap: 10,
                      padding: "12px 14px 4px",
                      borderBottom: "1px solid var(--border-hairline)",
                    }}
                  >
                    {pendingAttachments.map((att) =>
                      att.previewUrl ? (
                        <div
                          key={att.id}
                          style={{
                            position: "relative",
                            width: 56,
                            height: 56,
                            borderRadius: 10,
                            overflow: "visible",
                            flexShrink: 0,
                          }}
                          title={`${att.name}\n${att.path}`}
                        >
                          <img
                            src={att.previewUrl}
                            alt={att.name}
                            style={{
                              width: 56,
                              height: 56,
                              objectFit: "cover",
                              borderRadius: 10,
                              border: "1px solid var(--border-strong)",
                              display: "block",
                            }}
                          />
                          <button
                            type="button"
                            onClick={() => removePendingAttachment(att.id)}
                            title="移除图片"
                            style={{
                              position: "absolute",
                              top: -6,
                              right: -6,
                              width: 20,
                              height: 20,
                              borderRadius: "50%",
                              border: "1px solid var(--border-strong)",
                              background: "var(--bg-elevated)",
                              color: "var(--ink-primary)",
                              display: "inline-flex",
                              alignItems: "center",
                              justifyContent: "center",
                              cursor: "pointer",
                              padding: 0,
                              boxShadow: "0 2px 6px rgba(0, 0, 0, 0.35)",
                            }}
                          >
                            <X size={11} />
                          </button>
                        </div>
                      ) : (
                        <div
                          key={att.id}
                          style={{
                            position: "relative",
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 7,
                            padding: "6px 10px",
                            borderRadius: 10,
                            border: "1px solid var(--border-strong)",
                            background: "var(--bg-elevated)",
                            fontSize: 12,
                            maxWidth: 220,
                            height: 44,
                          }}
                          title={`${att.name}\n${att.path}`}
                        >
                          <FileText size={15} style={{ color: "var(--accent)", flexShrink: 0 }} />
                          <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
                            <span
                              style={{
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                                color: "var(--ink-primary)",
                                fontWeight: 500,
                              }}
                            >
                              {att.name}
                            </span>
                            <span style={{ fontSize: 10.5, color: "var(--ink-muted)" }}>{formatBytes(att.size)}</span>
                          </div>
                          <button
                            type="button"
                            onClick={() => removePendingAttachment(att.id)}
                            title="移除文件"
                            style={{
                              position: "absolute",
                              top: -6,
                              right: -6,
                              width: 20,
                              height: 20,
                              borderRadius: "50%",
                              border: "1px solid var(--border-strong)",
                              background: "var(--bg-elevated)",
                              color: "var(--ink-primary)",
                              display: "inline-flex",
                              alignItems: "center",
                              justifyContent: "center",
                              cursor: "pointer",
                              padding: 0,
                              boxShadow: "0 2px 6px rgba(0, 0, 0, 0.35)",
                            }}
                          >
                            <X size={11} />
                          </button>
                        </div>
                      )
                    )}
                  </div>
                )}

                {/* Borderless Textarea */}
                <textarea
                  className="edca-composer-textarea"
                  rows={2}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  onPaste={(e) => {
                    const items = Array.from(e.clipboardData?.items || []);
                    const files: File[] = [];
                    for (const item of items) {
                      if (item.kind === "file") {
                        const f = item.getAsFile();
                        if (f) files.push(f);
                      }
                    }
                    if (files.length > 0) {
                      void uploadFilesToGroup(files);
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                      e.preventDefault();
                      void handleSend();
                    }
                  }}
                  placeholder={
                    uploadingFiles
                      ? "正在添加附件…"
                      : targetMemberId
                      ? "向选中的 Agent 提问或分配任务，支持拖入/粘贴图片与文件…"
                      : "描述任务目标或提出问题，支持拖入/粘贴图片与文件…"
                  }
                  style={{
                    width: "100%",
                    resize: "none",
                    minHeight: 58,
                    maxHeight: 160,
                    padding: "12px 14px 6px",
                    border: "none",
                    outline: "none",
                    background: "transparent",
                    color: "var(--ink-primary)",
                    fontSize: chatFontSize,
                    lineHeight: 1.55,
                  }}
                />

                {/* Bottom Action Toolbar inside card */}
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 8,
                    padding: "6px 12px 10px",
                    flexWrap: "wrap",
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap", minWidth: 0 }}>
                    <button
                      type="button"
                      disabled={uploadingFiles || !detail}
                      onClick={() => fileInputRef.current?.click()}
                      title="添加图片或文件（也可直接拖入群聊区域或 Ctrl+V 粘贴截图）"
                      style={{
                        width: 30,
                        height: 30,
                        borderRadius: "50%",
                        border: "1px solid var(--border-strong)",
                        background: "var(--bg-elevated)",
                        color: "var(--ink-primary)",
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        cursor: uploadingFiles ? "not-allowed" : "pointer",
                        flexShrink: 0,
                        padding: 0,
                      }}
                    >
                      <Plus size={16} />
                    </button>

                    {/* DeepSeek Harness-style permission dropdown pill */}
                    <div style={{ position: "relative" }}>
                      <button
                        type="button"
                        onClick={() => setShowPermMenu((v) => !v)}
                        style={{
                          height: 28,
                          padding: "0 10px",
                          borderRadius: 999,
                          fontSize: 12,
                          fontWeight: 500,
                          border: `1px solid ${
                            detail.group.access_mode === "full_access" ? "rgba(251, 113, 133, 0.45)" : "var(--border-hairline)"
                          }`,
                          background:
                            detail.group.access_mode === "full_access" ? "var(--status-err-bg)" : "var(--bg-elevated)",
                          color:
                            detail.group.access_mode === "full_access" ? "var(--status-err)" : "var(--ink-primary)",
                          display: "inline-flex",
                          alignItems: "center",
                          gap: 5,
                          cursor: "pointer",
                          whiteSpace: "nowrap",
                        }}
                        title="切换本群 Agent 执行权限"
                      >
                        {detail.group.access_mode === "full_access" ? (
                          <ShieldAlert size={13} />
                        ) : (
                          <Shield size={13} />
                        )}
                        <span>
                          {detail.group.access_mode === "read_only"
                            ? "只读模式"
                            : detail.group.access_mode === "full_access"
                            ? "完全权限"
                            : "工作区读写"}
                        </span>
                        <span style={{ fontSize: 10, opacity: 0.7 }}>⌄</span>
                      </button>
                      {showPermMenu && (
                        <div
                          style={{
                            position: "absolute",
                            bottom: 34,
                            left: 0,
                            minWidth: 200,
                            background: "var(--bg-panel)",
                            border: "1px solid var(--border-strong)",
                            borderRadius: 12,
                            boxShadow: "0 10px 28px rgba(0, 0, 0, 0.45)",
                            padding: 5,
                            zIndex: 50,
                            display: "flex",
                            flexDirection: "column",
                            gap: 2,
                          }}
                        >
                          {[
                            { id: "read_only" as const, label: "只读模式", desc: "仅讨论与查看代码" },
                            { id: "workspace_write" as const, label: "工作区读写", desc: "可修改已授权目录" },
                            { id: "full_access" as const, label: "完全权限", desc: "需用户授权确认" },
                          ].map((opt) => (
                            <button
                              key={opt.id}
                              type="button"
                              onClick={() => void applyAccessMode(opt.id)}
                              style={{
                                border: "none",
                                borderRadius: 8,
                                padding: "7px 10px",
                                textAlign: "left",
                                cursor: "pointer",
                                background:
                                  detail.group.access_mode === opt.id ? "var(--bg-selected)" : "transparent",
                                color:
                                  opt.id === "full_access" ? "var(--status-err)" : "var(--ink-primary)",
                                display: "flex",
                                flexDirection: "column",
                                gap: 1,
                              }}
                            >
                              <span style={{ fontSize: 12.5, fontWeight: 600 }}>{opt.label}</span>
                              <span style={{ fontSize: 10.5, color: "var(--ink-muted)" }}>{opt.desc}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>

                    <button
                      type="button"
                      onClick={() => setTargetMemberId("")}
                      style={{
                        height: 28,
                        padding: "0 11px",
                        borderRadius: 999,
                        fontSize: 12,
                        fontWeight: targetMemberId === "" ? 600 : 400,
                        border: `1px solid ${targetMemberId === "" ? "var(--accent)" : "var(--border-hairline)"}`,
                        background: targetMemberId === "" ? "var(--bg-selected)" : "var(--bg-elevated)",
                        color: targetMemberId === "" ? "var(--accent)" : "var(--ink-secondary)",
                        cursor: "pointer",
                        whiteSpace: "nowrap",
                      }}
                    >
                      全群协作
                    </button>
                    {detail.members.map((m) => (
                      <button
                        type="button"
                        key={m.member_id}
                        onClick={() => setTargetMemberId(m.member_id)}
                        style={{
                          height: 28,
                          padding: "0 11px",
                          borderRadius: 999,
                          fontSize: 12,
                          fontWeight: targetMemberId === m.member_id ? 600 : 400,
                          border: `1px solid ${targetMemberId === m.member_id ? "var(--accent)" : "var(--border-hairline)"}`,
                          background: targetMemberId === m.member_id ? "var(--bg-selected)" : "var(--bg-elevated)",
                          color: targetMemberId === m.member_id ? "var(--accent)" : "var(--ink-secondary)",
                          cursor: "pointer",
                          whiteSpace: "nowrap",
                        }}
                      >
                        @{m.display_name}
                      </button>
                    ))}
                  </div>

                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexShrink: 0 }}>
                    {!isRunning && (
                      <span style={{ fontSize: 11, color: "var(--ink-muted)", whiteSpace: "nowrap" }}>
                        Ctrl+Enter
                      </span>
                    )}
                    <button
                      type="button"
                      disabled={
                        (!draft.trim() && pendingAttachments.length === 0) ||
                        sending ||
                        uploadingFiles ||
                        detail.members.length === 0
                      }
                      onClick={() => void handleSend()}
                      title={isRunning ? "发送" : "发送（Ctrl+Enter）"}
                      style={{
                        width: 32,
                        height: 32,
                        borderRadius: "50%",
                        border: "none",
                        background:
                          (draft.trim() || pendingAttachments.length > 0) &&
                          !sending &&
                          !uploadingFiles &&
                          detail.members.length > 0
                            ? "var(--accent)"
                            : "var(--bg-elevated)",
                        color:
                          (draft.trim() || pendingAttachments.length > 0) &&
                          !sending &&
                          !uploadingFiles &&
                          detail.members.length > 0
                            ? "var(--accent-ink)"
                            : "var(--ink-muted)",
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        cursor:
                          (!draft.trim() && pendingAttachments.length === 0) ||
                          sending ||
                          uploadingFiles ||
                          detail.members.length === 0
                            ? "not-allowed"
                            : "pointer",
                        padding: 0,
                        flexShrink: 0,
                      }}
                    >
                      <ArrowUp size={17} strokeWidth={2.5} />
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </>
        )}
      </main>

      {/* RIGHT COLUMN: Members & Dispatched Tasks */}
      {detail && (!isCompactRight || rightDrawerOpen) && (
        <aside
          style={{
            width: isCompactRight ? "min(330px, 88vw)" : 310,
            flexShrink: 0,
            borderLeft: "1px solid var(--border-hairline)",
            background: "var(--bg-panel)",
            display: "flex",
            flexDirection: "column",
            minHeight: 0,
            ...(isCompactRight
              ? {
                  position: "absolute" as const,
                  top: 0,
                  right: 0,
                  bottom: 0,
                  zIndex: 40,
                  boxShadow: "-8px 0 28px rgba(0, 0, 0, 0.45)",
                }
              : {}),
          }}
        >
          <div style={{ padding: "10px 12px", borderBottom: "1px solid var(--border-hairline)", display: "flex", alignItems: "center", gap: 6 }}>
            <div className="tab-group" style={{ flex: 1, display: "grid", gridTemplateColumns: "1fr 1fr 1fr" }}>
              <button
                className={`tab-btn ${rightTab === "members" ? "active" : ""}`}
                onClick={() => setRightTab("members")}
              >
                成员({detail.members.length})
              </button>
              <button
                className={`tab-btn ${rightTab === "tasks" ? "active" : ""}`}
                onClick={() => setRightTab("tasks")}
              >
                分工({detail.tasks.length})
              </button>
              <button
                className={`tab-btn ${rightTab === "schedules" ? "active" : ""}`}
                onClick={() => setRightTab("schedules")}
              >
                定时({(detail.schedules || []).length})
              </button>
            </div>
            {isCompactRight && (
              <button
                className="btn btn-ghost"
                style={{ height: 30, width: 30, padding: 0, flexShrink: 0 }}
                onClick={() => setRightDrawerOpen(false)}
                title="收起右侧栏"
              >
                <X size={15} />
              </button>
            )}
          </div>

          {rightTab === "members" ? (
            <div style={{ flex: 1, overflowY: "auto", padding: 12, display: "flex", flexDirection: "column", gap: 10 }}>
              <button
                className="btn btn-primary"
                style={{ width: "100%", height: 34, fontSize: 12.5 }}
                onClick={openAddMemberModal}
              >
                <UserPlus size={14} />
                拉入 Agent 聊天（选已有会话）
              </button>

              {detail.members.length === 0 ? (
                <div style={{ fontSize: 12.5, color: "var(--ink-muted)", lineHeight: 1.6, padding: "6px 2px" }}>
                  点击上方按钮，分别拉入 Codex、Antigravity 或 DeepSeek Harness 的特定聊天，并指定 1 个主 Agent。
                </div>
              ) : (
                detail.members.map((m) => {
                  const isLead = m.role === "lead";
                  const ameta = AGENT_LABELS[m.agent_type] || { name: m.agent_type, color: "var(--accent)" };
                  return (
                    <div
                      key={m.member_id}
                      style={{
                        padding: "10px 11px",
                        borderRadius: "var(--radius-md)",
                        background: "var(--bg-elevated)",
                        border: `1px solid ${isLead ? "rgba(251, 191, 36, 0.45)" : "var(--border-hairline)"}`,
                        display: "flex",
                        flexDirection: "column",
                        gap: 6,
                      }}
                    >
                      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                        <div style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                          {isLead && <Crown size={13} style={{ color: "var(--status-warn)", flexShrink: 0 }} />}
                          <strong
                            style={{
                              fontSize: 13,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {m.display_name}
                          </strong>
                        </div>
                        <span
                          style={{
                            fontSize: 10.5,
                            padding: "1px 6px",
                            borderRadius: 4,
                            color: ameta.color,
                            border: `1px solid ${ameta.color}44`,
                            flexShrink: 0,
                          }}
                        >
                          {ameta.name}
                        </span>
                      </div>

                      <div style={{ fontSize: 11.5, color: "var(--ink-secondary)", lineHeight: 1.5 }}>
                        {m.specialty || (isLead ? "主 Agent：任务拆解、分工协调与验收" : "子 Agent：执行主 Agent 派发的任务")}
                      </div>

                      <div
                        style={{
                          fontSize: 11,
                          color: "var(--ink-muted)",
                          background: "var(--bg-app)",
                          padding: "5px 8px",
                          borderRadius: "var(--radius-sm)",
                          fontFamily: "var(--font-mono)",
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                        title={m.session_id ? `${m.session_title || ""} (${m.session_id})` : "尚未绑定会话，首次发言将自动创建并绑定"}
                      >
                        {m.session_id
                          ? `会话：${m.session_title ? m.session_title.slice(0, 18) + " · " : ""}${m.session_id.slice(0, 10)}`
                          : "会话：新建（首次发言自动绑定）"}
                        {m.model_override ? ` · 模型：${m.model_override}` : ""}
                      </div>

                      {/* Context length meter */}
                      {m.context_stats && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                          <div
                            style={{
                              display: "flex",
                              justifyContent: "space-between",
                              fontSize: 10.5,
                              color: "var(--ink-muted)",
                            }}
                          >
                            <span>
                              上下文：约 {(m.context_stats.est_tokens / 1000).toFixed(1)}K / 128K tok
                              {m.context_stats.has_digest ? "（含摘要）" : ""}
                            </span>
                            <span
                              style={{
                                color:
                                  m.context_stats.percent >= 70
                                    ? "var(--status-err)"
                                    : m.context_stats.percent >= 40
                                    ? "var(--status-warn)"
                                    : "var(--accent)",
                                fontWeight: 600,
                              }}
                            >
                              {m.context_stats.percent}%
                            </span>
                          </div>
                          <div
                            style={{
                              height: 4,
                              borderRadius: 99,
                              background: "var(--bg-app)",
                              overflow: "hidden",
                            }}
                          >
                            <div
                              style={{
                                height: "100%",
                                width: `${Math.max(2, Math.min(100, m.context_stats.percent))}%`,
                                background:
                                  m.context_stats.percent >= 70
                                    ? "var(--status-err)"
                                    : m.context_stats.percent >= 40
                                    ? "var(--status-warn)"
                                    : "var(--accent)",
                              }}
                            />
                          </div>
                        </div>
                      )}

                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 2 }}>
                        <button
                          className="btn"
                          style={{ height: 24, fontSize: 11, padding: "0 8px" }}
                          disabled={busyMemberAction === `${m.member_id}:compact`}
                          title="将历史对话压缩为交接摘要，存入 EDCA 记忆并切换新会话继续"
                          onClick={async () => {
                            setBusyMemberAction(`${m.member_id}:compact`);
                            try {
                              await edcaApi.groupCompactMember(detail.group.group_id, m.member_id);
                              await loadDetail(detail.group.group_id);
                              flashToast(`已压缩「${m.display_name}」的上下文`);
                            } catch (e: any) {
                              setErrorMsg(e?.message || "压缩上下文失败");
                            } finally {
                              setBusyMemberAction("");
                            }
                          }}
                        >
                          <Minimize2 size={11} />
                          压缩上下文
                        </button>
                        <button
                          className="btn"
                          style={{ height: 24, fontSize: 11, padding: "0 8px" }}
                          disabled={busyMemberAction === `${m.member_id}:reset`}
                          title="保留相同的模型、角色和分工设置，替换为一个全新的对话会话"
                          onClick={async () => {
                            if (!window.confirm(`确定将「${m.display_name}」替换为同规格的新对话吗？（会保留角色、模型与分工）`))
                              return;
                            setBusyMemberAction(`${m.member_id}:reset`);
                            try {
                              await edcaApi.groupResetMemberSession(detail.group.group_id, m.member_id);
                              await loadDetail(detail.group.group_id);
                              flashToast(`已将「${m.display_name}」换为同规格新对话`);
                            } catch (e: any) {
                              setErrorMsg(e?.message || "更换新对话失败");
                            } finally {
                              setBusyMemberAction("");
                            }
                          }}
                        >
                          <RotateCcw size={11} />
                          换新对话
                        </button>
                        {!isLead && (
                          <button
                            className="btn"
                            style={{ height: 24, fontSize: 11, padding: "0 8px" }}
                            onClick={async () => {
                              await edcaApi.groupUpdateMember(detail.group.group_id, m.member_id, { role: "lead" });
                              await loadDetail(detail.group.group_id);
                              flashToast(`已将「${m.display_name}」设为主 Agent`);
                            }}
                          >
                            <Crown size={11} />
                            设为主 Agent
                          </button>
                        )}
                        <button
                          className="btn"
                          style={{ height: 24, fontSize: 11, padding: "0 8px" }}
                          onClick={() => openEditMemberModal(m)}
                        >
                          编辑 / 换会话
                        </button>
                        <button
                          className="btn btn-ghost"
                          style={{ height: 24, fontSize: 11, padding: "0 6px", color: "var(--status-err)" }}
                          onClick={async () => {
                            await edcaApi.groupRemoveMember(detail.group.group_id, m.member_id);
                            await loadDetail(detail.group.group_id);
                            await loadGroups(true);
                          }}
                        >
                          移除
                        </button>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          ) : rightTab === "tasks" ? (
            <div style={{ flex: 1, overflowY: "auto", padding: 12, display: "flex", flexDirection: "column", gap: 8 }}>
              {detail.tasks.length === 0 ? (
                <div style={{ fontSize: 12.5, color: "var(--ink-muted)", lineHeight: 1.6 }}>
                  暂无派发记录。当主 Agent 拆解任务分配给子 Agent 时，任务进度和产出摘要会实时显示在这里。
                </div>
              ) : (
                detail.tasks.map((t) => {
                  const st = TASK_STATUS_META[t.status] || TASK_STATUS_META.pending;
                  const expanded = expandedTaskId === t.task_id;
                  return (
                    <div
                      key={t.task_id}
                      onClick={() => setExpandedTaskId(expanded ? null : t.task_id)}
                      style={{
                        padding: "9px 11px",
                        borderRadius: "var(--radius-md)",
                        background: "var(--bg-elevated)",
                        border: "1px solid var(--border-hairline)",
                        cursor: "pointer",
                        display: "flex",
                        flexDirection: "column",
                        gap: 5,
                      }}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
                        <strong style={{ fontSize: 12.5 }}>{t.title}</strong>
                        <span
                          style={{
                            fontSize: 10.5,
                            padding: "1px 6px",
                            borderRadius: 99,
                            color: st.color,
                            background: st.bg,
                            flexShrink: 0,
                          }}
                        >
                          {st.label}
                        </span>
                      </div>
                      <div style={{ fontSize: 11.5, color: "var(--ink-muted)" }}>
                        负责人：{t.assignee_name} · 第 {t.round_index} 轮
                      </div>
                      {expanded && (
                        <div
                          style={{
                            marginTop: 4,
                            paddingTop: 6,
                            borderTop: "1px solid var(--border-hairline)",
                            fontSize: 12,
                            color: "var(--ink-secondary)",
                            whiteSpace: "pre-wrap",
                            wordBreak: "break-word",
                          }}
                        >
                          <div style={{ fontWeight: 600, marginBottom: 3 }}>指令：</div>
                          {t.instruction}
                          {t.result_text && (
                            <>
                              <div style={{ fontWeight: 600, marginTop: 8, marginBottom: 3, color: "var(--status-ok)" }}>汇报结果：</div>
                              {t.result_text.slice(0, 600)}
                            </>
                          )}
                          {t.error_text && (
                            <div style={{ marginTop: 6, color: "var(--status-err)" }}>错误：{t.error_text}</div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>
          ) : (
            <div style={{ flex: 1, overflowY: "auto", padding: 12, display: "flex", flexDirection: "column", gap: 10 }}>
              <button
                className="btn btn-primary"
                style={{ width: "100%", height: 34, fontSize: 12.5 }}
                onClick={openNewScheduleModal}
              >
                <Clock size={14} />
                新建定时任务
              </button>

              {(detail.schedules || []).length === 0 ? (
                <div style={{ fontSize: 12.5, color: "var(--ink-muted)", lineHeight: 1.65, padding: "6px 2px" }}>
                  还没有定时任务。你可以设置每天固定时间（如 09:00）或每隔几小时，让群里的 Agent 自动执行巡检、总结或整理任务。
                </div>
              ) : (
                (detail.schedules || []).map((s) => {
                  const targetMember = detail.members.find((m) => m.member_id === s.target_member_id);
                  const freqLabel =
                    s.schedule_type === "daily"
                      ? `每天 ${s.daily_time}`
                      : s.interval_minutes % 60 === 0
                      ? `每 ${s.interval_minutes / 60} 小时`
                      : `每 ${s.interval_minutes} 分钟`;
                  return (
                    <div
                      key={s.schedule_id}
                      style={{
                        padding: "10px 12px",
                        borderRadius: "var(--radius-md)",
                        background: "var(--bg-elevated)",
                        border: `1px solid ${s.enabled ? "rgba(94, 234, 212, 0.28)" : "var(--border-hairline)"}`,
                        opacity: s.enabled ? 1 : 0.72,
                        display: "flex",
                        flexDirection: "column",
                        gap: 6,
                      }}
                    >
                      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                        <strong style={{ fontSize: 13, color: "var(--ink-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {s.title}
                        </strong>
                        <button
                          className={`btn ${s.enabled ? "btn-primary" : "btn-ghost"}`}
                          style={{ height: 22, padding: "0 8px", fontSize: 11, flexShrink: 0 }}
                          onClick={() => void handleToggleSchedule(s)}
                        >
                          {s.enabled ? "运行中" : "已暂停"}
                        </button>
                      </div>

                      <div style={{ display: "flex", flexWrap: "wrap", gap: 6, fontSize: 11, color: "var(--ink-secondary)" }}>
                        <span className="mono" style={{ color: "var(--accent)", fontWeight: 600 }}>{freqLabel}</span>
                        <span>·</span>
                        <span>{targetMember ? `@${targetMember.display_name}` : "全群统筹"}</span>
                        {s.run_count > 0 && (
                          <>
                            <span>·</span>
                            <span>已执行 {s.run_count} 次</span>
                          </>
                        )}
                      </div>

                      {s.enabled && s.next_run_at && (
                        <div className="mono" style={{ fontSize: 11, color: "var(--ink-muted)" }}>
                          下次执行：{s.next_run_at.replace("T", " ").slice(0, 16)}
                        </div>
                      )}

                      {s.last_status === "error" && s.last_error && (
                        <div style={{ fontSize: 11, color: "var(--status-err)" }}>上次失败：{s.last_error}</div>
                      )}
                      {s.last_status === "skipped_busy" && (
                        <div style={{ fontSize: 11, color: "var(--status-warn)" }}>上次触发时群聊正忙已跳过</div>
                      )}

                      <div
                        style={{
                          fontSize: 12,
                          color: "var(--ink-secondary)",
                          lineHeight: 1.5,
                          whiteSpace: "pre-wrap",
                          wordBreak: "break-word",
                          display: "-webkit-box",
                          WebkitLineClamp: 3,
                          WebkitBoxOrient: "vertical",
                          overflow: "hidden",
                        }}
                      >
                        {s.prompt}
                      </div>

                      <div style={{ display: "flex", gap: 6, marginTop: 2 }}>
                        <button
                          className="btn btn-ghost"
                          style={{ height: 26, padding: "0 8px", fontSize: 11.5, flex: 1 }}
                          disabled={schedRunningId === s.schedule_id}
                          onClick={() => void handleRunScheduleNow(s)}
                        >
                          <Play size={11} />
                          {schedRunningId === s.schedule_id ? "触发中..." : "立即运行"}
                        </button>
                        <button
                          className="btn btn-ghost"
                          style={{ height: 26, padding: "0 8px", fontSize: 11.5 }}
                          onClick={() => openEditScheduleModal(s)}
                        >
                          编辑
                        </button>
                        <button
                          className="btn btn-ghost"
                          style={{ height: 26, padding: "0 8px", fontSize: 11.5, color: "var(--status-err)" }}
                          onClick={() => void handleDeleteSchedule(s)}
                          title="删除定时任务"
                        >
                          <Trash2 size={12} />
                        </button>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          )}
        </aside>
      )}

      {/* Bottom-Right Task Completion Report Card */}
      {completionReport && (
        <div
          role="status"
          style={{
            position: "fixed",
            right: 20,
            bottom: 20,
            width: "min(360px, calc(100vw - 32px))",
            background: "rgba(14, 20, 32, 0.96)",
            border: "1px solid rgba(94, 234, 212, 0.42)",
            borderRadius: 14,
            padding: "12px 14px",
            boxShadow: "0 16px 40px rgba(0, 0, 0, 0.52)",
            backdropFilter: "blur(14px)",
            zIndex: 1150,
            display: "flex",
            flexDirection: "column",
            gap: 6,
          }}
        >
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <div style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13, fontWeight: 700, color: "var(--accent)" }}>
              <Check size={15} />
              <span>任务完成报告 · {completionReport.groupName}</span>
            </div>
            <button
              type="button"
              className="btn btn-ghost"
              style={{ height: 22, width: 22, padding: 0 }}
              onClick={() => setCompletionReport(null)}
              aria-label="关闭报告"
            >
              <X size={13} />
            </button>
          </div>
          <div style={{ fontSize: 11.5, color: "var(--ink-muted)" }}>
            本次耗时约 {completionReport.durationText}
          </div>
          <div
            style={{
              fontSize: 12.5,
              color: "var(--ink-primary)",
              lineHeight: 1.55,
              display: "-webkit-box",
              WebkitLineClamp: 3,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
            }}
          >
            {completionReport.summary}
          </div>
        </div>
      )}

      {/* MODAL: Create / Edit Scheduled Task */}
      {showScheduleModal && detail && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.62)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 1000,
            padding: 16,
          }}
          onClick={() => setShowScheduleModal(false)}
        >
          <div
            style={{
              width: "min(520px, 100%)",
              background: "var(--bg-panel)",
              border: "1px solid var(--border-strong)",
              borderRadius: 14,
              padding: 18,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <strong style={{ fontSize: 15, display: "inline-flex", alignItems: "center", gap: 6 }}>
                <Clock size={16} color="var(--accent)" />
                {editingSchedule ? "编辑群聊定时任务" : "新建群聊定时任务"}
              </strong>
              <button className="btn btn-ghost" style={{ padding: 4 }} onClick={() => setShowScheduleModal(false)}>
                <X size={16} />
              </button>
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
              <label style={{ fontSize: 12, color: "var(--ink-secondary)" }}>任务名称</label>
              <input
                className="search-input"
                style={{ height: 34, padding: "0 11px", fontSize: 13 }}
                placeholder="例如：每日代码巡检与进度汇总"
                value={schedTitle}
                onChange={(e) => setSchedTitle(e.target.value)}
              />
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              <label style={{ fontSize: 12, color: "var(--ink-secondary)" }}>触发周期</label>
              <div className="tab-group" style={{ display: "grid", gridTemplateColumns: "1fr 1fr" }}>
                <button
                  type="button"
                  className={`tab-btn ${schedType === "daily" ? "active" : ""}`}
                  onClick={() => setSchedType("daily")}
                >
                  每天定时
                </button>
                <button
                  type="button"
                  className={`tab-btn ${schedType === "interval" ? "active" : ""}`}
                  onClick={() => setSchedType("interval")}
                >
                  每隔固定小时/分钟
                </button>
              </div>

              {schedType === "daily" ? (
                <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                  <span style={{ fontSize: 12.5, color: "var(--ink-secondary)" }}>每天执行时间：</span>
                  <input
                    type="time"
                    className="search-input"
                    style={{ width: 140, height: 34, padding: "0 10px" }}
                    value={schedDailyTime}
                    onChange={(e) => setSchedDailyTime(e.target.value)}
                  />
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                    {[
                      [30, "30 分钟"],
                      [60, "1 小时"],
                      [120, "2 小时"],
                      [180, "3 小时"],
                      [360, "6 小时"],
                      [720, "12 小时"],
                    ].map(([mins, label]) => (
                      <button
                        key={mins}
                        type="button"
                        className={`btn ${schedIntervalMins === mins ? "btn-primary" : "btn-ghost"}`}
                        style={{ height: 28, padding: "0 10px", fontSize: 12 }}
                        onClick={() => setSchedIntervalMins(Number(mins))}
                      >
                        每 {label}
                      </button>
                    ))}
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12.5, color: "var(--ink-secondary)" }}>
                    <span>自定义间隔（分钟，5～10080）：</span>
                    <input
                      type="number"
                      min={5}
                      max={10080}
                      className="search-input"
                      style={{ width: 100, height: 32, padding: "0 10px" }}
                      value={schedIntervalMins}
                      onChange={(e) => setSchedIntervalMins(Number(e.target.value) || 60)}
                    />
                  </div>
                </div>
              )}
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
              <label style={{ fontSize: 12, color: "var(--ink-secondary)" }}>执行对象</label>
              <select
                className="space-select"
                style={{ width: "100%", height: 34 }}
                value={schedTargetMemberId}
                onChange={(e) => setSchedTargetMemberId(e.target.value)}
              >
                <option value="">全群（主 Agent 统筹拆解）</option>
                {detail.members.map((m) => (
                  <option key={m.member_id} value={m.member_id}>
                    @{m.display_name}（{m.role === "lead" ? "主 Agent" : "子 Agent"}）
                  </option>
                ))}
              </select>
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
              <label style={{ fontSize: 12, color: "var(--ink-secondary)" }}>定时发送给群聊的指令</label>
              <textarea
                className="search-input"
                rows={4}
                style={{ resize: "vertical", lineHeight: 1.6, padding: "8px 11px", height: "auto" }}
                placeholder="例如：检查工作区 git 状态与最近修改，汇总今日进展并存入 EDCA 长期记忆。"
                value={schedPrompt}
                onChange={(e) => setSchedPrompt(e.target.value)}
              />
            </div>

            <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={schedAdvanceGoals}
                onChange={(e) => setSchedAdvanceGoals(e.target.checked)}
                style={{ width: 16, height: 16, accentColor: "var(--accent)" }}
              />
              <span>定时唤醒时自动推进「长期目标清单」（全部完成后自动暂停）</span>
            </label>

            <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={schedEnabled}
                onChange={(e) => setSchedEnabled(e.target.checked)}
                style={{ width: 16, height: 16, accentColor: "var(--accent)" }}
              />
              <span>保存后立即启用定时调度（EDCA 后台运行时自动触发）</span>
            </label>

            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
              <button className="btn btn-ghost" onClick={() => setShowScheduleModal(false)}>
                取消
              </button>
              <button
                className="btn btn-primary"
                disabled={schedSaving || (!schedPrompt.trim() && !schedAdvanceGoals)}
                onClick={() => void handleSaveSchedule()}
              >
                {schedSaving ? "保存中..." : "保存定时任务"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* MODAL 1: Create Group */}
      {showCreateModal && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.62)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 1000,
            padding: 16,
          }}
        >
          <div
            style={{
              width: "100%",
              maxWidth: 480,
              background: "var(--bg-panel)",
              border: "1px solid var(--border-strong)",
              borderRadius: "var(--radius-lg)",
              padding: 20,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <strong style={{ fontSize: 15 }}>新建多 Agent 协作群聊</strong>
              <button className="btn btn-ghost" style={{ padding: 4 }} onClick={() => setShowCreateModal(false)}>
                <X size={16} />
              </button>
            </div>

            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>群聊名称</span>
              <input
                className="search-input"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder="例如：EDCA 功能开发协作群"
              />
            </label>

            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>项目工作目录（各 Agent 读写代码的根目录）</span>
              <input
                className="search-input"
                value={newWorkspace}
                onChange={(e) => setNewWorkspace(e.target.value)}
                placeholder="例如：D:\EDCA_Desktop_Release\edca_desktop（留空默认 EDCA 目录）"
              />
            </label>

            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
                <span>代码权限模式</span>
                <select
                  className="space-select"
                  value={newAccessMode}
                  onChange={(e) => setNewAccessMode(e.target.value as any)}
                >
                  <option value="workspace_write">允许读写代码（默认）</option>
                  <option value="read_only">只读讨论模式</option>
                </select>
              </label>

              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
                <span>单次最多分工轮次</span>
                <select
                  className="space-select"
                  value={newMaxRounds}
                  onChange={(e) => setNewMaxRounds(Number(e.target.value))}
                >
                  {[1, 2, 3, 4, 5, 6].map((n) => (
                    <option key={n} value={n}>
                      最多 {n} 轮
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>关联 EDCA 记忆空间</span>
              <select className="space-select" value={newSpaceId} onChange={(e) => setNewSpaceId(e.target.value)}>
                {spaces.map((s) => (
                  <option key={s.space_id} value={s.space_id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>

            <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12.5, cursor: "pointer" }}>
              <input type="checkbox" checked={newAutoSave} onChange={(e) => setNewAutoSave(e.target.checked)} />
              <span>每轮最终汇总后，自动将主 Agent 结论写入 EDCA 长期记忆</span>
            </label>

            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 6 }}>
              <button className="btn" onClick={() => setShowCreateModal(false)}>
                取消
              </button>
              <button className="btn btn-primary" onClick={() => void handleCreateGroup()}>
                创建群聊
              </button>
            </div>
          </div>
        </div>
      )}

      {/* MODAL 2: Edit Group Settings */}
      {showGroupSettings && detail && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.62)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 1000,
            padding: 16,
          }}
        >
          <div
            style={{
              width: "100%",
              maxWidth: 460,
              background: "var(--bg-panel)",
              border: "1px solid var(--border-strong)",
              borderRadius: "var(--radius-lg)",
              padding: 20,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <strong style={{ fontSize: 15 }}>群聊设置</strong>
              <button className="btn btn-ghost" style={{ padding: 4 }} onClick={() => setShowGroupSettings(false)}>
                <X size={16} />
              </button>
            </div>
            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>群名称</span>
              <input className="search-input" value={editGroupName} onChange={(e) => setEditGroupName(e.target.value)} />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>工作目录</span>
              <input
                className="search-input"
                value={editGroupWorkspace}
                onChange={(e) => setEditGroupWorkspace(e.target.value)}
              />
            </label>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
                <span>代码权限</span>
                <select
                  className="space-select"
                  value={editGroupAccess}
                  onChange={(e) => setEditGroupAccess(e.target.value as any)}
                >
                  <option value="read_only">只读模式（保留）</option>
                  <option value="workspace_write">工作区读写模式（保留）</option>
                  <option value="full_access">完全权限（需用户授权）</option>
                </select>
              </label>
              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
                <span>最大运行时长（分钟，每 20 分钟自动巡检）</span>
                <input
                  type="number"
                  min={20}
                  max={720}
                  className="search-input"
                  value={editTimeoutMinutes}
                  onChange={(e) => setEditTimeoutMinutes(Number(e.target.value))}
                />
              </label>
            </div>
            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>多项目工作区（每行一个目录，可同时授权电脑端和手机端目录）</span>
              <textarea
                rows={2}
                className="search-input"
                style={{ resize: "vertical", padding: "7px 10px" }}
                placeholder="例如：D:\EDCA_Desktop_Release\edca_mobile"
                value={editExtraWorkspaces}
                onChange={(e) => setEditExtraWorkspaces(e.target.value)}
              />
            </label>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
                <span>最多分工轮次</span>
                <select
                  className="space-select"
                  value={editGroupRounds}
                  onChange={(e) => setEditGroupRounds(Number(e.target.value))}
                >
                  {[1, 2, 3, 4, 5, 6].map((n) => (
                    <option key={n} value={n}>
                      {n} 轮
                    </option>
                  ))}
                </select>
              </label>
              <div style={{ display: "flex", flexDirection: "column", justifyContent: "center", gap: 6, fontSize: 12 }}>
                <label style={{ display: "flex", alignItems: "center", gap: 7, cursor: "pointer" }}>
                  <input type="checkbox" checked={editAllowNetwork} onChange={(e) => setEditAllowNetwork(e.target.checked)} />
                  <span>网络依赖下载（单独授权）</span>
                </label>
                <label style={{ display: "flex", alignItems: "center", gap: 7, cursor: "pointer" }}>
                  <input
                    type="checkbox"
                    checked={editConfirmToolInstall}
                    onChange={(e) => setEditConfirmToolInstall(e.target.checked)}
                  />
                  <span>开发工具安装需确认</span>
                </label>
              </div>
            </div>
            <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12.5, cursor: "pointer" }}>
              <input type="checkbox" checked={editGroupAutoSave} onChange={(e) => setEditGroupAutoSave(e.target.checked)} />
              <span>每轮最终汇总自动存入 EDCA 记忆</span>
            </label>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 6 }}>
              <button className="btn" onClick={() => setShowGroupSettings(false)}>
                取消
              </button>
              <button className="btn btn-primary" onClick={() => void handleSaveGroupSettings()}>
                保存设置
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Handoff Summary & Switch Lead Modal */}
      {showHandoffModal && detail && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.68)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 120,
            padding: 16,
          }}
        >
          <div
            style={{
              width: "100%",
              maxWidth: 440,
              background: "var(--bg-panel)",
              border: "1px solid var(--border-strong)",
              borderRadius: "var(--radius-lg)",
              padding: 20,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <strong style={{ fontSize: 15, display: "inline-flex", alignItems: "center", gap: 6 }}>
                <BookmarkPlus size={16} style={{ color: "var(--accent)" }} />
                总结群聊工作并交接
              </strong>
              <button className="btn btn-ghost" style={{ padding: 4 }} onClick={() => setShowHandoffModal(false)}>
                <X size={16} />
              </button>
            </div>

            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>选择负责总结的 Agent（结果将存入 EDCA 记忆库）</span>
              <select
                className="space-select"
                value={handoffMemberId}
                onChange={(e) => setHandoffMemberId(e.target.value)}
              >
                {detail.members.map((m) => (
                  <option key={m.member_id} value={m.member_id}>
                    {m.display_name}（{AGENT_LABELS[m.agent_type]?.name || m.agent_type}
                    {m.role === "lead" ? " · 当前主 Agent" : ""}）
                  </option>
                ))}
              </select>
            </label>

            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>总结完成后切换新领导（可选）</span>
              <select
                className="space-select"
                value={handoffNewLeadId}
                onChange={(e) => setHandoffNewLeadId(e.target.value)}
              >
                <option value="">暂不切换主 Agent</option>
                {detail.members.map((m) => (
                  <option key={m.member_id} value={m.member_id}>
                    切换为：{m.display_name}（{AGENT_LABELS[m.agent_type]?.name || m.agent_type}）
                  </option>
                ))}
              </select>
            </label>

            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 6 }}>
              <button className="btn" onClick={() => setShowHandoffModal(false)}>
                取消
              </button>
              <button
                className="btn btn-primary"
                disabled={!handoffMemberId}
                onClick={async () => {
                  try {
                    const res = await edcaApi.groupSummarizeHandoff(detail.group.group_id, {
                      member_id: handoffMemberId,
                      ...(handoffNewLeadId ? { new_lead_member_id: handoffNewLeadId } : {}),
                    });
                    if (!res.ok) {
                      setErrorMsg(res.error || "启动总结失败");
                      return;
                    }
                    setShowHandoffModal(false);
                    flashToast("已开始总结群聊工作并写入记忆库");
                    await loadDetail(detail.group.group_id);
                  } catch (e: any) {
                    setErrorMsg(e?.message || "启动总结失败");
                  }
                }}
              >
                开始总结并存入记忆库
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Explicit User Authorization Modal for Full Access */}
      {showFullAccessConfirm && detail && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.7)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 120,
            padding: 16,
          }}
        >
          <div
            style={{
              width: "100%",
              maxWidth: 440,
              background: "var(--bg-panel)",
              border: "1px solid rgba(251, 113, 133, 0.55)",
              borderRadius: "var(--radius-lg)",
              padding: 20,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: 8, color: "var(--status-err)" }}>
              <ShieldAlert size={20} />
              <strong style={{ fontSize: 15 }}>确认授权「完全权限」？</strong>
            </div>
            <div style={{ fontSize: 13, color: "var(--ink-secondary)", lineHeight: 1.65 }}>
              开启后，本群 Agent（如 Codex）将以<strong>不受工作区限制的完全权限</strong>执行命令与文件操作，可能修改工作区外的系统文件或运行任意命令。你可以随时在输入框左下角切换回「工作区读写」或「只读模式」。
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
              <button className="btn" onClick={() => setShowFullAccessConfirm(false)}>
                取消
              </button>
              <button className="btn btn-danger" onClick={() => void confirmGrantFullAccess()}>
                我已了解风险，确认授权
              </button>
            </div>
          </div>
        </div>
      )}

      {/* MODAL 3: Add / Edit Member + Specific Local Chat Session Picker */}
      {showMemberModal && detail && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.65)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 1000,
            padding: 16,
          }}
        >
          <div
            style={{
              width: "100%",
              maxWidth: 620,
              maxHeight: "88vh",
              background: "var(--bg-panel)",
              border: "1px solid var(--border-strong)",
              borderRadius: "var(--radius-lg)",
              padding: 20,
              display: "flex",
              flexDirection: "column",
              gap: 12,
              overflowY: "auto",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <strong style={{ fontSize: 15 }}>
                {editingMember ? "编辑群成员 / 切换绑定聊天" : "拉入 Agent 的特定聊天进群"}
              </strong>
              <button className="btn btn-ghost" style={{ padding: 4 }} onClick={() => setShowMemberModal(false)}>
                <X size={16} />
              </button>
            </div>

            {/* Agent software selector */}
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: 8 }}>
              {(["codex", "antigravity", "dsh"] as const).map((atype) => {
                const spec = agents.find((a) => a.agent_type === atype);
                const selected = pickAgentType === atype;
                return (
                  <button
                    key={atype}
                    disabled={Boolean(editingMember)}
                    onClick={() => {
                      setPickAgentType(atype);
                      setPickSessionId("");
                      setPickSessionTitle("");
                      setPickModel("");
                      setPickEffort("");
                      setCustomModelMode(false);
                      void fetchSessionsForAgent(atype);
                      void fetchModelsForAgent(atype, false);
                    }}
                    style={{
                      padding: "9px 10px",
                      borderRadius: "var(--radius-md)",
                      border: `1px solid ${selected ? "var(--accent)" : "var(--border-hairline)"}`,
                      background: selected ? "var(--bg-selected)" : "var(--bg-elevated)",
                      color: "var(--ink-primary)",
                      cursor: editingMember ? "default" : "pointer",
                      textAlign: "left",
                    }}
                  >
                    <div style={{ fontSize: 13, fontWeight: 600 }}>{AGENT_LABELS[atype].name}</div>
                    <div style={{ fontSize: 11, color: spec?.installed ? "var(--status-ok)" : "var(--ink-muted)" }}>
                      {spec?.installed ? "本机 CLI 已就绪" : "未检测到 CLI"}
                    </div>
                  </button>
                );
              })}
            </div>

            {/* Existing local chats picker */}
            <div
              style={{
                border: "1px solid var(--border-hairline)",
                borderRadius: "var(--radius-md)",
                padding: 10,
                background: "var(--bg-app)",
                display: "flex",
                flexDirection: "column",
                gap: 8,
              }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                <span style={{ fontSize: 12.5, fontWeight: 600 }}>
                  选择 {AGENT_LABELS[pickAgentType].name} 的特定历史聊天（或新建）
                </span>
                <button
                  className="btn btn-ghost"
                  style={{ height: 24, fontSize: 11.5, padding: "0 6px" }}
                  onClick={() => void fetchSessionsForAgent(pickAgentType)}
                >
                  <RefreshCw size={11} />
                  刷新扫描
                </button>
              </div>

              <input
                className="search-input"
                style={{ height: 32, fontSize: 12.5 }}
                value={sessionFilter}
                onChange={(e) => setSessionFilter(e.target.value)}
                placeholder="搜索历史聊天标题、工作目录或 session_id…"
              />

              <div style={{ maxHeight: 190, overflowY: "auto", display: "flex", flexDirection: "column", gap: 5 }}>
                <button
                  onClick={() => {
                    setPickSessionId("");
                    setPickSessionTitle("");
                  }}
                  style={{
                    textAlign: "left",
                    padding: "7px 10px",
                    borderRadius: "var(--radius-sm)",
                    border: `1px solid ${pickSessionId === "" ? "var(--accent)" : "var(--border-hairline)"}`,
                    background: pickSessionId === "" ? "var(--bg-selected)" : "var(--bg-panel)",
                    color: "var(--ink-primary)",
                    cursor: "pointer",
                    fontSize: 12,
                  }}
                >
                  <strong>＋ 新建独立会话</strong>（首次在群里发言后自动记住并续聊）
                </button>

                {sessionsLoading ? (
                  <div style={{ fontSize: 12, color: "var(--ink-muted)", padding: 8 }}>正在扫描本机历史会话…</div>
                ) : filteredSessions.length === 0 ? (
                  <div style={{ fontSize: 12, color: "var(--ink-muted)", padding: 8 }}>
                    未扫描到历史会话文件，可直接选择「新建独立会话」或在下方手动粘贴 session_id。
                  </div>
                ) : (
                  filteredSessions.map((s) => {
                    const isPicked = pickSessionId === s.session_id;
                    return (
                      <button
                        key={s.session_id}
                        onClick={() => {
                          setPickSessionId(s.session_id);
                          setPickSessionTitle(s.title);
                          if (!pickDisplayName.trim()) {
                            setPickDisplayName(`${AGENT_LABELS[pickAgentType].name} · ${s.title.slice(0, 12)}`);
                          }
                        }}
                        style={{
                          textAlign: "left",
                          padding: "7px 10px",
                          borderRadius: "var(--radius-sm)",
                          border: `1px solid ${isPicked ? "var(--accent)" : "var(--border-hairline)"}`,
                          background: isPicked ? "var(--bg-selected)" : "var(--bg-panel)",
                          color: "var(--ink-primary)",
                          cursor: "pointer",
                          display: "flex",
                          flexDirection: "column",
                          gap: 2,
                        }}
                      >
                        <div style={{ fontSize: 12.5, fontWeight: 500 }}>{s.title}</div>
                        <div style={{ fontSize: 11, color: "var(--ink-muted)", fontFamily: "var(--font-mono)" }}>
                          {s.session_id.slice(0, 18)}… · {s.updated_at.slice(0, 16).replace("T", " ")}
                          {s.cwd ? ` · ${s.cwd}` : ""}
                        </div>
                      </button>
                    );
                  })
                )}
              </div>

              <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 11.5, color: "var(--ink-secondary)" }}>
                <span>绑定 Session / Conversation ID（支持手动粘贴，留空则新建）</span>
                <input
                  className="search-input"
                  style={{ height: 30, fontSize: 12, fontFamily: "var(--font-mono)" }}
                  value={pickSessionId}
                  onChange={(e) => setPickSessionId(e.target.value)}
                  placeholder="例如：019b8a12-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
                />
              </label>
            </div>

            {/* Member role & specialty */}
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
                <span>群内昵称</span>
                <input
                  className="search-input"
                  value={pickDisplayName}
                  onChange={(e) => setPickDisplayName(e.target.value)}
                  placeholder={`例如：${AGENT_LABELS[pickAgentType].name} 后端`}
                />
              </label>

              <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
                <span>群内身份</span>
                <select className="space-select" value={pickRole} onChange={(e) => setPickRole(e.target.value as any)}>
                  <option value="lead">主 Agent（统筹拆解任务与验收）</option>
                  <option value="worker">子 Agent（接收分工并执行）</option>
                </select>
              </label>
            </div>

            <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 12.5 }}>
              <span>职责 / 分工专长（主 Agent 会据此分配任务）</span>
              <input
                className="search-input"
                value={pickSpecialty}
                onChange={(e) => setPickSpecialty(e.target.value)}
                placeholder="例如：负责 Python 后端接口与单元测试 / 负责 React 前端界面 / 负责方案调研"
              />
            </label>

            <div style={{ display: "flex", flexDirection: "column", gap: 6, fontSize: 12.5 }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <span>
                  选择模型（已自动扫描 {AGENT_LABELS[pickAgentType].name} 可用模型
                  {modelCatalog?.models?.length ? ` · 共 ${modelCatalog.models.length} 个` : ""}）
                </span>
                <button
                  type="button"
                  className="btn btn-ghost"
                  style={{ height: 22, fontSize: 11.5, padding: "0 6px" }}
                  disabled={modelsLoading}
                  onClick={() => void fetchModelsForAgent(pickAgentType, true)}
                >
                  <RefreshCw size={11} />
                  {modelsLoading ? "扫描中…" : "重新扫描模型"}
                </button>
              </div>

              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: pickAgentType === "codex" ? "1.5fr 1fr" : "1fr",
                  gap: 8,
                }}
              >
                <select
                  className="space-select"
                  value={
                    customModelMode
                      ? "__custom__"
                      : pickModel && !(modelCatalog?.models || []).some((m) => m.id === pickModel)
                        ? "__custom__"
                        : pickModel
                  }
                  onChange={(e) => {
                    const val = e.target.value;
                    if (val === "__custom__") {
                      setCustomModelMode(true);
                    } else {
                      setCustomModelMode(false);
                      setPickModel(val);
                      const meta = (modelCatalog?.models || []).find((m) => m.id === val);
                      if (meta?.efforts && meta.efforts.length > 0 && pickEffort && !meta.efforts.includes(pickEffort)) {
                        setPickEffort(meta.efforts.includes("low") ? "low" : meta.efforts[0]);
                      }
                    }
                  }}
                >
                  <option value="">
                    {modelCatalog?.default_model
                      ? `沿用软件默认（${modelCatalog.default_model}）`
                      : "沿用软件默认模型"}
                  </option>
                  {(modelCatalog?.models || []).map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.label}
                    </option>
                  ))}
                  <option value="__custom__">手动输入其他模型 ID…</option>
                </select>

                {pickAgentType === "codex" && (() => {
                  const allOpts = modelCatalog?.effort_options || [
                    { id: "", label: "沿用默认推理强度" },
                    { id: "low", label: "轻度 (low)" },
                    { id: "medium", label: "中度 (medium)" },
                    { id: "high", label: "深度 (high)" },
                    { id: "xhigh", label: "极深 (xhigh)" },
                    { id: "max", label: "极限 (max)" },
                    { id: "minimal", label: "极轻 (minimal)" },
                  ];
                  const selectedMeta = (modelCatalog?.models || []).find((m) => m.id === pickModel);
                  const allowed = selectedMeta?.efforts && selectedMeta.efforts.length > 0 ? selectedMeta.efforts : null;
                  const visibleOpts = allowed
                    ? allOpts.filter((o) => !o.id || allowed.includes(o.id))
                    : allOpts;
                  return (
                    <select
                      className="space-select"
                      value={pickEffort}
                      onChange={(e) => setPickEffort(e.target.value)}
                    >
                      {visibleOpts.map((opt) => (
                        <option key={opt.id || "default"} value={opt.id}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  );
                })()}
              </div>

              {(customModelMode || (pickModel && !(modelCatalog?.models || []).some((m) => m.id === pickModel))) && (
                <input
                  className="search-input"
                  value={pickModel}
                  onChange={(e) => setPickModel(e.target.value)}
                  placeholder="手动输入模型 ID，例如：gpt-6.3-astra"
                />
              )}

              {modelCatalog?.error && (
                <div style={{ fontSize: 11.5, color: "var(--ink-muted)" }}>
                  提示：{modelCatalog.error}（仍可选择「手动输入其他模型 ID」或留空沿用默认）
                </div>
              )}
            </div>

            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 4 }}>
              <button className="btn" onClick={() => setShowMemberModal(false)}>
                取消
              </button>
              <button className="btn btn-primary" onClick={() => void handleSaveMember()}>
                {editingMember ? "保存修改" : "拉入群聊"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
