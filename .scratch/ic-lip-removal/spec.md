# IC 简化：主体归属交给 ASR，移除 lip-speaking 逻辑

**Labels**: ready-for-agent

## Problem Statement

InteractionCore（IC）的裁定代码里，`lip_speaking_confidence` 同时承担了三件事：

1. **主体归属**：`speech_is_subject` 要求一句话在说出的过程中嘴动过（`mouth_backed_key` / 话轮身份），否则当成画外音，不问内容探针、不 ANSWER、不让路。
2. **播报中打断**：`_non_subject_voice` 用唇动过滤旁听；`barge_yield_signal` 要求 face + speak + lip 三档同时成立才能进入打断。
3. **迎宾/开口判定**：`engage_if_user_opened`、`user_opened_since_greet_signal` 里也各有一处唇动分支。

问题有三层：

- **归属错误**。ASR 定稿经常在句首加词、改同音字，或把一句话拆成多个 VAD 段；定稿到达时唇动往往已经回落（`lip=LOW`）。这类句子被 IC 判成非主体，直接 HOLD。AGV 全量跑里 `agv-ADD01-3` 就是这样红的：主体问题「你可以给我介绍一下。」定稿时 `lip=LOW`，内容探针不问，最后没有 ANSWER。
- **上游已经接管**。ASR 侧即将更新的处理会结合 lip-speaking 的信息与时间，完全吸收「这段是不是主说话人」的判断。IC 再维护一套唇动背书/话轮关联，是在重复上游的职责，而且两套判断会互相打架。
- **过时逻辑堆积**。为支撑上述机制，代码里还留着一整套已经不工作的路径：`USE_PAUSE_RESUME=False` 的 pause/resume 空转、所有终端都 `ATTENTION=()` 的注意力暂停机、只被测试使用的 `advance_barge` 相位机、从不参与裁定的 `barge_hold_ms` / `barge_yield_ms`，以及随之而来的 `playback_ducked`、`attention_paused`、`barge_pause_reason` 等状态字段。代码因此难以阅读，也无法判断哪些字段仍然有效。

另有一个已核实的边界：StartLux 的 `expects_reply` / `addressed` **不能**替代唇动做主客体区分——旁观者的问题「哦，你不能上来是吗？」会被判 `expects_reply=yes`、`addressed=0.83`。因此这次不是「把 lip 换成 probe」，而是**主体归属整体上移到 ASR**；IC 只消费已经下发的话轮。

## Solution

IC 的输入契约改为：**ASR 送给 IC 的话轮就是主用户语音**。IC 不再用视觉信号判断「谁在说」。

- 删除 `lip_speaking_confidence` 在**裁定逻辑**中的全部引用，以及为它服务的口型背书状态机（`mouth_backed_key` 等）。
- 主体归属不再由 IC 判定：`speech_is_subject`、`subject_mouth_open`、`MOUTH_SUBJECT` / `MOUTH_BARGE` 规则删除。
- 播报中的打断只看两件事：**音频开口**（`user_speaking_confidence`）与 **StartLux 的 `barge_class`**（本话轮、同正文键、置信过闸的 `true_interrupt`）。`backchannel` / `false_barge` / 低置信 / 无票一律继续播报。
- 交接（hand-off）不再要求唇动背书；「交接标记 + 还有正文」即可让路，空帧不能掐断播报。
- 删除已经停用/无路径的逻辑：pause/resume 管线、注意力暂停机、旧 `advance_barge` 相位机、`barge_hold_ms` / `barge_yield_ms`、ducking、宿主的「对着当前会话」追问链路。
- **保留 raw 事实**：`lip_speaking_confidence`、`lip_t_ms`、`asr_t0_ms`/`asr_t1_ms` 仍被接收、写入快照并在 viz 展示（display-only，IC 规则零引用）；`Vision`（attention/action/emotion/...）仍作为 raw 上下文发给 StartLux，只是 IC 不再用 attention 文本做裁定。
- 验收以 **AGV suite** 为准。由于今天的 ASR 仍会漏进个别旁听句，`agv-ADD01-2/3` 可能暂时红；按「感知失败不在 IC 打补丁」的原则如实归因 ASR，不靠调阈值或加词表掩盖。

## User Stories

