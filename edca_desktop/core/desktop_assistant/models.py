"""Data models, multi-monitor DPI coordinate helpers, and privacy-safe logging."""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CONFIG: Dict[str, Any] = {
    "desktop_assistant_enabled": False,
    "desktop_assistant_remote_enabled": False,
    "desktop_assistant_remote_propose_enabled": False,
    "desktop_assistant_mode": "chat_only",  # chat_only | point_only | allow_control
    "desktop_assistant_use_memory": False,
    "desktop_assistant_hotkey": "Ctrl+Alt+Esc",
    "desktop_assistant_confirm_ttl_sec": 30,
    "desktop_assistant_executor_idle_sec": 60,
    "desktop_assistant_overlay_pos": None,  # {"x": int, "y": int, "w": int, "h": int}
    # Skydive trimmed SayHand Rust voice-control engine (OFF / rollbackable to legacy_note)
    "desktop_assistant_engine": "legacy_note",  # legacy_note | skydive_voice
    "desktop_assistant_ptt_hotkey": "F8",
    "desktop_assistant_continuous_voice": False,
    "desktop_assistant_external_vision": False,
    "desktop_assistant_continuous_watch": False,
    "desktop_assistant_allowed_apps": ["notepad.exe", "msedge.exe", "chrome.exe", "firefox.exe", "python.exe", "pythonw.exe"],
    # Skydive model provider config (non-secret; API keys live strictly in Windows Credential Manager)
    "desktop_assistant_model_provider": "local_rules",  # local_rules | codex | antigravity | dsh | minimax | openai_compatible
    "desktop_assistant_model_name": "",
    "desktop_assistant_model_effort": "",  # "" | none | minimal | low | medium | high | xhigh | max
    "desktop_assistant_model_service_tier": "",  # "" | default | fast
    "desktop_assistant_model_base_url": "",
    "desktop_assistant_vision_model": "",
    "desktop_assistant_bar_layout": None,  # {"x": int, "y": int, "width": int}
}

VALID_MODES = ("chat_only", "point_only", "allow_control")
VALID_ENGINES = ("legacy_note", "skydive_voice")
VALID_MODEL_PROVIDERS = ("local_rules", "codex", "antigravity", "dsh", "minimax", "openai_compatible")
VALID_MODEL_EFFORTS = ("", "none", "minimal", "low", "medium", "high", "xhigh", "max")
VALID_SERVICE_TIERS = ("", "default", "fast")
VALID_SOURCES = ("local_demo", "codex", "chatgpt_tool")
VALID_INTENTS = ("fill_blank_note",)
VALID_RESULT_STATUSES = (
    "pending_confirm",
    "verified",
    "paused",
    "failed",
    "unknown",
    "rejected",
    "expired",
    "cancelled",
)


@dataclass
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> Tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def to_dict(self) -> Dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Rect":
        return cls(
            left=int(data["left"]),
            top=int(data["top"]),
            right=int(data["right"]),
            bottom=int(data["bottom"]),
        )


@dataclass
class MonitorInfo:
    monitor_id: str
    bounds: Rect  # physical pixels (may include negative coordinates)
    work_area: Rect  # physical pixels excluding taskbar
    dpi_x: int = 96
    dpi_y: int = 96
    primary: bool = False

    @property
    def scale_x(self) -> float:
        return max(0.5, float(self.dpi_x) / 96.0)

    @property
    def scale_y(self) -> float:
        return max(0.5, float(self.dpi_y) / 96.0)

    def logical_to_physical(self, lx: float, ly: float) -> Tuple[int, int]:
        px = self.bounds.left + int(round(lx * self.scale_x))
        py = self.bounds.top + int(round(ly * self.scale_y))
        return (px, py)

    def physical_to_logical(self, px: int, py: int) -> Tuple[float, float]:
        lx = (px - self.bounds.left) / self.scale_x
        ly = (py - self.bounds.top) / self.scale_y
        return (lx, ly)


