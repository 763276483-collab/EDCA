"""Windows session lock detection, power state inspection, and non-visual audio cues.

Never modifies power plans, never simulates keyboard/mouse, never keeps the display on,
and never attempts to bypass the lock screen.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import subprocess
import threading
from typing import Any, Dict

_UOI_NAME = 2
_DESKTOP_SWITCHDESKTOP = 0x0100


def is_session_locked() -> bool:
    """Return True if the interactive Windows desktop is locked (Winlogon/ScreenSaver/no input desktop)."""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        user32.OpenInputDesktop.restype = wt.HANDLE
        user32.CloseDesktop.argtypes = [wt.HANDLE]
        user32.CloseDesktop.restype = wt.BOOL
        user32.GetUserObjectInformationW.argtypes = [
            wt.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
        ]
        user32.GetUserObjectInformationW.restype = wt.BOOL

        # Desktop switch check fails / returns NULL when session is locked or secure desktop is active
        hdesk = user32.OpenInputDesktop(0, False, _DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            return True
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = wt.DWORD(0)
            ok = user32.GetUserObjectInformationW(hdesk, _UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed))
            if not ok:
                return True
            name = (buf.value or "").strip().lower()
            return name != "default"
        finally:
            user32.CloseDesktop(hdesk)
    except Exception:
        # Fail closed (treat unknown security desktop state as locked)
        return True


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", wt.DWORD),
        ("BatteryFullLifeTime", wt.DWORD),
    ]


def get_power_status() -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ac_online": None,
        "battery_percent": None,
        "saver_mode": None,
        "session_locked": is_session_locked(),
    }
    if os.name != "nt":
        return out
    try:
        st = _SYSTEM_POWER_STATUS()
        ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st))
        if ok:
            out["ac_online"] = None if st.ACLineStatus == 255 else bool(st.ACLineStatus == 1)
            out["battery_percent"] = None if st.BatteryLifePercent == 255 else int(st.BatteryLifePercent)
            out["saver_mode"] = bool(st.SystemStatusFlag == 1)
    except Exception:
        pass
    return out


def query_powercfg_timeouts() -> Dict[str, Any]:
    """Read-only inspection of current AC/DC display-off and sleep timeouts."""
    res: Dict[str, Any] = {
        "video_idle_ac_sec": None,
        "video_idle_dc_sec": None,
        "sleep_idle_ac_sec": None,
        "sleep_idle_dc_sec": None,
        "s0_low_power_idle": None,
    }
    if os.name != "nt":
        return res

    def _parse_hex_pair(text: str) -> tuple[Any, Any]:
        hits = re.findall(r"0x([0-9a-fA-F]{8})", text)
        if len(hits) >= 2:
            # First two are min/max; last two are AC/DC
            return (int(hits[-2], 16), int(hits[-1], 16))
        return (None, None)

    def _run_powercfg(args: list[str]) -> str:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(args, capture_output=True, timeout=4, creationflags=flags)
        raw = r.stdout or b""
        for enc in ("utf-8", "gbk", "cp936", "mbcs"):
            try:
                return raw.decode(enc)
            except Exception:
                continue
        return raw.decode("utf-8", errors="ignore")

    try:
        res["video_idle_ac_sec"], res["video_idle_dc_sec"] = _parse_hex_pair(
            _run_powercfg(["powercfg", "/query", "SCHEME_CURRENT", "SUB_VIDEO", "VIDEOIDLE"])
        )
    except Exception:
        pass
    try:
        res["sleep_idle_ac_sec"], res["sleep_idle_dc_sec"] = _parse_hex_pair(
            _run_powercfg(["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"])
        )
    except Exception:
        pass
    try:
        txt = _run_powercfg(["powercfg", "/a"])
        res["s0_low_power_idle"] = ("S0" in txt)
    except Exception:
        pass
    return res


def play_cue(kind: str = "wake") -> None:
    """Play a short subtle local beep cue without waking the display."""
    patterns = {
        "wake": [(784, 80), (1046, 100)],
        "ready": [(880, 90)],
        "done": [(659, 80), (880, 120)],
        "error": [(330, 160), (262, 200)],
        "locked": [(440, 100), (440, 100)],
        "stop": [(523, 80)],
    }
    seq = patterns.get(kind, patterns["wake"])

    def _run() -> None:
        if os.name != "nt":
            return
        try:
            import winsound
            for freq, dur in seq:
                winsound.Beep(int(freq), int(dur))
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
