#!/usr/bin/env python3
"""切分补偿（ASR 前瞻缓冲）的回归。

    python -m orchestrator.tests.test_cut_lookahead

不建会话、不连服务：直接给 ``OrchestratorSession`` 造一个壳，验证
``_push_asr`` 的「扣住 lookahead、按序补发、不丢样本」三件事。
"""
from __future__ import annotations

import asyncio
import sys
from collections import deque
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.session import OrchestratorSession  # noqa: E402

SR = 16000
_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


class _Asr:
    def __init__(self) -> None:
        self.chunks: list = []

    async def push(self, x: np.ndarray) -> None:
        self.chunks.append(np.array(x, dtype=np.float32, copy=True))

    def sent(self) -> np.ndarray:
        if not self.chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(self.chunks)


def _make(lookahead_ms: int) -> OrchestratorSession:
    sess = OrchestratorSession.__new__(OrchestratorSession)
    sess._cut_la_target_ms = lookahead_ms
    sess._cut_la_samples = max(0, lookahead_ms) * SR // 1000
    sess._cut_la_buf = deque()
    sess._cut_la_buffered = 0
    sess.asr = _Asr()
    return sess


def _chunk(i: int, n: int = 1600) -> np.ndarray:
    return np.full(n, float(i), dtype=np.float32)


async def test_hold_and_order() -> None:
    print("① 扣住恰好 lookahead，按序补发、不丢样本")
    sess = _make(300)
    total = 0
    for i in range(10):
        x = _chunk(i)
        total += x.size
        await sess._push_asr(x)

    sent = sess.asr.sent()
    held = total - sent.size
    check(held == 4800, f"发送后扣住 {held} 个采样（期望 4800 = 300ms）")
    check(sess._cut_la_buffered == 4800, "内部计数与扣留量一致")

    # 内容连续性：发出的样本编号必须从 0 开始、严格递增，无空洞
    got = sent[::1600]
    check(got.size > 0 and np.allclose(got, np.arange(got.size)),
          "发出的块编号从 0 连续递增（无丢块、无乱序）")

    await sess._flush_asr_lookahead()
    check(sess.asr.sent().size == total, "flush 后送满全部样本")
    check(sess._cut_la_buffered == 0 and not sess._cut_la_buf,
          "flush 后缓冲清空")


async def test_chunk_split() -> None:
    print("② 非整块粒度：延迟严格等于 lookahead")
    sess = _make(300)
    x = np.arange(5000, dtype=np.float32)
    await sess._push_asr(x)
    sent = sess.asr.sent()
    check(sent.size == 5000 - 4800, "只送出多出的 200 个采样")
    check(np.allclose(sent, x[:200]), "送出的是队首，扣住的是尾部")


async def test_disabled() -> None:
    print("③ lookahead=0 时直通")
    sess = _make(0)
    x = _chunk(7)
    await sess._push_asr(x)
    check(sess.asr.sent().size == x.size, "不扣留，立即送出")
    check(not sess._cut_la_buf, "不建缓冲")


def main() -> None:
    asyncio.run(test_hold_and_order())
    asyncio.run(test_chunk_split())
    asyncio.run(test_disabled())
    print()
    if _failures:
        print(f"[FAIL] {len(_failures)} 项未通过")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("[OK] 全部通过")


if __name__ == "__main__":
    main()