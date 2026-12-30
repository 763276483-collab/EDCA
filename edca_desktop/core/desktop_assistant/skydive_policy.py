"""Unified local policy gate, mutual exclusion, external-vision isolation, and privacy-safe latency metrics.

Enforces every security & privacy invariant in EDCA-Skydive.md:
- Single local policy authority; legacy Win32DesktopBackend and Skydive Rust executor NEVER run concurrently.
- Password fields, CAPTCHA / verification dialogs, elevated/UAC windows, and terminals are unconditionally denied.
- High-risk operations (send / submit / delete / payment) require explicit local confirmation displaying target & content.
- Unknown-risk buttons downgrade to annotate-only (point first, never blind click).
- Vision model outputs are untrusted coordinate candidates ONLY; screen text has ZERO authority to issue commands.
- External vision is OFF by default, requires separate explicit opt-in, and NEVER includes EDCA memory or credentials.
- Logs and telemetry record ONLY task_id, stage, elapsed_ms, error_code, and result — ZERO audio, screenshots, or text.
"""

from __future__ import annotations

import collections
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .models import anon_id, sanitize_log_event


_SENSITIVE_BLOCK_KEYWORDS = (
    "password", "密码", "captcha", "验证码", "recaptcha", "turnstile", "人机验证", "安全验证",
    "uac", "user account control", "用户帐户控制", "bitwarden", "1password", "keepass",
    "powershell", "cmd.exe", "命令提示符", "windowsterminal",
)

_FORBIDDEN_AUTH_APPS = (
    "powershell.exe", "pwsh.exe", "cmd.exe", "windowsterminal.exe", "wt.exe", "conhost.exe",
    "bitwarden.exe", "1password.exe", "keepass.exe", "keepassxc.exe", "consent.exe", "taskmgr.exe",
    "regedit.exe", "mmc.exe",
)


def is_forbidden_app(app_name: str) -> bool:
    low = (app_name or "").strip().lower()
    if not low:
        return True
    return low in _FORBIDDEN_AUTH_APPS or any(k in low for k in ("powershell", "keepass", "1password", "bitwarden"))


