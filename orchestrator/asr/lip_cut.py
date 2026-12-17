"""唇动切分状态机（canonical implementation lives in vendor package)."""
from __future__ import annotations

from multimodal_state_manager.asr.cut import (
    FaceArbiterResult, FaceSpeakerArbiter, FaceSwitchVerdict, LipCutGate,
    SpeakingFaceTracker,
)


SR = 16000
__all__ = [
    "LipCutGate", "SpeakingFaceTracker", "FaceArbiterResult",
    "FaceSpeakerArbiter", "FaceSwitchVerdict",
]
