"""EDCA Desktop Assistant (桌面龙龙) orchestrator & restricted tool host."""

from __future__ import annotations

import collections
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .codex_client import CodexAppServerClient, LocalDemoStreamClient
from .models import (
    VALID_ENGINES,
    VALID_MODES,
    VALID_MODEL_EFFORTS,
    VALID_MODEL_PROVIDERS,
    VALID_SERVICE_TIERS,
    AssistantConfig,
    Observation,
    Proposal,
    anon_id,
    normalize_overlay_style,
    normalize_wake_word,
    overlay_point,
    sanitize_log_event,
    text_digest,
)
from .pipe_server import DesktopPipeServer
from .skydive_model import (
    SkydiveModelClient,
    SkydiveModelConfig,
    SkydiveSecretStore,
    sanitize_model_id,
    validate_base_url,
)
from .skydive_policy import GLOBAL_BACKEND_ARBITRATOR
from .skydive_client import find_executor_binary
from .skydive_voice import discover_local_asr_model
from .skydive_session import SkydiveSessionService
from .tools import sanitize_overlay_text, validate_id, validate_note_text
from .win32_backend import (
    IS_WINDOWS,
    BackendError,
    BaseDesktopBackend,
    SimulatedBackend,
    Win32DesktopBackend,
)

# Rate limits for overlay_message
_OVERLAY_MSG_MIN_INTERVAL_SEC = 0.5
_OVERLAY_MSG_MAX_PER_MIN = 20
_OVERLAY_DEDUP_CAP = 128
_MAX_AUDIT_EVENTS = 200


