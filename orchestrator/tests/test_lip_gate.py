#!/usr/bin/env python3
"""唇动门控（``LipAsrGate``）验证。

锁住四条契约：

1. **采样守恒**：任何模式下 ``sum(输出块) == sum(输入块)`` —— 送进
   ASR 的采样数必须与音频时钟严格相等，否则时间轴整体漂移。
2. **前导缓冲**：闭门期间不该立刻把音频判死，最后 ``preroll_ms``
   的真实音频要保留；一开门先补发它，句首不掉。
3. **失败开放**：一条观测都收不到 / 观测停摆超过 ``stale_ms`` ⇒ 放行；
   但 **观测在流动、只是 valid=False（画面里没人）⇒ 闭门** —— 背景人声
   正是这种场景（回放实测：背景说话时相机里一直没人脸）。
4. **持有窗**：最后一次 ``speaking=True`` 之后 ``hold_ms`` 内不闭门
   （跨词停顿不把一句话切碎）。``hold_ms=0`` 是特例：**以最新观测的
   ``speaking`` 为准**（状态锁存），说完立刻闭门。

    python -m orchestrator.tests.test_lip_gate
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.asr.lip_gate import LipAsrGate  # noqa: E402

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


CHUNK = 1600          # 100ms @16k


def run_chunks(gate: LipAsrGate, n: int, clock: FakeClock, value: float = 0.1):
    """喂 n 个 100ms 块（每块内容恒定），返回拼接后的输出。"""
    outs = []
    for _ in range(n):
        seg = np.full(CHUNK, value, dtype=np.float32)
        outs.extend(gate.process(seg))
        clock.t += CHUNK / 16000.0
    return outs


def main() -> None:
    # ---------------------------------------------------------------- #
    print("1) 没有任何人脸观测：失败开放，音频原样通过")
    clk = FakeClock()
    g = LipAsrGate(mode="apply", clock=clk)
    outs = run_chunks(g, 5, clk)
    check(sum(o.size for o in outs) == 5 * CHUNK, "采样守恒")
    check(all(np.all(o == np.float32(0.1)) for o in outs), "全部是真实音频")

    # ---------------------------------------------------------------- #
    print("2) 有效观测且主说话人没在说：超过 preroll 后开始置零")
    clk = FakeClock()
    g = LipAsrGate(mode="apply", preroll_ms=600, clock=clk)
    g.observe(True, False)
    outs = run_chunks(g, 10, clk)          # 1.0s
    total = sum(o.size for o in outs)
    check(total + g._pending_n == 10 * CHUNK,
          "守恒：已输出 + 缓冲内 == 已接收（有延迟但不丢不重）")
    check(g._pending_n == 600 * 16,
          f"闭门期间只保留 preroll=600ms 真实音频（实际 {g._pending_n / 16:.0f}ms）")
    zeros = sum(o.size for o in outs if not np.any(o))
    check(zeros == 10 * CHUNK - 600 * 16,
          f"其余 {zeros / 16:.0f}ms 全部置零")
    check(g.stats["zero_samples"] == zeros, "统计与实际置零一致")

    # ---------------------------------------------------------------- #
    print("3) 开门时先补发被压住的真实音频（句首不丢）")
    clk = FakeClock()
    g = LipAsrGate(mode="apply", preroll_ms=600, hold_ms=1000, clock=clk)
    g.observe(True, False)
    run_chunks(g, 8, clk)                  # 闭门 0.8s
    g.observe(True, True)                  # 用户开口
    seg = np.full(CHUNK, 0.3, dtype=np.float32)
    outs = g.process(seg)
    total = sum(o.size for o in outs)
    check(total == 600 * 16 + CHUNK,
          f"开门这一拍补发了缓冲（{total / 16:.0f}ms）")
    check(any(np.allclose(o, np.float32(0.3)) for o in outs),
          "补发内容包含用户音频")

    # ---------------------------------------------------------------- #
    print("4) 持有窗：说完后 hold_ms 内仍开；超过后闭门")
    clk = FakeClock()
    g = LipAsrGate(mode="apply", hold_ms=1000, clock=clk)
    g.observe(True, True)
    run_chunks(g, 3, clk)                  # 0.3s，仍开
    check(g._is_open(clk.t), "刚说完仍开门")
    clk.t += 0.9                            # 距最后 True 1.2s
    check(not g._is_open(clk.t), "超过 hold_ms 闭门")

    # ---------------------------------------------------------------- #
    print("5) 观测过期：失败开放")
    clk = FakeClock()
    g = LipAsrGate(mode="apply", stale_ms=1500, clock=clk)
    g.observe(True, False)
    run_chunks(g, 10, clk)                  # 1.0s，正常闭门
    clk.t += 2.0                            # 2s 没有新观测
    check(g._is_open(clk.t), "观测过期后放行")
    outs = run_chunks(g, 3, clk)
    check(all(np.all(o == np.float32(0.1)) for o in outs), "放行后音频原样通过")

    # ---------------------------------------------------------------- #
    print("6) valid=False（画面里没人）：链路活着 ⇒ 继续闭门")
    clk = FakeClock()
    g = LipAsrGate(mode="apply", stale_ms=1500, clock=clk)
    g.observe(True, False)
    clk.t += 1.0
    g.observe(False, True)                  # 无效观测：不该被当成「在说」
    check(not g._is_open(clk.t), "无效观测不会开门")
    clk.t += 1.0                             # 距最近观测仅 1s < stale
    check(not g._is_open(clk.t), "观测在流动（即使 valid=False）就不放行")
    clk.t += 1.0                             # 距最近观测 2s > stale
    check(g._is_open(clk.t), "观测整个停摆后才失败开放")

    # ---------------------------------------------------------------- #
    print("7) shadow：音频照发，只统计本应置零的时长")
    clk = FakeClock()
    g = LipAsrGate(mode="shadow", clock=clk)
    g.observe(True, False)
    outs = run_chunks(g, 10, clk)
    check(all(np.all(o == np.float32(0.1)) for o in outs), "音频原样通过")
    check(g.stats["zero_samples"] > 0, "统计到本应置零的采样")

    # ---------------------------------------------------------------- #
    print("8) off：process 恒等")
    g = LipAsrGate(mode="off")
    seg = np.full(CHUNK, 0.2, dtype=np.float32)
    out = g.process(seg)
    check(len(out) == 1 and np.array_equal(out[0], seg), "原样返回")

    # ---------------------------------------------------------------- #
    print("9) hold_ms=0：以最新观测的 speaking 为准（说完立刻闭门）")
    clk = FakeClock()
    g = LipAsrGate(mode="apply", hold_ms=0, preroll_ms=1000, clock=clk)
    g.observe(True, True)
    clk.t += 0.04                          # 25Hz 的帧间隔
    check(g._is_open(clk.t),
          "最新观测在说 ⇒ 下一块音频仍开门（不是零长度时间窗）")
    clk.t += 0.2                           # 观测间隔 200ms（无新观测）
    check(g._is_open(clk.t), "没有新观测时沿用上一次的 speaking 状态")
    g.observe(True, False)
    clk.t += 0.04
    check(not g._is_open(clk.t), "最新观测不在说 ⇒ 立刻闭门")

    # 短于 preroll 的闭门只延迟、不置零（缓冲还在）
    outs = run_chunks(g, 5, clk)           # 0.5s，小于 preroll=1s
    check(sum(o.size for o in outs) == 0 and g._pending_n == 5 * CHUNK,
          "闭门 < preroll：音频留在缓冲里，不置零")
    g.observe(True, True)
    outs2 = g.process(np.full(CHUNK, 0.3, dtype=np.float32))
    total2 = sum(o.size for o in outs2)
    check(total2 == 6 * CHUNK, f"开门后整段补发（{total2 / 16:.0f}ms）")
    check(all(np.all(o == np.float32(0.3)) or np.all(o == np.float32(0.1))
              for o in outs2), "补发的都是真实音频")

    print()
    if _failures:
        print(f"FAILED {len(_failures)} 项")
        sys.exit(1)
    print("ALL OK")


if __name__ == "__main__":
    main()
