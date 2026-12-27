"""EDCA Desktop Voice Assistant local subsystem (lazy-exported to avoid 380ms startup cost when disabled)."""

from typing import Any

__all__ = ["VoiceAssistantService"]


def __getattr__(name: str) -> Any:
    if name == "VoiceAssistantService":
        from .engine import VoiceAssistantService
        return VoiceAssistantService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
