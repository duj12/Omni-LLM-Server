#!/usr/bin/env python3
"""声纹换人切分的状态机回归（离线，不跑 ONNX）。

    python -m orchestrator.tests.test_spk_cut
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.asr.spk_cut import SR, SpeakerChangeGate  # noqa: E402

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


def test_gate() -> None:
    print("① SpeakerChangeGate 状态机")
    ms = SR // 1000
    g = SpeakerChangeGate(threshold=0.35, confirm=2, warmup_ms=1500,
                          cooldown_ms=1500, min_rms_dbfs=-55.0)

    check(not g.observe(0, 0.1, -40.0), "段未开始时不触发")
    g.segment_started(0)

    # 首段没有「刚切过」的上下文：不预热，连续 confirm 个低相似就切
    check(not g.observe(250 * ms, 0.32, -40.0), "首段低相似第 1 窗")
    check(not g.observe(500 * ms, 0.10, -70.0),
          "低电平窗不计入（也不触发）")
    check(g.observe(750 * ms, 0.32, -40.0), "首段连续 2 个有效窗触发")
    check(g.last_sim is not None and abs(g.last_sim - 0.32) < 1e-6,
          "记录最近一次有效相似度")

    # 触发后 pending：不再重复触发，直到 fired/resume/segment_started
    g.fired(750 * ms)
    check(not g.observe(1000 * ms, 0.32, -40.0), "pending 期间不重复触发")

    # 切过一次的新段：min_seg 预热生效
    g.segment_started(1000 * ms)
    check(not g.observe(1500 * ms, 0.32, -40.0), "切后新段预热内不触发")
    check(not g.observe(2400 * ms, 0.32, -40.0), "预热未满 1500ms 不触发")
    check(not g.observe(2600 * ms, 0.32, -40.0), "预热后低相似第 1 窗")
    check(g.observe(2850 * ms, 0.32, -40.0), "预热后连续 2 窗再次触发")

    # 同人不触发
    g2 = SpeakerChangeGate(threshold=0.30, confirm=2, warmup_ms=0)
    g2.segment_started(0)
    check(not g2.observe(250 * ms, 0.50, -40.0), "同人（0.50）不触发")
    check(not g2.observe(500 * ms, 0.60, -40.0), "同人（0.60）不触发")

    # 2-of-3：边界上有一个窗卡在阈值上方，仍应触发
    g3 = SpeakerChangeGate(threshold=0.35, confirm=2, warmup_ms=0,
                           cooldown_ms=0)
    g3.segment_started(0)
    check(not g3.observe(250 * ms, 0.32, -40.0), "低相似第 1 窗")
    check(not g3.observe(500 * ms, 0.36, -40.0), "中间一窗略高于阈值")
    check(g3.observe(750 * ms, 0.32, -40.0), "2-of-3 触发（不必严格连续）")

    # 非常低（< threshold-0.05）＝强证据，不等第二个窗
    g4 = SpeakerChangeGate(threshold=0.35, confirm=2, warmup_ms=0,
                           cooldown_ms=0)
    g4.segment_started(0)
    check(g4.observe(250 * ms, 0.28, -40.0), "强证据单窗即触发")


def test_cooldown() -> None:
    print("② 冷却与恢复")
    ms = SR // 1000
    g = SpeakerChangeGate(threshold=0.30, confirm=1, warmup_ms=0,
                          cooldown_ms=1500)
    g.segment_started(0)
    check(g.observe(0, 0.1, -40.0), "confirm=1 时首窗即触发")
    g.fired(0)
    g.resume()                       # 上层拒绝切分 → 继续观察
    check(not g.observe(500 * ms, 0.1, -40.0), "冷却期内 resume 也不触发")
    check(g.observe(1500 * ms, 0.1, -40.0), "冷却结束后可再次触发")

    # 静音不打断/不推进计数
    g2 = SpeakerChangeGate(threshold=0.35, confirm=2, warmup_ms=0,
                           cooldown_ms=0)
    g2.segment_started(0)
    check(not g2.observe(0, 0.32, -40.0), "低相似第 1 窗")
    check(not g2.observe(250 * ms, 0.32, -80.0), "静音窗跳过")
    check(g2.observe(500 * ms, 0.32, -40.0),
          "静音窗不会打断连续低相似计数")


def main() -> None:
    test_gate()
    test_cooldown()
    print()
    if _failures:
        print(f"[FAIL] {len(_failures)} 项未通过")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("[OK] 全部通过")


if __name__ == "__main__":
    main()