"""EDCA 2D R3 Smart Collaboration Engine:
1. Local deterministic task difficulty assessment & reasoning-effort resolution
   (Codex `model_reasoning_effort` + Antigravity standalone `--effort`, with graceful CLI fallback).
2. Structured subscription quota normalization, active model-pool matching,
   strict error classification (auth / probe / transient / budget vs. genuine quota exhaustion),
   and latest-blocking-window wakeup calculation.
3. Persistent per-task budget specification & window percentage-point / hard call-count accounting helpers.

Zero external network or model calls; strictly deterministic and local.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# A. Task Difficulty Assessment & Reasoning Effort Resolution
# ---------------------------------------------------------------------------

VALID_EFFORT_LEVELS: Tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

VALID_EFFORT_MODES: Tuple[str, ...] = ("follow_group", "auto", "manual")

DIFFICULTY_TO_EFFORT: Dict[str, str] = {
    "simple": "low",
    "normal": "medium",
    "complex": "high",
}

EFFORT_LABELS_ZH: Dict[str, str] = {
    "none": "关闭 (none)",
    "minimal": "极轻 (minimal)",
    "low": "轻度 (low)",
    "medium": "中度 (medium)",
    "high": "深度 (high)",
    "xhigh": "极深 (xhigh)",
    "max": "极限 (max)",
}

ANTIGRAVITY_DEFAULT_EFFORTS: Tuple[str, ...] = (
    "none",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

CODEX_DEFAULT_EFFORTS: Tuple[str, ...] = (
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

# Nearest-capability fallback chains when a requested effort is unsupported by a specific CLI/model.
_EFFORT_FALLBACK_CHAIN: Dict[str, Tuple[str, ...]] = {
    "none": ("minimal", "low", "medium"),
    "minimal": ("low", "none", "medium"),
    "low": ("minimal", "medium", "none"),
    "medium": ("low", "high"),
    "high": ("medium", "xhigh", "low"),
    "xhigh": ("high", "max", "medium"),
    "max": ("xhigh", "high", "medium"),
}

_COMPLEX_ARCH_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("架构/系统设计", re.compile(r"架构|系统设计|方案设计|技术规划|总体设计|设计文档|底层重构|全面重构|architect|system\s+design|rfc", re.I)),
    ("并发/事务/一致性", re.compile(r"并发|竞态|死锁|互斥锁|原子|事务|一致性|幂等|租约|崩溃恢复|故障恢复|持久化队列|状态机|线程安全|concurren|race\s*condition|deadlock|atomic|idempoten|transaction|consistency|lease", re.I)),
    ("全面审查/深度调试", re.compile(r"全面审查|代码审查|深度审查|安全审计|根因|深挖|全链路|端到端|压测|压力测试|性能调优|性能基准|基准测试|memory\s*leak|profil|benchmark|root\s*cause|comprehensive\s+review|audit", re.I)),
    ("数据结构/迁移/权限安全", re.compile(r"数据库迁移|表结构|schema|索引重建|回滚方案|权限控制|权限隔离|撤权|越权|鉴权|加密|安全边界|migration|rollback|authorization|security", re.I)),
    ("跨层/多模块/多步骤", re.compile(r"前后端|全栈|跨模块|多模块|多阶段|分阶段|多步骤|多\s*agent|并行调度|自动唤醒|预算控制|end[- ]to[- ]end|full[- ]stack|multi[- ]step|cross[- ]layer", re.I)),
)

_NORMAL_WORK_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("功能实现/改造", re.compile(r"实现|开发|新增|添加|编写|接入|改造|集成|重构|支持|implement|add\s+feature|build|integrate|refactor", re.I)),
    ("缺陷修复/调试", re.compile(r"修复|解决|排查|调试|报错|异常|失败|缺陷|bug|fix|debug|issue|error", re.I)),
    ("测试/验证", re.compile(r"单元测试|回归测试|测试用例|补齐测试|验证|unit\s+test|regression|test\s+case", re.I)),
    ("接口/页面逻辑", re.compile(r"接口|路由|组件|状态管理|脚本|api|endpoint|component|handler", re.I)),
)

_SIMPLE_WORK_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("查询/查看/列举", re.compile(r"^(?:请|帮我|帮忙)?\s*(?:查一下|查询|查看|列出|看看|检查一下|读取|搜索|找一下|确认一下|测试连接|ping|status|list|show|check|read|find|get)\b", re.I)),
    ("文案/命名/注释/样式微调", re.compile(r"修改.{0,6}文案|改.{0,4}文案|改标题|改提示|拼写|错别字|注释|格式化|缩进|改颜色|改字号|重命名|按钮文字|文案调整|typo|copy\s+edit|rename|format|comment|label\s+text|wording", re.I)),
    ("简短解释/翻译/摘要", re.compile(r"^(?:请|帮我)?\s*(?:翻译|解释|总结|概括|简述|说明一下|什么是|什么意思|explain|translate|summarize)", re.I)),
)

_MULTI_ITEM_BULLET_RE = re.compile(r"(?:^|\n)\s*(?:[-*•]|\d+[.)、])\s+\S")
_CONJUNCTION_STEP_RE = re.compile(r"(?:并且|同时|以及|然后再|随后|另外还要|还要|and\s+also|as\s+well\s+as)", re.I)


def normalize_effort_value(value: Any) -> str:
    v = str(value or "").strip().lower()
    if v in VALID_EFFORT_LEVELS:
        return v
    return ""


def normalize_effort_mode(value: Any) -> str:
    v = str(value or "").strip().lower()
    if v in VALID_EFFORT_MODES:
        return v
    return "follow_group"


_AGY_EMBEDDED_EFFORT_RE = re.compile(
    r"^.+-(none|minimal|low|medium|high|xhigh|max)$",
    re.I,
)


def extract_model_embedded_effort(agent_type: str, model_override: str) -> str:
    """Detect reasoning effort baked directly into an Antigravity model ID suffix.

    Current `agy` CLI models encode effort in the model ID (e.g. `gemini-helium-high`,
    `claude-opus-5-5-medium`) and reject any conflicting standalone `--effort` flag.
    """
    atype = str(agent_type or "").strip().lower()
    if atype != "antigravity":
        return ""
    base_model, _ = parse_member_model_and_effort(atype, model_override)
    if not base_model:
        return ""
    m = _AGY_EMBEDDED_EFFORT_RE.match(base_model.strip())
    return normalize_effort_value(m.group(1)) if m else ""


def parse_member_model_and_effort(agent_type: str, model_override: str) -> Tuple[str, str]:
    """Split optional `model@effort` (or `@effort`) without ever leaving `@effort` in model name.

    Works for both `codex` and `antigravity` so member-level manual effort can be persisted
    without altering `group_members` schema and NEVER concatenated into `--model`.
    """
    raw = str(model_override or "").strip()
    if not raw:
        return "", ""
    atype = str(agent_type or "").strip().lower()
    if atype in ("codex", "antigravity") and "@" in raw:
        base, eff = raw.rsplit("@", 1)
        clean_eff = normalize_effort_value(eff)
        if clean_eff:
            return base.strip(), clean_eff
    return raw, ""


def assess_task_difficulty(
    user_text: str,
    *,
    subtask_title: str = "",
    subtask_instruction: str = "",
    work_mode: str = "dev",
    role: str = "lead",
    has_workers: bool = False,
) -> Dict[str, Any]:
    """Deterministically assess task difficulty (`simple`/`normal`/`complex`) -> (`low`/`medium`/`high`).

    STRICTLY inspects only the raw user request, subtask title & instruction, and work mode.
    NEVER scores prompt templates, conversation history, or injected EDCA memory length.
    """
    raw_user = str(user_text or "").strip()
    raw_sub_title = str(subtask_title or "").strip()
    raw_sub_inst = str(subtask_instruction or "").strip()

    # For a worker subtask, evaluate primarily the subtask itself (so a trivial subtask inside
    # a complex parent mission still gets `low`, while a complex subtask gets `high`).
    is_subtask = bool(raw_sub_title or raw_sub_inst)
    target_text = (
        f"{raw_sub_title}\n{raw_sub_inst}".strip()
        if is_subtask
        else raw_user
    )
    if not target_text:
        return {
            "level": "normal",
            "suggested_effort": "medium",
            "reason": "未提供明确任务特征，按常规任务处理",
            "signals": [],
        }

    score = 0
    signals: List[str] = []

    complex_hits: List[str] = []
    for label, pat in _COMPLEX_ARCH_PATTERNS:
        if pat.search(target_text):
            complex_hits.append(label)
            score += 2

    normal_hits: List[str] = []
    for label, pat in _NORMAL_WORK_PATTERNS:
        if pat.search(target_text):
            normal_hits.append(label)
            score += 1

    simple_hits: List[str] = []
    for label, pat in _SIMPLE_WORK_PATTERNS:
        if pat.search(target_text):
            simple_hits.append(label)

    # Structural multi-step cues in the user's OWN request / subtask (not template length!)
    bullet_count = len(_MULTI_ITEM_BULLET_RE.findall(target_text))
    conj_count = len(_CONJUNCTION_STEP_RE.findall(target_text))
    if bullet_count >= 3:
        score += 2
        signals.append(f"多步骤清单({bullet_count}项)")
    elif bullet_count == 2 or conj_count >= 2:
        score += 1
        signals.append("多点协作要求")

    mode_clean = str(work_mode or "dev").strip().lower()
    if not is_subtask and mode_clean == "council":
        # Multi-agent council debate is at least normal, and complex if architectural/review cues exist
        if score < 1:
            score += 1
        if complex_hits:
            score += 1
        signals.append("参谋深度讨论")
    elif not is_subtask and mode_clean == "goal" and complex_hits:
        score += 1
        signals.append("持久目标推进")

    # Classify deterministically
    if complex_hits and (len(complex_hits) >= 2 or score >= 3 or (len(complex_hits) == 1 and (normal_hits or bullet_count >= 2 or conj_count >= 1))):
        level = "complex"
        matched = complex_hits[:2] + [s for s in signals if s not in complex_hits][:1]
        reason = f"涉及{'、'.join(matched)}，判定为复杂任务"
    elif complex_hits and not simple_hits:
        # Even a single explicit architecture / concurrency / audit cue warrants high effort
        level = "complex"
        reason = f"涉及{complex_hits[0]}，判定为复杂任务"
    elif simple_hits and not complex_hits and not normal_hits and bullet_count < 2 and conj_count == 0 and len(target_text) <= 120:
        level = "simple"
        reason = f"属于{simple_hits[0]}类单点操作，判定为简单任务"
    elif simple_hits and not complex_hits and len(normal_hits) == 0 and len(target_text) <= 80:
        level = "simple"
        reason = f"属于{simple_hits[0]}，判定为简单任务"
    elif not complex_hits and not normal_hits and bullet_count == 0 and conj_count == 0 and len(target_text) <= 24:
        # Very short plain message/question with no implementation or complex cues
        level = "simple"
        reason = "简短单点请求，判定为简单任务"
    else:
        level = "normal"
        if normal_hits:
            reason = f"属于{'、'.join(normal_hits[:2])}，判定为常规任务"
        elif signals:
            reason = f"包含{'、'.join(signals[:2])}，判定为常规任务"
        else:
            reason = "常规协作任务"

    all_signals = complex_hits + normal_hits + simple_hits + signals
    return {
        "level": level,
        "suggested_effort": DIFFICULTY_TO_EFFORT[level],
        "reason": reason,
        "signals": all_signals[:6],
    }


def _select_compatible_effort(
    requested: str,
    supported_efforts: Sequence[str],
) -> Tuple[str, bool, str]:
    """Return `(effective_effort, fallback_applied, fallback_reason)` for a capability list."""
    req = normalize_effort_value(requested)
    if not req:
        return "", False, ""
    supported = [normalize_effort_value(x) for x in supported_efforts if normalize_effort_value(x)]
    if not supported:
        return "", True, f"模型/CLI 未声明可用思考档位，无法传入 {req}，已回退默认设置"
    if req in supported:
        return req, False, ""
    for cand in _EFFORT_FALLBACK_CHAIN.get(req, ()):
        if cand in supported:
            return cand, True, f"当前 CLI/模型不支持 {req}，已降级为 {cand}"
    return "", True, f"当前 CLI/模型不支持 {req}，已回退默认设置"


def resolve_reasoning_effort(
    *,
    agent_type: str,
    member_model_override: str = "",
    group_policy: Optional[Dict[str, Any]] = None,
    message_effort_mode: str = "follow_group",
    message_manual_effort: str = "",
    difficulty: Optional[Dict[str, Any]] = None,
    supports_effort: bool = True,
    supported_efforts: Optional[Sequence[str]] = None,
    capability_note: str = "",
) -> Dict[str, Any]:
    """Resolve final reasoning effort with strict precedence & graceful capability degradation.

    Precedence:
    1. Explicit per-message manual (`message_effort_mode == 'manual'` with valid `message_manual_effort`)
    2. Explicit per-message auto (`message_effort_mode == 'auto'`) -> overrides group switch AND member manual effort
    3. Follow group (`message_effort_mode == 'follow_group'`):
       3a. Member's existing manual effort (`@effort` on `member_model_override`)
       3b. Group auto-effort (`group_policy['auto_effort_enabled'] is True`)
       3c. Disabled / default -> return empty `effective_effort` so original behavior is preserved untouched.
    """
    atype = str(agent_type or "").strip().lower()
    policy = group_policy or {}
    mode = normalize_effort_mode(message_effort_mode)
    msg_manual = normalize_effort_value(message_manual_effort)
    base_model, member_manual = parse_member_model_and_effort(atype, member_model_override)
    embedded_effort = extract_model_embedded_effort(atype, member_model_override)
    diff = difficulty or {}
    suggested = normalize_effort_value(diff.get("suggested_effort"))
    diff_level = str(diff.get("level") or "")
    diff_reason = str(diff.get("reason") or "")

    requested = ""
    source = "default"
    reason = ""

    if mode == "manual" and msg_manual:
        requested = msg_manual
        source = "message_manual"
        reason = f"本次消息手动指定思考强度为 {msg_manual}"
    elif mode == "auto":
        requested = suggested or "medium"
        source = "message_auto"
        reason = diff_reason or f"本次消息强制自动评估，建议 {requested}"
    else:
        # follow_group
        if member_manual:
            requested = member_manual
            source = "member_manual"
            reason = f"沿用成员手动设置的思考强度 {member_manual}"
        elif bool(policy.get("auto_effort_enabled", False)):
            requested = suggested or "medium"
            source = "group_auto"
            reason = diff_reason or f"群聊自动难度评估，建议 {requested}"
        else:
            requested = ""
            source = "default"
            reason = "未启用自动思考强度且无手动指定，沿用原默认设置"

    if not requested:
        return {
            "mode": mode,
            "source": source,
            "difficulty_level": diff_level,
            "suggested_effort": suggested,
            "requested_effort": "",
            "effective_effort": "",
            "fallback_applied": False,
            "fallback_reason": "",
            "reason": reason,
            "supported": bool(supports_effort),
        }

    # Antigravity model IDs that embed an effort suffix (e.g. `gemini-helium-high`)
    # reject conflicting standalone `--effort` flags. Preserve the explicit model selection.
    if atype == "antigravity" and embedded_effort:
        conflict = bool(requested and requested != embedded_effort)
        fb_note = (
            f"模型 {base_model} 已内置思考强度 {embedded_effort}，已保留显式模型选择并跳过冲突的 --effort={requested}"
            if conflict
            else f"模型 {base_model} 已内置思考强度 {embedded_effort}，不再重复传递 --effort"
        )
        return {
            "mode": mode,
            "source": source,
            "difficulty_level": diff_level,
            "suggested_effort": suggested,
            "requested_effort": requested,
            "effective_effort": "",
            "model_embedded_effort": embedded_effort,
            "fallback_applied": conflict,
            "fallback_reason": fb_note,
            "reason": f"{reason}（{fb_note}）",
            "supported": True,
        }

    # Check CLI capability
    if atype not in ("codex", "antigravity") or not supports_effort:
        fb_note = capability_note or f"{atype} CLI 当前不支持思考强度参数，已回退原默认设置"
        return {
            "mode": mode,
            "source": source,
            "difficulty_level": diff_level,
            "suggested_effort": suggested,
            "requested_effort": requested,
            "effective_effort": "",
            "fallback_applied": True,
            "fallback_reason": fb_note,
            "reason": f"{reason}（{fb_note}）",
            "supported": False,
        }

    if supported_efforts is not None:
        effective, fb, fb_reason = _select_compatible_effort(requested, supported_efforts)
    else:
        # Capability list known-supported with default set
        defaults = CODEX_DEFAULT_EFFORTS if atype == "codex" else ANTIGRAVITY_DEFAULT_EFFORTS
        effective, fb, fb_reason = _select_compatible_effort(requested, defaults)

    final_reason = f"{reason}（{fb_reason}）" if fb and fb_reason else reason
    return {
        "mode": mode,
        "source": source,
        "difficulty_level": diff_level,
        "suggested_effort": suggested,
        "requested_effort": requested,
        "effective_effort": effective,
        "fallback_applied": fb,
        "fallback_reason": fb_reason,
        "reason": final_reason,
        "supported": True,
    }


def parse_agy_help_effort_capability(help_text: str) -> Dict[str, Any]:
    """Parse `agy --help` output to detect whether `--effort` is supported and its valid values."""
    text = str(help_text or "")
    if not text or "--effort" not in text:
        return {
            "supported": False,
            "efforts": [],
            "note": "当前 Antigravity CLI 帮助信息未包含 --effort 参数，已回退默认设置",
        }
    # Search line(s) near --effort for explicit choices such as:
    # --effort <level>  Reasoning effort (none, low, medium, high, xhigh, max)
    found: List[str] = []
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if "--effort" in line:
            snippet = " ".join(lines[idx : min(len(lines), idx + 4)]).lower()
            for lv in ANTIGRAVITY_DEFAULT_EFFORTS:
                if re.search(rf"(?<![a-z0-9_-]){re.escape(lv)}(?![a-z0-9_-])", snippet):
                    if lv not in found:
                        found.append(lv)
            break
    if not found:
        # `--effort` flag is present even if values aren't enumerated inline
        found = list(ANTIGRAVITY_DEFAULT_EFFORTS)
    return {
        "supported": True,
        "efforts": found,
        "note": "",
    }


# ---------------------------------------------------------------------------
# B. Strict Error Classification, Quota Pool Matching & Blocking Windows
# ---------------------------------------------------------------------------

_BUDGET_ERR_RE = re.compile(
    r"task_budget_exhausted|budget_exhausted|任务预算已耗尽|任务资金已耗尽|任务调用次数上限|任务额度上限已达到",
    re.I,
)

_AUTH_ERR_RE = re.compile(
    r"invalid\s+credentials?|invalid_api_key|invalid\s+api\s+key|invalid\s+token|token\s+expired|"
    r"unauthorized|forbidden|authentication\s+(?:failed|error|required)|not\s+logged\s+in|"
    r"login\s+required|please\s+login|re-?authenticate|access\s+denied|"
    r"\b(?:401|403)\b|"
    r"凭据无效|无效凭据|未登录|需要登录|登录已过期|鉴权失败|认证失败|身份验证失败|密钥无效",
    re.I,
)

_PROBE_ERR_RE = re.compile(
    r"quota\s+probe\s+unavailable|probe\s+failed|failed\s+to\s+(?:probe|query|fetch)\s+quota|"
    r"app-server\s+无响应|额度探测失败|额度查询失败|无法读取额度|配额接口不可用",
    re.I,
)

_GENUINE_QUOTA_ERR_RE = re.compile(
    r"quota\s+exceeded|exceeded\s+(?:your\s+)?(?:current\s+)?quota|out\s+of\s+quota|"
    r"insufficient_quota|resource_exhausted|resource\s+has\s+been\s+exhausted|"
    r"usage\s+limit(?:\s+reached|\s+exceeded)?|usage\s+cap|"
    r"(?:5[- ]?hour|five[- ]?hour|weekly|daily|monthly|rolling)\s+(?:usage\s+)?limit|"
    r"hit\s+(?:your\s+)?(?:usage|rate|plan)\s+limit|reached\s+(?:your\s+)?(?:usage|plan)\s+limit|"
    r"you['’]?ve\s+hit\s+your\s+limit|limit\s+reached.*(?:try\s+again|reset)|"
    r"额度已用尽|额度用尽|额度不足|配额不足|配额已用尽|配额用尽|用量已达上限|达到使用上限|超出使用上限|已达额度上限",
    re.I,
)

_TRANSIENT_RATE_LIMIT_RE = re.compile(
    r"too\s+many\s+requests|\b429\b|rate[_\s-]?limit|overloaded|server\s+busy|temporarily\s+unavailable|"
    r"限流|请求过于频繁|服务繁忙|稍后再试",
    re.I,
)


def classify_agent_error(error_text: str, *, is_budget_error: bool = False) -> str:
    """Strictly classify agent errors so ONLY genuine subscription quota exhaustion triggers wakeup.

    Returns one of:
      - `task_budget_exhausted`
      - `auth_error`
      - `probe_error`
      - `quota_exhausted`
      - `transient_rate_limit`
      - `other_error`
    """
    if is_budget_error:
        return "task_budget_exhausted"
    low = str(error_text or "").strip()
    if not low:
        return "other_error"
    if _BUDGET_ERR_RE.search(low):
        return "task_budget_exhausted"
    if _AUTH_ERR_RE.search(low):
        return "auth_error"
    if _PROBE_ERR_RE.search(low):
        return "probe_error"
    if _GENUINE_QUOTA_ERR_RE.search(low):
        return "quota_exhausted"
    if _TRANSIENT_RATE_LIMIT_RE.search(low):
        return "transient_rate_limit"
    return "other_error"


def resolve_agent_quota_pool(agent_type: str, model_override: str = "") -> str:
    """Resolve the active subscription quota pool for `(agent_type, model_override)`."""
    atype = str(agent_type or "").strip().lower()
    base_model, _ = parse_member_model_and_effort(atype, model_override)
    low = base_model.lower()
    if atype == "antigravity":
        if any(tok in low for tok in ("claude", "sonnet", "opus", "haiku", "gpt", "openai", "o1", "o3", "o4")):
            return "claude_gpt"
        return "gemini"
    if atype == "codex":
        if "spark" in low:
            return "codex_spark"
        return "codex"
    return atype or "unknown"


def infer_row_pool(agent_type: str, row: Dict[str, Any]) -> str:
    """Determine canonical pool identifier for a quota row."""
    explicit = str(row.get("pool") or "").strip().lower()
    if explicit:
        return explicit
    atype = str(row.get("agent_type") or agent_type or "").strip().lower()
    label = str(row.get("label") or "").lower()
    pool_label = str(row.get("pool_label") or "").lower()
    joined = f"{pool_label} {label}"
    if atype == "antigravity":
        if any(tok in joined for tok in ("claude", "gpt", "anthropic", "openai")):
            return "claude_gpt"
        if any(tok in joined for tok in ("gemini", "google")):
            return "gemini"
        return "gemini"
    if atype == "codex":
        if "spark" in joined:
            return "codex_spark"
        return "codex"
    return atype or "unknown"


def infer_row_window_key(row: Dict[str, Any]) -> str:
    """Normalize a quota row's window identifier (e.g. `5h`, `weekly`, `daily`)."""
    explicit = str(row.get("window_key") or "").strip().lower()
    if explicit:
        return explicit
    mins = row.get("window_minutes")
    if mins is not None:
        try:
            m = int(mins)
            if m <= 360:
                return f"{max(1, round(m / 60))}h" if m % 60 == 0 else f"{m}m"
            if m >= 10000:
                return "weekly"
            if m >= 1400:
                return f"{max(1, round(m / 1440))}d"
        except Exception:
            pass
    label = str(row.get("label") or "").strip().lower()
    if any(k in label for k in ("周", "week", "7d", "7天", "secondary")):
        return "weekly"
    if any(k in label for k in ("5h", "5 小时", "5小时", "5-hour", "five-hour", "primary")):
        return "5h"
    if any(k in label for k in ("日", "day", "24h", "daily")):
        return "daily"
    m = re.search(r"(\d+)\s*(?:h|小时)", label)
    if m:
        return f"{m.group(1)}h"
    clean = re.sub(r"[^a-z0-9_-]+", "_", label).strip("_")
    return clean or "default"


