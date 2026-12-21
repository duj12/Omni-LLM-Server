"""Compatibility shim: 画框与框对齐已迁入 multimodal-state-manager。

真实实现见 ``multimodal_state_manager.vlm.box``；编排侧只保留模块路径
防止旧导入（测试 / 工具）断裂。
"""
from multimodal_state_manager.vlm.box import (  # noqa: F401
    FaceBoxTracker, draw_face_box, draw_state_frame,
)

__all__ = ["FaceBoxTracker", "draw_face_box", "draw_state_frame"]