1. As an AGV 用户, I want 我问出一个完整问题后总能得到回答, so that 不会因为某一帧唇动没检测到就被当成画外音。
2. As an AGV 用户, I want 旁边的同事说话时机器人不回答、也不打断自己的播报, so that 公共空间里的旁听不会劫持会话——这条由 ASR 在入口处保证，IC 只消费主说话人的话轮。
3. As an AGV 用户, I want 播报中说「别说了」时播报立即停止, so that 我能拿回话轮。
4. As an AGV 用户, I want 播报中说「嗯」「对」「原来如此」时播报不被打断, so that 附和不会被当成打断。
5. As an AGV 用户, I want 回答刚播完我又提出新问题时旧播报先让路, so that 我的新问题不会被过期的 TTS 盖住。
6. As an AGV 用户, I want 播报中 StartLux 判出真正的打断时收到 YIELD, so that 打断只由语义判单决定，而不是本地的视觉猜测。
7. As an AGV 用户, I want 纯语音（导航）时我一开口就进入聆听, so that 没有摄像头也能正常交互。
8. As an AGV 用户, I want 停驻时迎宾仍由「出现 + 停稳 + 未迎过」决定, so that 移除唇动不影响迎宾流程。
9. As an AGV 用户, I want 外部结束请求仍然「先播结束语、播完再 END」, so that 结束链路不受本次简化影响。
10. As an AGV 用户, I want 点击提问仍然无条件优先回答, so that 显式输入不被任何感知信号影响。
11. As a 大屏用户, I want 现有迎宾、问答、打断、结束行为保持不变, so that 这次内部简化不会让大屏退化。
12. As an ASR 工程师, I want IC 只消费 ASR 已下发的话轮, so that lip-speaking 的时序与过滤完全由 ASR 拥有，不必与 IC 的第二套判断对齐。
13. As an ASR 工程师, I want IC 不再发送 pause/resume 或依赖唇动的探针触发, so that 双方契约更窄、联调面更小。
14. As an IC 开发者, I want 只有一个「用户正在说话」的定义（音频 `user_speaking_confidence`）, so that 打断、聆听、开口判定不会再出现三套档位。
15. As an IC 开发者, I want 打断状态用一个布尔表示「已确认硬打断」, so that 不再需要 NONE/SOFT/QUICK_CHECK/HARD 相位机。
16. As an IC 开发者, I want 删除所有不可能执行到的 pause/resume/attention/duck 代码, so that 读代码时能相信每个字段都是活的。
17. As an IC 开发者, I want 话轮身份的既有语义（ADR-0002）保持不变, so that 删除唇动状态时不破坏 ASR 拆分/定稿的身份判定。
18. As an 编排服务维护者, I want 删除「对着当前会话」的追问与回写链路, so that 宿主不再有只为一个兜底分支存在的死代码。
19. As a 测试作者, I want 通过 `Engine.tick()` 喂 raw 信号、断言 Action 的既有测试缝, so that 新模型可以直接复用现有测试骨架，不需要新 seam。
20. As a 测试作者, I want AGV 回放 suite 作为最终验收, so that 单元测试绿不等于 clip 绿。
21. As a reviewer, I want GLOSSARY 与 ADR 明确「主体归属由 ASR 拥有」, so that 后来者不会再往 IC 里加回唇动/oracle 判定。
22. As a 未来大屏开发者, I want `lip` 与 `Vision` 的 raw 字段仍在快照与事件里可见, so that viz 与排障信息不丢失，后续需要时可以重新装配规则。
23. As a 未来大屏开发者, I want `face_voice` / `voice_only` 下 Vision 仍作为 raw 上下文发给 StartLux, so that 上游判单的上下文不被这次简化削掉。
24. As a maintainer, I want 删除后 `AGENTS.md` 里「不得按台词/标签匹配」的约束仍然成立, so that 简化不会引入新的词表。

## Implementation Decisions

### 主体归属

