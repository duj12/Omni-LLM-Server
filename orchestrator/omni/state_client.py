"""OneJev state head 客户端 —— 实现在 ``multimodal_state_manager.vlm.state_client``。"""
from __future__ import annotations

from orchestrator._vendor import ensure_vendor_on_path

ensure_vendor_on_path()

from multimodal_state_manager.vlm.state_client import (  # noqa: E402,F401
    OneJevStateClient, StateClient,
)

__all__ = ["StateClient", "OneJevStateClient"]
