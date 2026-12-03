#!/usr/bin/env python3
"""事件级唇动确认（``LipConfirmGate``）验证。

锁住这些契约：

1. ``off`` / ``disable`` / ``moving`` 是**同一条旁路**：全部 ASR 结果直接下发。
2. 冷启动（一条观测都没有）⇒ 挡住，等唇动；曾活过后停摆 ⇒ 失败开放放行。
3. 停止状态且链路活着：段内无唇动证据 ⇒ 屏蔽、final 暂挂 → 丢弃 → 尾屏蔽。
4. 确认点：起点前 hold 窗、段中、段末 lip_tail 窗，任一命中即放行。
5. 宽限内迟到唇动 ⇒ 放行；宽限内观测停摆 ⇒ 失败开放放行。
6. 短句能量画像：跟**用户自己**已确认的电平比；能量确认不污染画像。
7. 重复帧 / 重复 offline 不重复计数、不重置宽限。

    python -m orchestrator.tests.test_lip_confirm
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.asr.lip_confirm import (  # noqa: E402
    ACT_CONFIRMED_ACTIVE,
    ACT_CONFIRMED_PENDING,
    ACT_DROP,
    ACT_NONE,
    ACT_RELEASE,
    LipConfirmGate,
)

_failures: list = []
SR = 16000


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


def ms(seconds: float) -> int:
    return int(round(seconds * SR))


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def alive(g: LipConfirmGate, clk: FakeClock, at_s: float = 0.0) -> None:
    """保持链路活着的一次「没人说话」观测。"""
    g.observe(ms(at_s), True, False, wall=clk.t)


def final(g: LipConfirmGate, clk: FakeClock, t0_s: float, t1_s: float,
          *, level=None):
    return g.on_final(ms(t0_s), ms(t1_s), clk.t, level=level)


def main() -> None:
    # ---------------------------------------------------------------- #
    print("1) off：恒等放行")
    clk = FakeClock()
    g = LipConfirmGate(mode="off", clock=clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(not g.policy_mask(clk.t), "policy_mask 恒 False")
    check(not g.enforcing_mask(clk.t), "enforcing_mask 恒 False")
    v = final(g, clk, 1.0, 2.0)
    check(v.action == "post", "final 直接 post")

    # ---------------------------------------------------------------- #
    print("2) 冷启动挡住；观测停摆才失败开放")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", grace_ms=600, clock=clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(g.policy_mask(clk.t), "冷启动（无任何观测）⇒ 屏蔽")
    check(final(g, clk, 1.0, 3.0).action == "hold",   # 2s，走长段宽限
          "冷启动 ⇒ final 暂挂，不失败开放")
    check(g.poll(clk.t + 0.7) == ACT_DROP, "冷启动 ⇒ 宽限到期丢弃")
    check(g.stats["fail_open_episodes"] == 0, "冷启动不计 fail-open")

    clk = FakeClock()
    g = LipConfirmGate(mode="apply", stale_ms=1500, clock=clk)
    alive(g, clk)
    clk.t += 3.0                       # 超过 stale
    g.on_segment_start(ms(2.0), clk.t)
    check(final(g, clk, 2.0, 3.0).action == "post", "曾活过但停摆 ⇒ post")
    check(g.stats["fail_open_episodes"] >= 1, "记录 fail-open")

    # ---------------------------------------------------------------- #
    print("3) 链路活着、无唇动证据：屏蔽 → final 暂挂 → 丢弃 → 尾屏蔽")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", grace_ms=600, tail_ms=1500, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(g.policy_mask(clk.t), "活跃未确认段 ⇒ 策略屏蔽")
    check(g.enforcing_mask(clk.t), "apply 真正屏蔽")
    v = final(g, clk, 1.0, 3.0)          # 2s，走「长段」宽限
    check(v.action == "hold", "final 暂挂")
    check(g.has_pending(), "有暂挂")
    check(g.poll(clk.t + 0.3) == ACT_NONE, "宽限未到不处置")
    check(g.poll(clk.t + 0.7) == ACT_DROP, "宽限到期 ⇒ drop")
    g.observe(ms(0.0), True, False, wall=clk.t + 0.7)   # 保持链路活着
    check(g.policy_mask(clk.t + 0.7), "丢弃后仍在尾屏蔽内")
    g.observe(ms(0.0), True, False, wall=clk.t + 2.3)
    check(not g.policy_mask(clk.t + 2.3), "尾屏蔽结束 ⇒ 解除")
    check(g.stats["dropped_finals"] == 1, "统计 dropped_finals")

    # ---------------------------------------------------------------- #
    print("4) 起点前 hold 窗内有唇动 ⇒ 段直接确认")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", hold_ms=2500, clock=clk)
    g.observe(ms(0.0), True, False, wall=clk.t)
    g.observe(ms(1.0), True, True, wall=clk.t)     # 起点前 1s（<2.5s）
    g.on_segment_start(ms(2.0), clk.t)
    check(not g.policy_mask(clk.t), "起点确认 ⇒ 不屏蔽")
    check(final(g, clk, 2.0, 3.0).action == "post", "final post")
    check(g.stats["confirmed_at_start"] == 1, "统计 confirmed_at_start")

    # ---------------------------------------------------------------- #
    print("5) 段中唇动确认 ⇒ 立即解除屏蔽")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(g.policy_mask(clk.t), "起点无证据暂屏蔽")
    act = g.observe(ms(1.5), True, True, wall=clk.t)
    check(act == ACT_CONFIRMED_ACTIVE, "observe 返回 confirmed_active")
    check(not g.policy_mask(clk.t), "确认后不再屏蔽")
    check(final(g, clk, 1.0, 2.0).action == "post", "final post")
    check(g.stats["confirmed_mid"] == 1, "统计 confirmed_mid")

    # ---------------------------------------------------------------- #
    print("6) 宽限内迟到唇动 ⇒ 放行")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", grace_ms=600, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(final(g, clk, 1.0, 2.0).action == "hold", "先暂挂")
    act = g.observe(ms(2.5), True, True, wall=clk.t)   # t1+1.0s 内
    check(act == ACT_CONFIRMED_PENDING, "observe 返回 confirmed_pending")
    check(g.release_pending(), "release_pending 成功")
    check(not g.has_pending(), "暂挂已清")
    check(g.stats["released_in_grace"] == 1, "统计 released_in_grace")

    # ---------------------------------------------------------------- #
    print("7) 宽限内观测停摆 ⇒ 失败开放放行")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", grace_ms=3000, stale_ms=1500, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    final(g, clk, 1.0, 2.0)
    clk.t += 3.0
    check(g.poll(clk.t) == ACT_RELEASE, "观测停摆 ⇒ release")

    # ---------------------------------------------------------------- #
    print("8) 新确认段取消尾屏蔽")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", grace_ms=400, tail_ms=1500, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    final(g, clk, 1.0, 3.0)              # 2s，走「长段」宽限
    check(g.poll(clk.t + 0.5) == ACT_DROP, "先丢弃并进入尾屏蔽")
    check(g.policy_mask(clk.t + 0.5), "尾屏蔽生效")
    g.observe(ms(3.0), True, True, wall=clk.t + 0.6)    # 下一段起点前证据
    g.on_segment_start(ms(3.5), clk.t + 0.6)
    check(not g.policy_mask(clk.t + 0.6), "确认段清掉尾屏蔽")

    # ---------------------------------------------------------------- #
    print("9) valid=False 永远不算证据")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    alive(g, clk)
    g.observe(ms(0.5), False, True, wall=clk.t)   # speaking=True 但无效
    g.on_segment_start(ms(1.0), clk.t)
    check(g.policy_mask(clk.t), "无效观测不开门")
    check(final(g, clk, 1.0, 2.0).action == "hold", "final 仍暂挂")

    # ---------------------------------------------------------------- #
    print("10) shadow：只统计，不拦")
    clk = FakeClock()
    g = LipConfirmGate(mode="shadow", clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(g.policy_mask(clk.t), "shadow 的策略口径也是屏蔽")
    check(not g.enforcing_mask(clk.t), "但 enforcing=False")
    v = final(g, clk, 1.0, 3.0)          # 2s，走「长段」判定
    check(v.action == "post" and v.shadow_drop, "final 照发并标记 would_drop")
    check(g.stats["would_drop_finals"] == 1, "统计 would_drop_finals")
    check(not g.has_pending(), "shadow 不暂挂")

    # ---------------------------------------------------------------- #
    print("11) 重复 speaking 帧不重复计数")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    a1 = g.observe(ms(1.5), True, True, wall=clk.t)
    a2 = g.observe(ms(1.5), True, True, wall=clk.t)   # 同一采样，重复
    check(a1 == ACT_CONFIRMED_ACTIVE and a2 == ACT_NONE, "第二次无动作")
    check(g.stats["confirmed_mid"] == 1, "计数只加一次")

    # ---------------------------------------------------------------- #
    print("12) 重复 offline 不重复暂挂")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(final(g, clk, 1.0, 2.0).action == "hold", "第一条暂挂")
    check(final(g, clk, 1.0, 2.0).action == "ignore", "重复到达 ⇒ ignore")
    check(g.stats["held_finals"] == 1, "只暂挂一次")

    # ---------------------------------------------------------------- #
    print("13) 运动模式：全部放行；停止后下一段重新要求唇动")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    alive(g, clk)
    check(g.set_motion(True, clk.t) == ACT_NONE, "进入运动")
    check(not g.policy_mask(clk.t), "运动时不屏蔽")
    g.on_segment_start(ms(1.0), clk.t)
    check(final(g, clk, 1.0, 2.0).reason == "motion", "运动段直接 post")
    check(g.stats["motion_segments"] == 1, "统计 motion_segments")
    g.set_motion(False, clk.t)
    alive(g, clk)
    g.on_segment_start(ms(5.0), clk.t)
    check(g.policy_mask(clk.t), "停止后新段重新要唇动")
    check(final(g, clk, 5.0, 6.0).action == "hold", "新段无证据 ⇒ 暂挂")

    # ---------------------------------------------------------------- #
    print("14) disable 与 off 逐项一致")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    g.disable("perception_mode=voice_only")
    check(g.mode == "off", "mode 置 off")
    check(not g.policy_mask(clk.t), "policy_mask False")
    g.on_segment_start(ms(1.0), clk.t)
    v = final(g, clk, 1.0, 2.0)
    check(v.action == "post" and v.reason == "off", "final post / off")
    check(not g.has_pending(), "无暂挂")

    # ---------------------------------------------------------------- #
    print("15) moving 与 off 对同一输入产生相同的转发判定")
    seq = [("start", 1.0), ("final", 1.0, 2.0),
           ("start", 3.0), ("final", 3.0, 4.0)]
    verdicts = []
    for mode, moving in (("off", False), ("apply", True)):
        clk = FakeClock()
        g = LipConfirmGate(mode=mode, clock=clk)
        if moving:
            g.set_motion(True, clk.t)
        out = []
        for item in seq:
            if item[0] == "start":
                g.on_segment_start(ms(item[1]), clk.t)
                out.append("mask=%d" % g.policy_mask(clk.t))
            else:
                out.append(final(g, clk, item[1], item[2]).action)
        verdicts.append(out)
    check(verdicts[0] == verdicts[1], "两条旁路判定完全一致")

    # ---------------------------------------------------------------- #
    print("16) 短句能量兜底：与用户已确认电平相当 ⇒ 立即 post")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", level_tol_db=6.0, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    g.observe(ms(1.5), True, True, wall=clk.t)          # 学习段：唇动确认
    final(g, clk, 1.0, 2.0, level={"peak_db": -32.0, "floor_db": -55.0})
    check(g.user_level_db is not None
          and abs(g.user_level_db - (-32.0)) < 0.1, "画像学到 -32dBFS")

    g.on_segment_start(ms(10.0), clk.t)
    v = final(g, clk, 10.0, 10.4,
              level={"peak_db": -33.0, "floor_db": -55.0})   # 400ms 短句
    check(v.action == "post" and v.reason == "short_level",
          "短句能量确认 ⇒ 立即 post")
    check(g.stats["confirmed_short_level"] == 1, "统计 confirmed_short_level")
    check(not g.has_pending(), "不暂挂")

    # ---------------------------------------------------------------- #
    print("17) 短句低于噪底 + margin ⇒ 不确认、暂挂后丢弃")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", short_grace_ms=2500, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    g.observe(ms(1.5), True, True, wall=clk.t)
    final(g, clk, 1.0, 2.0, level={"peak_db": -32.0, "floor_db": -55.0})
    g.on_segment_start(ms(10.0), clk.t)
    v = final(g, clk, 10.0, 10.4,
              level={"peak_db": -46.0, "floor_db": -55.0})   # < -45
    check(v.action == "hold", "能量不够 ⇒ 暂挂等迟到唇动")
    g.observe(ms(0.0), True, False, wall=clk.t + 2.6)   # 链路保持活着
    check(g.poll(clk.t + 2.6) == ACT_DROP, "2.5s 后丢弃")
    check(g.stats["short_dropped"] == 1, "统计 short_dropped")

    # ---------------------------------------------------------------- #
    print("18) 会话第一句（无画像）：cold_dbfs 兜底")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", cold_dbfs=-45.0, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(final(g, clk, 1.0, 1.4,
                level={"peak_db": -40.0, "floor_db": -55.0}).action == "post",
          "-40dBFS ≥ cold ⇒ post")

    clk = FakeClock()
    g = LipConfirmGate(mode="apply", cold_dbfs=-45.0, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    check(final(g, clk, 1.0, 1.4,
                level={"peak_db": -50.0, "floor_db": -60.0}).action == "hold",
          "-50dBFS < cold ⇒ 暂挂")

    # ---------------------------------------------------------------- #
    print("19) 能量确认的段不更新画像")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    g.observe(ms(1.5), True, True, wall=clk.t)
    final(g, clk, 1.0, 2.0, level={"peak_db": -32.0, "floor_db": -55.0})
    before = g.stats["profile_updates"]
    g.on_segment_start(ms(10.0), clk.t)
    final(g, clk, 10.0, 10.4, level={"peak_db": -33.0, "floor_db": -55.0})
    check(g.stats["profile_updates"] == before, "short_level 不学画像")

    # ---------------------------------------------------------------- #
    print("20) 运动状态切换清空画像")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    g.observe(ms(1.5), True, True, wall=clk.t)
    final(g, clk, 1.0, 2.0, level={"peak_db": -32.0, "floor_db": -55.0})
    check(g.user_level_db is not None, "先有画像")
    g.set_motion(True, clk.t)
    g.set_motion(False, clk.t)
    check(g.user_level_db is None, "退出运动后画像清空")

    # ---------------------------------------------------------------- #
    print("21) 已确认的新段优先于上一段的暂挂/尾屏蔽")
    clk = FakeClock()
    g = LipConfirmGate(mode="apply", grace_ms=600, tail_ms=1500, clock=clk)
    alive(g, clk)
    g.on_segment_start(ms(1.0), clk.t)
    final(g, clk, 1.0, 3.0)                     # 上一段背景暂挂
    check(g.has_pending(), "上一段仍在宽限内")
    g.on_segment_start(ms(4.0), clk.t + 0.1)    # 用户紧接着开口（新段）
    g.observe(ms(4.05), True, True, wall=clk.t + 0.1)
    check(not g.policy_mask(clk.t + 0.1),
          "新段已确认 ⇒ 不被上一段暂挂压住")
    check(g.poll(clk.t + 0.7) == ACT_DROP, "上一段宽限到期照常丢弃")

    print()
    if _failures:
        print(f"FAILED {len(_failures)} 项")
        sys.exit(1)
    print("ALL OK")


if __name__ == "__main__":
    main()