def find_monitor_for_point(monitors: List[MonitorInfo], px: int, py: int) -> Optional[MonitorInfo]:
    for m in monitors:
        if m.bounds.contains(px, py):
            return m
    for m in monitors:
        if m.primary:
            return m
    return monitors[0] if monitors else None


def find_monitor_for_rect(monitors: List[MonitorInfo], rect: Rect) -> Optional[MonitorInfo]:
    cx, cy = rect.center
    hit = find_monitor_for_point(monitors, cx, cy)
    if hit is not None:
        return hit
    best: Optional[MonitorInfo] = None
    best_area = -1
    for m in monitors:
        ix = max(0, min(rect.right, m.bounds.right) - max(rect.left, m.bounds.left))
        iy = max(0, min(rect.bottom, m.bounds.bottom) - max(rect.top, m.bounds.top))
        area = ix * iy
        if area > best_area:
            best_area = area
            best = m
    return best


def clamp_overlay_position(
    x: int,
    y: int,
    width: int,
    height: int,
    monitors: List[MonitorInfo],
    margin: int = 8,
) -> Tuple[int, int, int, int]:
    """Clamp an overlay window rect into a connected monitor's work area.

    Supports negative coordinates and monitor disconnects by falling back to primary.
    """
    if not monitors:
        return (max(0, x), max(0, y), max(220, width), max(120, height))
    target = find_monitor_for_rect(monitors, Rect(x, y, x + max(1, width), y + max(1, height)))
    if target is None:
        target = monitors[0]
    wa = target.work_area
    max_w = max(220, wa.width - margin * 2)
    max_h = max(120, wa.height - margin * 2)
    cw = max(220, min(width, max_w))
    ch = max(120, min(height, max_h))
    cx = max(wa.left + margin, min(x, wa.right - cw - margin))
    cy = max(wa.top + margin, min(y, wa.bottom - ch - margin))
    return (cx, cy, cw, ch)


def logical_size_to_physical(
    logical_w: int,
    logical_h: int,
    dpi: int,
) -> Tuple[int, int]:
    scale = max(0.5, float(dpi) / 96.0)
    return (int(round(logical_w * scale)), int(round(logical_h * scale)))