def parse_remaining_pct(row: Dict[str, Any]) -> Optional[float]:
    """Extract numeric remaining percentage (0..100). Prefer exact numeric fields over display strings."""
    for key in ("remaining_pct", "remaining_percent"):
        val = row.get(key)
        if val is not None and val != "":
            try:
                f = float(val)
                return max(0.0, min(100.0, f))
            except Exception:
                pass
    used = row.get("used_pct")
    if used is None:
        used = row.get("used_percent")
    if used is not None and used != "":
        try:
            return max(0.0, min(100.0, 100.0 - float(used)))
        except Exception:
            pass
    rem_str = str(row.get("remaining") or "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", rem_str)
    if m:
        try:
            return max(0.0, min(100.0, float(m.group(1))))
        except Exception:
            pass
    return None


def parse_reset_datetime(row: Dict[str, Any], now: datetime) -> Optional[datetime]:
    """Parse reset timestamp from structured `reset_ts` / `reset_iso` or display `reset_at`."""
    tz = now.tzinfo
    reset_ts = row.get("reset_ts")
    if reset_ts is not None and reset_ts != "":
        try:
            ts = float(reset_ts)
            if ts > 1e12:
                ts /= 1000.0
            if ts > 1e8:
                return datetime.fromtimestamp(ts, tz=tz)
        except Exception:
            pass
    for key in ("reset_iso", "reset_at"):
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        dt = parse_reset_text_datetime(raw, now)
        if dt is not None:
            return dt
    return None


