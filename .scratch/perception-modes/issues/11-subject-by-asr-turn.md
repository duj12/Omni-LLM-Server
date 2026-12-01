# 11 — 用 ASR 话轮身份判断「这句话是不是主体说的」

Type: task
Status: resolved
Blocked by: —

## Problem

IC 用「定稿文本是不是说话时 partial 的前缀延伸」来判断 ASR 定稿是否属于
同一句话、同一个人。ASR 定稿经常在句首加词、改同音字或并入旁白，此时人已
闭嘴（`lip=LOW`、`说=NONE`），代码的补救条件也不成立，这句就被判成非主体，
内容探针不问，直接 HOLD。

AGV 全量复跑里 9 条属于这一类：

- `agv-11-1`、`agv-12-1`、`agv-12-4`、`agv-16-1`（英文问）、`agv-A06-2`、
  `agv-A26-2`、`agv-A07-1`（第二问）、`agv-A07-5`、`agv-ADD01-3`。
- 这些句子的 ASR 定稿 `turn_complete=HIGH`、`asr_confidence=HIGH`，唇动在
  说话期间正常；失败点只在 IC 的文本归属判断。

## Root cause

`advance_mouth_back` 把「同一句话」记录成 `mouth_backed_key`，`speech_is_subject`
要求当前定稿的 `transcript_content_key` 与它是前缀关系，或满足很窄的
`same_mouth_revision`。ASR 的 `index` 是 per-VAD 段号，一句话会被拆成多段，
不能直接当身份；需要本轮**起点**段号（`turn_index`）作为话轮身份，但编排层
和 IC 都没有把它传下来。

## Fix

- ASR 每条消息的 `index`（online/offline 都有）经 `AsrState` 归一成本轮
  起点 `turn_index`，再经 `AsrFinal` 传到 IC 的 `apply_asr(turn_index=...)`。
- `mouth_backed_turn` 在落「这句话是主体说的」时记录当前 `turn_index`。
- `speech_is_subject` 在两边都有身份时**只认话轮身份相同**；没有身份（旧 IC /
  旧测试）时退回现有文本规则。
- 换话轮表示另一句，旧归属不能继承；静音窗口、迟到唇动、09 的防误归属
  约束保持不变。

不新增任何 ASR 短语/同义词表；身份来自 ASR 协议字段，不是文本含义。

## Acceptance

- 新增 IC 测试：同一 `turn_index` 内定稿改写（句首加词/同音修订）仍判主体
  并 ANSWER。
- 新增 IC 测试：不同 `turn_index` 的相似新句不继承归属。
- 09 的 `test_mouth_anchor_does_not_transfer_to_a_closed_mouth_sentence`、
  `test_offscreen_after_silence_does_not_inherit_mouth` 等保持绿。
- 编排侧测试：`AsrState`/`AsrFinal` 的 `turn_index` 透传，旧 IC 不带该关键字时
  不发。
- 回放：`agv-11-1`、`agv-12-1`、`agv-12-4`、`agv-16-1` 英文问、
  `agv-A06-2`、`agv-A26-2`、`agv-A07-1` 第二问、`agv-A07-5`、
  `agv-ADD01-3` 的目标句能进入内容探针。

## Out of scope

- ASR `turn_complete` 不达 HIGH：`agv-11-5`、`agv-ADD01-1`、`agv-ADD01-4`、
  `agv-16-1`（英文问；2026-12-01 按用户要求暂 block，由 ASR 侧排查后恢复）。
- hand-off 分支对 backchannel 发 YIELD：`agv-03-3`（见
  [[10-handoff-bypasses-subject]]）。
- 素材前提/SOP 话术：`agv-01-2`、`agv-D15-1`、`agv-A07-1` 第一问、
  `agv-ADD01-3` 的 SOP 文案（已单独更正）。

## Result

- ASR 每条消息的 `index` 进 `AsrState`；`AsrStateTracker` 另存本轮**起点**
  身份 `turn_index`（同一话轮被拆成多个 VAD 段时不变，`完=HIGH` 后的下一句
  才换），经 `AsrStateUpdate` / `AsrFinal` 传到 IC 的
  `apply_asr(turn_index=...)`。编排侧用 `ic.supports()` 探测，旧 IC 不发。
- IC 的 `mouth_backed_turn` 记录落归属时的 `turn_index`；
  `speech_is_subject` 在两边都有身份时只认身份相同，没有身份才退回文本规则。
  `advance_mouth_back` 在同一身份下不再因定稿改写或 1.5s 静音清掉归属；
  换身份才清。09 的迟到唇动、闭嘴上新句等约束保持不变。
- 测试：IC 新增 2 条（同一身份定稿改写仍 ANSWER；不同身份相似新句不继承），
  IC 全量 **439 passed**；`test_asr_state` 新增原始段号/话轮身份透传与两拍
  清零；`test_ic_state_passthrough` 覆盖 `turn_index` 转发；编排相关
  **35 passed, 3 skipped**。
- 回放 9 条：`agv-11-1`、`agv-12-4`、`agv-16-1`、`agv-A06-2`、`agv-A26-2`、
  `agv-A07-1`、`agv-A07-5`、`agv-ADD01-3` **PASS**；`agv-12-1` 仍 FAIL，
  但原因已不是文本归属：StartLux 对「看，今天访客很多，感觉有点焦虑。」
  返回 `expects_reply=yes` 但置信度 **0.15**，低于 `CONTENT_COMMIT_CONFIDENCE
  = 0.55`，IC 按设计不猜，pending 1.5s 超时。这是决策探针置信度问题。
- 修复后完整 41 条：**34 PASS / 7 FAIL**，文本归属类失败清零。剩余失败为
  ASR `turn_complete`（11-5 / ADD01-1 / ADD01-4，16-1 英文问本轮也停在 LOW）、
  StartLux 置信度（12-1）、素材前提（01-2 / D15-1）。`agv-03-3` 也转绿。

## Code-review follow-up (2026-12-01 18:30)

- IC 字段/API 统一改名为 `turn_index`（`Speech.turn_index`、
  `apply_asr(turn_index=...)`、`mouth_backed_turn`），与 GLOSSARY 的
  “话轮身份”一致；不再用 `segment_index` 这个会与 per-VAD 段号混淆的名字。
- 编排侧只发 `turn_index`；删除 `turn_index or segment_index` 回退，
  per-VAD `segment_index` 只留在 `AsrState` 里做观测。
- 修 `turn_index` 空正文状态帧吃掉换轮闩的问题：`prev_tc == HIGH` 时，
  空正文帧先把身份清 0，等新轮第一句正文再取自己的 index。
- 提取 `_same_turn_backed` / `_set_mouth_back` / `_clear_mouth_back`，
  以及编排侧的 `_ic_turn_kwargs`，消除重复块。
- 新增测试：`AsrFinal` 的 `turn_index` 透传（新旧 IC 各一条）、空正文帧
  换轮、IC 不同话轮不继承。
- 回归：IC **439 passed**；编排/打分相关 **67 passed, 3 skipped**；
  `test_asr_state` 通过。
- 回放 9 条：8 PASS；`agv-12-1` 仍只差 StartLux 置信度（0.15）。
  `agv-16-1` 已按用户要求 blocked，不在本轮。
- 2026-12-01 19:00：review 修正后完整 37 条（4 条 ASR block）复跑：
  **34 PASS / 3 FAIL**，失败只剩 `agv-01-2`（素材/ASR）、`agv-12-1`
  （StartLux 置信度）、`agv-D15-1`（画外音+唇动误报）；文本归属类失败为零。
