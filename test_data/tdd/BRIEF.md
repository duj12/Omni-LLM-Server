# SOP TDD brief（给实现 agent）

## Why

用终端侧 SOP 表组织可机器判定的测试数据集，支撑 InteractionCore / 编排侧的 TDD。不要用宽松「有 ANSWER 就算过」当唯一闸。

源 md 已按 Demo 列写清 **IC 判什么 / Agent 答什么**。本 brief 与 `cases.json`（version 2）与之对齐。

## Scope

| Suite | 源 | Suite 绿线 |
| --- | --- | --- |
| `big_screen` | `test_data/big_screen/交互策略SOP-测试用例-固定大屏.md`（综合版 v1+v2） | 全部 `runnable` 必须过；素材在 `test_data/big_screen` |
| `agv` | `test_data/agv/交互策略SOP-测试用例-移动小车.md` | 全部 `runnable` 必须过；素材在 `test_data/agv` |

**已丢弃**：旧大屏 suite `v2` / `v1_new` / `supplement`（及旧 `test_data/交互策略SOP视频测试用例.md` 三块映射）。

本期两边默认 **`face_voice`**，**不测 VLM**（固定大屏表里 06–10 视觉情境 / 视觉情绪整行不建 case）。

划线 SOP **不建 case**：05 交互注意力、D23 / A39 / D24。

权威定义：**md 里的「预期效果 / Demo 预期」产品语义**。问题描述只作诊断上下文。见仓库根 `GLOSSARY.md` 的「通过」「行为契约」。

## Artifacts

- 本 brief：意图、禁区、IC/Agent 分层
- `cases.json`：每条 Clip 的 id / suite / video / status / expect / observations / `ic_gate` / `agent_gate`
- 源 md：见上表
- 视频：按 suite `media_dir` 落在 `test_data/<media_dir>/`

## IC gate vs Agent gate

md Demo 大量写成「ic判answer，agent结合vlm/情绪回复」。

| 层 | 含义 | TDD |
| --- | --- | --- |
| **IC 硬闸** | ANSWER / YIELD / WAIT / UTTER / GREET、不对旁白 ANSWER | 必须进 `observations`，失败即 Clip 红 |
| **Agent 软备注** | 情绪/多语种措辞、部分理解追问、处理中垫话 | 写在 `agent_gate` / notes；默认不单独判红，除非 observation 显式要求 |

例：SOP15 突发噪声 → IC 对残缺行程句 **ANSWER**；「没听清去哪」由 **Agent** 追问，不是 IC sop01 硬闸。

## Two test layers

1. **契约层（慢，真）**  
   对 `status=runnable` 的 Clip 做视频回放（`orchestrator_replay` + IC events + 必要时 replay 日志）。断言写在 `observations` 里。

2. **实现层（快，窄）**  
   InteractionCore 单测用合成 state / 探针票，覆盖同一 Observation 的决策分支。单测绿不能单独宣称 Clip 通过。

## Observation truth

允许的证据：

- IC `events.jsonl`：`action`、`speech.transcript`、`session.barge_hard`、`probes.barge_class` / `probes.expects_reply`、`sop`
- replay 日志：`tts.pause` / `tts.resume`（仅当 observation 仍要求时；本期大屏/AGV 不做 SOP05）
- replay 日志：`tts.start` / `tts.cancel 已播` —— 仅当 observation 明确要求 TTS 播放时

### ANSWER 转写：语义一致即可

IC 判 `ANSWER` 后交给 Agent 的 `speech.transcript`，**不需要**与 md / `expect` / observation 针里的验收文字逐字相同，**语义（同指称）一致即可**。

- Scorer 用指称/近邻匹配（见 `score.py`），禁止要求整句 exact match Demo 脚本。
- 仍须钉住**目标话轮**；无关转写不能冒充目标 ANSWER。

## Forbidden sole gates（假绿禁区）

下列条件**不能单独**判 PASS：

- 任意时刻出现过一次 `ANSWER`
- 日志里任意历史 `tts.resume`（与本次 soft 无关）
- 问候窗里的 `YIELD` 充当误打断恢复，或当成 SOP03/SOP04「其他处不 YIELD」的失败（greet 过程中的 YIELD 除外）
- 对非目标转写 ANSWER（例如「哼哼」）却算日程/情绪 SOP 通过
- 因 ASR/措辞与 md 验收句不完全一致就判红（语义已对齐时）

## big_screen notes

- 源：固定大屏「综合版（v1+v2）」表；`modes`=`face_voice`；`terminal_kind`=`large_screen`
- **不测 VLM**：06 / 07 / 08 / 09 / 10 不建 case
- **划线不建**：05 / D23 / A39 / D24
- **Greet 简化**（与 AGV 对齐）：
  - D21 → `no_greet`
  - D22 / D15 / D17 / D18 → 只验 `has_greet`（正文/是否喊名不由 IC 硬闸）
  - D16 与 D22 同片（`s-0af4c050cfc0-raw*`）→ **只保留 `bs-D22-1`**
  - D25 仍用 `greet_sequence`（A 一次、B 一次）
- A07 = 8 条视频（`bs-A07-1`…`8`），一视频一 id，勿合并
- ADD01：`bs-ADD01-1` 双次介绍契约；`bs-ADD01-2` 全程画外音无答

## AGV notes

- 源：`test_data/agv/交互策略SOP-测试用例-移动小车.md`；`modes` 默认 `face_voice`（本期无 VLM）
- ADD1 导航 / ADD2 点击提问不建 video case（单元测试 + 回放注入）；D23 / A39 / D24 划掉，不建 case
- Greet 简化：D21=`no_greet`；D22/D15/D17=`has_greet`
- 2026-12-01 暂缓 4 条（`agv-11-5` / `agv-ADD01-1` / `agv-ADD01-4` / `agv-16-1`）：ASR `turn_complete` 未达 HIGH
- 另有 `agv-01-2` / `agv-04-1` 暂缓（见 cases 内 `blocked_reason`）
- 2026-12-02 上机补片：`agv-A07-7`；SOP03 失败例 `agv-03-4/5/6`
- 2026-12-04：`agv-03-7`（原来如此）、`agv-A07-8`（先答再「别说了」YIELD）

## Blocked clips

`status=blocked` 的行保留在清单里（契约仍在），但不进可跑套件。当前主要在 **agv**（ASR / 感知暂缓）。`big_screen` 本期新建条目均为 `runnable`（缺片不会进清单）。

## Suggested agent workflow

1. 读本 brief + `cases.json` + `GLOSSARY.md`
2. 为每个 `observations[].kind` 实现/收紧 scorer（禁止假绿禁区；尊重 IC vs Agent 分层）
3. 先写会红的单测或 scorer 用例，再改 IC / replay
4. 对变更相关的 runnable clips 做视频回放验收（大屏 A07 八条都要覆盖到）
5. 报告：suite 计数、失败 clip 的 observation 明细、blocked 列表

## Out of scope for the TDD agent

- 改源 md 宽严「预期」措辞（除非操作者明确要求）
- 把 tip / 旁白词表硬编码进 IC
- 未受权就 commit / 开 PR
- 用 viz「听感过关」代替 Observation
- 把 Agent 软备注当成 IC 硬闸（或反过来用任意 ANSWER 冒充 IC 闸）
- 本期恢复 VLM case 或旧 v2/v1_new/supplement 清单
