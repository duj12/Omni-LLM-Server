"""Voice-identity side channel (canonical implementation lives in vendor package)."""
from __future__ import annotations

from multimodal_state_manager.speaker.ring import RingBuffer
from multimodal_state_manager.speaker.tracker import SpeakerTracker, _SERVICE
from multimodal_state_manager.types import SpeakerResult

__all__ = ["RingBuffer", "SpeakerTracker", "SpeakerResult", "_SERVICE"]
