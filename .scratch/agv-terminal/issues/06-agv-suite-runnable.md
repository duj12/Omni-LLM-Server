# 06: AGV suite 启用（41 条从 blocked 到 runnable）

**What to build:** 把 AGV 的 41 条停驻期 clip 从 `blocked` 翻为 `runnable`，在 8101 影子编排上逐条回放并给出 verdict。失败时只按「语义一致」原则调整 needle、fixture 或观测，不修改判定逻辑，不新增短语或标签例外。ADD1 导航与 ADD2 点击提问没有 video，不在本 ticket 的范围内。

**Blocked by:** 02（终端形态与 AGV 停驻）

**Status:** ready-for-agent

- [ ] `agv` suite 的 41 条 case 全部 `runnable`，可按套件或单条运行
- [ ] 每条 verdict 来自真实回放（ADD1 / ADD2 除外），不以单测替代
- [ ] 失败项要么修 fixture / 观测 / 转写 needle，要么登记为行为缺口；不得新增短语、同义词或 VLM 标签例外
- [ ] 产出可复现的运行命令与结果摘要（通过数、失败清单、blocked 清单）
- [ ] 大屏 suite 不受影响；13 / 14 / 15 保持 blocked

## Comments

- 2026-11-30：41 条全部转为 `runnable`，回放链路按 suite 声明 `terminal_kind: agv` 与 `media_dir: agv` 跑通；11/12/16 的 Demo2 观测已按素材实际话术对齐。本轮未全绿：TTS / ASR 出现拒连，另有 mouth-subject 锚点、YIELD 连发等行为缺口。明细、分类与 07 前置条件见 [`06-results.md`](../06-results.md)。
- 2026-12-01：素材与 SOP 更新后复核：43 个 mkv 全部对应 SOP，D17 无视频（`agv-D17-1` 改 blocked），可用 clip 为 40。A07 按 SOP 逐条改观测（部分 clip 允许 ANSWER，不再一律要求 YIELD）；A26 的 Agent 垫话降为软备注；ADD01 补主体应答与拒绝画外音 YIELD；A06 改为「WAIT 后对目标句 ANSWER」。明细见 [`06-results.md`](../06-results.md) 的 2026-12-01 节。
- 2026-12-01 13:04：SOP 修正 D17，补上 `s-f55048a6aeff-raw.mkv` 引用；该文件尚未进 `test_data/agv/`，`agv-D17-1` 仍 `blocked`，原因改为「素材文件未到」。其余 case 与 SOP 映射不变。
- 2026-12-01 14:16：`s-f55048a6aeff-raw.mkv` 已补入 `test_data/agv/`；`agv-D17-1` 翻为 `runnable` 并回放 PASS（`GREET sop=17`，未喊姓名）。SOP 44 个引用 / 44 个 mkv 全部命中，可用 clip 为 41 条。
