# 08: 文档与 AGV 全量验收

**What to build:** 更新 GLOSSARY 的「主体语音 / 非主体语音」、新增 ADR（主体归属由 ASR 拥有，IC 只消费已下发话轮）、更新宿主契约；跑快测、三条抽样回放与 AGV 全量 suite，逐 clip 记录结果。

**Blocked by:** 07

**Status:** ready-for-agent

- [ ] GLOSSARY、ADR 与宿主契约更新，明确 lip 与时间戳是 raw 事实、IC 不读取
- [ ] InteractionCore + orchestrator 快测全绿
- [ ] 抽样回放通过：真打断（A07-6）、附和不让路（03-1）、ADD01-3
- [ ] AGV 全量逐 clip 记录；`ADD01` 若仍红，如实归因 ASR，不调阈值、不加词表、不改为 blocked