def parse_reset_text_datetime(raw: str, now: datetime) -> Optional[datetime]:
    """Parse ISO-8601, `YYYY-MM-DD HH:MM[:SS]`, `MM-DD HH:MM`, or relative durations."""
    s = str(raw or "").strip()
    if not s:
        return None
    tz = now.tzinfo
    # Relative countdown like `in 2h 15m` or `35m`
    m_rel = re.search(r"(?:in\s+)?(?:(\d+)\s*d(?:ays?)?\s*)?(?:(\d+)\s*h(?:ours?)?\s*)?(?:(\d+)\s*m(?:in(?:ute)?s?)?)", s, re.I)
    if m_rel and any(m_rel.groups()) and not re.search(r"\d{4}-\d{2}-\d{2}", s) and ":" not in s:
        d = int(m_rel.group(1) or 0)
        h = int(m_rel.group(2) or 0)
        mi = int(m_rel.group(3) or 0)
        if d + h + mi > 0:
            return now + timedelta(days=d, hours=h, minutes=mi)
    try:
        iso_s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        else:
            dt = dt.astimezone(tz)
        return dt
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=tz)
        except Exception:
            continue
    m_md = re.match(r"^(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})$", s)
    if m_md:
        try:
            cand = now.replace(
                month=int(m_md.group(1)),
                day=int(m_md.group(2)),
                hour=int(m_md.group(3)),
                minute=int(m_md.group(4)),
                second=0,
                microsecond=0,
            )
            if cand < now - timedelta(days=2):
                cand = cand.replace(year=now.year + 1)
            return cand
        except Exception:
            pass
    m_hm = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m_hm:
        try:
            cand = now.replace(hour=int(m_hm.group(1)), minute=int(m_hm.group(2)), second=0, microsecond=0)
            if cand <= now:
                cand += timedelta(days=1)
            return cand
        except Exception:
            pass
    return None


