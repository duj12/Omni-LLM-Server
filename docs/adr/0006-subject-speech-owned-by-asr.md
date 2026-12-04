# 主体语音由 ASR 拥有，IC 不再看唇动

IC 原先用 `lip_speaking_confidence` 判断「这句话是不是当前这张脸说的」：`speech_is_subject` 要求一句话在说出的过程中嘴动过（以 `mouth_backed_key` 与话轮身份作锚），并据此决定是否问内容判单、是否 ANSWER、播报中是否让路。ASR 侧即将更新的处理会结合唇动信息与时间，完全吸收「这段是不是主说话人」的判断；IC 再维护一套唇动背书，等于把同一职责实现两遍，两套判断会互相打架。

实测失败点也集中在这里：ASR 定稿常在句首加词、改同音字或把一句话拆成多个 VAD 段，定稿到达时唇动往往已经回落（`lip=LOW`），这句话被 IC 判成非主体并一直 HOLD。`agv-ADD01-3` 就是这样红的。另一方面，StartLux 的 `expects_reply` / `addressed` 不能替代唇动做主客体区分——旁观者的问题「哦，你不能上来是吗？」会被判 `expects_reply=yes`、`addressed=0.83`。

## Decision

主体归属上移到 ASR。IC 视 **ASR 已下发的话轮** 为主用户语音，不再用视觉信号判断谁在说：

- 删除 `speech_is_subject`、`subject_mouth_open`、`MOUTH_SUBJECT` / `MOUTH_BARGE`、口型背书状态机与 `advance_mouth_back`；`complete_subject_request` 改为 `complete_request`。
- 播报中的打断只看本话轮、同正文键、过置信闸的 StartLux `true_interrupt`；`backchannel` / `false_barge` / 低置信 / 无票继续播报。face、lip 与瞬时 VAD 都不参与（A07-6 实测「别说了」定稿时 `user_speaking` 已回落到 NONE）。
- 交接 YIELD 只要求「交接标记 + 有意义的正文」，不再要求唇动背书。
- 删除已无路径的 pause/resume、注意力暂停机、旧 `advance_barge` 相位机、「对着当前会话」追问链路。
- `lip_speaking_confidence`、`lip_t_ms`、`asr_t0_ms` / `asr_t1_ms` 保留为 raw 事实，写入快照与事件、供 viz 与 StartLux 上下文使用；IC 裁定逻辑不读。

## Considered Options

- **保留唇动主体判定，只放宽阈值**（未选中）：仍与 ASR 的判断重复，定稿时延与 ASR 改写会让阈值永远追不上。
- **用 StartLux 的 `addressed` / `expects_reply` 替代唇动**（未选中）：实测不能区分旁听句（`addressed=0.83`、`expects_reply=yes`）。
- **用瞬时 VAD 给打断加闸**（未选中）：用户说完「别说了」的下一拍 VAD 常已 NONE，会漏掉真打断。
- **把唇动转成宿主侧的布尔/轨迹再喂给 IC**（未选中）：只是把同一判断改个名字，职责仍分散在两层。
- **保留 pause/resume 接口备将来启用**（未选中）：字段与分支全是空转，读代码时无法判断哪些是活的。

## Consequences

- 旁听/画外音的过滤由 ASR 负责。在 ASR 新版本落地前，个别 clip（如 `ADD01-2/3`）可能仍因旁听句被下发而红；按「感知失败不在 IC 打补丁」的原则如实归因 ASR，不调阈值、不加词表、不改 blocked 来掩盖。
- IC 的输入契约变窄：宿主只负责透传 ASR 已下发的话轮与 raw 视觉事实，不再有 `pending_question` / `addressed_to_session` 这条回写通道。
- 「用户正在说话」只剩一个定义（音频 `user_speaking_confidence`），打断状态只剩 `barge_hard` 一个布尔。
- 话轮身份（ADR-0002）保持不变，且不再依赖口型清理。
- 大屏 suite 的注意力相关预期（SOP05）不再由 IC 实现；需要时另行决策是否重新装配。