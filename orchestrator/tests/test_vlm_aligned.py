#!/usr/bin/env python3
"""`vlm_aligned.py` 对齐网格重采样验证（不启 ffmpeg/窗口/cv2）。

覆盖：
  · 首帧晚于 0（t_ms=3000）→ 网格从 0 起步 hold 首帧，时长对齐音频；
  · 帧间空洞（t=1000, 4000）→ 中间网格行全部 hold 前帧，不再被压缩；
  · 帧超出音频时长 → 截断到音频长度；
  · 无音频时长 → 以 last_t + 1/fps 收尾；
  · hold-forward 的 state/desc 语义在网格上不回归；
  · `AlignedVlmRenderer.render` 实际走网格（帧数/时长随网格）。

    python -m orchestrator.tests.test_vlm_aligned
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import vlm_aligned as va  # noqa: E402

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


def _row(t_ms: int, tag: str = "") -> dict:
    return {"t_ms": t_ms, "kind": "state", "ref": tag or f"f{t_ms}",
            "state": None, "desc": None}


def test_first_frame_late() -> None:
    print("\n[1] 首帧 t_ms=3000、音频 10s")
    rows = [_row(3000), _row(4000)]
    grid = va.resample_to_grid(rows, fps=2.0, total_s=10.0)
    check(len(grid) == 20, "网格 20 帧（10s @ 2fps）")
    check(grid[0] is rows[0], "第 0 秒即显示首帧（不丢首帧、不从 3s 才开始）")
    check(grid[7] is rows[0], "t=3.5s 仍是首帧")
    check(grid[8] is rows[1], "t=4.0s 切到第二帧")
    check(grid[-1] is rows[1], "末帧 hold 到音频结束")


def test_gap_hold_forward() -> None:
    print("\n[2] 帧间空洞 t=1000 / 4000（无音频时长）")
    rows = [_row(1000), _row(4000)]
    grid = va.resample_to_grid(rows, fps=2.0)
    check(len(grid) == 9, "总长 4.5s（last_t + 1 拍）→ 9 帧")
    check(all(g is rows[0] for g in grid[:8]),
          "t=0~3.5s 共 8 帧全部 hold 第一帧")
    check(grid[8] is rows[1], "t=4.0s 切到第二帧")


def test_truncate_to_audio() -> None:
    print("\n[3] 帧超出音频 → 截断")
    rows = [_row(1000), _row(5000), _row(9000)]
    grid = va.resample_to_grid(rows, fps=2.0, total_s=5.0)
    check(len(grid) == 10, "只铺 5s → 10 帧")
    check(all(g is rows[0] for g in grid), "音频 5s 内只有 t=1s 那一帧")


def test_no_audio_tail() -> None:
    print("\n[4] 无音频时长 → last_t + 1/fps 收尾")
    rows = [_row(1000), _row(2000)]
    grid = va.resample_to_grid(rows, fps=2.0, total_s=None)
    check(len(grid) == 5, "2.0s + 0.5s → 5 帧")
    check(grid[-1] is rows[1], "末帧为 t=2s 那帧")


def test_hold_forward_state() -> None:
    print("\n[5] hold-forward 的 state/desc 语义")
    frame_log = [
        (1, 1000, "state", b"a"),
        (2, 2000, "state", b"b"),
    ]
    state_log = [
        {"t_ms": 1500, "source_frame_ids": [1], "label": "s1"},
        {"t_ms": 2600, "source_frame_ids": [2], "label": "s2"},
    ]
    desc_log = [
        {"t_ms": 1800, "source_frame_id": 1, "text": "d1"},
    ]
    frame_by_id, timeline = va.build_frame_index(frame_log)
    rows, unpaired = va.build_aligned_timeline(
        timeline, state_log, desc_log, frame_by_id)
    check(not unpaired, "无未配对事件")
    check(rows[0]["state"]["label"] == "s1", "t=1s 拿到 s1")
    check(rows[0]["desc"]["text"] == "d1", "t=1s 拿到 d1")
    check(rows[1]["state"]["label"] == "s2", "t=2s 切换到 s2")
    check(rows[1]["desc"]["text"] == "d1", "desc 无新结论时沿用 d1")
    grid = va.resample_to_grid(rows, fps=2.0, total_s=3.0)
    check(len(grid) == 6, "网格 6 帧")
    check(grid[0]["state"]["label"] == "s1"
          and grid[3]["state"]["label"] == "s1"
          and grid[4]["state"]["label"] == "s2",
          "网格 t=0/0.5/1.0/1.5s→s1，t=2.0s→s2")


def test_render_uses_grid() -> None:
    print("\n[6] AlignedVlmRenderer.render 走网格")
    orig = va._decode_jpeg
    va._decode_jpeg = lambda _jpeg: np.zeros((4, 4, 3), dtype=np.uint8)
    try:
        frame_log = [
            (1, 3000, "state", b"a"),
            (2, 4000, "state", b"b"),
        ]
        state_log = [
            {"t_ms": 3100, "source_frame_ids": [1], "label": "s1"},
        ]
        r = va.AlignedVlmRenderer(None, fps=2.0, audio_duration_s=10.0)
        res = r.render(frame_log, state_log, [])
        check(res["frames"] == 20, "render 输出 20 帧（对齐 10s 音频）")
        check(abs(res["duration_s"] - 10.0) < 1e-6, "duration_s=10.0")
        check(res["dropped"] == 0 and res["unpaired"] == 0,
              "无 drop / 无未配对")
    finally:
        va._decode_jpeg = orig


def main() -> int:
    test_first_frame_late()
    test_gap_hold_forward()
    test_truncate_to_audio()
    test_no_audio_tail()
    test_hold_forward_state()
    test_render_uses_grid()
    print(f"\n{'全部通过' if not _failures else f'{len(_failures)} 项失败'}")
    return 1 if _failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
