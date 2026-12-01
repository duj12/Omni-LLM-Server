# 07: 全量回归与收尾

**What to build:** 在 AGV 能力全部落地后跑完整验收：大屏行为零回归，AGV 停驻 clip 全绿，导航与点击提问有注入证据；观测字段与日志可查；tracker 的 blocked 清单收敛到「等更完整视频」与「无 video」两类。

**Blocked by:** 03（导航活动）、04（外部结束）、05（点击提问）、06（AGV suite 启用）

**Status:** ready-for-agent

- [ ] 大屏 388 条 IC 测试全绿
- [ ] `big_screen` 可跑 clip 全绿；`v2-13-*` / `v2-14` / `v2-15` 仍 blocked 且不计入绿线
- [ ] AGV 41 条 clip 全绿
- [ ] ADD1 导航与 ADD2 点击提问的注入证据归档到 tracker
- [ ] 终端形态、活动、外部结束、点击提问在快照与日志中可查
- [ ] blocked 清单只剩 SOP13 / 14 / 15（等更完整视频）与 ADD1 / ADD2（无 video）
- [ ] 两套终端各留下一条可复现的验收命令

## Comments

- 2026-11-30：外部欢迎与导航活动是真实 AGV 运行时事件，本仓库的简易编排不模拟（`/v1/ic/greet` 对 AGV `face_voice` 返回 409 是此限制）。本仓库只验证 IC 侧实现；端到端验收需 **E2EMPServer + 真实 AGV 小车**。见 ADR 0004「验证边界」。
- 2026-12-01：AGV 首轮全量回放 26 PASS / 14 FAIL；失败项按「ASR 定稿改写丢口型锚 / ASR 并话轮 / 唇动误报 / 素材前提」分类，明细见 [`06-results.md`](../06-results.md)。D17 的 `s-f55048a6aeff-raw.mkv` 已到位并回放 PASS，当前按 41 条可跑计。
- 2026-12-01 15:15：合并后（父仓 `e17b7db`、IC `9127584`）在 8105 影子编排全量复跑 41 条：**25 PASS / 16 FAIL / 0 INCONCLUSIVE**。失败聚类为口型锚被 ASR 定稿改写清空（11 条）、hand-off 对 backchannel 发 YIELD（03-3）、唇动漏检（A07-4，单条复跑转绿）、唇动误报（D15-1）、SOP01 素材前提（01-2）、SOP 与素材话术不一致（A07-1 第一问、ADD01-3）。本轮未改判定逻辑、观测或素材。明细与复跑命令见 [`06-results.md`](../06-results.md)「2026-12-01 15:15 合并后全量复跑」。
- 2026-12-01 15:56：合并 `origin/dev` 的 `aa79834`（唇动 wav 按帧时刻取音频，修 8103 积压）后，只复跑 15:15 的 16 条失败 clip：**1 PASS / 15 FAIL**。转绿的是 `agv-A07-4`（SOP A07 打断让话，`s-6135b3b2a0df-raw.mkv`，首问 ANSWER）。15 条失败按真实原因拆开，**不是人脸唇动检测错，也不是 `user_speaking` 不准**：
  - **IC 文本归属逻辑（9 条）**：`agv-11-1`、`agv-12-1`、`agv-12-4`、`agv-16-1`（英文问）、`agv-A06-2`、`agv-A26-2`、`agv-A07-1`（第二问）、`agv-A07-5`、`agv-ADD01-3`。这些句子 ASR 定稿 `turn_complete=HIGH`、`asr_confidence=HIGH`，唇动和 `说` 正常；IC 用「定稿文本是否是说话时 partial 的前缀延伸」判断同句，定稿改写文本且人已闭嘴后判成非主体，内容探针不触发。
  - **ASR 服务端 `turn_complete`（2 条）**：`agv-11-5`（SOP11 声音情绪，`s-f7125221559d`，问题句 `完` 三轮都是 LOW）、`agv-ADD01-4`（SOP ADD01 忽略画外音，`s-b77da1503d07`，多数轮次 LOW，15:15 曾 HIGH）。这类即使修好 IC 归属逻辑也不会答。
  - **`agv-ADD01-1`**（SOP ADD01，`s-02bf67463f01`）：主体请求 `完=MEDIUM`（三轮一致），叠加 hand-off 连发 YIELD，先答了外卖画外音。
  - **`agv-03-3`**（SOP03 附和不停播，`s-8d5453389c64`）：hand-off 分支在「原来如此」处发 YIELD。
  - **`agv-01-2`**（SOP01 请求重说，`s-98b270813401`）：ASR 对碎片给 HIGH、StartLux 判 `expects_reply=False`；素材没有「第一次没听清」。
  - **`agv-D15-1`**（SOP D15 通用欢迎，`s-9c94bce66a63`）：素材是「已在对话中」，3.1s 直接进 LISTENING。
  - 两处 SOP/素材话术不一致：`agv-A07-1` 首问（SOP「终端产品」vs 素材「你们公司」）、`agv-ADD01-3`（SOP「你们公司」vs 素材「你吗」）。
  逐条话术、期望与归因见 [`06-results.md`](../06-results.md)「2026-12-01 15:56」的逐条表。其余 25 条未重跑，全量基线在 merge 后尚未重验。
