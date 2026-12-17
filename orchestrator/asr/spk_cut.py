"""声纹换人切分（canonical implementation lives in vendor package)."""
from __future__ import annotations

from multimodal_state_manager.asr.spk_cut import SpeakerChangeGate
from multimodal_state_manager.speaker.detector import VoiceChangeDetector


SR = 16000
__all__ = ["SpeakerChangeGate", "VoiceChangeDetector"]
