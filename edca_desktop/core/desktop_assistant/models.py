"""Data models, multi-monitor DPI coordinate helpers, and privacy-safe logging."""

from __future__ import annotations

import hashlib
import math
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .skydive_router import is_confirm_phrase, is_stop_phrase


DEFAULT_WAKE_WORD = "龙龙"
# Splitting a wake prefix must never turn “不要往下滚” into “往下滚”,
# or strip the dictation marker from literal text.
_RESERVED_WAKE_PREFIX = re.compile(
    r"^(?:请你?|麻烦你?)?(?:我|你)?(?:先|暂时|暂)?"
    r"(?:不|别|禁止|勿|无需|取消|暂停|停止|停下|"
    r"帮我|给我|输入|打字|写入|写上|填入|点击|点一下|单击|打开|关闭|复制|全选|粘贴|撤销|重做|确认)"
    r"|^(?:no|not|dont|never|stop|cancel)$", re.I,
)


def normalize_wake_word(value: Any) -> Optional[str]:
    """Reject malformed or reserved phrases before they can mask a stop command."""
    word = value.strip() if isinstance(value, str) else ""
    if not re.fullmatch(r"[\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9]{2,12}", word):
        return None
    if is_stop_phrase(word) or is_confirm_phrase(word) or _RESERVED_WAKE_PREFIX.match(word):
        return None
    return word


def overlay_point(value: Any) -> Optional[Dict[str, int]]:
    if not isinstance(value, dict) or not all(type(value.get(k)) is int and abs(value[k]) <= 1_000_000 for k in ("x", "y")):
        return None
    return {"x": value["x"], "y": value["y"]}


DEFAULT_CARD_STYLE = {"font_size": 16, "text_color": "#EFF5FC", "bold": False}
DEFAULT_BAR_STYLE = {**DEFAULT_CARD_STYLE, "font_size": 18}


def normalize_overlay_style(value: Any) -> Optional[Dict[str, Any]]:
    """Accept complete overlay styles only. Never coerce JSON booleans to integers."""
    if not isinstance(value, dict) or value.keys() != DEFAULT_CARD_STYLE.keys():
        return None
    size, color, bold = value["font_size"], value["text_color"], value["bold"]
    if type(size) is not int or not 12 <= size <= 36 or type(bold) is not bool:
        return None
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
        return None
    return {"font_size": size, "text_color": color.upper(), "bold": bold}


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
    "desktop_assistant_wake_word": DEFAULT_WAKE_WORD,
    "desktop_assistant_followup": True,
    "desktop_assistant_continuous_voice": False,
    "desktop_assistant_external_vision": False,
    "desktop_assistant_screen_on_request": False,
    "desktop_assistant_screen_context": False,
    "desktop_assistant_foreground_control": False,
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
    "desktop_assistant_ball_position": None,
    "desktop_assistant_card_position": None,
    "desktop_assistant_card_style": DEFAULT_CARD_STYLE.copy(),
    "desktop_assistant_bar_style": DEFAULT_BAR_STYLE.copy(),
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
    screen_on_request: bool = False
    screen_context: bool = False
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
    ball_position: Optional[Dict[str, int]] = None
    card_position: Optional[Dict[str, int]] = None
    wake_word: str = DEFAULT_WAKE_WORD
    followup: bool = True
    foreground_control: bool = False
    card_style: Dict[str, Any] = field(default_factory=DEFAULT_CARD_STYLE.copy)
    bar_style: Dict[str, Any] = field(default_factory=DEFAULT_BAR_STYLE.copy)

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
            wake_word=normalize_wake_word(settings.get("desktop_assistant_wake_word")) or DEFAULT_WAKE_WORD,
            followup=bool(settings.get("desktop_assistant_followup", True)),
            continuous_voice=bool(settings.get("desktop_assistant_continuous_voice", False)),
            external_vision=bool(settings.get("desktop_assistant_external_vision", False)),
            screen_on_request=(settings.get("desktop_assistant_screen_on_request") is True
                               and settings.get("desktop_assistant_external_vision") is True),
            screen_context=all(settings.get("desktop_assistant_" + k) is True for k in
                               ("external_vision", "screen_on_request", "screen_context")),
            foreground_control=settings.get("desktop_assistant_foreground_control") is True,
            continuous_watch=bool(settings.get("desktop_assistant_continuous_watch", False)),
            allowed_apps=apps,
            model_provider=model_provider,
            model_name=model_name,
            model_effort=model_effort,
            model_service_tier=model_service_tier,
            model_base_url=model_base_url,
            vision_model=vision_model,
            bar_layout=bar_layout,
            ball_position=overlay_point(settings.get("desktop_assistant_ball_position")),
            card_position=overlay_point(settings.get("desktop_assistant_card_position")),
            card_style=normalize_overlay_style(settings.get("desktop_assistant_card_style")) or DEFAULT_CARD_STYLE.copy(),
            bar_style=normalize_overlay_style(settings.get("desktop_assistant_bar_style")) or DEFAULT_BAR_STYLE.copy(),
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
            "desktop_assistant_wake_word": self.wake_word,
            "desktop_assistant_followup": self.followup,
            "desktop_assistant_continuous_voice": self.continuous_voice,
            "desktop_assistant_external_vision": self.external_vision,
            "desktop_assistant_screen_on_request": self.screen_on_request,
            "desktop_assistant_screen_context": self.screen_context,
            "desktop_assistant_foreground_control": self.foreground_control,
            "desktop_assistant_continuous_watch": self.continuous_watch,
            "desktop_assistant_allowed_apps": list(self.allowed_apps),
            "desktop_assistant_model_provider": self.model_provider,
            "desktop_assistant_model_name": self.model_name,
            "desktop_assistant_model_effort": self.model_effort,
            "desktop_assistant_model_service_tier": self.model_service_tier,
            "desktop_assistant_model_base_url": self.model_base_url,
            "desktop_assistant_vision_model": self.vision_model,
            "desktop_assistant_bar_layout": self.bar_layout,
            "desktop_assistant_ball_position": self.ball_position,
            "desktop_assistant_card_position": self.card_position,
            "desktop_assistant_card_style": self.card_style.copy(),
            "desktop_assistant_bar_style": self.bar_style.copy(),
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