- IC 视 ASR 下发的话轮为主用户语音；不再存在「画外音」的 IC 内部概念。
- 删除 `speech_is_subject`、`subject_mouth_open`，以及口型背书状态机：`mouth_backed_key`、`mouth_backed_turn`、`mouth_new_turn_key`、`mouth_last_key`、`mouth_silence_ms`、`set_mouth_back`、`clear_mouth_back`、`same_turn_backed`、`advance_mouth_back`。
- `complete_subject_request` 改为 `complete_request`：只去掉「主体」这一项，其余条件（ASR 非 LOW、`turn_complete >= MEDIUM`、非截断、非纯标点、有正文）不变；继续用于把 StartLux 误判的 `ask_repeat` 纠回 `answer`。
- `ENGAGE_IF_USER_OPENED` 的「人脸模式不抢迎宾」改由新的 `has_face(state)` 判断（`FULL` / `FACE_VOICE`，且 NAVIGATING 视为纯语音）；纯语音分支内联原来的 fail-open 条件（有正文或 VAD ≥ MEDIUM）后进入 LISTENING。
- 话轮身份推导（`turn_identity_hold`、`turn_index`）保持 ADR-0002 的语义；只移除其中的唇动清理与 `mouth_new_turn_key` 分支。

### 播报中打断

- 「用户正在说话」只有一个定义：`speech.user_speaking_confidence >= MEDIUM`。`advance_speak_hold` 与 `user_is_speaking`（`speak_hold_ms`）沿用。
- 打断提交条件：播报生效（`playback_active`）∧ 本话轮 ∧ 本正文键 ∧ `barge_class == true_interrupt` ∧ 置信 ≥ `barge_class_commit_threshold`（保持 0.55）。满足即置 `hand_off_abandoned_utterance` 与 `barge_hard`，同一拍 `decide()` 发出 YIELD。
- `backchannel` / `false_barge` / 低置信 / 无票 / 短键：继续播报并清 `barge_hard`；不做 duck、不发 pause。
- face 存在与否不参与打断裁定。
- 删除 `PlaybackVoice`、`BargeEffect`、`playback_ducked`、`_record_for` 与 `addressed_to_session` 兜底。

### 交接（hand-off）

- 播报中：`hand_off_abandoned_utterance` ∧ `meaningful_transcript()` → YIELD（原 `speech_is_subject` 的「必须有这句话」语义）。
- 播报结束后：上一句已答、新正文、非背噪、非 `stamped_backchannel`、`turn_complete != HIGH` → 先 YIELD 再交给 Agent；不再要求主体背书。
- 删除整段「画面外人声 HOLD」。

### 状态与规则装配

- `Session.barge_hard: bool` 取代 `BargePhase` 枚举；`BargeClass` 保留。
- 删除 `Session.barge_hold_ms`、`barge_paused_at_ms`、`barge_pause_reason`、`barge_reclassify_since_ms`、`playback_ducked`、`attention_paused`、`attention_away_key`。
- 删除 `ATTENTION`、`MOUTH_SUBJECT`、`MOUTH_BARGE` 规则；保留 `EXTERNAL_GREET`、`EXTERNAL_END` 与 `rule_enabled` 的 NAVIGATING 口径；新增 `has_face(state)`。
- 删除 `barge.py`、`attention.py` 两个模块及其阈值对象；仍需的阈值留在 `Thresholds`。
- 删除 `Thresholds.barge_yield_ms`、`recovery_hold_ms`、`barge_reclassify_wait_ms`。
- `Vision` 字段、`Person.lip_speaking_confidence`、`Person.lip_t_ms`、`Speech.asr_t0_ms`/`asr_t1_ms` 保留为 raw（写入、快照、事件、viz、StartLux 上下文）。本轮 IC 裁定逻辑**不读取**这些字段，也不删除。

### 引擎与探针

- `USE_PAUSE_RESUME`、`pending_question`、`_apply_attention` / `_apply_playback_voice` / `_apply_barge_effect` 删除；`expression_sink` 保留（`play_template` / `stop` 仍在用）。
- `tick()` 删除 `advance_mouth_back` / `advance_barge_hold` 与注意力分支；播报所有权成立时调用简化的 `advance_playback_voice`。
- `apply_playback_active(playback_active)` 只写 `session.playback_active`。
- 每个 `turn_complete == HIGH` 的话轮都调度 `expects_reply` / `is_closing` 内容探针；不再以主体条件 `content_askable`。
- `addressed` 仍由 `turn_complete` 探针顺带产生；删除基于 attention off-screen 的额外 `trigger_addressed`。`compact_state` 继续携带 Vision 字段发给 StartLux。

### 宿主契约