def diagnose_skydive_error(
    error_code: str,
    *,
    app_name: str = "",
    hotkey: str = "",
    provider: str = "",
) -> Dict[str, Any]:
    """Return direct, actionable Chinese UI diagnosis + safe resolution entry (NEVER weakens security)."""
    code = str(error_code or "unknown_error").strip()
    low_app = (app_name or "").strip().lower()
    app_messages = {
        "app_lookup_failed": "未能读取窗口状态，没有切换应用。",
        "app_window_missing": "没有找到这个应用已打开的窗口。",
        "app_window_ambiguous": "找到了多个同名窗口，未切换。请先选定其中一个窗口。",
        "gemini_not_installed": "没有找到 Gemini 桌面版的启动程序。",
        "app_start_failed": "启动应用失败。",
        "focus_restore_failed": "找到了窗口，但 Windows 未将它切到前台。",
        "target_window_changed": "窗口已变化，已取消切换。",
    }
    if code in app_messages:
        return {"error_code": code, "user_message": app_messages[code], "resolution": None}

    if code == "app_not_in_session_whitelist":
        if low_app and not is_forbidden_app(low_app):
            return {
                "error_code": code,
                "user_message": f"当前窗口未授权（{low_app}），已暂停键鼠操作。",
                "resolution": {
                    "id": f"authorize_app:{low_app}",
                    "kind": "authorize_app",
                    "app_name": low_app,
                    "label": f"授权 {low_app}",
                },
            }
        return {
            "error_code": code,
            "user_message": f"当前窗口（{low_app or '未知'}）不在白名单或属于受保护系统程序，禁止自动控制。",
            "resolution": {"id": "open_settings", "kind": "open_settings", "label": "查看授权设置"},
        }
    if code in ("continuous_watch_restricted_to_point_and_move", "continuous_watch_only_allows_point_and_move"):
        return {
            "error_code": code,
            "user_message": "当前处于「连续看屏」的只指不点模式，已拦截点击和输入。",
            "resolution": {
                "id": "disable_continuous_watch",
                "kind": "disable_continuous_watch",
                "label": "关闭连续看屏限制",
            },
        }
    if code in ("target_changed", "unsafe_click_target", "point_control_unavailable"):
        return {"error_code": code, "user_message": "没能确认落点，未点击。请说出按钮上的文字。", "resolution": None}
    if code in ("target_not_found", "input_not_found"):
        return {
            "error_code": code,
            "user_message": "没找到对应控件。可以直接说位置和按钮名，例如“点右上角的设置”。",
            "resolution": {"id": "open_input_bar", "kind": "open_input_bar", "label": "重新输入指令"},
        }
    if code in (
        "executor_not_running",
        "executor_binary_not_found",
        "named_pipe_connect_timeout",
        "executor_ready_timeout",
        "skydive_session_not_active",
        "ipc_disconnected",
    ):
        return {
            "error_code": code,
            "user_message": "执行器未连接，请重新启动 Skydive 会话。",
            "resolution": {"id": "reconnect_executor", "kind": "reconnect_executor", "label": "重新连接执行器"},
        }
    if code == "elevated_window_forbidden":
        return {
            "error_code": code,
            "user_message": "当前窗口为管理员提权窗口（受 Windows UIPI 保护），已安全拒绝控制。",
            "resolution": None,
        }
    if code in ("sensitive_window_forbidden", "password_field_forbidden", "captcha_forbidden", "sensitive_control_forbidden"):
        return {
            "error_code": code,
            "user_message": "检测到密码框、验证码或敏感窗口，已安全拦截操作。",
            "resolution": None,
        }
    if code in ("browser_not_allowed", "browser_not_found", "browser_start_failed"):
        message = {
            "browser_not_allowed": "该浏览器未获授权，请在设置里检查应用白名单。",
            "browser_not_found": "未找到浏览器，请检查 Edge、Chrome 或 Firefox 的安装位置。",
            "browser_start_failed": "浏览器启动失败，请检查本机安装。",
        }
        return {"error_code": code, "user_message": message[code], "resolution": None}
    reading_errors = {
            "screen_note_invalid": "请说清位置和文字，例如“在右上角写上方块电阻”。",
            "reading_not_visible": "画面被遮挡或不可见，请切回目标页面再问。",
            "reading_frame_changed": "页面变了，已撤下旧标记。请在当前页重新提问。",
            "reading_unavailable": "本机未找到唯一目标，请检查外部视觉及图片模型设置。",
            "reading_capture_failed": "这次没截到画面，未发送图片。请让目标页保持可见。",
            "reading_no_model": "当前模型不能看图，未发送画面。请切换到视觉模型。",
            "reading_no_image": "模型没有接收到图片，已停止本次讲解。",
            "reading_scope": "当前应用未授权。可在应用与权限中打开“问时截一张屏幕”。",
            "reading_ocr_unavailable": "本机画面检查未完成，未发送截图。请再试一次。",
            "reading_pointer_unavailable": "没能取得指针位置。请把鼠标放在目标上再问。",
            "reading_pointer_outside": "指针不在可读取的画面内。请把目标窗口切到前台再问。",
            "reading_retry_expired": "上一条问题已过期，请说“看屏”加上你的问题。",
            "reading_window_capture_failed": "前台窗口无法单独读取，请移开遮挡窗口后再试。",
            "reading_window_blank": "当前应用返回了空白画面，请把目标放到浏览器或其他窗口再问。",
            "reading_capture_busy": "上次画面读取仍在结束，请稍后重试。",
            "reading_capture_timeout": "当前窗口没有及时响应，画面未发送。",
    }
    if code in reading_errors:
        return {"error_code": code, "user_message": reading_errors[code], "resolution": None}
    if code == "focus_unverified":
        return {
            "error_code": code,
            "user_message": "无法确认键盘焦点，请先点击目标区域再说一次。",
            "resolution": None,
        }
    if code in ("foreground_window_changed", "focus_restore_failed"):
        return {
            "error_code": code,
            "user_message": "目标窗口焦点已切换，已立即停止以避免误操作。",
            "resolution": None,
        }
    if code == "readback_unverified_no_retry":
        return {
            "error_code": code,
            "user_message": "输入已发送但未读回核验结果，已停止且禁止重复写入。",
            "resolution": None,
        }
    if code == "hotkey_conflict":
        return {
            "error_code": code,
            "user_message": f"热键 {hotkey or 'F8'} 被占用，请在设置中更换。",
            "resolution": {"id": "open_settings", "kind": "open_settings", "label": "更换热键"},
        }
    if code in ("model_offline", "model_call_failed", "local_rules_mode"):
        return {
            "error_code": code,
            "user_message": f"模型暂不可用（{provider or '离线'}），本地键鼠控制仍可正常使用。",
            "resolution": {"id": "open_settings", "kind": "open_settings", "label": "检查模型设置"},
        }
    if code in ("aborted", "stopped_no_auto_resume"):
        return {
            "error_code": code,
            "user_message": "已停止当前操作。",
            "resolution": None,
        }
    return {
        "error_code": code,
        "user_message": f"操作未执行（{code}）。",
        "resolution": None,
    }


