# 07: 删除口型主体机器与旧 barge 模块（lip 转 display-only）

**What to build:** 删除 `MOUTH_SUBJECT` / `MOUTH_BARGE`、`speech_is_subject` / `subject_mouth_open`、全部 `mouth_*` 状态与旧 barge 相位机；新增 `has_face` 取代 `MOUTH_SUBJECT` 做人脸 / 纯语音分支；`complete_subject_request` 改为 `complete_request`。`lip_speaking_confidence`、`lip_t_ms`、`asr_t0_ms` / `asr_t1_ms` 仍被接收、写入快照并在 viz 可见，IC 裁定逻辑零引用。

**Blocked by:** 05, 06

**Status:** ready-for-agent

- [ ] 口型主体函数、`mouth_*` 状态、`MOUTH_*` 规则与旧 barge 模块删除
- [ ] `has_face` 与 `engage_if_user_opened` 行为等价；纯语音下开口仍进入 LISTENING
- [ ] `complete_request` 除主体条件外行为不变
- [ ] lip 与两个时间戳字段仍写入、快照与 viz 可见，IC 无任何读取
- [ ] 单测全绿