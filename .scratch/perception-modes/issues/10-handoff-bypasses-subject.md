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