- 编排服务删除「对着当前会话」的追问、回写与相关常量；`apply_probe` 不再接受 `addressed_to_session`。
- 状态签名中删除 `barge_hold_ms` / `barge_paused_at_ms`。
- 宿主继续下发 `lip` 与 `Vision`（raw）；ASR 侧 `ORCH_LIP_CONFIRM=apply` 等开关不变。

### 文档

- GLOSSARY 的「主体语音 / 非主体语音」改写为：主体归属由 ASR 上游保证；IC 只消费已下发话轮，并用 `expects_reply` / `is_closing` / `addressed` / `barge_class` 决定回应与打断。
- 新增 ADR：`主体语音由 ASR 拥有，IC 不再用唇动归属`（难回退、有取舍、需要解释为什么）。

## Testing Decisions

**什么算好测试**：只测外部行为。通过 `Engine.tick()` 喂 raw 宿主信号（ASR / face / lip / playback / probe / activity），断言发出的 `Action` 与对外状态投影（快照/事件字段）；不直接调用私有 helper，不依赖唇动背书 fixture，不新增任何按 ASR/VLM 文本匹配的词表。

**测试缝（由高到低，均复用现有）**：

1. **`Engine.tick()` 公共入口 + 状态投影**（主缝）。沿用 `tests/helpers.make_runtime`，用合成 raw 信号覆盖 ANSWER / YIELD / HOLD / LISTEN / WAIT 与话轮身份。
2. **`DecisionProbe` + 假 `DecisionClient`**。验证 `barge_class`、`expects_reply`、`is_closing`、`addressed`、`repair` 的调度与回写；验证每个 HIGH 话轮都会问内容探针。
3. **AGV 回放 suite**（验收缝）。`test_data/tdd/run_suite.py agv` 对 live orchestrator 回放，逐 clip 断言。

**被测模块**：状态转移（话轮身份、`barge_hard`）、播报打断判定、`decide()` 的内容/交接闸、探针调度、`tick()` 编排。

**既有先例**：`test_p05_policy.py`、`test_p05_decision_e2e.py`、`test_playback_barge.py`、`test_agv_engine.py`、`test_mode_gates.py`、`test_voice_only_session.py`。这些文件里编码旧唇动/注意力/pause 模型的用例删除或按新模型重写；Greet / END / ANSWER / repair / barge_class 行为测试保留。

**验收口径**：

- 快测（IC + orchestrator 单测）全绿。
- 抽样回放：真打断（A07-6）、附和不让路（03-1）、旁听与拆分句（ADD01-3）。
- AGV suite 全量：所有 runnable 绿；若 `ADD01-2/3` 仍因今天的 ASR 漏进旁听而红，如实归因 ASR，不以调阈值、加词表或改 blocked 掩盖。
- 大屏 suite 本轮不跑（由用户后续决定）。

## Out of Scope

- ASR 侧的实现与调参（`lip_confirm` / `lip_gate` / CAST-ASD）；本次只改 IC 与宿主编排侧的消费逻辑。
- 大屏 v2 / v1_new / supplement suite 的验收。
- 重新启用 pause/resume 或注意力规则；接口不保留。
- 删除 `DESKTOP_SCREEN` 终端、外部欢迎排队、点击提问、外部结束链路。
- 新增任何按 ASR 转写或 VLM 文本匹配的规则（含“旁听词表”）。
- 为 `ADD01-2/3` 在 IC 内加回退（例如抬高 `barge_class` 阈值或按正文过滤）。

## Further Notes

- **证据**：ADD01-3 的失败点是主体问题定稿时 `lip=LOW`，内容探针未问即 HOLD；ADD01-2 的旁听句「哦，你不能上来是吗？」在播报中拿到 `true_interrupt 0.63`，今天靠唇动 `_non_subject_voice` 才没有 YIELD。StartLux 对该句给出 `expects_reply=yes 0.93`、`addressed=0.83`，说明 probe 不能替代 ASR 做主体归属。
- **预期过渡态**：ASR 新版本落地前，`ADD01-2/3` 可能仍红；这是本次改动已知且接受的代价。
- **风险点**：`turn_identity_hold` 与唇动清理代码交织，删除时必须用身份相关单测兜底；`barge_hard` 的置位/清除时序要保证同一拍 `decide()` 能发出 YIELD。
- **调用量**：每个 HIGH 话轮都问内容探针会增加 StartLux 调用；若后续有压力，按结构（非语义）再优化。