def layout_signature(monitors: List[MonitorInfo]) -> str:
    parts = [
        f"{m.monitor_id}:{m.bounds.left},{m.bounds.top},{m.bounds.right},{m.bounds.bottom}:{m.dpi_x}x{m.dpi_y}"
        for m in sorted(monitors, key=lambda it: it.monitor_id)
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


@dataclass
class TargetWindowBinding:
    target_id: str
    hwnd: int
    pid: int
    process_start_time: str
    display_label: str  # sanitized label shown locally only (never sent to remote)
    window_rect: Rect
    edit_hwnd: int
    edit_rect: Rect
    edit_class: str
    is_blank: bool
    is_password: bool = False
    is_elevated: bool = False
    is_sensitive: bool = False
    is_own_window: bool = False
    layout_sig: str = ""
    observed_at_mono: float = field(default_factory=time.monotonic)


@dataclass
class Observation:
    observation_id: str
    session_id: str
    target: TargetWindowBinding
    elements: List[Dict[str, Any]]
    created_at_mono: float = field(default_factory=time.monotonic)


@dataclass
class Proposal:
    request_id: str
    session_id: str
    observation_id: str
    element_id: str
    intent: str
    text_digest: str
    text_len: int
    _text: str  # kept strictly in memory; never logged or exposed by desktop_result
    source: str
    space_id: str
    binding: TargetWindowBinding
    status: str = "pending_confirm"  # VALID_RESULT_STATUSES
    error_code: Optional[str] = None
    created_at_mono: float = field(default_factory=time.monotonic)
    expires_at_mono: float = 0.0
    consumed: bool = False
    authorized_by_user: bool = False
    verified_match: Optional[bool] = None
    timings_ms: Dict[str, float] = field(default_factory=dict)

    def public_status(self) -> Dict[str, Any]:
        """Privacy-safe status dict: NEVER includes text or window title/path."""
        return {
            "request_id": self.request_id,
            "status": self.status,
            "intent": self.intent,
            "text_len": self.text_len,
            "error_code": self.error_code,
            "verified": self.verified_match,
            "timings_ms": dict(self.timings_ms),
        }

    def local_preview(self) -> Dict[str, Any]:
        """Local UI confirmation payload ONLY (shown to the user on this PC)."""
        return {
            "request_id": self.request_id,
            "intent": self.intent,
            "target_label": self.binding.display_label,
            "text": self._text,
            "text_len": self.text_len,
            "source": self.source,
            "status": self.status,
            "expires_in_sec": max(0.0, round(self.expires_at_mono - time.monotonic(), 1)),
            "will_use_system_mouse": True,
        }


@dataclass
class AssistantConfig:
    enabled: bool = False
    remote_enabled: bool = False
    remote_propose_enabled: bool = False
    mode: str = "chat_only"
    use_memory: bool = False
    hotkey: str = "Ctrl+Alt+Esc"
    confirm_ttl_sec: int = 30
    executor_idle_sec: int = 60
    overlay_pos: Optional[Dict[str, int]] = None
    engine: str = "legacy_note"
    ptt_hotkey: str = "F8"
    continuous_voice: bool = False
    external_vision: bool = False
    continuous_watch: bool = False
    allowed_apps: List[str] = field(
        default_factory=lambda: ["notepad.exe", "msedge.exe", "chrome.exe", "firefox.exe", "python.exe", "pythonw.exe"]
    )
    model_provider: str = "local_rules"
    model_name: str = ""
    model_effort: str = ""
    model_service_tier: str = ""
    model_base_url: str = ""
    vision_model: str = ""
    bar_layout: Optional[Dict[str, int]] = None

    @classmethod
    def from_settings(cls, settings: Dict[str, Any]) -> "AssistantConfig":
        mode = str(settings.get("desktop_assistant_mode") or "chat_only")
        if mode not in VALID_MODES:
            mode = "chat_only"
        engine = str(settings.get("desktop_assistant_engine") or "legacy_note")
        if engine not in VALID_ENGINES:
            engine = "legacy_note"
        model_provider = str(settings.get("desktop_assistant_model_provider") or "local_rules").strip().lower()
        if model_provider not in VALID_MODEL_PROVIDERS:
            model_provider = "local_rules"
        model_name = str(settings.get("desktop_assistant_model_name") or "").strip()[:128]
        model_effort = str(settings.get("desktop_assistant_model_effort") or "").strip().lower()
        if model_effort not in VALID_MODEL_EFFORTS:
            model_effort = ""
        model_service_tier = str(settings.get("desktop_assistant_model_service_tier") or "").strip().lower()
        if model_service_tier == "priority":
            model_service_tier = "fast"
        if model_service_tier not in VALID_SERVICE_TIERS:
            model_service_tier = ""
        model_base_url = str(settings.get("desktop_assistant_model_base_url") or "").strip().rstrip("/")[:300]
        vision_model = str(settings.get("desktop_assistant_vision_model") or "").strip()[:128]
        raw_bar = settings.get("desktop_assistant_bar_layout")
        bar_layout = None
        if isinstance(raw_bar, dict) and all(k in raw_bar for k in ("x", "y", "width")):
            try:
                bar_layout = {
                    "x": int(raw_bar["x"]),
                    "y": int(raw_bar["y"]),
                    "width": max(640, min(820, int(raw_bar["width"]))),
                }
            except (TypeError, ValueError):
                bar_layout = None
        raw_pos = settings.get("desktop_assistant_overlay_pos")
        pos = None
        if isinstance(raw_pos, dict) and all(k in raw_pos for k in ("x", "y", "w", "h")):
            try:
                pos = {k: int(raw_pos[k]) for k in ("x", "y", "w", "h")}
            except (TypeError, ValueError):
                pos = None
        raw_apps = settings.get("desktop_assistant_allowed_apps")
        if isinstance(raw_apps, list):
            apps = [str(a).strip().lower() for a in raw_apps if isinstance(a, str) and a.strip()][:32]
        else:
            apps = ["notepad.exe", "msedge.exe", "chrome.exe", "firefox.exe", "python.exe", "pythonw.exe"]
        return cls(
            enabled=bool(settings.get("desktop_assistant_enabled", False)),
            remote_enabled=bool(settings.get("desktop_assistant_remote_enabled", False)),
            remote_propose_enabled=bool(settings.get("desktop_assistant_remote_propose_enabled", False)),
            mode=mode,
            use_memory=bool(settings.get("desktop_assistant_use_memory", False)),
            hotkey=str(settings.get("desktop_assistant_hotkey") or "Ctrl+Alt+Esc").strip() or "Ctrl+Alt+Esc",
            confirm_ttl_sec=max(5, min(120, int(settings.get("desktop_assistant_confirm_ttl_sec", 30) or 30))),
            executor_idle_sec=max(15, min(600, int(settings.get("desktop_assistant_executor_idle_sec", 60) or 60))),
            overlay_pos=pos,
            engine=engine,
            ptt_hotkey=str(settings.get("desktop_assistant_ptt_hotkey") or "F8").strip() or "F8",
            continuous_voice=bool(settings.get("desktop_assistant_continuous_voice", False)),
            external_vision=bool(settings.get("desktop_assistant_external_vision", False)),
            continuous_watch=bool(settings.get("desktop_assistant_continuous_watch", False)),
            allowed_apps=apps,
            model_provider=model_provider,
            model_name=model_name,
            model_effort=model_effort,
            model_service_tier=model_service_tier,
            model_base_url=model_base_url,
            vision_model=vision_model,
            bar_layout=bar_layout,
        )

    def to_settings_patch(self) -> Dict[str, Any]:
        return {
            "desktop_assistant_enabled": self.enabled,
            "desktop_assistant_remote_enabled": self.remote_enabled,
            "desktop_assistant_remote_propose_enabled": self.remote_propose_enabled,
            "desktop_assistant_mode": self.mode,
            "desktop_assistant_use_memory": self.use_memory,
            "desktop_assistant_hotkey": self.hotkey,
            "desktop_assistant_confirm_ttl_sec": self.confirm_ttl_sec,
            "desktop_assistant_executor_idle_sec": self.executor_idle_sec,
            "desktop_assistant_overlay_pos": self.overlay_pos,
            "desktop_assistant_engine": self.engine,
            "desktop_assistant_ptt_hotkey": self.ptt_hotkey,
            "desktop_assistant_continuous_voice": self.continuous_voice,
            "desktop_assistant_external_vision": self.external_vision,
            "desktop_assistant_continuous_watch": self.continuous_watch,
            "desktop_assistant_allowed_apps": list(self.allowed_apps),
            "desktop_assistant_model_provider": self.model_provider,
            "desktop_assistant_model_name": self.model_name,
            "desktop_assistant_model_effort": self.model_effort,
            "desktop_assistant_model_service_tier": self.model_service_tier,
            "desktop_assistant_model_base_url": self.model_base_url,
            "desktop_assistant_vision_model": self.vision_model,
            "desktop_assistant_bar_layout": self.bar_layout,
        }

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def anon_id(prefix: str = "t") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def sanitize_log_event(
    task_id: str,
    stage: str,
    elapsed_ms: Optional[float] = None,
    error_code: Optional[str] = None,
    result: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a strictly anonymized audit/telemetry event.

    NEVER accepts text, screenshots, window titles, paths, keys, or raw tool payloads.
    """
    ev: Dict[str, Any] = {
        "ts_mono": round(time.monotonic(), 4),
        "task_id": str(task_id)[:32],
        "stage": str(stage)[:48],
    }
    if elapsed_ms is not None and math.isfinite(elapsed_ms):
        ev["elapsed_ms"] = round(max(0.0, float(elapsed_ms)), 3)
    if error_code:
        ev["error_code"] = str(error_code)[:64]
    if result:
        ev["result"] = str(result)[:32]
    return ev
