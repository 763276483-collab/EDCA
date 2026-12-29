"""EDCA Desktop Assistant (桌面龙龙) — restricted local desktop companion subsystem.

All features are gated behind an explicit feature flag (default OFF).
"""

from .models import DEFAULT_CONFIG, AssistantConfig
from .service import DesktopAssistantService
from .skydive_session import SkydiveSessionService

__all__ = ["DEFAULT_CONFIG", "AssistantConfig", "DesktopAssistantService", "SkydiveSessionService"]