def filter_rows_for_pool(
    agent_type: str,
    model_override: str,
    quota_rows: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Keep ONLY quota rows applicable to the active `(agent_type, model_override)` pool."""
    atype = str(agent_type or "").strip().lower()
    active_pool = resolve_agent_quota_pool(atype, model_override)
    matched: List[Dict[str, Any]] = []
    for r in quota_rows or []:
        if not isinstance(r, dict):
            continue
        r_pool = infer_row_pool(atype, r)
        if atype == "codex":
            # Main `codex` pool limits apply to all codex models; `codex_spark` only when using spark
            if active_pool == "codex_spark":
                if r_pool in ("codex", "codex_spark"):
                    matched.append(r)
            else:
                if r_pool == "codex":
                    matched.append(r)
        else:
            if r_pool == active_pool:
                matched.append(r)
    return matched


def compute_blocking_wakeup_time(
    *,
    agent_type: str,
    model_override: str,
    quota_rows: Sequence[Dict[str, Any]],
    now: datetime,
    buffer_minutes: int = 3,
    fallback_wait_minutes: int = 60,
    exhausted_threshold_pct: float = 5.0,
) -> Dict[str, Any]:
    """Compute wakeup time from ALL blocking windows on the active model pool.

    CRITICAL RULE:
    When multiple windows on the active pool are blocking (e.g., 5h resets at 11:00 AND
    weekly resets at 22:00), pick the LATEST blocking reset time + buffer (22:03, NOT 11:03!).
    """
    buf = max(0, min(60, int(buffer_minutes)))
    fb = max(5, min(720, int(fallback_wait_minutes)))
    pool = resolve_agent_quota_pool(agent_type, model_override)
    pool_rows = filter_rows_for_pool(agent_type, model_override, quota_rows)

    blocking: List[Dict[str, Any]] = []
    for r in pool_rows:
        rem = parse_remaining_pct(r)
        is_exhausted = bool(r.get("exhausted")) or (rem is not None and rem <= exhausted_threshold_pct)
        if is_exhausted:
            dt = parse_reset_datetime(r, now)
            blocking.append({
                "label": str(r.get("label") or infer_row_window_key(r)),
                "window_key": infer_row_window_key(r),
                "remaining_pct": rem,
                "reset_dt": dt,
            })

    known_future: List[Tuple[datetime, Dict[str, Any]]] = []
    unknown_blocking: List[Dict[str, Any]] = []
    for b in blocking:
        dt = b["reset_dt"]
        if dt is not None and dt > now:
            known_future.append((dt, b))
        else:
            unknown_blocking.append(b)

    if known_future:
        # Pick the LATEST blocking window!
        known_future.sort(key=lambda item: item[0])
        latest_dt, latest_row = known_future[-1]
        wake_dt = latest_dt + timedelta(minutes=buf)
        labels = "、".join(b["label"] for _, b in known_future)
        if unknown_blocking:
            unk_labels = "、".join(b["label"] for b in unknown_blocking)
            reason = (
                f"{pool} 池阻塞窗口（{labels}）最晚于 {latest_dt.strftime('%Y-%m-%d %H:%M')} 重置，"
                f"另有未知重置窗口（{unk_labels}），已预约 +{buf} 分钟后复核"
            )
            return {
                "wakeup_at": wake_dt,
                "known_reset": False,
                "pool": pool,
                "blocking_windows": [b["window_key"] for b in blocking],
                "reason": reason,
            }
        reason = (
            f"{pool} 池阻塞窗口（{labels}）最晚重置时间为 {latest_dt.strftime('%Y-%m-%d %H:%M')}，"
            f"+{buf} 分钟缓冲后自动复核唤醒"
        )
        return {
            "wakeup_at": wake_dt,
            "known_reset": True,
            "pool": pool,
            "blocking_windows": [b["window_key"] for _, b in known_future],
            "reason": reason,
        }

    # No future blocking window reset time found -> bounded fallback check
    wake_dt = now + timedelta(minutes=fb)
    if unknown_blocking:
        unk_labels = "、".join(b["label"] for b in unknown_blocking)
        reason = f"{pool} 池窗口（{unk_labels}）重置时间未知，将在 {fb} 分钟后复查额度"
    else:
        reason = f"未读取到 {pool} 池明确的额度重置时间，将在 {fb} 分钟后复查额度"
    return {
        "wakeup_at": wake_dt,
        "known_reset": False,
        "pool": pool,
        "blocking_windows": [b["window_key"] for b in blocking],
        "reason": reason,
    }


def evaluate_quota_recovery(
    *,
    agent_type: str,
    model_override: str,
    quota_info: Optional[Dict[str, Any]],
    now: datetime,
    buffer_minutes: int = 3,
    fallback_wait_minutes: int = 60,
    min_recovered_pct: float = 1.0,
) -> Dict[str, Any]:
    """Re-verify whether active pool quota has ACTUALLY recovered before invoking a model on wakeup."""
    pool = resolve_agent_quota_pool(agent_type, model_override)
    if not quota_info or not quota_info.get("quota_available"):
        return {
            "recovered": False,
            "reason": f"未能读取 {agent_type}({pool}) 实时额度状态，暂不发起模型调用",
            "next_wakeup_at": now + timedelta(minutes=max(5, int(fallback_wait_minutes))),
            "known_reset": False,
            "pool": pool,
        }
    if quota_info.get("quota_stale"):
        return {
            "recovered": False,
            "reason": f"{agent_type}({pool}) 额度数据已过期，暂不发起模型调用",
            "next_wakeup_at": now + timedelta(minutes=max(5, int(fallback_wait_minutes))),
            "known_reset": False,
            "pool": pool,
        }
    rows = quota_info.get("quota_rows") or []
    pool_rows = filter_rows_for_pool(agent_type, model_override, rows)
    if not pool_rows:
        return {
            "recovered": False,
            "reason": f"未找到 {agent_type}({pool}) 对应模型池的额度窗口，暂不发起模型调用",
            "next_wakeup_at": now + timedelta(minutes=max(5, int(fallback_wait_minutes))),
            "known_reset": False,
            "pool": pool,
        }
    blocking = []
    for r in pool_rows:
        rem = parse_remaining_pct(r)
        if rem is None or rem < min_recovered_pct:
            blocking.append(r)
    if blocking:
        calc = compute_blocking_wakeup_time(
            agent_type=agent_type,
            model_override=model_override,
            quota_rows=pool_rows,
            now=now,
            buffer_minutes=buffer_minutes,
            fallback_wait_minutes=fallback_wait_minutes,
            exhausted_threshold_pct=max(0.0, min_recovered_pct - 0.0001) if min_recovered_pct > 0 else 0.0,
        )
        return {
            "recovered": False,
            "reason": f"{agent_type}({pool}) 仍有窗口未恢复：{calc['reason']}",
            "next_wakeup_at": calc["wakeup_at"],
            "known_reset": calc["known_reset"],
            "pool": pool,
            "blocking_windows": calc["blocking_windows"],
        }
    return {
        "recovered": True,
        "reason": f"{agent_type}({pool}) 全部限制窗口已恢复",
        "next_wakeup_at": None,
        "known_reset": True,
        "pool": pool,
        "blocking_windows": [],
    }


# ---------------------------------------------------------------------------
# C. Task Budget Spec & Window Percentage-Point Accounting
# ---------------------------------------------------------------------------

def make_budget_window_key(agent_type: str, pool: str, window_key: str) -> str:
    return f"{str(agent_type).strip().lower()}:{str(pool).strip().lower()}:{str(window_key).strip().lower()}"


def validate_and_normalize_budget_spec(raw: Any) -> Tuple[Dict[str, Any], str]:
    """Strictly validate & canonicalize optional per-task budget spec.

    Distinguishes omitted/empty (unlimited) from invalid values (e.g. max_calls=0, 0.5, -1,
    or max_pct_points<=0 / >100 / NaN), rejecting invalid inputs instead of silently treating
    them as unlimited. Preserves valid window-only configs with `max_calls=None`.
    """
    empty = {"enabled": False, "max_calls": None, "window_budgets": []}
    if raw is None:
        return (empty, "")
    if not isinstance(raw, dict):
        return (empty, "任务预算参数格式无效（必须为对象）。")

    max_calls: Optional[int] = None
    if "max_calls" in raw:
        mc = raw.get("max_calls")
        if mc is not None and not (isinstance(mc, str) and mc.strip() == ""):
            if isinstance(mc, bool):
                return (empty, "任务调用次数上限（max_calls）必须为正整数（1～10000），不能为布尔值。")
            if isinstance(mc, int):
                iv = mc
            elif isinstance(mc, float):
                if mc != mc or mc in (float("inf"), float("-inf")) or not mc.is_integer():
                    return (empty, f"任务调用次数上限（max_calls={mc}）必须为正整数，不能为小数。")
                iv = int(mc)
            elif isinstance(mc, str):
                s = mc.strip()
                if not re.fullmatch(r"[+-]?\d+", s):
                    return (empty, f"任务调用次数上限（max_calls={s}）必须为正整数（1～10000），留空表示不限制。")
                iv = int(s)
            else:
                return (empty, "任务调用次数上限（max_calls）必须为正整数（1～10000）。")
            if iv < 1 or iv > 10000:
                return (empty, f"任务调用次数上限（max_calls={iv}）超出有效范围，必须为 1～10000 的正整数。")
            max_calls = iv

    window_budgets: List[Dict[str, Any]] = []
    seen_keys = set()
    if "window_budgets" in raw and raw.get("window_budgets") is not None:
        raw_windows = raw.get("window_budgets")
        if not isinstance(raw_windows, list):
            return (empty, "订阅窗口预算（window_budgets）必须为列表。")
        for idx, item in enumerate(raw_windows):
            if not isinstance(item, dict):
                return (empty, f"第 {idx + 1} 条窗口预算格式无效。")
            atype = str(item.get("agent_type") or "").strip().lower()
            if atype not in ("codex", "antigravity"):
                return (empty, f"第 {idx + 1} 条窗口预算的 agent_type 无效（仅支持 codex / antigravity）。")
            pool = str(item.get("pool") or resolve_agent_quota_pool(atype, "")).strip().lower()
            wkey = str(item.get("window_key") or "5h").strip().lower()
            raw_pts = item.get("max_pct_points")
            if isinstance(raw_pts, bool) or raw_pts is None or (isinstance(raw_pts, str) and raw_pts.strip() == ""):
                return (empty, f"第 {idx + 1} 条窗口预算缺少有效的百分点数值（max_pct_points）。")
            try:
                pts = float(raw_pts)
            except Exception:
                return (empty, f"第 {idx + 1} 条窗口预算的百分点数值无效：{raw_pts}。")
            if pts != pts or pts in (float("inf"), float("-inf")) or pts <= 0.0 or pts > 100.0:
                return (empty, f"第 {idx + 1} 条窗口预算的百分点必须大于 0 且不超过 100（当前：{raw_pts}）。")
            pts = round(pts, 3)
            bkey = make_budget_window_key(atype, pool, wkey)
            if bkey in seen_keys:
                continue
            seen_keys.add(bkey)
            label = str(item.get("label") or f"{atype} · {pool} · {wkey}").strip()
            window_budgets.append({
                "budget_key": bkey,
                "agent_type": atype,
                "pool": pool,
                "window_key": wkey,
                "label": label,
                "max_pct_points": pts,
            })

    enabled = bool(max_calls is not None or len(window_budgets) > 0)
    return (
        {
            "enabled": enabled,
            "max_calls": max_calls,
            "window_budgets": window_budgets,
        },
        "",
    )


def normalize_budget_spec(raw: Any) -> Dict[str, Any]:
    """Backwards-compatible wrapper returning normalized spec (raises no exception)."""
    spec, err = validate_and_normalize_budget_spec(raw)
    if err:
        return {"enabled": False, "max_calls": None, "window_budgets": []}
    return spec


def matching_window_budgets_for_call(
    budget_spec: Dict[str, Any],
    agent_type: str,
    model_override: str,
) -> List[Dict[str, Any]]:
    """Return window budget rules that apply to the exact `(agent_type, active_pool)`."""
    if not budget_spec or not budget_spec.get("enabled"):
        return []
    atype = str(agent_type or "").strip().lower()
    active_pool = resolve_agent_quota_pool(atype, model_override)
    out: List[Dict[str, Any]] = []
    for wb in budget_spec.get("window_budgets") or []:
        if wb.get("agent_type") != atype:
            continue
        wb_pool = str(wb.get("pool") or "").strip().lower()
        if atype == "codex" and active_pool == "codex_spark" and wb_pool in ("codex", "codex_spark"):
            out.append(wb)
        elif wb_pool == active_pool:
            out.append(wb)
    return out


def init_budget_state(budget_spec: Dict[str, Any]) -> Dict[str, Any]:
    windows: Dict[str, Dict[str, Any]] = {}
    for wb in budget_spec.get("window_budgets") or []:
        bkey = wb["budget_key"]
        windows[bkey] = {
            "budget_key": bkey,
            "agent_type": wb["agent_type"],
            "pool": wb["pool"],
            "window_key": wb["window_key"],
            "label": wb["label"],
            "max_pct_points": float(wb["max_pct_points"]),
            "carried_used_pct_points": 0.0,
            "used_pct_points": 0.0,
            "baseline_remaining_pct": None,
            "baseline_reset_ts": None,
            "last_remaining_pct": None,
            "last_checked_at": "",
            "status": "pending",
            "status_reason": "",
        }
    return {
        "windows": windows,
        "topup_history": [],
    }


def evaluate_window_budget_with_quota(
    *,
    budget_spec: Dict[str, Any],
    budget_state: Dict[str, Any],
    agent_type: str,
    model_override: str,
    quota_info: Optional[Dict[str, Any]],
    now: datetime,
    phase: str = "pre",
) -> Dict[str, Any]:
    """Update window percentage-point accounting from numeric quota info and decide allow/pause.

    - Strictly uses numeric `remaining_pct` (never rounded display strings).
    - Unknown / errored / stale / missing window / cross-window reset => `status = 'paused_untrackable'`
      (NEVER treated as free!).
    - Reached or exceeded `max_pct_points` => `status = 'paused_budget'` (NEVER bypassed by wakeup!).
    """
    applicable = matching_window_budgets_for_call(budget_spec, agent_type, model_override)
    if not applicable:
        return {"ok": True, "pause_kind": "", "pause_reason": "", "budget_state": budget_state}

    state = {
        "windows": {k: dict(v) for k, v in (budget_state.get("windows") or {}).items()},
        "topup_history": list(budget_state.get("topup_history") or []),
    }
    now_str = now.isoformat(timespec="seconds")

    # Validate quota probe health first
    if not quota_info or not quota_info.get("quota_available"):
        msg = f"无法获取 {agent_type} 实时订阅额度（{quota_info.get('quota_status') if isinstance(quota_info, dict) else '探测失败'}），为防止超出任务预算已暂停，不按免费放行。"
        for wb in applicable:
            w = state["windows"].setdefault(wb["budget_key"], init_budget_state({"window_budgets": [wb]})["windows"][wb["budget_key"]])
            w["status"] = "untrackable"
            w["status_reason"] = msg
            w["last_checked_at"] = now_str
        return {"ok": False, "pause_kind": "paused_untrackable", "pause_reason": msg, "budget_state": state}

    if quota_info.get("quota_stale"):
        msg = f"{agent_type} 订阅额度数据已过期（stale），无法可靠核算任务预算百分点，已暂停等待刷新。"
        for wb in applicable:
            w = state["windows"].setdefault(wb["budget_key"], init_budget_state({"window_budgets": [wb]})["windows"][wb["budget_key"]])
            w["status"] = "untrackable"
            w["status_reason"] = msg
            w["last_checked_at"] = now_str
        return {"ok": False, "pause_kind": "paused_untrackable", "pause_reason": msg, "budget_state": state}

    rows = quota_info.get("quota_rows") or []
    pool_rows = filter_rows_for_pool(agent_type, model_override, rows)
    rows_by_wkey: Dict[str, Dict[str, Any]] = {}
    for r in pool_rows:
        rows_by_wkey[infer_row_window_key(r)] = r

    pause_kind = ""
    pause_reason = ""

    for wb in applicable:
        bkey = wb["budget_key"]
        wkey = wb["window_key"]
        w = state["windows"].setdefault(bkey, init_budget_state({"window_budgets": [wb]})["windows"][bkey])
        w["max_pct_points"] = float(wb["max_pct_points"])
        w["last_checked_at"] = now_str

        row = rows_by_wkey.get(wkey)
        if row is None:
            msg = f"未找到 {wb['label']} 对应的订阅窗口数值，无法可靠核算任务预算，已暂停。"
            w["status"] = "untrackable"
            w["status_reason"] = msg
            if not pause_kind:
                pause_kind = "paused_untrackable"
                pause_reason = msg
            continue

        curr_rem = parse_remaining_pct(row)
        if curr_rem is None:
            msg = f"{wb['label']} 缺少有效数值剩余百分比，无法核算任务预算，已暂停。"
            w["status"] = "untrackable"
            w["status_reason"] = msg
            if not pause_kind:
                pause_kind = "paused_untrackable"
                pause_reason = msg
            continue

        reset_dt = parse_reset_datetime(row, now)
        curr_reset_ts = reset_dt.timestamp() if reset_dt is not None else None

        base_rem = w.get("baseline_remaining_pct")
        base_reset = w.get("baseline_reset_ts")
        last_rem = w.get("last_remaining_pct")
        carried = float(w.get("carried_used_pct_points") or 0.0)

        if base_rem is None:
            # First live baseline capture (or freshly rebased after explicit user top-up)
            w["baseline_remaining_pct"] = round(curr_rem, 4)
            w["baseline_reset_ts"] = curr_reset_ts
            w["last_remaining_pct"] = round(curr_rem, 4)
            used = round(carried, 4)
            w["used_pct_points"] = used
        else:
            # Detect window reset or upward jump that breaks single-window delta accounting
            reset_changed = (
                base_reset is not None
                and curr_reset_ts is not None
                and abs(curr_reset_ts - float(base_reset)) > 120.0
            )
            jumped_up = last_rem is not None and curr_rem > float(last_rem) + 0.5
            if reset_changed or jumped_up:
                msg = (
                    f"{wb['label']} 订阅窗口已发生重置（基线 {base_rem:.1f}% → 当前 {curr_rem:.1f}%），"
                    f"已保留先前消耗 {float(w.get('used_pct_points') or 0.0):.2f} 个百分点，无法跨窗口可靠续算，已暂停等待用户确认或追加。"
                )
                w["status"] = "untrackable"
                w["status_reason"] = msg
                if not pause_kind:
                    pause_kind = "paused_untrackable"
                    pause_reason = msg
                continue

            delta_from_base = max(0.0, float(base_rem) - curr_rem)
            used = round(carried + delta_from_base, 4)
            w["used_pct_points"] = used
            w["last_remaining_pct"] = round(curr_rem, 4)

        limit_pts = float(w["max_pct_points"])
        if w["used_pct_points"] >= limit_pts - 1e-6:
            msg = (
                f"用户设定的任务预算上限已达到：{wb['label']} 已消耗约 "
                f"{w['used_pct_points']:.2f} / {limit_pts:.2f} 个百分点（当前窗口剩余 {curr_rem:.1f}%），任务已自动暂停。"
            )
            w["status"] = "exhausted"
            w["status_reason"] = msg
            # Budget exhaustion ALWAYS takes priority over untrackable on another window
            pause_kind = "paused_budget"
            pause_reason = msg
        else:
            w["status"] = "ok"
            w["status_reason"] = ""

    return {
        "ok": not bool(pause_kind),
        "pause_kind": pause_kind,
        "pause_reason": pause_reason,
        "budget_state": state,
    }