- 2026-12-01 17:05：口型归属修复（`perception-modes/issues/11`）后复跑 9 条代码逻辑用例：**8 PASS / 1 FAIL**。`agv-11-1`、`agv-12-4`、`agv-16-1`、`agv-A06-2`、`agv-A26-2`、`agv-A07-1`、`agv-A07-5`、`agv-ADD01-3` 转绿；`agv-12-1` 仍未答，但原因已不是文本归属——StartLux 返回 `expects_reply=yes` 但置信度 0.15，低于 `CONTENT_COMMIT_CONFIDENCE=0.55`，IC 按设计不猜、pending 超时。另有 `agv-A07-1` / `agv-ADD01-3` 的 SOP 与 `cases.json` 话术已按素材更正。ASR `turn_complete`（`agv-11-5`、`agv-ADD01-1`、`agv-ADD01-4`）等 ASR 侧修复；`agv-03-3`、`agv-01-2`、`agv-D15-1` 未处理。其余 25 条未重跑，建议修复批次结束后跑完整 41 条。
- 2026-12-01 17:42：口型归属修复后跑完整 41 条：**34 PASS / 7 FAIL**。失败只剩：ASR `turn_complete`（`agv-11-5`、`agv-ADD01-1`、`agv-ADD01-4`；`agv-16-1` 英文问本轮也停在 LOW，属 ASR 侧波动）、StartLux 置信度（`agv-12-1`，0.15 < 0.55）、素材前提/感知（`agv-01-2`、`agv-D15-1`）。`agv-03-3` 转绿。文本归属类失败已清零。明细见 [`06-results.md`](../06-results.md)「2026-12-01 17:42」。
- 2026-12-01 18:00：按用户要求，`agv-11-5`、`agv-ADD01-1`、`agv-ADD01-4`、`agv-16-1` 暂 `blocked`（ASR `turn_complete` 未达 HIGH，等 ASR 侧修复），不参与回放；AGV 可跑集 41 → 37，`test_score.py` 断言同步。按 17:42 全量折算，37 条中 34 绿，剩余 `agv-12-1`（StartLux 置信度）、`agv-01-2`（素材前提）、`agv-D15-1`（画外音+唇动误报）。ASR 修复后恢复这 4 条并重跑。
- 2026-12-01 18:30：按 code-review 修了命名（`turn_index`）、per-VAD 回退和 `turn_index` 空正文帧换轮漏洞；补 `AsrFinal` 透传/空帧/不同话轮测试。IC 439 passed，编排/打分 67 passed, 3 skipped。复跑 9 条（16-1 已 block）：8 PASS，`agv-12-1` 仍只差 StartLux 0.15 置信度。
- 2026-12-01 19:00：review 修正后完整 37 条（4 条 ASR block）：**34 PASS / 3 FAIL**，失败为 `agv-01-2`（素材/ASR）、`agv-12-1`（StartLux 置信度 0.15）、`agv-D15-1`（画外音+唇动误报）；无回归。
- 2026-12-01 22:07：方案 B 重构后跑完整 37 条（4 条 ASR block）：**33 PASS / 4 FAIL**。失败为 `agv-01-2`（素材/ASR）、`agv-12-1`（StartLux 0.15）、`agv-D15-1`（画外音+唇动误报）、`agv-ADD01-3`（ASR 合并/未达 HIGH，单条 retry PASS）。宿主只透传原始 `asr_index`，IC 推导话轮身份；IC 440 passed，编排/打分 67 passed, 3 skipped。ASR 归属类失败为零。
