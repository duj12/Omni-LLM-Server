#!/usr/bin/env python3
"""换人判定窗口（门控压住 + 人脸/声纹投票）的回归。

    python -m orchestrator.tests.test_lip_hold
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.asr.lip_cut import FaceSwitchVerdict  # noqa: E402
from orchestrator.asr.lip_gate import LipAsrGate  # noqa: E402

SR = 16000
_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


class _Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def _chunk(n: int = 1600, v: float = 1.0) -> np.ndarray:
    return np.full(n, v, dtype=np.float32)


def test_gate_decision() -> None:
    print("① LipAsrGate 判定窗口（先压住，flush 后归属明确）")
    clk = _Clock()
    g = LipAsrGate(mode="apply", hold_ms=0, preroll_ms=200,
                   decide_ms=500, clock=clk)
    # 开门：正常发
    out = g.process(_chunk())
    check(len(out) == 1 and out[0].size == 1600, "开门时正常发送")
    # 主说话人闭嘴 → 闭门；只压最后 200ms
    g.observe(True, False)
    sent = 0
    for _ in range(5):                       # 500ms
        out = g.process(_chunk())
        sent += sum(c.size for c in out)
    held = g._pending_n
    check(held == 200 * SR // 1000, f"只压住 preroll（{held} 采样）")
    check(sent == 3 * 1600, "超出 preroll 的部分按静音发出（时钟不丢）")
    # 重新开口：先不 flush，进入判定窗口
    g.observe(True, True)
    out = g.process(_chunk())
    check(out == [], "开门不立刻 flush")
    check(g.decision_active, "进入判定窗口")
    check(g._pending_n == held + 1600, "窗口内的音频继续压住")
    # 判定为换人：先切（切点在门关处 = 已发样本数）再 flush
    pos_before = g._pending_n
    flushed = g.flush_pending()
    check(sum(c.size for c in flushed) == pos_before,
          "flush 返回全部压住的真实音频")
    check(not g.decision_active and g._pending_n == 0, "flush 后清空判定状态")
    # 判定窗口关闭（decide_ms=0）：恢复老行为
    clk2 = _Clock()
    g2 = LipAsrGate(mode="apply", hold_ms=0, preroll_ms=200,
                    decide_ms=0, clock=clk2)
    g2.process(_chunk())
    g2.observe(True, False)
    for _ in range(3):
        g2.process(_chunk())
    g2.observe(True, True)
    out = g2.process(_chunk())
    check(sum(c.size for c in out) > 0, "decide_ms=0 时开门立即 flush（老行为）")
    check(not g2.decision_active, "decide_ms=0 不进入判定窗口")


def test_face_verdict() -> None:
    print("② FaceSwitchVerdict（持续 confirm 才判换人）")
    ms = SR // 1000
    v = FaceSwitchVerdict(confirm_ms=160)
    check(v.update(0, ["A"], "A", "A") is None, "同一张脸不判")
    check(v.update(0, ["B"], "B", "A") is None, "新脸第 1 帧只起计时")
    check(v.update(80 * ms, ["B"], "B", "A") is None, "未满 confirm 不判")
    check(v.update(200 * ms, ["B"], "B", "A") == "B", "持续满 160ms → 换人")
    # primary 每帧乱跳（8775 换人瞬间）：不能判
    v2 = FaceSwitchVerdict(confirm_ms=160)
    check(v2.update(0, ["A", "B"], "B", "A") is None, "primary=B 第 1 帧")
    check(v2.update(80 * ms, ["A", "B"], "A", "A") is None,
          "primary 翻回 A → 计时清零")
    check(v2.update(160 * ms, ["A", "B"], "B", "A") is None,
          "再次 B 重新计时")
    check(v2.update(240 * ms, ["A", "B"], "A", "A") is None,
          "乱跳期间始终不判")
    # 多张脸且 primary 不在 speaking 集合：不猜
    check(v2.update(400 * ms, ["C", "D"], "A", "A") is None,
          "多脸且 primary 不可用 → 不猜")


def main() -> None:
    test_gate_decision()
    test_face_verdict()
    print()
    if _failures:
        print(f"[FAIL] {len(_failures)} 项未通过")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("[OK] 全部通过")


if __name__ == "__main__":
    main()