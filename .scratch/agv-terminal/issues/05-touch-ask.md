# 05: 点击提问（强制打断并回答）

**What to build:** 屏幕点选的问题经控制接口送达 IC（文本 + 请求标识）。它走最高优先级分支，不依赖人脸、口型、注意力或 `barge_class`：未播报时下一拍直接 `ANSWER`；正在播报时先 `YIELD`（停 TTS 并通知 Agent 取消旧生成），下一拍再 `ANSWER`。同一请求标识幂等；终端能力 `has_touch_ask` 控制是否启用，导航中同样生效。

**Blocked by:** 02（终端形态与 AGV 停驻）

**Status:** ready-for-agent

- [ ] 控制接口接受 `text` + `request_id`；缺少请求标识或能力未启用时明确拒绝
- [ ] 未播报：下一拍直接 `ANSWER`，即使没有人脸或口型
- [ ] 播报中：先 `YIELD`（停 TTS + Agent 取消旧生成），下一拍 `ANSWER`
- [ ] 不经过主体判定、注意力 / 播报语音门控、`barge_class`；不进 ASR、不走探针、不加词表
- [ ] 相同 `request_id` 重复点击只回答一次；回答后或会话重置才清除待答请求
- [ ] 导航中点击提问同样生效
- [ ] S1 覆盖两条路径与幂等；S2 用注入方式验收（ADD2 无 video）
