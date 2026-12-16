#!/usr/bin/env python3
"""`vlm_debug` 调试回传链路离线验证。

覆盖：
  · protocol 三个调试消息的字段/`to_json`；
  · InteractionDownstream 的 `on_vlm_desc` / `on_vlm_state` 回调只在
    生效事件上触发（空/无变化/滞回丢弃不触发），t_ms 口径正确；
  · session `enable_vlm_debug` 开关控制 `_emit_vlm_frame_debug`。

    python -m orchestrator.tests.test_vlm_debug_messages
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


def test_protocol_messages() -> None:
    print("\n[1] protocol 调试消息字段 / to_json")
    from orchestrator.protocol import (
        VlmDescDisplay, VlmFrameDisplay, VlmStateDisplay, to_json,
    )
    st = VlmStateDisplay(t_ms=1000, stage="full", state={"ENV": {}},
                         confidence={"env.scene": 0.9}, latency_ms=12,
                         model="onebit")
    d = json.loads(to_json(st))
    check(d["type"] == "vlm.state" and d["t_ms"] == 1000, "vlm.state 基本字段")
    check(d["state"] == {"ENV": {}} and d["confidence"]["env.scene"] == 0.9,
          "state / confidence 透传")
    check(d["model"] == "onebit" and d["latency_ms"] == 12, "model/latency")

    ds = VlmDescDisplay(t_ms=2000, stage="turn", text="ENV: 展厅")
    d = json.loads(to_json(ds))
    check(d["type"] == "vlm.desc" and d["text"] == "ENV: 展厅"
          and d["t_ms"] == 2000, "vlm.desc 字段")

    fr = VlmFrameDisplay(t_ms=3000, kind="state", jpeg_base64="abc")
    d = json.loads(to_json(fr))
    check(d["type"] == "vlm.frame" and d["kind"] == "state"
          and d["jpeg_base64"] == "abc", "vlm.frame 字段")


def test_downstream_callbacks() -> None:
    print("\n[2] downstream 回调：只对生效事件触发 + t_ms 口径")
    from orchestrator.downstream.interface import OmniDescription, OmniState
    from orchestrator.interaction.downstream import InteractionDownstream

    state_calls: list = []
    desc_calls: list = []

    def on_state(**kw):
        state_calls.append(kw)

    def on_desc(**kw):
        desc_calls.append(kw)

    d = InteractionDownstream(
        "inprocess", "", session_id="t-vlm-debug", ic_mode="inprocess",
        on_vlm_state=on_state, on_vlm_desc=on_desc)
    d.ic.available = True

    # 描述：t 是采样轴（16000 = 1s）→ 输出毫秒
    d._on_vlm_description(
        OmniDescription(t=16000, stage="full", text="ENV: 展厅"))
    check(len(desc_calls) == 1, "接受描述触发一次回调")
    check(desc_calls[0] == {
        "t_ms": 1000, "stage": "full", "text": "ENV: 展厅",
        "source_frame_id": None},
        f"desc 回调参数（实际 {desc_calls[0]}）")

    d._on_vlm_description(
        OmniDescription(t=32000, stage="turn", text="无变化"))
    d._on_vlm_description(
        OmniDescription(t=48000, stage="turn", text="   "))
    check(len(desc_calls) == 1, "「无变化」/空描述不触发回调")

    # E2：t 已经是毫秒；收到有效状态触发
    e2 = {
        "ATTENTION": {"orientation": {"label": "facing_camera",
                                      "confidence": 0.9},
                      "gaze": {"label": "at_screen", "confidence": 0.8}},
        "ACTION": {"events": []},
        "ENV": {"scene": {"label": "office", "confidence": 0.88}},
    }
    d._on_state(OmniState(t=1234, stage="full", state=e2,
                          confidence={"env.scene": 0.88},
                          latency_ms=20, model="onebit"))
    check(len(state_calls) == 1, "有效 E2 触发一次回调")
    kw = state_calls[0]
    check(kw["t_ms"] == 1234 and kw["stage"] == "full",
          f"state t_ms/stage（实际 {kw['t_ms']}/{kw['stage']}）")
    check(kw["state"].get("ACTION", {}).get("events") == [],
          "回调带生效 E2 dict")
    check(kw["confidence"] == {"env.scene": 0.88}
          and kw["latency_ms"] == 20 and kw["model"] == "onebit",
          "confidence/latency/model 透传")

    # 人物可见性翻转待确认的那一拍整份丢弃 → 不应触发
    gone = {
        "ATTENTION": {"orientation": {"label": None, "confidence": None},
                      "gaze": {"label": None, "confidence": None}},
        "ACTION": {"events": None},
    }
    d._on_state(OmniState(t=2000, stage="turn", state=gone))
    check(len(state_calls) == 1, "滞回丢弃的拍不触发回调")


def test_session_debug_gate() -> None:
    print("\n[3] session vlm_debug 开关控制 vlm.frame 回传")
    from orchestrator.session import OrchestratorSession

    async def _run():
        sess = OrchestratorSession("t-vlm-debug-gate", {
            "omni_vision": True, "omni_vlm_box_draw": False})
        sent: list = []
        sess._send_display = lambda msg, **kw: sent.append(msg) or True
        sess._emit_vlm_frame_debug(0, b"jpeg", "state")
        check(sent == [], "默认关：不回传")
        sess.enable_vlm_debug(True)
        sess._emit_vlm_frame_debug(123, b"jpeg", "omni")
        check(len(sent) == 1 and sent[0].type == "vlm.frame",
              "开启后下发 vlm.frame")
        check(sent[0].t_ms == 123 and sent[0].kind == "omni"
              and sent[0].jpeg_base64 == "anBlZw==",
              f"frame 字段（实际 {sent[0]}）")
        sess.enable_vlm_debug(False)
        sess._emit_vlm_frame_debug(456, b"jpeg", "state")
        check(len(sent) == 1, "再次关闭后不再回传")

    asyncio.run(_run())


def main() -> int:
    test_protocol_messages()
    test_downstream_callbacks()
    test_session_debug_gate()
    print("=" * 68)
    if _failures:
        print(f"FAILED: {len(_failures)} 项")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print("通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
