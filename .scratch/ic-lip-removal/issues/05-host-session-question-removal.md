# 05: 移除宿主「对着当前会话」追问链路

**What to build:** IC 不再产生「对着当前会话」的待问事项；宿主不再向 StartLux 发该追问，也不再回写 `addressed_to_session`。播报中的打断只由 `barge_class` 决定，宿主不再有只为这个兜底分支存在的代码。

**Blocked by:** 04

**Status:** ready-for-agent

- [ ] IC 状态中不再有 `pending_question` / `addressed_to_session`；对应回写与兜底删除
- [ ] 宿主 tick 不再发该追问；相关常量与专属测试删除
- [ ] 状态签名只清理已删的 pause / barge 计时，保留 lip 与 ASR 时间戳
- [ ] IC 与 orchestrator 单测全绿