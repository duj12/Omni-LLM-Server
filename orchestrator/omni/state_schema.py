"""E2 合并/融合/渲染 —— 实现在 ``multimodal_state_manager.vlm.schema``。"""
from __future__ import annotations

from orchestrator._vendor import ensure_vendor_on_path

ensure_vendor_on_path()

from multimodal_state_manager.vlm.schema import (  # noqa: E402,F401
    DEFAULT_STATE_SLOTS, KEY_SLOTS, SCHEMA_VERSION, STATE_KEYS, _HALF_KEYS,
    _SLOT_PATHS, filter_e2_slots, flatten_confidence, fuse_emotion, merge_e2,
    merge_vision_text, parse_slots, partial_keys, person_missing,
    render_e2_json, to_vision_strings,
)

__all__ = [
    "SCHEMA_VERSION", "STATE_KEYS", "merge_e2", "fuse_emotion",
    "to_vision_strings", "render_e2_json", "merge_vision_text",
    "flatten_confidence", "KEY_SLOTS", "DEFAULT_STATE_SLOTS", "parse_slots",
    "filter_e2_slots", "partial_keys", "person_missing",
]