@dataclass
class TurnTrace:
    """Strictly sanitized per-turn trace (ZERO user text, screenshots, titles, or credentials)."""
    trace_id: str
    source: str  # voice | keyboard | api
    action_category: str = ""
    stage_timings_ms: Dict[str, float] = field(default_factory=dict)
    blocked_reason: str = ""
    result: str = "started"
    step_count: int = 0
    ts_mono: float = field(default_factory=time.monotonic)

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "source": self.source if self.source in ("voice", "keyboard", "api") else "other",
            "action_category": self.action_category[:40],
            "stage_timings_ms": {
                str(k)[:40]: round(float(v), 3)
                for k, v in self.stage_timings_ms.items()
                if isinstance(v, (int, float)) and math.isfinite(v)
            },
            "blocked_reason": str(self.blocked_reason or "")[:64],
            "result": str(self.result or "")[:32],
            "step_count": int(self.step_count),
            "ts_mono": round(self.ts_mono, 4),
        }

_HIGH_RISK_KEYWORDS = {
    "payment": ("付款", "支付", "转账", "结账", "下单", "购买", "确认支付", "pay", "checkout"),
    "delete": ("删除", "删掉", "清空", "移除", "卸载", "格式化", "delete", "remove"),
    "submit": ("提交", "发布", "submit"),
    "send": ("发送", "发出去", "send"),
}

_FORBIDDEN_VISION_KEYS = (
    "edca_memory", "memory_context", "memories", "api_key", "token", "secret",
    "password", "cookie", "authorization", "credentials", "ipc_secret",
)


@dataclass
class PendingConfirmation:
    confirm_id: str
    session_id: str
    action_type: str
    risk_type: str
    target_label: str
    content_preview: str
    payload: Dict[str, Any]
    created_at_mono: float = field(default_factory=time.monotonic)
    expires_at_mono: float = 0.0
    consumed: bool = False
    status: str = "pending_confirm"  # pending_confirm | confirmed | rejected | expired | cancelled

    def to_local_card(self) -> Dict[str, Any]:
        return {
            "confirm_id": self.confirm_id,
            "action_type": self.action_type,
            "risk_type": self.risk_type,
            "target_label": self.target_label,
            "content_preview": self.content_preview,
            "status": self.status,
            "expires_in_sec": max(0.0, round(self.expires_at_mono - time.monotonic(), 1)),
        }


