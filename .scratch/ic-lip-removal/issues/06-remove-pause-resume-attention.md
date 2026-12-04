# 06: 删除 pause/resume 与注意力子系统

**What to build:** 删除在所有终端都不装配的注意力规则与 pause/resume 副作用，包括 VLM attention 文本 token 匹配、注意力暂停状态、三个副作用方法、相关阈值与快照字段。无用户可见行为变化；表达式 sink 仍保留播放与停止能力。

**Blocked by:** 04（可与 05 并行）

**Status:** ready-for-agent

- [ ] attention 规则、常量、token 匹配与注意力暂停状态删除
- [ ] pause/resume 开关与副作用方法删除；表达式 sink 的播放 / 停止能力保留
- [ ] 快照与事件不再包含 pause / attention 相关字段
- [ ] 单测全绿；AGV / 大屏回放无行为变化