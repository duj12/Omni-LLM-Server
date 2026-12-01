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

## Fix（方案 B，2026-12-01 最终版）

- 宿主只透传 ASR 服务端消息顶层的原始 `index`（per-VAD 段号）：
  `apply_asr(asr_index=...)`，`AsrStateUpdate` 和 `AsrFinal` 都带。
- IC 自己推导 `Speech.turn_index`：
  - 上一条消息 `turn_complete=HIGH` 后的第一条正文取该条 `asr_index`；
  - 新轮开口前的空正文帧先把身份清 0；
  - 定稿前的空转写收尾帧（旧句未答完）暂存身份，同一句回来时保持，
    换成另一句才换轮；
  - 同一话轮内后续 VAD 段的 `index` 变化忽略；
  - `0`/省略 = 本条没有 index，不更新身份；从未有身份则走文本兜底。
- 新话轮开始时主动清空实时主体标记；`pending_turn` 的冻结证据不受影响。
- 标记读写集中到 `InteractionState` 的 `set_mouth_back` /
  `clear_mouth_back` / `same_turn_backed`；`policy.py` 不再持有私有助手。
- 不新增任何 ASR 短语/同义词表；身份来自协议字段与状态转移。

## Acceptance

- IC 测试：同一 `turn_index` 内定稿改写（句首加词/同音修订）仍判主体并
  ANSWER。
- IC 测试：不同话轮（含空正文帧换轮）的相似新句不继承归属。
- IC 测试：新话轮清空实时标记，pending 话轮仍能靠冻结证据 ANSWER。
- 编排侧测试：`AsrState` / `AsrFinal` 只透传原始 `asr_index`；旧 IC
  不带该关键字时不发。
- 09 的迟到唇动、闭嘴上新句等约束保持绿。
- 回放：9 条目标句能进入内容探针；完整 AGV suite 不回归。
## Out of scope

- ASR `turn_complete` 不达 HIGH：`agv-11-5`、`agv-ADD01-1`、`agv-ADD01-4`、
  `agv-16-1`（英文问；2026-12-01 按用户要求暂 block，由 ASR 侧排查后恢复）。
- hand-off 分支对 backchannel 发 YIELD：`agv-03-3`（见
  [[10-handoff-bypasses-subject]]）。
- 素材前提/SOP 话术：`agv-01-2`、`agv-D15-1`、`agv-A07-1` 第一问、
  `agv-ADD01-3` 的 SOP 文案（已单独更正）。

## Result（方案 B，最终）

- 宿主只透传 ASR 服务端消息顶层的原始 `index`：
  `AsrState.asr_index` / `AsrFinal.asr_index` → `apply_asr(asr_index=...)`；
  编排侧不再推导 `turn_index`。
- IC 在 `_advance_turn_identity` 里推导 `Speech.turn_index`：上一条
  `turn_complete=HIGH` 后的首句取 index、空正文帧清 0、同轮忽略后续 index、
  0/省略不更新。
- 新话轮主动清空实时主体标记；`mouth_new_turn_key` 让同一文本的新句在嘴动时
  重新落标记，同时不追认旧句的迟到唇动；`pending_turn` 的冻结证据不受影响。
- 定稿前的空转写收尾帧暂存身份（`turn_identity_hold`），同一句回来时保持；
  空帧不擦掉「刚答过哪句」，已答后出现不同正文则开新话轮。
- 标记读写集中到 `InteractionState.set_mouth_back` /
  `clear_mouth_back` / `same_turn_backed`；`policy.py` 只调用。
- 测试：IC **440 passed**；编排/打分 **67 passed, 3 skipped**；
  `test_asr_state` 覆盖原始 index 透传与两拍清零。
- 回放：复跑完整 37 条（4 条 ASR block）：**33 PASS / 4 FAIL**。失败为
  `agv-01-2`（素材/ASR）、`agv-12-1`（StartLux 0.15）、`agv-D15-1`
  （画外音+唇动误报）、`agv-ADD01-3`（ASR 合并/未达 HIGH；单条 retry **PASS**，
  属 ASR 波动）。ASR 归属类失败为零。
- E2EMPServer：最终以 submodule 引入；迁移时只透传原始 ASR `index`，
  不把它的 `turn_id` 当 `asr_index`。本次不改它的 fork。

## Code-review follow-up (2026-12-01 18:30)（中间版本，最终改为方案 B）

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
