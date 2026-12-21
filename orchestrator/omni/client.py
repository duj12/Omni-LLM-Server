"""Qwen3-Omni 全双工客户端 —— 实现在 ``multimodal_state_manager.vlm.omni_client``。"""
from __future__ import annotations

from orchestrator._vendor import ensure_vendor_on_path

ensure_vendor_on_path()

from multimodal_state_manager.vlm.omni_client import (  # noqa: E402,F401
    OmniClient, _OmniWsClient,
)

__all__ = ["OmniClient"]
