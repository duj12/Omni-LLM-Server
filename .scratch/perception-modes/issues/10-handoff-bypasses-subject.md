# 10 — 播报中的 hand-off 分支绕过 `speech_is_subject()`

Type: task
Status: open
Blocked by: —

## Problem

播报中、主体已答过、当前转写被视为「主体新的一句」时，hand-off 分支（`vendor/interactioncore/interaction/policy.py` 约 1717 行）直接决定 YIELD/ANSWER，没有先问 `speech_is_subject()`。画外音在播报期间说一句完整的话，只要先被别的路径置上 `answered_since_greet=True`，就能从这条分支把话轮拿走。

## Evidence

写 [[09-add01-stale-mouth-attribution]] 的转移回归测试时碰到：tick 1 走 hand-off 路径把 `answered_since_greet` 置真，tick 2 即便 `speech_is_subject=False`，hand-off 分支照样 ANSWER。测试里靠 `answered_since_greet = False` 绕开了这条路径，问题本身没修。

## Acceptance

- hand-off 分支在放行前调用 `speech_is_subject()`，未背书时保持 HOLD，不 YIELD。
- 现有 SOP07 / 播报中主体提问用例仍绿。
- 补一条回归：播报中画外音提问 → 零 YIELD、零 ANSWER。

## Notes

与 09 分开做：09 是「这句转写归谁」，10 是「两处判断必须用同一把尺」。合在一起改会让 ADD01 的回归信号和 SOP07 的行为变化混在同一次提交里，难分辨。

## Comments

- 2026-12-01：AGV 全量复跑在 `agv-03-3`（`s-8d5453389c64-raw.mkv`，影子编排 8105）复现同一分支的另一个表现：主问题已 ANSWER，18.1s 播报已结束、Agent 仍 busy，转写「原来如此」在 `barge_class=None` 时被 `speech_is_subject()` 放行，`policy.py` 约 1784 行的 hand-off 分支直接 `YIELD sop=07`。`_is_backchannel("原来如此")` 为真，但该分支没有用它；`stamped_backchannel()` 又因没有 StartLux 票返回 False。建议本 ticket 的验收同时覆盖「播报结束后的短附和不得触发 YIELD」，而不只是 `speech_is_subject()`。失败明细见 `.scratch/agv-terminal/06-results.md`「2026-12-01 15:15」。