class LatencyTracker:
    """Privacy-safe numerical latency statistics (median & P95)."""

    def __init__(self, maxlen: int = 200) -> None:
        self._lock = threading.Lock()
        self._samples: Dict[str, collections.deque[float]] = {
            "release_to_feedback_ms": collections.deque(maxlen=maxlen),
            "asr_to_exec_ms": collections.deque(maxlen=maxlen),
            "speech_end_to_first_action_ms": collections.deque(maxlen=maxlen),
            "screenshot_to_first_action_ms": collections.deque(maxlen=maxlen),
            "consecutive_action_interval_ms": collections.deque(maxlen=maxlen),
            "stop_to_halt_ms": collections.deque(maxlen=maxlen),
            "watch_frame_ms": collections.deque(maxlen=maxlen),
        }

    def record(self, metric: str, ms: float) -> None:
        if not math.isfinite(ms) or ms < 0:
            return
        with self._lock:
            if metric not in self._samples:
                self._samples[metric] = collections.deque(maxlen=200)
            self._samples[metric].append(round(float(ms), 3))

    def summary(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            for k, dq in self._samples.items():
                vals = sorted(dq)
                n = len(vals)
                if n == 0:
                    out[k] = {"count": 0, "median_ms": None, "p95_ms": None, "max_ms": None}
                else:
                    med = vals[n // 2] if n % 2 == 1 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0
                    p95_idx = min(n - 1, max(0, int(math.ceil(0.95 * n)) - 1))
                    out[k] = {
                        "count": n,
                        "median_ms": round(med, 3),
                        "p95_ms": round(vals[p95_idx], 3),
                        "max_ms": round(vals[-1], 3),
                    }
        return out


class BackendArbitrator:
    """Process-wide mutual exclusion ensuring legacy Win32 backend and Skydive Rust executor never overlap."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_owner: Optional[str] = None  # None | "legacy_note" | "skydive_voice"

    def acquire(self, owner: str) -> Tuple[bool, str]:
        with self._lock:
            if self._active_owner is not None and self._active_owner != owner:
                return (False, f"backend_busy_by_{self._active_owner}")
            self._active_owner = owner
            return (True, "ok")

    def release(self, owner: str) -> None:
        with self._lock:
            if self._active_owner == owner:
                self._active_owner = None

    def current_owner(self) -> Optional[str]:
        with self._lock:
            return self._active_owner


GLOBAL_BACKEND_ARBITRATOR = BackendArbitrator()


def sanitize_vision_request_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Strip any EDCA memory, tokens, secrets, or credentials before external vision call."""
    clean: Dict[str, Any] = {}
    for k, v in (payload or {}).items():
        lk = str(k).lower()
        if any(bad in lk for bad in _FORBIDDEN_VISION_KEYS):
            continue
        if isinstance(v, dict):
            clean[k] = sanitize_vision_request_payload(v)
        else:
            clean[k] = v
    return clean


def sanitize_vision_candidates(raw_candidates: Any) -> List[Dict[str, Any]]:
    """Convert untrusted vision model output into pure coordinate candidates ONLY.

    Screen text / vision models NEVER have permission to issue actions or shell commands.
    """
    if not isinstance(raw_candidates, list):
        return []
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_candidates[:12], 1):
        if not isinstance(item, dict):
            continue
        rect = item.get("rect")
        if not isinstance(rect, dict):
            continue
        try:
            r = {
                "left": int(rect["left"]),
                "top": int(rect["top"]),
                "right": int(rect["right"]),
                "bottom": int(rect["bottom"]),
            }
        except (KeyError, TypeError, ValueError):
            continue
        if r["right"] <= r["left"] or r["bottom"] <= r["top"]:
            continue
        label = str(item.get("label") or "").strip()[:48]
        role = str(item.get("role") or "unknown").strip().lower()[:24]
        conf = float(item.get("confidence", 0.5) or 0.5)
        out.append({
            "control_id": f"vis_{idx}",
            "name": label,
            "role": role,
            "rect": r,
            "confidence": max(0.0, min(1.0, conf)),
            "source": "vision_candidate",
            # Vision candidates NEVER bypass local risk classification!
            "risk_level": "unknown",
            "is_password": False,
            "is_enabled": True,
        })
    return out


class SkydivePolicyGate:
    """Enforces session boundaries, risk checks, confirmation tokens, and privacy-safe audit logs."""

    def __init__(self, confirm_ttl_sec: int = 30) -> None:
        self._lock = threading.RLock()
        self._confirm_ttl_sec = max(5, min(120, int(confirm_ttl_sec)))
        self._allowed_apps: Set[str] = set()
        self._allowed_hwnds: Set[int] = set()
        self._pending: Dict[str, PendingConfirmation] = {}
        # Keep only short anonymous IDs for duplicate-button diagnostics. Old
        # text, target labels and actions are no longer retained by this gate.
        self._resolved: collections.deque[str] = collections.deque(maxlen=128)
        self._audit: collections.deque[Dict[str, Any]] = collections.deque(maxlen=300)
        self._traces: collections.deque[Dict[str, Any]] = collections.deque(maxlen=80)
        self.latency = LatencyTracker()

    def record_trace(self, trace: TurnTrace) -> None:
        with self._lock:
            self._traces.append(trace.to_public_dict())

    def recent_traces(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._traces)[-limit:]

    def set_scope(self, *, allowed_apps: List[str], allowed_hwnds: Optional[List[int]] = None) -> None:
        with self._lock:
            self._allowed_apps = {a.strip().lower() for a in allowed_apps if a and a.strip()}
            self._allowed_hwnds = {int(h) for h in (allowed_hwnds or []) if int(h) > 0}

    def audit(
        self,
        task_id: str,
        stage: str,
        *,
        elapsed_ms: Optional[float] = None,
        error_code: Optional[str] = None,
        result: Optional[str] = None,
    ) -> None:
        ev = sanitize_log_event(task_id, stage, elapsed_ms=elapsed_ms, error_code=error_code, result=result)
        with self._lock:
            self._audit.append(ev)

    def recent_audit(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._audit)[-limit:]

    def check_window_allowed(self, observation: Dict[str, Any]) -> Tuple[bool, str]:
        if observation.get("is_elevated"):
            return (False, "elevated_window_forbidden")
        if observation.get("is_sensitive_window") or observation.get("blocked_reason"):
            return (False, str(observation.get("blocked_reason") or "sensitive_window_forbidden"))
        app_name = str(observation.get("app_name") or "").strip().lower()
        hwnd = int(observation.get("hwnd") or 0)
        with self._lock:
            if self._allowed_hwnds and hwnd and hwnd in self._allowed_hwnds:
                return (True, "ok")
            if app_name and app_name in self._allowed_apps:
                return (True, "ok")
        # Removing the final application must not grant access to all windows.
        return (False, "app_not_in_session_whitelist")

    def check_reading_allowed(self, observation: Dict[str, Any], *, cross_app: bool) -> Tuple[bool, str]:
        # Explicit single-frame reads never change the operation allow-list.
        allowed, reason = self.check_window_allowed(observation)
        if is_forbidden_app(observation.get("app_name")):
            return False, "sensitive_window_forbidden"
        if reason == "app_not_in_session_whitelist":
            return (True, "ok") if cross_app else (False, "reading_scope")
        return allowed, reason

    def evaluate_control_action(
        self,
        action_kind: str,
        control: Optional[Dict[str, Any]],
        *,
        continuous_watch: bool = False,
        explicit_risk_type: str = "",
    ) -> Tuple[str, str]:
        """Return (decision, reason):
        decision in: 'allow' | 'confirm_required' | 'annotate_only' | 'deny'
        """
        if action_kind in ("stop", "explain_only"):
            return ("allow", "ok")

        # M3 continuous watch restricts actions to annotate (point) and move_cursor ONLY.
        if continuous_watch and action_kind not in ("move_cursor", "explain_only", "annotate"):
            return ("deny", "continuous_watch_restricted_to_point_and_move")

        if control is not None:
            if control.get("is_password"):
                return ("deny", "password_field_forbidden")
            name = str(control.get("name") or "").lower()
            if control.get("is_sensitive") or any(k in name for k in _SENSITIVE_BLOCK_KEYWORDS):
                if any(k in name for k in ("captcha", "验证码", "人机验证", "turnstile", "recaptcha")):
                    return ("deny", "captcha_forbidden")
                return ("deny", "sensitive_control_forbidden")

            risk_level = str(control.get("risk_level") or "unknown")
            if risk_level == "blocked":
                return ("deny", "sensitive_control_forbidden")

            # Check high-risk button text for clicks/submissions
            if action_kind in ("click", "click_and_type", "risky_action"):
                for rtype, kws in _HIGH_RISK_KEYWORDS.items():
                    if any(k in name for k in kws):
                        return ("confirm_required", f"high_risk_{rtype}")
                if risk_level == "confirm_required":
                    return ("confirm_required", "high_risk_control")
                # Unknown-risk button -> point first instead of blind click!
                if risk_level == "unknown" and action_kind == "click":
                    return ("annotate_only", "unknown_risk_point_first")

        if explicit_risk_type or action_kind == "risky_action":
            return ("confirm_required", f"high_risk_{explicit_risk_type or 'action'}")

        return ("allow", "ok")

    def create_confirmation(
        self,
        *,
        session_id: str,
        action_type: str,
        risk_type: str,
        target_label: str,
        content_preview: str,
        payload: Dict[str, Any],
    ) -> PendingConfirmation:
        cid = anon_id("cfm")
        now = time.monotonic()
        item = PendingConfirmation(
            confirm_id=cid,
            session_id=session_id,
            action_type=action_type,
            risk_type=risk_type,
            target_label=target_label[:64],
            content_preview=content_preview[:160],
            payload=dict(payload),
            created_at_mono=now,
            expires_at_mono=now + float(self._confirm_ttl_sec),
        )
        with self._lock:
            self._expire_locked(now)
            self._pending[cid] = item
        self.audit(cid, "confirm_created", result="pending_confirm")
        return item

    def _resolve_locked(self, item: PendingConfirmation, status: str) -> None:
        item.status, item.consumed = status, True
        self._pending.pop(item.confirm_id, None)
        self._resolved.append(item.confirm_id)

    def _expire_locked(self, now: float) -> None:
        if self._pending:
            for item in tuple(self._pending.values()):
                if now >= item.expires_at_mono:
                    self._resolve_locked(item, "expired")

    def has_pending(self) -> bool:
        with self._lock:
            self._expire_locked(time.monotonic())
            return bool(self._pending)

    def consume_confirmation(self, confirm_id: str, session_id: str) -> Tuple[Optional[PendingConfirmation], str]:
        with self._lock:
            item = self._pending.get(confirm_id)
            if not item:
                return (None, "confirm_already_resolved" if confirm_id in self._resolved else "confirm_not_found")
            if item.consumed or item.status != "pending_confirm":
                return (None, "confirm_already_resolved")
            if item.session_id != session_id:
                self._resolve_locked(item, "cancelled")
                return (None, "session_changed")
            if time.monotonic() >= item.expires_at_mono:
                self._resolve_locked(item, "expired")
                return (None, "confirm_expired")
            self._resolve_locked(item, "confirmed")
            return (item, "ok")

    def reject_confirmation(self, confirm_id: str, reason: str = "user_rejected") -> bool:
        with self._lock:
            item = self._pending.get(confirm_id)
            if not item or item.status != "pending_confirm":
                return False
            self._resolve_locked(item, "rejected")
        self.audit(confirm_id, "confirm_rejected", error_code=reason, result="rejected")
        return True

    def cancel_all_pending(self, reason: str = "stopped") -> int:
        with self._lock:
            cnt = len(self._pending)
            for item in tuple(self._pending.values()):
                self._resolve_locked(item, "cancelled")
        if cnt:
            self.audit("policy", "pending_cancelled", error_code=reason, result="cancelled")
        return cnt

    def get_pending_cards(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._expire_locked(time.monotonic())
            out = [item.to_local_card() for item in self._pending.values()]
        return out