class DesktopAssistantService:
    """Host controller owning all validation, authorization, state transitions, and desktop I/O."""

    def __init__(
        self,
        *,
        data_dir: Path,
        get_settings: Callable[[], Dict[str, Any]],
        update_settings: Callable[[Dict[str, Any]], Dict[str, Any]],
        retrieve_memory: Optional[Callable[[str, str], str]] = None,
        backend: Optional[BaseDesktopBackend] = None,
        state_file: Optional[Path] = None,
        shared_voice_service: Any = None,
        model_catalog_provider: Any = None,
        secret_store: Optional[SkydiveSecretStore] = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._get_settings = get_settings
        self._update_settings = update_settings
        self._retrieve_memory = retrieve_memory
        self._explicit_backend = backend
        self._backend: Optional[BaseDesktopBackend] = backend
        self._shared_voice_service = shared_voice_service
        self._model_catalog_provider = model_catalog_provider
        self._skydive_model_client = SkydiveModelClient(
            self._build_skydive_model_config(),
            secret_store=secret_store,
            catalog_provider=model_catalog_provider,
        )
        self._skydive: Optional[SkydiveSessionService] = None
        self._launch_lock = threading.RLock()
        self._state_file = state_file or (self._data_dir / "config" / "desktop_assistant_state.json")
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._session_id: str = anon_id("sess")
        self._active_space: str = "personal"
        self._source: str = "local_demo"  # local_demo | codex | chatgpt_tool
        self._observations: Dict[str, Observation] = {}
        self._proposals: Dict[str, Proposal] = {}
        self._pending_request_id: Optional[str] = None
        self._overlay_messages: collections.deque[Dict[str, Any]] = collections.deque(maxlen=40)
        self._seen_msg_ids: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._msg_timestamps: collections.deque[float] = collections.deque()
        self._audit_log: collections.deque[Dict[str, Any]] = collections.deque(maxlen=_MAX_AUDIT_EVENTS)
        self._hotkey_status: Dict[str, Any] = {"registered": False, "hotkey": "", "error": "disabled"}
        self._pipe_server: Optional[DesktopPipeServer] = None
        self._codex_client: Optional[CodexAppServerClient] = None
        self._demo_client: Optional[LocalDemoStreamClient] = None
        self._executor_last_used_mono: float = 0.0
        self._active_exec_count: int = 0
        self._own_hwnds: Tuple[int, ...] = ()
        self._ui_callbacks: List[Callable[[Dict[str, Any]], None]] = []
        self._pointer_callback: Optional[Callable[[Optional[Dict[str, Any]]], None]] = None
        self._stopped_reason: Optional[str] = None
        self._chat_history: collections.deque[Dict[str, Any]] = collections.deque(maxlen=40)
        self._overlay_lock = threading.Lock()
        self._overlay_thread: Optional[threading.Thread] = None
        self._overlay_events: Optional[queue.Queue] = None
        self._selected_target = ""
        self._selection_identity = None
        self._chat_lock = threading.Lock()
        self._load_unresolved_on_startup()

    # ------------------------------------------------------------------
    # Config & lifecycle
    # ------------------------------------------------------------------

    def get_config(self) -> AssistantConfig:
        raw = self._get_settings() or {}
        cfg = AssistantConfig.from_settings(raw)
        return cfg

    def is_enabled(self) -> bool:
        return self.get_config().enabled

    def update_config(self, patch: Dict[str, Any], *, from_session: bool = False) -> Dict[str, Any]:
        style_keys = {"desktop_assistant_card_style", "desktop_assistant_bar_style"}
        allowed_keys = {
            *style_keys,
            "desktop_assistant_enabled",
            "desktop_assistant_remote_enabled",
            "desktop_assistant_remote_propose_enabled",
            "desktop_assistant_mode",
            "desktop_assistant_use_memory",
            "desktop_assistant_hotkey",
            "desktop_assistant_confirm_ttl_sec",
            "desktop_assistant_executor_idle_sec",
            "desktop_assistant_overlay_pos",
            "desktop_assistant_engine",
            "desktop_assistant_ptt_hotkey",
            "desktop_assistant_wake_word",
            "desktop_assistant_followup",
            "desktop_assistant_continuous_voice",
            "desktop_assistant_external_vision",
            "desktop_assistant_screen_on_request",
            "desktop_assistant_screen_context",
            "desktop_assistant_foreground_control",
            "desktop_assistant_continuous_watch",
            "desktop_assistant_allowed_apps",
            "desktop_assistant_model_provider",
            "desktop_assistant_model_name",
            "desktop_assistant_model_effort",
            "desktop_assistant_model_service_tier",
            "desktop_assistant_model_base_url",
            "desktop_assistant_vision_model",
            "desktop_assistant_bar_layout",
            "desktop_assistant_ball_position",
            "desktop_assistant_card_position",
        }
        clean = {k: v for k, v in patch.items() if k in allowed_keys}
        for key in style_keys.intersection(clean):
            style = normalize_overlay_style(clean[key])
            if style is None:
                return {"ok": False, "error": "invalid_overlay_style"}
            clean[key] = style
        position_keys = ("desktop_assistant_ball_position", "desktop_assistant_card_position")
        for key in position_keys:
            if clean.get(key) is not None:
                position = overlay_point(clean[key])
                if position is None:
                    return {"ok": False, "error": "invalid_overlay_position"}
                clean[key] = position
        if "desktop_assistant_wake_word" in clean:
            word = normalize_wake_word(clean["desktop_assistant_wake_word"])
            if word is None:
                return {"ok": False, "error": "invalid_wake_word"}
            clean["desktop_assistant_wake_word"] = word
        if "desktop_assistant_allowed_apps" in clean:
            apps = clean["desktop_assistant_allowed_apps"]
            if not isinstance(apps, list) or len(apps) > 32 or not all(isinstance(s, str) and s.strip() for s in apps):
                return {"ok": False, "error": "invalid_allowed_apps"}
        if "desktop_assistant_mode" in clean and clean["desktop_assistant_mode"] not in VALID_MODES:
            return {"ok": False, "error": "invalid_mode"}
        if "desktop_assistant_engine" in clean and clean["desktop_assistant_engine"] not in VALID_ENGINES:
            return {"ok": False, "error": "invalid_engine"}
        if "desktop_assistant_model_provider" in clean:
            mp = str(clean["desktop_assistant_model_provider"] or "").strip().lower()
            if mp not in VALID_MODEL_PROVIDERS:
                return {"ok": False, "error": "invalid_model_provider"}
            clean["desktop_assistant_model_provider"] = mp
        if "desktop_assistant_model_effort" in clean:
            me = str(clean["desktop_assistant_model_effort"] or "").strip().lower()
            if me not in VALID_MODEL_EFFORTS:
                return {"ok": False, "error": "invalid_model_effort"}
            clean["desktop_assistant_model_effort"] = me
        if "desktop_assistant_model_service_tier" in clean:
            st = str(clean["desktop_assistant_model_service_tier"] or "").strip().lower()
            if st == "priority":
                st = "fast"
            if st not in VALID_SERVICE_TIERS:
                return {"ok": False, "error": "invalid_service_tier"}
            clean["desktop_assistant_model_service_tier"] = st
        if "desktop_assistant_model_base_url" in clean:
            ok_url, norm_url = validate_base_url(str(clean["desktop_assistant_model_base_url"] or ""))
            if not ok_url:
                return {"ok": False, "error": norm_url}
            clean["desktop_assistant_model_base_url"] = norm_url
        if "desktop_assistant_model_name" in clean:
            clean["desktop_assistant_model_name"] = sanitize_model_id(str(clean["desktop_assistant_model_name"] or ""))
        if "desktop_assistant_vision_model" in clean:
            clean["desktop_assistant_vision_model"] = sanitize_model_id(str(clean["desktop_assistant_vision_model"] or ""))
        for key in (
            "desktop_assistant_enabled",
            "desktop_assistant_remote_enabled",
            "desktop_assistant_remote_propose_enabled",
            "desktop_assistant_use_memory",
            "desktop_assistant_continuous_voice",
            "desktop_assistant_followup",
            "desktop_assistant_external_vision",
            "desktop_assistant_screen_on_request",
            "desktop_assistant_screen_context",
            "desktop_assistant_foreground_control",
            "desktop_assistant_continuous_watch",
        ):
            if key in clean and type(clean[key]) is not bool:
                return {"ok": False, "error": "invalid_switch"}
        if clean.get("desktop_assistant_enabled") is False:
            clean.update(
                desktop_assistant_mode="chat_only",
                desktop_assistant_remote_enabled=False,
                desktop_assistant_remote_propose_enabled=False,
                desktop_assistant_use_memory=False,
                desktop_assistant_continuous_voice=False,
                desktop_assistant_external_vision=False,
                desktop_assistant_foreground_control=False,
                desktop_assistant_continuous_watch=False,
            )
        if clean.get("desktop_assistant_external_vision") is False:
            clean["desktop_assistant_screen_on_request"] = False
        elif clean.get("desktop_assistant_screen_on_request") is True and not (
                clean.get("desktop_assistant_external_vision", self.get_config().external_vision)):
            return {"ok": False, "error": "external_vision_required"}
        if clean.get("desktop_assistant_screen_on_request") is False:
            clean["desktop_assistant_screen_context"] = False
        elif clean.get("desktop_assistant_screen_context") is True and not (
                clean.get("desktop_assistant_screen_on_request", self.get_config().screen_on_request)):
            return {"ok": False, "error": "screen_on_request_required"}
        rebind = None
        if clean:
            try:
                AssistantConfig.from_settings(clean)
            except (ValueError, TypeError):
                return {"ok": False, "error": "invalid_config"}
            if not from_session and self._skydive and any("desktop_assistant_" + k in clean for k in (
                "allowed_apps", "external_vision", "screen_on_request", "screen_context", "continuous_watch",
                "foreground_control", "continuous_voice", "ptt_hotkey", "hotkey"
            )):
                status = self._skydive.get_status()
                if status["active"]:
                    rebind = (status["sim_mode"], status["mic_enabled"],
                              clean.get("desktop_assistant_continuous_voice", status.get("continuous_voice", False)),
                              status.get("session_mode", "default"), status.get("manual_screen_pause", False))
                    # Revoke previous scope even if the UI disconnects before the response.
                    self._skydive.close()
            self._update_settings(clean)
        cfg = self.get_config()
        # The session already applied these changes, possibly while holding its lock.
        # Do not re-enter it through get_status(), model sync or an overlay command.
        if from_session and clean and clean.keys() <= {*style_keys, *position_keys, "desktop_assistant_bar_layout"}:
            return {"ok": True, "config": cfg.to_dict()}
        style_applied = None
        self._sync_skydive_model_client(cfg)
        if not cfg.enabled:
            self.close()
        else:
            if clean.get("desktop_assistant_engine") == "legacy_note" and self._skydive is not None:
                # Instant rollback to legacy note prototype without migrating memory DB.
                self._skydive.close()
            elif rebind is not None and cfg.engine == "skydive_voice":
                result = self.start_skydive(sim_mode=rebind[0], start_mic=rebind[1],
                                            continuous_voice=rebind[2], session_mode=rebind[3],
                                            manual_screen_pause=rebind[4])
                if not result.get("ok"):
                    return {"ok": False, "error": result.get("error", "rebind_failed"), "status": self.get_status()}
            elif "desktop_assistant_wake_word" in clean and self._skydive is not None:
                # This is a local transcript filter. Keep the current microphone
                # stream, hotkeys and any session-only voice preference intact.
                self._skydive.set_wake_word(cfg.wake_word)
            if "desktop_assistant_followup" in clean and self._skydive is not None:
                self._skydive.set_followup(cfg.followup)
            if not from_session and self._skydive is not None and any(k in clean for k in position_keys):
                self._skydive.set_positions(cfg.ball_position, cfg.card_position)
            if (not from_session and rebind is None and self._skydive is not None
                    and style_keys.intersection(clean) and self._skydive.active):
                # Settings already committed. Distinguish a failed live repaint
                # from a failed save so the user can keep the new preference.
                style_result = self._skydive.set_styles(cfg.card_style, cfg.bar_style)
                style_applied = bool(style_result.get("ok"))
            if "desktop_assistant_mode" in clean and clean["desktop_assistant_mode"] != "allow_control":
                # Leaving allow_control immediately revokes any pending proposal authorization.
                self.stop_session(reason="mode_downgraded")
        if "desktop_assistant_mode" in clean:
            self._emit_ui({"type": "mode", "mode": cfg.mode})
        result = {"ok": True, "config": cfg.to_dict(), "status": self.get_status()}
        if style_applied is not None:
            result["style_applied"] = style_applied
        return result

    def show_overlay(self) -> Dict[str, Any]:
        # Tk widgets are created, used and destroyed by the same thread.
        with self._overlay_lock:
            if not self.is_enabled():
                return {"ok": False, "error": "desktop_assistant_disabled"}
            if self._overlay_thread and self._overlay_thread.is_alive():
                self._overlay_events.put({"type": "show"})
                return {"ok": True, "reused": True}
            events = self._overlay_events = queue.Queue()
            ready = threading.Event()
            result = {"ok": False, "error": "overlay_start_failed"}

            def host() -> None:
                import gc
                try:
                    from .overlay import DesktopLonglongOverlay
                    ui = DesktopLonglongOverlay(self, events)
                    result.clear()
                    result.update(ok=True, reused=False)
                    ready.set()
                    ui.run()
                except Exception as exc:
                    self._log(self._session_id, "overlay_error", error_code=type(exc).__name__)
                finally:
                    ready.set()
                    with self._lock:
                        self._ui_callbacks = [cb for cb in self._ui_callbacks if cb != events.put]
                        self._pointer_callback = None
                        self._own_hwnds = ()
                    if "ui" in locals():
                        del ui
                    gc.collect()

            self._overlay_thread = threading.Thread(target=host, name="edca-longlong-ui", daemon=True)
            self._overlay_thread.start()
            if not ready.wait(6):
                events.put({"type": "close"})
                return {"ok": False, "error": "overlay_start_timeout"}
            return result

    def _close_overlay(self) -> None:
        with self._overlay_lock:
            if self._overlay_events is not None:
                self._overlay_events.put({"type": "close"})
            if self._overlay_thread and self._overlay_thread is not threading.current_thread():
                self._overlay_thread.join(timeout=3)

    def register_ui_callback(self, cb: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._ui_callbacks.append(cb)

    def set_pointer_callback(self, cb: Optional[Callable[[Optional[Dict[str, Any]]], None]]) -> None:
        with self._lock:
            self._pointer_callback = cb

    def set_own_hwnds(self, hwnds: Tuple[int, ...]) -> None:
        with self._lock:
            self._own_hwnds = tuple(int(h) for h in hwnds if h)

    def _emit_ui(self, ev: Dict[str, Any]) -> None:
        with self._lock:
            cbs = list(self._ui_callbacks)
        for cb in cbs:
            try:
                cb(ev)
            except Exception:
                pass

    def _log(self, task_id: str, stage: str, elapsed_ms: Optional[float] = None, error_code: Optional[str] = None, result: Optional[str] = None) -> None:
        ev = sanitize_log_event(task_id, stage, elapsed_ms=elapsed_ms, error_code=error_code, result=result)
        with self._lock:
            self._audit_log.append(ev)

    # ------------------------------------------------------------------
    # Persistence of anonymous unresolved IDs (restart -> 'unknown')
    # ------------------------------------------------------------------

    def _load_unresolved_on_startup(self) -> None:
        self._restored_unknown_ids: set[str] = set()
        try:
            if not self._state_file.exists():
                return
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            for req_id in data.get("unresolved_request_ids", []):
                if isinstance(req_id, str) and req_id:
                    # Mark as unknown on restart; NEVER replay!
                    self._audit_log.append(sanitize_log_event(req_id, "restart_recovery", result="unknown"))
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps({"unresolved_request_ids": []}, ensure_ascii=False), encoding="utf-8")
            self._restored_unknown_ids = set(
                x for x in data.get("unresolved_request_ids", []) if isinstance(x, str) and x
            )
        except Exception:
            self._restored_unknown_ids = set()

    def _persist_unresolved_ids(self) -> None:
        try:
            ids: List[str] = []
            with self._lock:
                for p in self._proposals.values():
                    if p.status == "pending_confirm" or (p.consumed and p.status not in ("verified", "failed", "rejected", "expired", "cancelled", "paused")):
                        ids.append(p.request_id)
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps({"unresolved_request_ids": ids}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Lazy executor lifecycle (respects battery & idle budget)
    # ------------------------------------------------------------------

    def _ensure_backend(self) -> BaseDesktopBackend:
        with self._lock:
            self._executor_last_used_mono = time.monotonic()
            if self._backend is not None:
                return self._backend
            if self._explicit_backend is not None:
                self._backend = self._explicit_backend
                return self._backend
            if IS_WINDOWS:
                self._backend = Win32DesktopBackend()
            else:
                self._backend = SimulatedBackend()
            cfg = self.get_config()
            if cfg.enabled and not self._hotkey_status.get("registered"):
                self._hotkey_status = self._backend.start_global_hotkey(
                    cfg.hotkey,
                    lambda: self.stop_session(reason="emergency_hotkey"),
                )
            return self._backend

    def release_executor(self, *, force: bool = False) -> bool:
        """Release executor when idle (never kills an active task unless force=True)."""
        with self._lock:
            if not force and self._active_exec_count > 0:
                return False
            if not force and self._pending_request_id is not None:
                return False
            if self._backend is None or self._backend is self._explicit_backend:
                return False
            cfg = self.get_config()
            if not force and (time.monotonic() - self._executor_last_used_mono) < cfg.executor_idle_sec:
                return False
            backend = self._backend
            self._backend = None
            self._observations.clear()
            self._selected_target = ""
            self._selection_identity = None
            self._hotkey_status = {"registered": False, "hotkey": cfg.hotkey, "error": "idle_released"}
        try:
            backend.close()
        except Exception:
            pass
        self._log(self._session_id, "executor_released", result="ok")
        return True

    def maybe_release_idle_executor(self) -> bool:
        return self.release_executor(force=False)

    def ensure_hotkey(self) -> Dict[str, Any]:
        cfg = self.get_config()
        if not cfg.enabled:
            return {"registered": False, "hotkey": cfg.hotkey, "error": "module_disabled"}
        backend = self._ensure_backend()
        res = backend.start_global_hotkey(cfg.hotkey, lambda: self.stop_session(reason="emergency_hotkey"))
        with self._lock:
            self._hotkey_status = res
        return res

    # ------------------------------------------------------------------
    # Space switching (switches thread, revokes auth, clears temp context)
    # ------------------------------------------------------------------

    def switch_space(self, space_id: str) -> Dict[str, Any]:
        sp = (space_id or "").strip() or "personal"
        with self._lock:
            changed = sp != self._active_space
            self._active_space = sp
            if changed:
                self._observations.clear()
                self._selected_target = ""
                self._selection_identity = None
                self._chat_history.clear()
                self._overlay_messages.clear()
                self._session_id = anon_id("sess")
        if changed:
            self.stop_session(reason="space_switched")
            if self._codex_client is not None:
                self._codex_client.reset_thread()
            self._log(self._session_id, "space_switched", result="ok")
            self._emit_ui({"type": "space_switched", "space_id": sp, "session_id": self._session_id})
        return {"ok": True, "space_id": sp, "session_id": self._session_id}

    # ------------------------------------------------------------------
    # Status (privacy-safe: NEVER leaks paths or window titles)
    # ------------------------------------------------------------------

    def get_status(self, *, remote: bool = False, panel: bool = False) -> Dict[str, Any]:
        cfg = self.get_config()
        with self._lock:
            backend_caps = self._backend.capabilities() if self._backend else {"backend": "not_loaded", "can_observe": False, "can_control": False, "global_hotkey": False}
            has_pending = self._pending_request_id is not None
            info: Dict[str, Any] = {
                "enabled": cfg.enabled,
                "mode": cfg.mode,
                "session_id": self._session_id,
                "source": self._source,
                "has_pending_proposal": has_pending,
                "stopped_reason": self._stopped_reason,
                "capabilities": {
                    "chat": True,
                    "point": cfg.enabled and cfg.mode in ("point_only", "allow_control"),
                    "control": cfg.enabled and cfg.mode == "allow_control" and not remote,
                    "overlay_message": cfg.enabled,
                    "remote_propose": cfg.enabled and cfg.remote_enabled and cfg.remote_propose_enabled,
                    "backend": backend_caps.get("backend"),
                    "simulated": bool(backend_caps.get("simulated", False)),
                },
                "hotkey": dict(self._hotkey_status),
                "usage_info": self._codex_client.usage_info if self._codex_client else "未知",
                "codex_connected": bool(self._codex_client and self._codex_client.connected),
                "mcp_isolation": bool(self._codex_client and self._codex_client.mcp_isolation_active),
                "version": "0.1.0",
            }
            if not remote:
                info["overlay_running"] = bool(self._overlay_thread and self._overlay_thread.is_alive())
                info["space_id"] = self._active_space
                info["use_memory"] = cfg.use_memory
                info["remote_enabled"] = cfg.remote_enabled
                info["remote_propose_enabled"] = cfg.remote_propose_enabled
                info["overlay_pos"] = cfg.overlay_pos
                info["will_use_system_mouse"] = (cfg.mode == "allow_control")
                info["audit_count"] = len(self._audit_log)
                info["engine"] = cfg.engine
                info["ptt_hotkey"] = cfg.ptt_hotkey
                info["wake_word"] = cfg.wake_word
                info["followup"] = cfg.followup
                info["continuous_voice"] = cfg.continuous_voice
                info["external_vision"] = cfg.external_vision
                info["screen_on_request"] = cfg.screen_on_request
                info["screen_context"] = cfg.screen_context
                info["foreground_control"] = cfg.foreground_control
                info["continuous_watch"] = cfg.continuous_watch
                info["allowed_apps"] = list(cfg.allowed_apps)
                info["bar_layout"] = cfg.bar_layout
                info["ball_position"] = cfg.ball_position
                info["card_position"] = cfg.card_position
                info["card_style"] = cfg.card_style
                info["bar_style"] = cfg.bar_style
                self._sync_skydive_model_client(cfg)
                info["skydive"] = self._skydive_status_snapshot(cfg, panel=panel)
                info["model"] = info["skydive"]["model"].copy()
                info["will_use_system_mouse"] |= bool(info["skydive"]["active"] and not info["skydive"].get("sim_mode"))
            return info

    # ------------------------------------------------------------------
    # Skydive Model Configuration & Connectivity Check
    # ------------------------------------------------------------------

    def _build_skydive_model_config(self, cfg: Optional[AssistantConfig] = None) -> SkydiveModelConfig:
        c = cfg or self.get_config()
        return SkydiveModelConfig.from_raw(
            provider=c.model_provider,
            model=c.model_name,
            effort=c.model_effort,
            service_tier=c.model_service_tier,
            base_url=c.model_base_url,
            vision_model=c.vision_model,
        )

    def _sync_skydive_model_client(self, cfg: Optional[AssistantConfig] = None) -> SkydiveModelConfig:
        mc = self._build_skydive_model_config(cfg)
        self._skydive_model_client.set_config(mc)
        if self._skydive is not None:
            self._skydive.set_model_client(self._skydive_model_client)
        return mc

    def get_skydive_model_config(self, *, refresh: bool = False) -> Dict[str, Any]:
        self._sync_skydive_model_client()
        asr_info = (self.get_skydive_status().get("voice") or {}).get("asr") or {}
        return self._skydive_model_client.describe_catalog(refresh=refresh, asr_info=asr_info)

    def update_skydive_model_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "invalid_payload"}
        cur = self.get_config()
        provider = str(payload.get("provider", cur.model_provider) or "local_rules").strip().lower()
        if provider not in VALID_MODEL_PROVIDERS:
            return {"ok": False, "error": "invalid_model_provider"}

        patch: Dict[str, Any] = {"desktop_assistant_model_provider": provider}
        if "model" in payload:
            patch["desktop_assistant_model_name"] = sanitize_model_id(str(payload.get("model") or ""))
        if "effort" in payload:
            eff = str(payload.get("effort") or "").strip().lower()
            if eff not in VALID_MODEL_EFFORTS:
                return {"ok": False, "error": "invalid_model_effort"}
            patch["desktop_assistant_model_effort"] = eff
        if "service_tier" in payload:
            tier = str(payload.get("service_tier") or "").strip().lower()
            if tier == "priority":
                tier = "fast"
            if tier not in VALID_SERVICE_TIERS:
                return {"ok": False, "error": "invalid_service_tier"}
            patch["desktop_assistant_model_service_tier"] = tier
        if "base_url" in payload:
            ok_url, norm_url = validate_base_url(str(payload.get("base_url") or ""))
            if not ok_url:
                return {"ok": False, "error": norm_url}
            patch["desktop_assistant_model_base_url"] = norm_url
        if "vision_model" in payload:
            patch["desktop_assistant_vision_model"] = sanitize_model_id(str(payload.get("vision_model") or ""))

        if payload.get("clear_api_key"):
            clr = self._skydive_model_client.secret_store.clear_key(provider)
            if not clr.get("ok"):
                return clr
        elif isinstance(payload.get("api_key"), str) and payload["api_key"].strip():
            saved = self._skydive_model_client.secret_store.save_key(provider, payload["api_key"])
            if not saved.get("ok"):
                return saved

        upd = self.update_config(patch)
        if not upd.get("ok"):
            return upd
        self._log(self._session_id, "skydive_model_updated", result="ok")
        return self.get_skydive_model_config(refresh=False)

    def test_skydive_model(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._sync_skydive_model_client()
        asr_info = (self.get_skydive_status().get("voice") or {}).get("asr") or {}
        override_cfg = None
        override_key = None
        if isinstance(payload, dict) and any(k in payload for k in ("provider", "model", "effort", "service_tier", "base_url", "vision_model", "api_key")):
            cur = self._skydive_model_client.config
            prov = str(payload.get("provider", cur.provider) or cur.provider).strip().lower()
            if prov not in VALID_MODEL_PROVIDERS:
                return {"ok": False, "error": "invalid_model_provider"}
            eff = str(payload.get("effort", cur.effort) or "").strip().lower()
            if eff not in VALID_MODEL_EFFORTS:
                return {"ok": False, "error": "invalid_model_effort"}
            tier = str(payload.get("service_tier", cur.service_tier) or "").strip().lower()
            if tier == "priority":
                tier = "fast"
            if tier not in VALID_SERVICE_TIERS:
                return {"ok": False, "error": "invalid_service_tier"}
            raw_url = str(payload.get("base_url", cur.base_url) or "")
            ok_url, norm_url = validate_base_url(raw_url)
            if not ok_url:
                return {"ok": False, "error": norm_url}
            override_cfg = SkydiveModelConfig.from_raw(
                provider=prov,
                model=str(payload.get("model", cur.model) or ""),
                effort=eff,
                service_tier=tier,
                base_url=norm_url,
                vision_model=str(payload.get("vision_model", cur.vision_model) or ""),
            )
            if isinstance(payload.get("api_key"), str) and payload["api_key"].strip():
                override_key = payload["api_key"].strip()
        return self._skydive_model_client.test_connection(
            override_cfg=override_cfg,
            override_api_key=override_key,
            asr_info=asr_info,
        )

    # ------------------------------------------------------------------
    # Skydive Voice Control Engine (trimmed SayHand Rust executor)
    # ------------------------------------------------------------------

    def ensure_skydive(self, *, sim_mode: bool = False) -> SkydiveSessionService:
        with self._lock:
            self._sync_skydive_model_client()
            if self._skydive is not None and self._skydive._sim_mode != bool(sim_mode):
                # Recreate cleanly if caller switches between simulated and real sessions
                try:
                    self._skydive.close()
                except Exception:
                    pass
                self._skydive = None
            if self._skydive is None:
                self._skydive = SkydiveSessionService(
                    shared_voice_service=self._shared_voice_service,
                    model_client=self._skydive_model_client,
                    sim_mode=sim_mode,
                    on_ui_event=self._emit_ui,
                    on_config_patch=lambda p: self.update_config(p, from_session=True),
                    allow_screen_context=self._allow_screen_context,
                )
            return self._skydive

    def _allow_screen_context(self) -> bool:
        raw = self._get_settings()
        cfg = AssistantConfig.from_settings(raw)
        return (not raw.get("private_mode") and not raw.get("is_paused") and cfg.enabled
                and cfg.engine == "skydive_voice" and cfg.screen_context)

    def start_skydive(self, *, sim_mode: bool = False, start_mic: bool = True,
                      continuous_voice: Optional[bool] = None, start_paused: bool = False,
                      session_mode: str = "default", manual_screen_pause: bool = False) -> Dict[str, Any]:
        cfg = self.get_config()
        if not cfg.enabled:
            return {"ok": False, "error": "desktop_assistant_disabled"}
        # Release legacy Win32 backend AND close legacy Tkinter overlay so two surfaces never collide.
        self.stop_session(reason="switching_to_skydive")
        self.release_executor(force=True)
        self._close_overlay()
        sky = self.ensure_skydive(sim_mode=sim_mode)
        return sky.start_session(
            session_mode=session_mode,
            ptt_hotkey=cfg.ptt_hotkey,
            wake_word=cfg.wake_word,
            followup=cfg.followup,
            stop_hotkey=cfg.hotkey,
            allowed_apps=cfg.allowed_apps,
            continuous_voice=cfg.continuous_voice if continuous_voice is None else continuous_voice,
            external_vision_enabled=cfg.external_vision,
            screen_on_request=cfg.screen_on_request,
            screen_context=cfg.screen_context,
            foreground_control=cfg.foreground_control,
            start_paused=start_paused,
            manual_screen_pause=manual_screen_pause,
            continuous_watch=cfg.continuous_watch,
            start_mic=start_mic,
            bar_layout=cfg.bar_layout,
            ball_position=cfg.ball_position,
            card_position=cfg.card_position,
            card_style=cfg.card_style,
            bar_style=cfg.bar_style,
        )

    def open_skydive_input_bar(self, *, visible: bool = True, focus: bool = True,
                                require_active: bool = False) -> Dict[str, Any]:
        if not visible:
            if self._skydive is None:
                return {"ok": True, "visible": False}
            return self._skydive.hide_input_bar()
        if self._skydive is None or not self._skydive.active:
            if require_active:
                return {"ok": False, "error": "skydive_session_not_active"}
            started = self.toggle_skydive(True)
            if not started.get("ok"):
                return started
        assert self._skydive is not None
        return self._skydive.open_input_bar(focus=focus)

    def authorize_skydive_app(self, app_name: str) -> Dict[str, Any]:
        if self._skydive is not None and self._skydive.active:
            return self._skydive.authorize_app(app_name)
        from .skydive_policy import is_forbidden_app
        low = (app_name or "").strip().lower()
        if not low or is_forbidden_app(low):
            return {"ok": False, "error": "forbidden_or_invalid_app"}
        cfg = self.get_config()
        apps = list(cfg.allowed_apps)
        if low not in apps:
            apps.append(low)
        upd = self.update_config({"desktop_assistant_allowed_apps": apps})
        if not upd.get("ok"):
            return upd
        return {"ok": True, "app_name": low, "allowed_apps": apps}

    def get_skydive_capabilities(self, *, refresh: bool = False) -> Dict[str, Any]:
        self._sync_skydive_model_client()
        summary = self._skydive_model_client.public_summary()
        codex_caps = None
        if self._skydive_model_client.config.provider == "codex" or refresh:
            codex_caps = self._skydive_model_client.probe_codex_capabilities(force=refresh)
        return {
            "ok": True,
            "model": summary,
            "codex": codex_caps,
            "external_vision_enabled": self.get_config().external_vision,
        }

    def stop_skydive(self, reason: str = "user_stop", *, close_process: bool = False) -> Dict[str, Any]:
        if self._skydive is None:
            return {"ok": True, "stopped": True, "active": False}
        res = self._skydive.stop_session(reason=reason)
        if close_process:
            self._skydive.close()
        return res

    def quick_start_skydive(self, mode: str, *, sim_mode: bool = False) -> Dict[str, Any]:
        if mode not in ("text", "ptt"):
            return {"ok": False, "error": "invalid_session_mode"}
        with self._launch_lock:
            if self._skydive is not None and self._skydive.active:
                return {"ok": False, "error": "session_already_active"}
            return self._launch_skydive(sim_mode, mode == "ptt", mode)

    def toggle_skydive(self, enabled: bool, *, sim_mode: bool = False, start_mic: bool = True) -> Dict[str, Any]:
        """Streamlined 1-click toggle used by the top navigation bar & Skydive settings card."""
        with self._launch_lock:
            if not enabled:
                self.stop_skydive(reason="topbar_off", close_process=True)
                return {"ok": True, "active": False, "status": self.get_status()}
            # A repeated tray action or stale tab must not silently upgrade
            # a temporary session to continuous listening or automatic screen capture.
            if self._skydive is not None and self._skydive.active:
                return {"ok": True, "active": True, "reused": True, "status": self._skydive.get_status(),
                        "assistant_status": self.get_status()}
            return self._launch_skydive(sim_mode, start_mic, "default")

    def _launch_skydive(self, sim_mode: bool, start_mic: bool, mode: str) -> Dict[str, Any]:
        cfg = self.get_config()
        if not cfg.enabled or cfg.engine != "skydive_voice":
            upd = self.update_config({
                "desktop_assistant_enabled": True,
                "desktop_assistant_engine": "skydive_voice",
            })
            if not upd.get("ok"):
                return upd
        res = self.start_skydive(sim_mode=sim_mode, start_mic=start_mic, session_mode=mode)
        if not res.get("ok"):
            return res
        return {"ok": True, "active": True, **res, "assistant_status": self.get_status()}

    def preview_skydive_typing(self, text: str = "", *, require_active: bool = False) -> Dict[str, Any]:
        if self._skydive is None or not self._skydive.active:
            if require_active:
                return {"ok": False, "error": "skydive_session_not_active"}
            started = self.toggle_skydive(True)
            if not started.get("ok"):
                return started
        assert self._skydive is not None
        return self._skydive.preview_screen_typing(text)

    def _inactive_skydive_status(self, cfg: AssistantConfig) -> Dict[str, Any]:
        return {
            "active": False, "busy": False, "executor_running": False,
            "executor_binary_available": find_executor_binary() is not None,
            "sim_mode": False, "mic_enabled": False, "ptt_hotkey": cfg.ptt_hotkey,
            "wake_word": cfg.wake_word,
            "followup": cfg.followup,
            "stop_hotkey": cfg.hotkey, "allowed_apps": list(cfg.allowed_apps),
            "continuous_voice": cfg.continuous_voice, "continuous_watch": cfg.continuous_watch,
            "external_vision_enabled": cfg.external_vision,
            "screen_on_request": cfg.screen_on_request,
            "screen_context": cfg.screen_context, "screen_context_state": "idle",
            "foreground_control": cfg.foreground_control,
            "voice": {"stream_active": False, "asr": discover_local_asr_model()},
            "model": self._skydive_model_client.public_summary(),
            "metrics": {}, "recent_traces": [], "pending_confirmations": [],
        }

    def _skydive_status_snapshot(self, cfg: AssistantConfig, *, panel: bool = False) -> Dict[str, Any]:
        sky = self._skydive
        status = sky.get_status(panel=panel) if sky else self._inactive_skydive_status(cfg)
        if not status.get("active"):
            # A stopped session can outlive its window. Show the next launch's preferences.
            status["card_style"] = cfg.card_style.copy()
            status["bar_style"] = cfg.bar_style.copy()
        return status

    def set_skydive_screen_pause(self, paused: bool, session_id: str) -> Dict[str, Any]:
        sky = self._skydive
        if not sky:
            return {"ok": False, "error": "skydive_session_changed"}
        return sky.set_screen_pause(paused, session_id)

    def get_skydive_live(self) -> Dict[str, Any]:
        sky = self._skydive
        return sky.live_status() if sky else {"active": False}

    def panel_status(self) -> Dict[str, Any]:
        """Settings and header never need the text of an overlay or a dictation."""
        status = self.get_status(panel=True)
        sky = status["skydive"]
        for key in ("active_card", "partial_preview", "last_action_label", "pending_confirmations",
                    "recent_traces", "metrics", "safety_counters", "bar_layout"):
            sky.pop(key, None)
        voice = sky.get("voice") or {}
        asr = voice.get("asr") or {}
        sky["voice"] = {**{k: voice.get(k) for k in ("stream_active", "decoding", "mic_error")},
                        "asr": {k: asr.get(k) for k in ("available", "loaded", "error")}}
        sky.pop("model", None)
        status["live"] = self.get_skydive_live()
        return status

    def preview_command(self, text: Any) -> Dict[str, Any]:
        from .skydive_guide import preview_command
        return preview_command(text, self.get_config())

    def get_skydive_status(self) -> Dict[str, Any]:
        cfg = self.get_config()
        self._sync_skydive_model_client(cfg)
        base = self._skydive_status_snapshot(cfg)
        base["engine"] = cfg.engine
        base["enabled"] = cfg.enabled
        return base

    def get_local_ui_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            pending_preview = None
            if self._pending_request_id and self._pending_request_id in self._proposals:
                pending_preview = self._proposals[self._pending_request_id].local_preview()
            return {
                "status": self.get_status(remote=False),
                "pending_proposal": pending_preview,
                "messages": list(self._overlay_messages),
                "chat": list(self._chat_history),
                "recent_audit": list(self._audit_log)[-20:],
            }

    # ------------------------------------------------------------------
    # Restricted Tool Dispatch (host enforces every invariant)
    # ------------------------------------------------------------------

    def call_tool(self, name: str, arguments: Dict[str, Any], *, remote: bool = False) -> Dict[str, Any]:
        cfg = self.get_config()
        if not cfg.enabled and name != "desktop_status":
            return {"ok": False, "error": "desktop_assistant_disabled"}
        if remote:
            if not cfg.remote_enabled:
                return {"ok": False, "error": "remote_desktop_disabled"}
            if name in ("desktop_observe", "desktop_point", "desktop_result"):
                return {"ok": False, "error": "tool_not_allowed_remotely"}
            if name == "desktop_propose" and not cfg.remote_propose_enabled:
                return {"ok": False, "error": "remote_propose_disabled"}

        if name == "desktop_status":
            return {"ok": True, **self.get_status(remote=remote)}
        if name == "overlay_message":
            return self._tool_overlay_message(arguments, source="chatgpt_tool" if remote else self._source)
        if name == "desktop_observe":
            return self._tool_observe(arguments)
        if name == "desktop_point":
            return self._tool_point(arguments)
        if name == "desktop_propose":
            return self._tool_propose(arguments, source="chatgpt_tool" if remote else self._source, remote=remote)
        if name == "desktop_result":
            return self._tool_result(arguments)
        if name == "desktop_stop":
            return self._tool_stop(arguments)
        return {"ok": False, "error": "unknown_tool"}

    def _tool_overlay_message(self, args: Dict[str, Any], *, source: str) -> Dict[str, Any]:
        msg_id, err = validate_id(args.get("message_id"), "message_id")
        if err:
            return {"ok": False, "error": err}
        text, err = sanitize_overlay_text(args.get("text"))
        if err:
            return {"ok": False, "error": err}
        now = time.monotonic()
        with self._lock:
            if msg_id in self._seen_msg_ids:
                return {"ok": True, "deduplicated": True, "message_id": msg_id}
            # Rate limit check
            while self._msg_timestamps and (now - self._msg_timestamps[0]) > 60.0:
                self._msg_timestamps.popleft()
            if self._msg_timestamps and (now - self._msg_timestamps[-1]) < _OVERLAY_MSG_MIN_INTERVAL_SEC:
                return {"ok": False, "error": "rate_limited"}
            if len(self._msg_timestamps) >= _OVERLAY_MSG_MAX_PER_MIN:
                return {"ok": False, "error": "rate_limited_per_minute"}
            self._msg_timestamps.append(now)
            self._seen_msg_ids[msg_id] = now
            while len(self._seen_msg_ids) > _OVERLAY_DEDUP_CAP:
                self._seen_msg_ids.popitem(last=False)
            entry = {
                "message_id": msg_id,
                "text": text,
                "source": source,
                "ts_mono": round(now, 4),
            }
            self._overlay_messages.append(entry)
        self._log(msg_id, "overlay_message", result="accepted")
        self._emit_ui({"type": "overlay_message", "message": entry})
        return {"ok": True, "accepted": True, "message_id": msg_id}

    def list_targets(self) -> List[Dict[str, Any]]:
        if not self.is_enabled():
            return []
        backend = self._ensure_backend()
        return backend.list_candidate_targets()

    def select_target(self, target_id: str) -> Dict[str, Any]:
        """Only the local picker can bind the logical 'selected' target for model tools."""
        self.stop_session(reason="target_changed")
        self._selected_target = ""
        self._selection_identity = None
        observed = self.call_tool("desktop_observe", {"target_id": target_id})
        if observed.get("ok") and observed["elements"][0]["is_blank"]:
            with self._lock:
                item = self._observations.get(observed["observation_id"])
                if not item:
                    return {"ok": False, "error": "selection_cancelled"}
                binding = item.target
                self._selection_identity = (binding.hwnd, binding.edit_hwnd, binding.pid, binding.process_start_time)
                self._selected_target = target_id
            return observed
        return {"ok": False, "error": observed.get("error", "target_not_blank")}

    def _tool_observe(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        target_id, err = validate_id(args.get("target_id"), "target_id")
        if err:
            return {"ok": False, "error": err}
        selected = target_id == "selected"
        if selected:
            target_id = self._selected_target
            if not target_id:
                return {"ok": False, "error": "select_blank_note_locally_first"}
        backend = self._ensure_backend()
        if isinstance(backend, Win32DesktopBackend) and self.get_config().mode == "chat_only":
            return {"ok": False, "error": "chat_only"}
        try:
            binding = backend.bind_target(target_id)
            if selected and self._selection_identity != (binding.hwnd, binding.edit_hwnd, binding.pid, binding.process_start_time):
                return {"ok": False, "error": "target_identity_changed"}
        except BackendError as exc:
            self._log(target_id, "observe_failed", (time.monotonic() - t0) * 1000, error_code=exc.code, result="rejected")
            return {"ok": False, "error": exc.code}
        obs_id = anon_id("obs")
        el_id = "note-input"
        obs = Observation(
            observation_id=obs_id,
            session_id=self._session_id,
            target=binding,
            elements=[
                {
                    "element_id": el_id,
                    "role": "edit",
                    "control_class": binding.edit_class,
                    "is_blank": binding.is_blank,
                    "is_password": False,
                    "rect": binding.edit_rect.to_dict(),
                }
            ],
        )
        with self._lock:
            self._observations[obs_id] = obs
            # Bound cache
            if len(self._observations) > 32:
                oldest = next(iter(self._observations))
                self._observations.pop(oldest, None)
        elapsed = (time.monotonic() - t0) * 1000
        self._log(obs_id, "observe", elapsed, result="ok")
        return {
            "ok": True,
            "observation_id": obs_id,
            "target_role": "blank_note_window" if binding.is_blank else "non_blank_note_window",
            "elements": [{"element_id": el_id, "role": "edit", "is_blank": binding.is_blank}],
            "elapsed_ms": round(elapsed, 3),
        }

    def _tool_point(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.get_config()
        if cfg.mode not in ("point_only", "allow_control"):
            return {"ok": False, "error": "point_mode_disabled"}
        obs_id, err = validate_id(args.get("observation_id"), "observation_id")
        if err:
            return {"ok": False, "error": err}
        el_id, err = validate_id(args.get("element_id"), "element_id")
        if err:
            return {"ok": False, "error": err}
        with self._lock:
            obs = self._observations.get(obs_id)
            cb = self._pointer_callback
        if not obs or obs.session_id != self._session_id:
            return {"ok": False, "error": "observation_not_found"}
        el = next((e for e in obs.elements if e["element_id"] == el_id), None)
        if not el:
            return {"ok": False, "error": "element_not_found"}
        # Indicator mode NEVER moves cursor or changes focus!
        payload = {"rect": el["rect"], "observation_id": obs_id, "element_id": el_id, "label": "目标输入区"}
        if cb:
            try:
                cb(payload)
            except Exception:
                pass
        self._log(obs_id, "point", result="ok")
        self._emit_ui({"type": "point", **payload})
        return {"ok": True, "pointed": True, "observation_id": obs_id, "element_id": el_id}

    def _tool_propose(self, args: Dict[str, Any], *, source: str, remote: bool = False) -> Dict[str, Any]:
        cfg = self.get_config()
        if cfg.mode != "allow_control":
            return {"ok": False, "error": "control_mode_disabled"}
        req_id, err = validate_id(args.get("request_id"), "request_id")
        if err:
            return {"ok": False, "error": err}
        obs_id, err = validate_id(args.get("observation_id"), "observation_id")
        if err:
            return {"ok": False, "error": err}
        el_id, err = validate_id(args.get("element_id"), "element_id")
        if err:
            return {"ok": False, "error": err}
        intent = str(args.get("intent") or "")
        if intent != "fill_blank_note":
            return {"ok": False, "error": "unsupported_intent"}
        clean_text, err = validate_note_text(args.get("text"))
        if err:
            return {"ok": False, "error": err}

        digest = text_digest(clean_text)
        with self._lock:
            # Idempotency check on request_id
            existing = self._proposals.get(req_id)
            if existing is not None:
                if existing.text_digest == digest and existing.intent == intent and existing.observation_id == obs_id and existing.element_id == el_id:
                    return {"ok": True, "idempotent": True, **existing.public_status()}
                return {"ok": False, "error": "request_id_conflict"}
            if req_id in self._restored_unknown_ids:
                return {"ok": False, "error": "request_id_unknown_after_restart", "status": "unknown"}
            if self._active_exec_count:
                return {"ok": False, "error": "operation_in_progress"}
            # Single pending proposal per session
            if self._pending_request_id is not None:
                cur = self._proposals.get(self._pending_request_id)
                if cur and cur.status == "pending_confirm" and time.monotonic() < cur.expires_at_mono:
                    return {"ok": False, "error": "another_proposal_pending"}
                self._pending_request_id = None

            obs = self._observations.get(obs_id)
            if not obs or obs.session_id != self._session_id:
                return {"ok": False, "error": "observation_not_found"}
            el = next((e for e in obs.elements if e["element_id"] == el_id), None)
            if not el:
                return {"ok": False, "error": "element_not_found"}
            if not obs.target.is_blank:
                return {"ok": False, "error": "target_not_blank"}

            self._stop_event.clear()
            self._stopped_reason = None
            prop = Proposal(
                request_id=req_id,
                session_id=self._session_id,
                observation_id=obs_id,
                element_id=el_id,
                intent=intent,
                text_digest=digest,
                text_len=len(clean_text),
                _text=clean_text,
                source=source,
                space_id=self._active_space,
                binding=obs.target,
                status="pending_confirm",
                expires_at_mono=time.monotonic() + float(cfg.confirm_ttl_sec),
            )
            self._proposals[req_id] = prop
            self._pending_request_id = req_id
        self._persist_unresolved_ids()
        self._log(req_id, "propose", result="pending_confirm")
        self._emit_ui({"type": "proposal_pending", "proposal": prop.local_preview()})
        return {"ok": True, **prop.public_status()}

    def _tool_result(self, args: Dict[str, Any]) -> Dict[str, Any]:
        req_id, err = validate_id(args.get("request_id"), "request_id")
        if err:
            return {"ok": False, "error": err}
        with self._lock:
            prop = self._proposals.get(req_id)
            if prop is None:
                if req_id in self._restored_unknown_ids:
                    return {"ok": True, "request_id": req_id, "status": "unknown", "verified": None}
                return {"ok": False, "error": "request_not_found"}
            if prop.status == "pending_confirm" and time.monotonic() >= prop.expires_at_mono:
                prop.status = "expired"
                prop.error_code = "confirm_expired"
                if self._pending_request_id == req_id:
                    self._pending_request_id = None
            return {"ok": True, **prop.public_status()}

    def _tool_stop(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess_id, err = validate_id(args.get("session_id"), "session_id")
        if err:
            return {"ok": False, "error": err}
        # Idempotent immediate stop; remote cannot resume.
        res = self.stop_session(reason="tool_stop")
        return {"ok": True, "session_id": sess_id, "stopped": True, **res}

    # ------------------------------------------------------------------
    # Local User Confirmation / Rejection / Execution / Readback
    # ------------------------------------------------------------------

    def reject_proposal(self, request_id: str, reason: str = "user_rejected") -> Dict[str, Any]:
        with self._lock:
            prop = self._proposals.get(request_id)
            if not prop:
                return {"ok": False, "error": "request_not_found"}
            if prop.status != "pending_confirm":
                return {"ok": False, "error": "not_pending", "status": prop.status}
            prop.status = "expired" if reason == "expired" else "rejected"
            prop.error_code = reason
            if self._pending_request_id == request_id:
                self._pending_request_id = None
        self._persist_unresolved_ids()
        self._log(request_id, "proposal_rejected", error_code=reason, result="rejected")
        self._emit_ui({"type": "proposal_updated", "status": prop.public_status()})
        return {"ok": True, **prop.public_status()}

    def confirm_and_execute(self, request_id: str) -> Dict[str, Any]:
        """Single-use local user authorization -> re-verify -> execute -> independent readback."""
        t_confirm = time.monotonic()
        with self._lock:
            prop = self._proposals.get(request_id)
            if not prop:
                return {"ok": False, "error": "request_not_found"}
            if prop.consumed:
                return {"ok": False, "error": "proposal_already_consumed", "status": prop.status}
            if prop.status != "pending_confirm":
                return {"ok": False, "error": "not_pending", "status": prop.status}
            if time.monotonic() >= prop.expires_at_mono:
                prop.status = "expired"
                prop.error_code = "confirm_expired"
                if self._pending_request_id == request_id:
                    self._pending_request_id = None
                self._persist_unresolved_ids()
                return {"ok": False, "error": "confirm_expired", "status": "expired"}
            if prop.session_id != self._session_id:
                prop.status = "cancelled"
                prop.error_code = "session_changed"
                self._pending_request_id = None
                return {"ok": False, "error": "session_changed", "status": "cancelled"}
            cfg = self.get_config()
            if not cfg.enabled or cfg.mode != "allow_control" or self._stop_event.is_set():
                prop.status = "paused"
                prop.error_code = "control_mode_disabled"
                self._pending_request_id = None
                return {"ok": False, "error": "control_mode_disabled", "status": "paused"}
            # Mark consumed BEFORE execution so it can never be replayed.
            prop.authorized_by_user = True
            prop.consumed = True
            self._pending_request_id = None
            self._active_exec_count += 1
            own_hwnds = self._own_hwnds
            stop_ev = self._stop_event


        self._persist_unresolved_ids()
        ok_arb, err_arb = GLOBAL_BACKEND_ARBITRATOR.acquire("legacy_note")
        if not ok_arb:
            prop.status = "paused"
            prop.error_code = err_arb
            with self._lock:
                self._active_exec_count = max(0, self._active_exec_count - 1)
            self._persist_unresolved_ids()
            return {"ok": False, **prop.public_status()}
        try:
            backend = self._ensure_backend()
            if isinstance(backend, Win32DesktopBackend) and (
                prop.binding.target_id != self._selected_target or not self._hotkey_status.get("registered")
            ):
                prop.status = "paused"
                prop.error_code = "check_selection_and_hotkey"
                return {"ok": False, **prop.public_status()}
            # 1. Re-verify target, identity, geometry, display layout, occlusion, and blankness
            t_verify = time.monotonic()
            ok, reason = backend.verify_binding(prop.binding, own_hwnds=own_hwnds)
            prop.timings_ms["reverify_ms"] = round((time.monotonic() - t_verify) * 1000.0, 3)
            if not ok:
                prop.status = "paused"
                prop.error_code = reason
                self._log(request_id, "reverify_failed", prop.timings_ms["reverify_ms"], error_code=reason, result="paused")
                self._emit_ui({"type": "proposal_updated", "status": prop.public_status()})
                return {"ok": False, **prop.public_status()}

            # 2. Execute move -> click -> focus -> type Unicode (no Enter/Send/Save)
            t_exec = time.monotonic()
            exec_res = backend.move_click_type_unicode(
                prop.binding,
                prop._text,
                stop_ev,
                own_hwnds=own_hwnds,
                on_preempt=lambda r: self.stop_session(reason=r),
            )
            prop.timings_ms["execute_ms"] = round((time.monotonic() - t_exec) * 1000.0, 3)

            # 3. Independent readback (always read back after timeout/partial/stop/success!)
            t_rb = time.monotonic()
            rb_ok, actual_text, rb_err = backend.read_edit_text(prop.binding)
            prop.timings_ms["readback_ms"] = round((time.monotonic() - t_rb) * 1000.0, 3)
            prop.timings_ms["total_after_confirm_ms"] = round((time.monotonic() - t_confirm) * 1000.0, 3)

            if exec_res.get("status") == "ok" and rb_ok and actual_text == prop._text:
                prop.status = "verified"
                prop.verified_match = True
                prop.error_code = None
            elif exec_res.get("status") == "paused":
                prop.status = "paused"
                prop.verified_match = (actual_text == prop._text) if rb_ok else None
                prop.error_code = exec_res.get("error_code") or "paused"
            elif exec_res.get("status") == "unknown" or not rb_ok:
                prop.status = "unknown"
                prop.verified_match = None
                prop.error_code = exec_res.get("error_code") or rb_err or "readback_failed"
            else:
                # Never retry blindly if readback mismatches
                prop.status = "unknown" if actual_text else "failed"
                prop.verified_match = False
                prop.error_code = "readback_mismatch"

            self._log(
                request_id,
                "execute_readback",
                prop.timings_ms["total_after_confirm_ms"],
                error_code=prop.error_code,
                result=prop.status,
            )
            self._emit_ui({"type": "proposal_updated", "status": prop.public_status()})
            return {"ok": prop.status == "verified", **prop.public_status()}
        except BackendError as exc:
            prop.status = "unknown"
            prop.error_code = exc.code
            self._emit_ui({"type": "proposal_updated", "status": prop.public_status()})
            return {"ok": False, **prop.public_status()}
        finally:
            GLOBAL_BACKEND_ARBITRATOR.release("legacy_note")
            with self._lock:
                self._active_exec_count = max(0, self._active_exec_count - 1)
                self._executor_last_used_mono = time.monotonic()
            self._persist_unresolved_ids()

    def _revoke_pending_proposal(self, reason: str) -> None:
        with self._lock:
            rid = self._pending_request_id
            self._pending_request_id = None
            prop = self._proposals.get(rid) if rid else None
            if prop and prop.status == "pending_confirm":
                prop.status = "paused"
                prop.error_code = reason
        if prop:
            self._persist_unresolved_ids()
            self._log(prop.request_id, "auth_revoked", error_code=reason, result="paused")
            self._emit_ui({"type": "proposal_updated", "status": prop.public_status()})

    def stop_session(self, reason: str = "user_stop") -> Dict[str, Any]:
        """Emergency stop: halt local input FIRST, revoke auth, clear pointer, then interrupt model."""
        t0 = time.monotonic()
        self._stop_event.set()
        if self._skydive is not None and self._skydive.active:
            try:
                self._skydive.stop_session(reason=reason)
            except Exception:
                pass
        with self._lock:
            self._stopped_reason = reason
            self._observations.clear()
            cb = self._pointer_callback
        self._revoke_pending_proposal(reason)
        if cb:
            try:
                cb(None)
            except Exception:
                pass
        # Interrupt model AFTER local stop is active.
        if self._demo_client is not None:
            self._demo_client.cancel()
        if self._codex_client is not None:
            try:
                self._codex_client.interrupt_turn()
            except Exception:
                pass
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self._log(self._session_id, "stop", elapsed_ms, error_code=reason, result="stopped")
        self._emit_ui({"type": "stopped", "reason": reason, "elapsed_ms": round(elapsed_ms, 3)})
        return {"stop_elapsed_ms": round(elapsed_ms, 3), "reason": reason}

    # ------------------------------------------------------------------
    # Named Pipe MCP Proxy host for restricted Codex session
    # ------------------------------------------------------------------

    def start_pipe_server(self) -> Optional[str]:
        if not IS_WINDOWS:
            return None
        with self._lock:
            if self._pipe_server is not None and self._pipe_server.running:
                return self._pipe_server.pipe_name

            def _dispatch(req: Dict[str, Any]) -> Dict[str, Any]:
                tname = str(req.get("tool") or "")
                targs = req.get("arguments") or {}
                if not isinstance(targs, dict):
                    return {"ok": False, "error": "invalid_arguments"}
                if tname == "desktop_observe" and targs.get("target_id") != "selected":
                    return {"ok": False, "error": "use_selected_target_only"}
                return self.call_tool(tname, targs, remote=False)

            srv = DesktopPipeServer(_dispatch)
            if srv.start():
                self._pipe_server = srv
                return srv.pipe_name
            return None

    def stop_pipe_server(self) -> None:
        with self._lock:
            srv = self._pipe_server
            self._pipe_server = None
        if srv is not None:
            srv.stop()

    # ------------------------------------------------------------------
    # Chat (Local Demo OR real Codex app-server streaming)
    # ------------------------------------------------------------------

    def send_chat(self, user_text: str, *, use_codex: bool = False) -> Dict[str, Any]:
        if not self._chat_lock.acquire(blocking=False):
            return {"ok": False, "error": "chat_busy"}
        try:
            return self._start_chat(user_text, use_codex=use_codex)
        finally:
            self._chat_lock.release()

    def _start_chat(self, user_text: str, *, use_codex: bool) -> Dict[str, Any]:
        cfg = self.get_config()
        if not cfg.enabled:
            return {"ok": False, "error": "desktop_assistant_disabled"}
        clean = (user_text or "").strip()
        if not clean:
            return {"ok": False, "error": "empty_message"}

        mem_ctx = ""
        if not use_codex and cfg.use_memory and self._retrieve_memory is not None:
            try:
                mem_ctx = str(self._retrieve_memory(clean, self._active_space) or "")[:256]
            except Exception:
                mem_ctx = ""  # Memory offline must never block current task

        if not use_codex:
            self._source = "local_demo"
            reply = f"【本地演示】收到你的消息（未调用外部模型）。当前模式：{cfg.mode}。"
            if mem_ctx:
                reply += f" 已附带 {len(mem_ctx)} 字本空间短记忆。"
            if self._demo_client is None:
                self._demo_client = LocalDemoStreamClient(on_event=self._emit_ui)
            self._demo_client.run_script(reply)
            return {"ok": True, "source": "local_demo", "streaming": True}

        with self._lock:
            if self._active_exec_count or self._pending_request_id:
                return {"ok": False, "error": "operation_in_progress"}
            self._source = "codex"
            self._stop_event.clear()
            self._stopped_reason = None
        if self._codex_client is None:
            pipe_name = self.start_pipe_server()
            console_py = Path(sys.executable).with_name("python.exe")
            proxy_cmd = [str(console_py) if console_py.is_file() else sys.executable, "-m", "core.desktop_assistant.mcp_proxy", "--pipe", pipe_name] if pipe_name else None
            if not proxy_cmd:
                return {"ok": False, "error": "desktop_proxy_not_ready"}
            self._codex_client = CodexAppServerClient(mcp_proxy_cmd=proxy_cmd, on_event=self._emit_ui)
        if not self._codex_client.connected:
            init = self._codex_client.start_session(
                developer_instructions="你是 EDCA 桌面龙龙。使用简短中文。桌面任务只能用 edca_desktop 工具，先查模式，desktop_observe 的 target_id 固定为 selected，代表用户在本机选定的便笺。仅聊天时不可观察和操作。只指示时用 desktop_point。允许操作时也只能提交一次 fill_blank_note 提案等待本机确认，不得声称已执行。不要访问文件、运行命令或使用其他工具。",
            )
            if not init.get("ok"):
                return {"ok": False, "error": init.get("error", "codex_unavailable"), "fallback": "local_demo"}
        if self._stop_event.is_set() or not self.is_enabled():
            return {"ok": False, "error": "cancelled"}
        client = self._codex_client
        res = client.start_turn(clean)
        if self._stop_event.is_set() or not self.is_enabled():
            client.interrupt_turn()
            return {"ok": False, "error": "cancelled"}
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error", "turn_start_failed"), "fallback": "local_demo"}
        return {
            "ok": True,
            "source": "codex",
            "streaming": True,
            "thread_id": res["thread_id"],
            "turn_id": res["turn_id"],
            "mcp_isolation": self._codex_client.mcp_isolation_active,
            "fallback_reason": self._codex_client.fallback_reason,
            "usage_info": self._codex_client.usage_info,
        }

    # ------------------------------------------------------------------
    # Clean shutdown
    # ------------------------------------------------------------------

    def close(self) -> None:
        self.stop_session(reason="shutdown")
        if self._skydive is not None:
            try:
                self._skydive.close()
            except Exception:
                pass
            self._skydive = None
        try:
            self._skydive_model_client.close()
        except Exception:
            pass
        self._close_overlay()
        self._selected_target = ""
        self._selection_identity = None
        if self._codex_client is not None:
            try:
                self._codex_client.stop()
            except Exception:
                pass
            self._codex_client = None
        if self._demo_client is not None:
            try:
                self._demo_client.close()
            except Exception:
                pass
            self._demo_client = None
        self.stop_pipe_server()
        self.release_executor(force=True)
        with self._lock:
            self._overlay_messages.clear()
            self._chat_history.clear()
            self._observations.clear()
            self._proposals.clear()
            self._session_id = anon_id("sess")
            self._source = "local_demo"
