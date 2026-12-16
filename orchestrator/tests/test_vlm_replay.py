#!/usr/bin/env python3
"""`vlm_replay.py` 离线验证（不连服务端、不启窗口/ffmpeg）。

覆盖：
  · CLI 参数：`--mode` / `--vlm-frame-kind` 缺省与切换，继承 replay 参数；
  · `VlmReplayClient` 接收 `vlm.state` / `vlm.desc` / `vlm.frame` 并保留最新值；
  · `VlmInfoBar.compose`：画布向下扩展信息栏、视频区域逐字节保留、栏内绘制；
  · `VlmFrameWindow`：收到新帧才出帧（2fps 最新帧语义）、无帧超时告警；
  · `FaceWindow._decorate_frame` 默认钩子与 `VlmFaceWindow` 扩展。

    python -m orchestrator.tests.test_vlm_replay
"""
from __future__ import annotations

import asyncio
import base64
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import orchestrator_replay as rep  # noqa: E402
import vlm_replay as vr  # noqa: E402

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


def test_parser() -> None:
    print("\n[1] CLI 参数")
    args = vr.build_parser().parse_args(["--audio", "x.wav"])
    check(args.mode == "vlm", "缺省 mode=vlm（对齐回放）")
    check(args.vlm_frame_kind == "state", "缺省 vlm-frame-kind=state")
    check(hasattr(args, "save_video") and hasattr(args, "face_hold_ms")
          and hasattr(args, "overlay_scale") and hasattr(args, "ic_events_out"),
          "继承 orchestrator_replay 的参数")
    args = vr.build_parser().parse_args([
        "--video", "x.mp4", "--mode", "vlm", "--vlm-frame-kind", "omni",
        "--face-hold-ms", "300", "--mute"])
    check(args.mode == "vlm" and args.vlm_frame_kind == "omni",
          "--mode vlm / --vlm-frame-kind omni")
    check(args.face_hold_ms == 300 and args.play_all is False,
          "继承参数生效（face-hold-ms / mute）")


async def test_client_handles_debug_messages() -> None:
    print("\n[2] VlmReplayClient 接收调试消息")
    c = vr.VlmReplayClient("ws://127.0.0.1:1", rep.VirtualClock())
    check(getattr(c, "vlm_debug", False) is True,
          "VlmReplayClient 强制 vlm_debug=True")
    await c._handle({
        "type": "vlm.state", "t_ms": 1000, "stage": "full",
        "state": {"ENV": {"scene": {"label": "office"}}},
        "confidence": {"env.scene": 0.88}, "latency_ms": 12,
        "model": "onebit"})
    check(c.vlm_state is not None and c.vlm_state["t_ms"] == 1000,
          "vlm.state 保存最新值")
    await c._handle({
        "type": "vlm.desc", "t_ms": 2000, "stage": "turn",
        "text": "ENV: 展厅"})
    check(c.vlm_desc is not None and c.vlm_desc["text"] == "ENV: 展厅",
          "vlm.desc 保存最新值")
    jpeg = b"\xff\xd8fake"
    await c._handle({
        "type": "vlm.frame", "t_ms": 3000, "kind": "state",
        "jpeg_base64": base64.b64encode(jpeg).decode()})
    info = c.latest_vlm_frame("state")
    check(info is not None and info[1] == 3000 and info[2] == jpeg,
          f"vlm.frame 按 kind 保存（实际 {info}）")
    check(c.latest_vlm_frame("omni") is None, "未收到的 kind 返回 None")
    check(c.vlm_frame_count == 1, "帧计数 +1")
    # 同 kind 新帧覆盖
    await c._handle({
        "type": "vlm.frame", "t_ms": 3500, "kind": "state",
        "jpeg_base64": base64.b64encode(b"new").decode()})
    info = c.latest_vlm_frame("state")
    check(info[1] == 3500 and info[2] == b"new" and info[0] == 2,
          "同 kind 新帧 seq 递增并覆盖")


class _DummyClient:
    def __init__(self, state=None, desc=None) -> None:
        self.vlm_state = state
        self.vlm_desc = desc


