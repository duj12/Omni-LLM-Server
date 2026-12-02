# 09 — ADD01：迟到的唇动追认画外音

Type: task
Status: resolved
Blocked by: —

## Goal

画外音说完一句话之后，主体嘴唇晚到动一下，不能把这句旧转写认成主体的话。

## Evidence

`s-04943133310b-raw.mkv`（wss://127.0.0.1:8100 回放）：

- 7.4–13.2s 画外音完整问「为什么2026年的appec会议选择在深圳举行？」，全程 `lip=LOW`、主体嘴闭着。IC 正确地 HOLD，没有回答。
- 19.2s 主体低头时唇动闪到 `MEDIUM`，转写还是那句画外音。旧 `speech_is_subject()` 有一条「反正现在嘴在动，这句话就算主体的」捷径，于是这句 6 秒前的画外音被追认，IC ANSWER，Agent 开始回答一个画面外的人。

## Root cause

`speech_is_subject()` 同时信任两样东西：口型锚 `mouth_backed_key`（这句正文说过时嘴和它同时出现过），和「此刻嘴在动」。后者没有时间约束，任何迟到的唇动都能给任意旧转写背书。

同一处还有第二个缺口：锚在整句改写时会无条件换到新键，即使新句子是嘴闭着说的、只是 VAD 还热着。

## Acceptance

- `speech_is_subject()` 只认 `mouth_backed_key`；纯语音（没有脸可比）保持原样。
- 锚只在 `subject_mouth_open && (speaking >= MEDIUM || 正文键这一拍变了)` 时设置。
- 非前缀改写只在 `same_mouth_revision(...) || (speaking && subject_mouth_open)` 时转移锚，否则清空。
- 改动落在 `speech_is_subject()` 全局，不只 ADD01。
- 回归：新增 `supp-0494`（`full` + `face_voice`），断言零 ANSWER、零 YIELD。

## Out of scope

hand-off 分支在 `speech_is_subject()` 之前就放行，见 [[10-handoff-bypasses-subject]]。人脸侧不加唇动防抖。

## Result

- `speech_is_subject()` 删掉活嘴捷径，只认 `mouth_backed_key` 的前缀延伸。
- 锚改为 `subject_mouth_open && (speaking >= MEDIUM || 正文键这一拍变了)` 才设置；新增 `mouth_last_key` 判键变化，加入两处 state 复位。
- 非前缀改写只在 `same_mouth_revision(...) || (speaking && subject_mouth_open)` 时转移锚，否则清空。
- 直接构造 state 的 7 个测试补上锚，新增两条回归：`test_offscreen_question_stays_unanswered_when_lips_move_later`、`test_mouth_anchor_does_not_transfer_to_a_closed_mouth_sentence`。IC 全量 **388 passed**。
- TDD：`supp-0494`（`full` + `face_voice`）＋新 checker `no_answer_or_yield_events`；SOP md ADD01 行补该素材。
- 影子编排 8101（patched）回放：`full` PASS、`face_voice` PASS，事件流里 5s 后只有 HOLD，画外音转写完整、零 ANSWER / 零 YIELD。产物 `/tmp/tdd_after/`。
- 现行 8100（未打补丁）同一素材回放：两种模式都 FAIL，失败点是 9.6–9.7s 的 SOP07 YIELD——画外音打断了欢迎播报；原始单会话回放里还出现过播报结束后 19.2s 迟到唇动导致的 ANSWER。同一根因的两种表现。

## Comments

- 2026-11-25：新 checker 有意严于 `no_answer_non_subject_aside`——后者对 `expects_reply=True` 的 ANSWER 一律放行，而画外音的提问同样 `expects_reply=True`，是这条 clip 的假绿来源。
