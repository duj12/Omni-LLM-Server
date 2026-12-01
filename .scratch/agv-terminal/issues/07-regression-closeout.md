# 07: 全量回归与收尾

**What to build:** 在 AGV 能力全部落地后跑完整验收：大屏行为零回归，AGV 停驻 clip 全绿，导航与点击提问有注入证据；观测字段与日志可查；tracker 的 blocked 清单收敛到「等更完整视频」与「无 video」两类。

**Blocked by:** 03（导航活动）、04（外部结束）、05（点击提问）、06（AGV suite 启用）

**Status:** ready-for-agent

- [ ] 大屏 388 条 IC 测试全绿
- [ ] `big_screen` 可跑 clip 全绿；`v2-13-*` / `v2-14` / `v2-15` 仍 blocked 且不计入绿线
- [ ] AGV 40 条 clip 全绿
- [ ] ADD1 导航与 ADD2 点击提问的注入证据归档到 tracker
- [ ] 终端形态、活动、外部结束、点击提问在快照与日志中可查
- [ ] blocked 清单只剩 SOP13 / 14 / 15（等更完整视频）与 ADD1 / ADD2（无 video）
- [ ] 两套终端各留下一条可复现的验收命令

## Comments

- 2026-11-30：外部欢迎与导航活动是真实 AGV 运行时事件，本仓库的简易编排不模拟（`/v1/ic/greet` 对 AGV `face_voice` 返回 409 是此限制）。本仓库只验证 IC 侧实现；端到端验收需 **E2EMPServer + 真实 AGV 小车**。见 ADR 0004「验证边界」。
- 2026-12-01：AGV 首轮全量回放 26 PASS / 14 FAIL；失败项按「ASR 定稿改写丢口型锚 / ASR 并话轮 / 唇动误报 / 素材前提」分类，明细见 [`06-results.md`](../06-results.md)。D17 的新 SOP 视频 `s-f55048a6aeff-raw.mkv` 尚未到 `test_data/agv/`，本轮仍按 40 条可跑计。
