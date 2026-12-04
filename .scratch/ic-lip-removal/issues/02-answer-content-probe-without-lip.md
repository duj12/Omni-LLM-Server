# 02: 已下发的话轮都可回答（ANSWER / 内容探针路径）

**What to build:** 任何 `turn_complete=HIGH` 的话轮都会调度 `expects_reply` / `is_closing` 内容探针并进入回答闸，不再要求唇动背书；删除「画面外人声 HOLD」整段。用户可见效果：主体问题定稿时 `lip=LOW` 也能得到 ANSWER。

**Blocked by:** 01

**Status:** ready-for-agent

- [ ] HIGH 话轮无论 lip 档位如何都会发出内容探针
- [ ] 已下发的话轮不再因「非主体」被 HOLD；画面外 HOLD 分支删除
- [ ] 单测：`lip=LOW` 的完整问题得到 ANSWER；空转写不触发内容探针
- [ ] 回放 `agv-ADD01-3`：记录主体问题是否得到 ANSWER；若仍失败，归因 ASR 定稿/拆分并记录

## Comments

2026-12-04：单元测试全绿。`agv-ADD01-3` 定向回放：主体问题在 8.3s 得到 ANSWER；随后 ASR 把旁听句并进同一段（「你可以给我介绍一下你吗？哦对对对就是门口…」），该段拿到 `true_interrupt` 票并在播报中触发 YIELD，clip 仍红。这是 ASR 未过滤旁听导致的输入问题，按 Q6(a) 归因 ASR；YIELD 侧由 03/04 继续收敛。