def test_info_bar_compose() -> None:
    print("\n[3] VlmInfoBar：底部信息栏扩展画布 + 文本绘制")
    ovl = rep.FaceOverlay(force_ascii=True)
    state = {
        "t_ms": 1000, "stage": "full",
        "state": {
            "ATTENTION": {
                "orientation": {"label": "facing_camera", "confidence": 0.9},
                "gaze": {"label": "at_screen", "confidence": 0.8}},
            "ACTION": {"events": []},
        },
        "confidence": {}, "latency_ms": 1, "model": "onebit",
    }
    desc = {"t_ms": 2000, "stage": "turn", "text": "ENV: 展厅 灯光很亮"}
    bar = vr.VlmInfoBar(ovl, lambda: _DummyClient(state, desc), scale=1.0)
    check(bar.bar_height() > 0, f"信息栏高度 > 0（{bar.bar_height()}）")
    frame = np.full((100, 200, 3), 7, dtype=np.uint8)
    out = bar.compose(frame)
    check(out.shape == (100 + bar.bar_height(), 200, 3),
          f"画布高度增加（实际 {out.shape}）")
    check(np.array_equal(out[:100], frame),
          "视频区域（上方 H 行）原样保留")
    if rep.cv2 is not None:
        check(int(out[100:].sum()) > 0, "信息栏内有绘制内容")
    # 无服务输出：占位文本，不崩
    bar2 = vr.VlmInfoBar(ovl, lambda: _DummyClient(None, None), scale=1.0)
    out2 = bar2.compose(frame)
    check(out2.shape == (100 + bar2.bar_height(), 200, 3)
          and np.array_equal(out2[:100], frame),
          "无 vlm.state/vlm.desc 也能正常合成")

    # 描述在右半区：左半区无该文本时右半区有像素
    if rep.cv2 is not None:
        right = out[100:, 100:]
        check(int(right.sum()) > 0, "Omni 描述落在右半区")


class _FakeFrameClient:
    def __init__(self) -> None:
        self.frame = None

    def latest_vlm_frame(self, kind: str):
        if kind != "state":
            return None
        return self.frame


def test_frame_window() -> None:
    print("\n[4] VlmFrameWindow：收到新帧才出帧，无帧超时告警")
    fc = _FakeFrameClient()
    w = vr.VlmFrameWindow(fc, out_path="", kind="state", fps=2.0,
                          show=False)
    w.ok = True
    w._decode_jpeg = lambda jpeg: (
        np.zeros((60, 80, 3), dtype=np.uint8) if jpeg else None)
    w._started_at = time.monotonic() - 5.0
    w.push()
    check(w.frames == 0, "还没收到 vlm.frame 不出帧")
    check(w.no_frame_warned is True, "超过 2s 未收到 vlm.frame ⇒ 已告警")
    fc.frame = (1, 0, b"jpg1")
    w.push()
    check(w.frames == 1, "收到新帧出 1 帧")
    w.push()
    check(w.frames == 1, "同一 seq 不重复出帧")
    fc.frame = (2, 500, b"jpg2")
    w.push()
    check(w.frames == 2, "下一帧 seq 再出 1 帧")
    check(w.size == (80, 60), f"窗口尺寸更新（实际 {w.size}）")


def test_face_window_decorate_hook() -> None:
    print("\n[5] FaceWindow._decorate_frame 钩子 / VlmFaceWindow 扩展")
    frame = np.zeros((10, 20, 3), dtype=np.uint8)
    w = object.__new__(rep.FaceWindow)
    check(w._decorate_frame(frame) is frame, "基类钩子原样返回帧")

    class FakeBar:
        def compose(self, f):
            return np.zeros((f.shape[0] + 5, f.shape[1], 3), dtype=np.uint8)

    vw = object.__new__(vr.VlmFaceWindow)
    vw.info_bar = FakeBar()
    out = vw._decorate_frame(frame)
    check(out.shape == (15, 20, 3), "VlmFaceWindow 钩子合成信息栏")


async def _amain() -> None:
    await test_client_handles_debug_messages()


def main() -> int:
    test_parser()
    asyncio.run(_amain())
    test_info_bar_compose()
    test_frame_window()
    test_face_window_decorate_hook()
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
