#!/usr/bin/env python3
"""逐脸说话人仲裁（换人 / 多人 overlap）的回归。

    python -m orchestrator.tests.test_face_arbiter
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.asr.lip_cut import FaceSpeakerArbiter  # noqa: E402
from orchestrator.asr.lip_gate import LipAsrGate  # noqa: E402

SR = 16000
MS = SR // 1000
_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


def _arb() -> FaceSpeakerArbiter:
    return FaceSpeakerArbiter(overlap_confirm_ms=160,
                              close_hold_ms=160,
                              switch_confirm_ms=160)


def test_sequential_switch() -> None:
    print("① 顺序换人：A True→False 保持住，B False→True 持续")
    a = _arb()
    # A 说 1s
    for t in range(0, 1000, 80):
        r = a.update(t * MS, True, ["A"])
        check(r.switch is None, "A 说话不切") if t == 0 else None
    # A 闭嘴 320ms（>= close_hold 160ms）
    for t in range(1000, 1320, 80):
        r = a.update(t * MS, True, [])
        check(r.switch is None and not r.overlap_seen, "A 闭嘴中不切/不重叠") \
            if t == 1000 else None
    # B 开口；需持续 confirm 160ms
    r1 = a.update(1320 * MS, True, ["B"])
    check(r1.switch is None, "B 第一帧只开始计时")
    r2 = a.update(1400 * MS, True, ["B"])
    check(r2.switch is None, "未满 160ms 不判")
    r3 = a.update(1480 * MS, True, ["B"])
    check(r3.switch == "B", "持续满 160ms → 判换人 B")
    r4 = a.update(1560 * MS, True, ["B"])
    check(r4.switch is None, "同一次换人不重复报")
    check(a.current == "B", "current 更新为 B")


def test_same_speaker_pause() -> None:
    print("② 同一个人停顿后恢复：不切")
    a = _arb()
    for t in range(0, 500, 80):
        a.update(t * MS, True, ["A"])
    for t in range(500, 1200, 80):
        r = a.update(t * MS, True, [])
        check(r.switch is None, "停顿中不切") if t == 500 else None
    for t in range(1200, 1800, 80):
        r = a.update(t * MS, True, ["A"])
        check(r.switch is None, "A 恢复不切") if t == 1200 else None
    check(a.current == "A" and not a.overlap_seen, "当前仍是 A、无重叠")


def test_overlap() -> None:
    print("③ 多人重叠：不切，段内粘滞")
    a = _arb()
    for t in range(0, 400, 80):
        a.update(t * MS, True, ["A"])
    # B 在 A 还在说时开口：前 80ms 不足 confirm，不判
    r = a.update(400 * MS, True, ["A", "B"])
    check(not r.overlap_seen, "短暂双 speaking 不判重叠")
    r = a.update(480 * MS, True, ["A", "B"])
    check(not r.overlap_seen, "80ms 仍不判重叠")
    r = a.update(560 * MS, True, ["A", "B"])
    check(r.overlap_started and r.overlap_seen, "持续满 160ms → 判重叠")
    # 之后 A 停、B 继续说：不得判换人（整段交给 ASR）
    for t in range(640, 1200, 80):
        r = a.update(t * MS, True, ["B"])
        check(r.switch is None, "重叠后不判换人") if t == 640 else None
        check(r.overlap_seen, "本段 overlap 粘滞") if t == 640 else None
    # primary 抖动不影响
    a2 = _arb()
    for t in range(0, 400, 80):
        a2.update(t * MS, True, ["A"])
    r = a2.update(400 * MS, True, ["A", "B"], primary="B")
    r = a2.update(480 * MS, True, ["A", "B"], primary="A")
    check(not r.overlap_seen, "primary 跳变 80ms 不判")
    r = a2.update(560 * MS, True, ["A", "B"], primary="B")
    check(r.overlap_seen and r.switch is None, "primary 来回跳仍判重叠不切")


def test_transient_double_not_overlap() -> None:
    print("④ 换人瞬间短暂双 speaking（<160ms）不影响切分")
    a = _arb()
    for t in range(0, 400, 80):
        a.update(t * MS, True, ["A"])
    for t in range(400, 640, 80):
        a.update(t * MS, True, [])
    # 瞬时双 speaking 一帧（80ms），不够 overlap
    r = a.update(640 * MS, True, ["A", "B"])
    check(not r.overlap_seen and r.switch is None, "瞬时双 speaking 忽略")
    # 下一帧只剩 B：A 已闭嘴 240ms 保持住、B 是新边沿
    r = a.update(720 * MS, True, ["B"])
    check(r.switch is None, "B 开始计时")
    r = a.update(800 * MS, True, ["B"])
    check(r.switch is None, "未满 confirm 不判")
    r = a.update(880 * MS, True, ["B"])
    check(r.switch == "B" and not r.overlap_seen, "随后正常判换人 B")


def test_close_hold_and_invalid() -> None:
    print("⑤ 闭嘴保持不足 / invalid 帧不当作证据")
    a = _arb()
    a.update(0, True, ["A"])
    # A 只消失 80ms，B 短暂开口后 A 又在说：闭嘴未保持住 → 不切
    for t in (80, 160):
        r = a.update(t * MS, True, ["B"])
    r = a.update(240 * MS, True, ["A"])
    check(r.switch is None and a.current == "A", "闭嘴未保持住不切")
    # 但 B 持续满 close_hold + confirm（A 不再回来）→ 确认换人
    b = _arb()
    b.update(0, True, ["A"])
    r1 = b.update(80 * MS, True, ["B"])
    r2 = b.update(160 * MS, True, ["B"])
    check(r1.switch is None and r2.switch is None, "新脸确认窗未满不切")
    r3 = b.update(240 * MS, True, ["B"])
    check(r3.switch == "B", "A 闭嘴保持 + B 持续确认 → 换人 B")

    a2 = _arb()
    for t in range(0, 400, 80):
        a2.update(t * MS, True, ["A"])
    for t in range(400, 800, 80):
        r = a2.update(t * MS, False, [])
        check(r.switch is None, "invalid 帧暂停") if t == 400 else None
    check(a2.current == "A", "invalid 帧不清 current")

    # reset：新 ASR 段清空
    a2.reset()
    check(a2.current is None and not a2.overlap_seen, "reset 清空段内状态")


def test_transient_double_then_switch() -> None:
    print("⑦ 换人瞬间一帧双 speaking（8637）：A 闭嘴保持后仍能切到 B")
    a = _arb()
    for t in range(0, 1000, 80):
        a.update(t * MS, True, ["A"])
    # 换人瞬间 40ms 双 speaking（不足 overlap 确认窗）
    r = a.update(1000 * MS, True, ["A", "B"])
    check(not r.overlap_seen and r.switch is None, "瞬态双 speaking 不算重叠")
    r = a.update(1040 * MS, True, ["B"])
    check(r.switch is None, "B 开始计时")
    r = a.update(1120 * MS, True, ["B"])
    check(r.switch is None, "未满确认窗不切")
    r = a.update(1200 * MS, True, ["B"])
    check(r.switch == "B" and not r.overlap_seen, "持续确认后切到 B")


def test_gate_force_open() -> None:
    print("⑥ LipAsrGate 重叠段强制开门（不进判定窗口）")
    clk = [100.0]
    g = LipAsrGate(mode="apply", hold_ms=0, preroll_ms=200,
                   decide_ms=500, clock=lambda: clk[0])
    g.process(np.ones(1600, dtype=np.float32))       # open
    g.observe(True, False)
    for _ in range(5):
        g.process(np.ones(1600, dtype=np.float32))   # closed, pending 200ms
    g.set_force_open(True)
    out = g.process(np.ones(1600, dtype=np.float32))
    check(sum(c.size for c in out) > 0, "force_open 立即放行音频")
    check(not g.decision_active, "force_open 不进入判定窗口")
    g.set_force_open(False)


def main() -> None:
    test_sequential_switch()
    test_same_speaker_pause()
    test_overlap()
    test_transient_double_not_overlap()
    test_close_hold_and_invalid()
    test_transient_double_then_switch()
    test_gate_force_open()
    print()
    if _failures:
        print(f"[FAIL] {len(_failures)} 项未通过")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("[OK] 全部通过")


if __name__ == "__main__":
    main()
