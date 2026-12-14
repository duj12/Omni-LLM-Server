#!/usr/bin/env python3
"""唇动切分回归（离线，不连服务）。

三块断言：

  ① ``LipCutGate`` 状态机 —— 武装 / 静音触发 / invalid 不算沉默 / 冷却；
  ② ``AsrClient.recv_loop`` —— 中途切分产生的 ``is_final`` **不能**退出
     接收循环（早先无条件 return，切一次 ASR 就永久冻结）；
  ③ ``AsrClient.ms_to_sample`` —— 切分后服务端把时间轴归零，毫秒值要加回
     切点偏移（实测：切在 11.5s，下一段 ``start_time`` 是 30ms）。

    python -m orchestrator.tests.test_lip_cut
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.asr.client import AsrClient  # noqa: E402
from orchestrator.asr.lip_cut import (  # noqa: E402
    SR, LipCutGate, SpeakingFaceTracker,
)

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


# ---------------------------------------------------------------------- #
#  ① 状态机
# ---------------------------------------------------------------------- #

def test_gate() -> None:
    print("① LipCutGate 状态机")

    g = LipCutGate(arm_ms=240, silence_ms=40, cooldown_s=0.8)
    ms = SR // 1000

    # 段不活跃：说什么都没用
    check(not g.step(0, True, True), "段未活跃时永不触发")
    g.segment_started()

    # 武装前闭嘴：不触发（背景人声/路人场景）
    check(not g.step(0, True, False), "未武装时闭嘴不触发")
    check(not g.armed, "闭嘴不会武装")

    # 说话 200ms：还不够
    check(not g.step(0, True, True), "说话第一帧不触发")
    check(not g.step(200 * ms, True, True), "说话 200ms 仍不触发")
    check(not g.armed, "说话 200ms 尚未武装（阈值 240ms）")
    # 到 240ms：武装
    g.step(240 * ms, True, True)
    check(g.armed, "持续说话 240ms 后武装")

    # invalid 帧不算沉默
    check(not g.step(300 * ms, False, False), "invalid 帧不触发")
    check(not g.step(340 * ms, False, False), "连续 invalid 也不触发")
    check(g.armed, "invalid 帧不会解除武装")

    # 第一帧静音：只记起点；第二帧（+40ms）触发
    check(not g.step(400 * ms, True, False), "静音第一帧不触发")
    check(g.step(440 * ms, True, False), "静音满 40ms 触发")

    # 冷却：立刻再触发会被压住
    g.fired(now=1.0)
    g.step(500 * ms, True, True)
    g.step(800 * ms, True, True)
    check(g.armed, "冷却期内仍可武装")
    check(not g.step(900 * ms, True, False, now=1.1), "冷却期内不触发")
    check(not g.step(960 * ms, True, False, now=2.0), "冷却后静音第一帧只记起点")
    check(g.step(1000 * ms, True, False, now=2.0), "冷却结束后静音满 40ms 可再触发")

    # 段关闭后重新开始：要重新武装
    g.segment_closed()
    check(not g.step(1000 * ms, True, True, now=3.0), "段关闭后不触发")
    g.segment_started()
    check(not g.armed, "新段需要重新武装")
    check(g.step(1000 * ms, True, False, now=3.0) is False,
          "新段闭嘴不触发（未武装）")

    # 短促一瞥（0.2s）不够武装 —— f712 的笑声毛刺就是这种
    g2 = LipCutGate(arm_ms=240, silence_ms=40, cooldown_s=0.8)
    g2.segment_started()
    g2.step(0, True, True)
    g2.step(120 * ms, True, True)
    g2.step(160 * ms, True, False)
    check(not g2.armed, "0.16s 的说话毛刺不会武装")


# ---------------------------------------------------------------------- #
#  ② 接收循环：中途切分的 is_final 不能退出
# ---------------------------------------------------------------------- #

class _FakeWS:
    def __init__(self) -> None:
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list = []

    async def recv(self):
        item = await self.q.get()
        if item is None:
            raise RuntimeError("closed")
        return item

    async def send(self, data) -> None:
        self.sent.append(data)


def _msg(text: str, final: bool, mode: str = "2pass-offline") -> str:
    return json.dumps({"mode": mode, "text": text, "is_final": final,
                       "state": {"turn_complete_confidence": "HIGH",
                                 "transcript": text}})


async def _recv_scenario() -> None:
    c = AsrClient("ws://fake")
    c.ws = _FakeWS()
    seen: list = []
    samples: list = []

    def on_msg(m):
        seen.append(m)
        samples.append(c.ms_to_sample(30))

    task = asyncio.create_task(c.recv_loop(on_msg))

    await c.ws.q.put(json.dumps({"mode": "2pass-online", "text": "你",
                                 "state": {"user_speaking_confidence": "HIGH"}}))
    # 中途切分产生的 final（模拟 cut_segment 之后服务端的收尾帧）
    await c.ws.q.put(_msg("你好。", True))
    await asyncio.sleep(0.05)
    check(not task.done(), "中途切分的 is_final 不会退出接收循环")
    check(len(seen) == 2, f"两条消息都回调了（实际 {len(seen)}）")

    # 空的中途收尾帧：直接跳过（不能喂 tracker，否则会把状态清零）
    await c.ws.q.put(_msg("", True))
    await asyncio.sleep(0.05)
    check(len(seen) == 2, "空的中途收尾帧被跳过，不进下游")

    # 切分触发的文本 final：服务端此时仍用**切前**轴上报（先别加新切点）。
    # 实测两种形态 —— 切点 12.4s 时文本 final 不带 is_final，随后单独一条
    # 空 is_final 收尾帧；切点 12.2s 时文本 final 自己带 is_final。
    c.samples_sent = 11 * SR + 8000          # 模拟切在 11.5s
    await c.cut_segment()
    await c.ws.q.put(_msg("新版测试。", False))
    await asyncio.sleep(0.05)
    check(samples and samples[-1] == int(round(30 * SR / 1000.0)),
          f"文本 final 用切前 base（30ms → {int(30 * SR / 1000.0)} 采样）")
    check(len(c._cut_bases) == 1, "收尾帧未到，切分记录仍在途")

    await c.ws.q.put(json.dumps({"is_final": True, "text": ""}))
    await asyncio.sleep(0.05)
    check(not c._cut_bases, "空收尾帧消费切分记录")
    check(len(samples) == 3, f"空收尾帧不进下游（消息数 {len(samples)}）")

    # 另一种形态：文本 final 自带 is_final
    c.samples_sent = 13 * SR + 8000          # 模拟再切在 13.5s
    await c.cut_segment()
    await c.ws.q.put(_msg("第二段。", True))
    await asyncio.sleep(0.05)
    want2 = int(round((11500 + 30) * SR / 1000.0))   # 切前 base 是上一次切点
    check(samples[-1] == want2,
          f"自带 is_final 的文本 final 也用切前 base（{samples[-1]} == {want2}）")
    check(not c._cut_bases, "自带 is_final 的文本 final 消费切分记录")

    # 真正的流结束：finish() 之后才允许退出
    c._ending = True
    await c.ws.q.put(_msg("再见。", True))
    await asyncio.wait_for(task, 2.0)
    check(c._end_seen, "流结束时 _end_seen 置位（drain 靠它）")

    # finish() 必须设置 _ending
    c2 = AsrClient("ws://fake")
    c2.ws = _FakeWS()
    await c2.finish()
    check(c2._ending and c2.ws.sent, "finish() 设置 _ending 并发结束消息")


# ---------------------------------------------------------------------- #
#  ③ 时间轴重基准
# ---------------------------------------------------------------------- #

async def _rebase_scenario() -> None:
    c = AsrClient("ws://fake")
    c.ws = _FakeWS()
    c.stream_t0 = 1000                 # 流起点在会话轴上的采样位置
    c.samples_sent = 11 * SR + 8000    # 切点时已送 11.5s
    ok = await c.cut_segment()
    check(ok, "cut_segment 成功")
    sent = json.loads(c.ws.sent[-1])
    check(sent == {"is_speaking": False}, "切分发的是 is_speaking=false")
    check(c.cuts == 1, "cuts 计数 +1")
    # 切分在途：服务端返回的切分相关消息仍用**切前**轴
    want_cut = 1000 + int(round(30 * SR / 1000.0))
    check(c.ms_to_sample(30) == want_cut,
          f"切分在途用切前 base（{c.ms_to_sample(30)} == {want_cut}）")
    # 收尾帧到达、切分记录出队后，新段的时间轴归零：30ms → 11.5s + 30ms
    c._cut_bases.popleft()
    want = 1000 + int(round((11500 + 30) * SR / 1000.0))
    check(c.ms_to_sample(30) == want,
          f"切分收尾后毫秒值加回切点偏移（{c.ms_to_sample(30)} == {want}）")

    # 没有切分时行为不变
    c2 = AsrClient("ws://fake")
    c2.stream_t0 = 0
    check(c2.ms_to_sample(1000) == SR, "未切分时 ms_to_sample 与原行为一致")


def test_post_final() -> None:
    print("①b 刚出 final：紧随的 false / 之前的 speaking 都归上一句")
    ms = SR // 1000
    g = LipCutGate(arm_ms=240, silence_ms=40, cooldown_s=0.8,
                   post_final_ms=800)
    g.segment_started()
    # final 的音频结束于 5.0s，墙上时间 10.0s 到达
    g.final_seen(5000 * ms, now=10.0)
    # final 之前的 speaking（t=4.0s）不能拿来武装新段
    check(not g.step(4000 * ms, True, True, now=10.1),
          "t1 之前的 speaking 不武装新段")
    check(not g.armed, "仍未武装")
    # final 之后很短的 false 归刚刚的 final，不切
    check(not g.step(5100 * ms, True, False, now=10.2),
          "final 之后的短暂 false 不触发切分")
    check(not g.step(5200 * ms, True, False, now=10.3),
          "持续 false 仍在归属窗口内也不切")
    # t1 之后真正重新开口：恢复正常判定（可武装）
    g.step(5400 * ms, True, True, now=10.4)
    g.step(5640 * ms, True, True, now=10.6)
    check(g.armed, "t1 之后重新开口可正常武装")
    check(g.step(5700 * ms, True, False, now=10.7) is False,
          "武装后静音第一帧只记起点")
    check(g.step(5740 * ms, True, False, now=10.7),
          "武装后静音满 40ms 正常切分")

    # 归属窗口过后（>800ms）即使没有新开口也恢复正常判定
    g2 = LipCutGate(arm_ms=240, silence_ms=40, cooldown_s=0.8,
                    post_final_ms=800)
    g2.segment_started()
    g2.final_seen(5000 * ms, now=20.0)
    g2.step(6000 * ms, True, True, now=21.0)
    g2.step(6240 * ms, True, True, now=21.2)
    check(g2.armed, "归属窗口过后恢复普通判定（可正常武装）")


def test_switch() -> None:
    print("①b LipCutGate 换人触发")
    ms = SR // 1000
    g = LipCutGate(arm_ms=240, silence_ms=10000, switch_ms=200,
                   cooldown_s=0.8)
    g.segment_started()
    g.step(0, True, True, speaker_key="A")
    g.step(240 * ms, True, True, speaker_key="A")
    check(g.armed, "A 说满 arm_ms 后武装")
    check(not g.step(300 * ms, True, True, speaker_key="A"),
          "同一 key 不触发切分")
    check(not g.step(320 * ms, True, True, speaker_key="B"),
          "换人第一帧不切")
    check(not g.step(500 * ms, True, True, speaker_key="B"),
          "新 key 未满 switch_ms 不切")
    check(g.step(520 * ms, True, True, speaker_key="B"),
          "新 key 持续 switch_ms 触发")
    check(g.last_reason == "switch", "触发原因标记为 switch")

    # 未武装时不因换人而切
    g2 = LipCutGate(arm_ms=240, silence_ms=10000, switch_ms=200)
    g2.segment_started()
    g2.step(0, True, True, speaker_key="A")
    check(not g2.step(200 * ms, True, True, speaker_key="B"),
          "未武装时换人不切")

    # key 为 None（没有 track）忽略
    g3 = LipCutGate(arm_ms=240, silence_ms=10000, switch_ms=200)
    g3.segment_started()
    g3.step(0, True, True, speaker_key="A")
    g3.step(240 * ms, True, True, speaker_key="A")
    check(not g3.step(500 * ms, True, True, speaker_key=None),
          "key=None 不当作换人")
    check(not g3.step(800 * ms, True, True, speaker_key="A"),
          "key=None 不会打断当前 key")

    # 抖动 A→B→A：计时重置
    g4 = LipCutGate(arm_ms=240, silence_ms=10000, switch_ms=200)
    g4.segment_started()
    g4.step(0, True, True, speaker_key="A")
    g4.step(240 * ms, True, True, speaker_key="A")
    g4.step(320 * ms, True, True, speaker_key="B")
    g4.step(400 * ms, True, True, speaker_key="A")
    g4.step(440 * ms, True, True, speaker_key="B")
    check(not g4.step(600 * ms, True, True, speaker_key="B"),
          "换人计时从中断处重新开始")
    check(g4.step(640 * ms, True, True, speaker_key="B"),
          "重新持续满 switch_ms 才切")

    # invalid 帧不推进换人计时
    g5 = LipCutGate(arm_ms=240, silence_ms=10000, switch_ms=200)
    g5.segment_started()
    g5.step(0, True, True, speaker_key="A")
    g5.step(240 * ms, True, True, speaker_key="A")
    g5.step(320 * ms, True, True, speaker_key="B")
    check(not g5.step(600 * ms, False, False, speaker_key="B"),
          "invalid 帧不触发换人切分")
    check(g5.step(820 * ms, True, True, speaker_key="B"),
          "有效帧恢复后仍按累计时长触发")


def test_face_switch() -> None:
    print("①c SpeakingFaceTracker（逐脸换人，与静音时长无关）")
    t = SpeakingFaceTracker()
    check(t.update(["A"], "A") is None, "第一张脸只记下，不切")
    check(t.update([], "A") is None, "A 停顿时不切")
    check(t.update(["A"], None) is None, "A 恢复（同一张脸）不切")
    check(t.update(["A", "B"], "A") is None, "A 还在说（交叠）不切")
    check(t.update(["B"], "B") == "B", "A 不说了、B 在说 → 换人")
    check(t.update(["B"], "B") is None, "同一张 B 后续帧不重复切")
    check(t.update(["C"], "A") == "C",
          "primary 过期（还没翻）但只有一张脸在说 → 照样切")
    check(t.update(["C", "D"], "A") is None,
          "多张脸在说且 primary 不可用 → 不猜")
    check(t.update(["C"], None) is None,
          "同一张 C 后续帧不重复切")


def main() -> None:
    asyncio.run(_scenario_runner())
    test_gate()
    test_switch()
    test_face_switch()
    test_post_final()
    print()
    if _failures:
        print(f"[FAIL] {len(_failures)} 项未通过")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("[OK] 全部通过")


async def _scenario_runner() -> None:
    print("② 接收循环（中途切分）")
    await _recv_scenario()
    print("③ 时间轴重基准")
    await _rebase_scenario()


if __name__ == "__main__":
    main()
