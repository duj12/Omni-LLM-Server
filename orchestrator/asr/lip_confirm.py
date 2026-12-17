"""事件级唇动确认（canonical implementation lives in vendor package)."""
from __future__ import annotations

from multimodal_state_manager.asr.lip_confirm import (
    ACT_CONFIRMED_ACTIVE, ACT_CONFIRMED_PENDING, ACT_DROP, ACT_NONE,
    ACT_RELEASE, FinalVerdict, LipConfirmGate,
)


SR = 16000
__all__ = [
    "LipConfirmGate", "FinalVerdict", "ACT_NONE", "ACT_CONFIRMED_ACTIVE",
    "ACT_CONFIRMED_PENDING", "ACT_RELEASE", "ACT_DROP",
]
