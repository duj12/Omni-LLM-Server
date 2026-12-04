#!/usr/bin/env python3
"""唇动 / ASR 时间戳从编排写进 IC 状态（离线，不连服务）。

锁住四件事：

1. `apply_lip(lip_t_ms=...)` / `apply_asr(asr_t0_ms=..., asr_t1_ms=...)`
   能写进 IC 状态，并由 `state_to_blocks` 自动出现在 `person` / `speech` 块；
2. 编排在 IC 版本支持时才传这些关键字（`supports()` 门控，旧 IC 不炸）；
3. 空文本收尾帧（t0 == t1 == 0）不覆盖上一句的真实 VAD 段；
4. 时间戳不参与 `_report_state_key` —— 否则 25Hz 的 lip_t_ms 会让
   「变化才发」退化成每拍刷屏。

    python -m orchestrator.tests.test_ic_timestamps
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


class FakeIC:
    """记录 apply 的入参；supports() 与当前 vendor IC 一致（True）。"""

    available = True
    target = "fake"

    def __init__(self):
        self.calls = []

    def apply(self, method, **kwargs):
        self.calls.append((method, kwargs))

    def last(self, method):
        for m, kw in reversed(self.calls):
            if m == method:
                return kw
        return None

    def supports(self, *_a, **_kw) -> bool:
        return True


def _mk_downstream():
    from orchestrator.interaction.downstream import InteractionDownstream
    d = InteractionDownstream.__new__(InteractionDownstream)
    d.session_id = "unit-test"
    d.ic = FakeIC()
    d._desc_enabled = False
    d._transcript = ""
    d._identity_id = None
    d._display_name = None
    return d


def test_feed_passes_timestamps() -> None:
    print("\n[编排 → IC] 时间戳作为 apply_* 关键字传入")
    from orchestrator.downstream.interface import AsrFinal, FaceLipState

    d = _mk_downstream()
    d._feed(FaceLipState(t0=48000, t1=48000, track_id=0,
                         speaking=True, lip_state="SPEAKING"))
    kw = d.ic.last("apply_lip") or {}
    check(kw.get("lip_t_ms") == 3000,
          f"lip_t_ms == 3000（实际 {kw.get('lip_t_ms')}）")

    d._feed(AsrFinal(t0=32000, t1=64000, text="介绍一下你们公司"))
    kw = d.ic.last("apply_asr")
    check(kw is not None, "调用 apply_asr")
    kw = kw or {}
    check(kw.get("asr_t0_ms") == 2000,
          f"asr_t0_ms == 2000（实际 {kw.get('asr_t0_ms')}）")
    check(kw.get("asr_t1_ms") == 4000,
          f"asr_t1_ms == 4000（实际 {kw.get('asr_t1_ms')}）")

    # 空文本收尾帧（0/0）不写段
    d._feed(AsrFinal(t0=0, t1=0, text="", is_final=True))
    kw = d.ic.last("apply_asr") or {}
    check("asr_t0_ms" not in kw and "asr_t1_ms" not in kw,
          "空文本收尾帧不带 VAD 段时间戳")


def test_ic_state_and_report_key() -> None:
    print("\n[IC 状态] 时间戳进入 state blocks，且不影响上报签名")
    from orchestrator.interaction.downstream import _report_state_key
    # 先 import 编排包（它负责把 vendor 放进 sys.path）
    from interaction.snapshot import state_to_blocks
    from interaction.state import Confidence, InteractionState

    st = InteractionState()
    st.apply_lip(lip_speaking_confidence=Confidence.HIGH, lip_t_ms=3000)
    st.apply_asr(transcript="介绍一下你们公司",
                 asr_t0_ms=2000, asr_t1_ms=4000)
    blocks = state_to_blocks(st)
    check(blocks["person"]["lip_t_ms"] == 3000,
          f"person.lip_t_ms == 3000（实际 {blocks['person'].get('lip_t_ms')}）")
    check(blocks["speech"]["asr_t0_ms"] == 2000,
          f"speech.asr_t0_ms == 2000（实际 {blocks['speech'].get('asr_t0_ms')}）")
    check(blocks["speech"]["asr_t1_ms"] == 4000,
          f"speech.asr_t1_ms == 4000（实际 {blocks['speech'].get('asr_t1_ms')}）")

    k1 = _report_state_key(state_to_blocks(st))
    st.apply_lip(lip_speaking_confidence=Confidence.HIGH, lip_t_ms=3040)
    st.apply_asr(asr_t0_ms=2040, asr_t1_ms=4040)
    k2 = _report_state_key(state_to_blocks(st))
    check(k1 == k2, "_report_state_key 不随时间戳变化（不会每拍刷屏）")

    # 默认值 0 = 上游没给，快照里也应存在（便于判断“还没收到”）
    empty = state_to_blocks(InteractionState())
    check(empty["person"]["lip_t_ms"] == 0
          and empty["speech"]["asr_t0_ms"] == 0
          and empty["speech"]["asr_t1_ms"] == 0,
          "默认 0 = 尚未上报")


def main() -> int:
    test_feed_passes_timestamps()
    test_ic_state_and_report_key()
    if _failures:
        print(f"\nFAILED: {len(_failures)} 项")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print("\n通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())