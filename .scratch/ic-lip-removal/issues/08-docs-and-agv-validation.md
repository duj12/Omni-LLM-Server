# 08: 文档与 AGV 全量验收

**What to build:** 更新 GLOSSARY 的「主体语音 / 非主体语音」、新增 ADR（主体归属由 ASR 拥有，IC 只消费已下发话轮）、更新宿主契约；跑快测、三条抽样回放与 AGV 全量 suite，逐 clip 记录结果。

**Blocked by:** 07

**Status:** ready-for-agent

- [ ] GLOSSARY、ADR 与宿主契约更新，明确 lip 与时间戳是 raw 事实、IC 不读取
- [ ] InteractionCore + orchestrator 快测全绿
- [ ] 抽样回放通过：真打断（A07-6）、附和不让路（03-1）、ADD01-3
- [ ] AGV 全量逐 clip 记录；`ADD01` 若仍红，如实归因 ASR，不调阈值、不加词表、不改为 blocked
## Comments

2026-12-04：文档更新完成（GLOSSARY「主体语音/非主体语音」、ADR-0006、IC README 宿主契约）。快测：InteractionCore 364 passed / 1 skipped；orchestrator 168 passed / 3 skipped；scorer 31 passed。

AGV 全量（`run_orch_agv.sh` 默认配置，8116）：**40/40 PASS**（40 runnable，0 FAIL）。关键 clip：A07-6 YIELD @19300「别说了。」；ADD01-2 subject ANSWER @14s；ADD01-3 subject ANSWER @8.1s；03-1 附和不让路。本轮 ADD01 未出现 ASR 旁听泄漏。
