# 04: 播报打断只看音频开口与 StartLux 真打断

**What to build:** 播报中 `true_interrupt` 过置信闸即 YIELD；`backchannel` / `false_barge` / 低置信 / 无票继续播报；face 与 lip 不再参与。打断状态收敛为单个布尔，删除 soft 相位、duck、pause 与「对着当前会话」之前的兜底动作。

**Blocked by:** 03

**Status:** ready-for-agent

- [ ] 本话轮、同正文键、`true_interrupt` 且置信 ≥ 0.55 → 同一拍 YIELD
- [ ] `backchannel` / `false_barge` / 低置信 / 无票 / 短正文 → 继续播报
- [ ] face / lip 任意档位都不改变打断结果
- [ ] 回放：A07-6「别说了」让路；03-1 附和不让路
- [ ] 单测覆盖真打断、附和、误打断、低置信四种

## Comments

2026-12-04：单元测试全绿；`agv-03-1` 回放 PASS（附和不让路），`agv-A07-6` 回放 PASS（「别说了」让路）。A07-6 暴露出瞬时 VAD 不能作为提交条件：`别说了。` 到达时 `true_interrupt=0.91` 但 `user_speaking=NONE`（说完的下一拍已回落）。提交条件最终收敛为「播报中 + 本话轮 + 同正文键 + `true_interrupt` 且置信 ≥0.55」；票本身就是音频想拿话轮的结论。旧相位机、duck、pause 与「对着当前会话」兜底一并删除。
