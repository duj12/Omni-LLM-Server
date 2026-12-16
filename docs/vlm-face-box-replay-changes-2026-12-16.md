# VLM 送帧画人脸框 + vlm_replay（2026-12-16）

本改动包含两部分：

- **A. VLM 送帧画人脸框**：在发给 VLM（Qwen3-Omni 主流 + state head）的帧**副本**上
  叠画 face 服务返回的人脸框，且框与 face 服务对该帧的判定按帧时间戳对齐；默认关。
- **B. `vlm_replay.py`**：基于 `orchestrator_replay.py` 的回放工具，除视频外还在画面
  下方扩展一条黑色信息栏：**左下**显示 vlm-jev（state head E2）字段，**右下**显示
  Omni 描述；支持 `face`（人脸服务 fps）与 `vlm`（VLM 2fps 回传帧）两种播放模式。

---

## A. VLM 送帧画人脸框

### A.1 新增环境变量（`orchestrator/config.py` Settings）

| env | 缺省 | 含义 |
|---|---|---|
| `ORCH_VLM_BOX_DRAW` | `0` | 总开关：`1` = 给送 VLM 的帧副本画框，并把 state head 人物分析题面切到「红框人物」；`0` = 逐字节保持原路径，题面仍问「主要人物」 |
| `ORCH_VLM_BOX_WAIT` | `1` | `1` = 先按 A（`obs.t == frame_t` 精确等待）；`0` = 不等，全部直接走 B |
| `ORCH_VLM_BOX_TIMEOUT_MS` | `50` | A 的等待总超时（毫秒） |
| `ORCH_VLM_BOX_POLL_ROUNDS` | `5` | A 的轮询轮数（每轮间隔 ≈ timeout_ms / rounds ≈ 10ms） |
| `ORCH_VLM_BOX_HOLD_MS` | `400` | B 兜底的「最新观测」保持窗口（毫秒），对齐 replay `--face-hold-ms` |

`orchestrator/requirements.txt` 新增 `pillow>=10.0`（画框用，与 state_head 同款；
缺 Pillow 时自动跳过画框、发原帧，不影响主路径）。

### A.2 选帧与等待逻辑（`orchestrator/session.py`）

- **draw=0**：原有同步路径完全不变（`_maybe_feed_omni` / `_feed_state_frame` /
  `on_video_omni` 直接 `offer_frame` / `offer_state_frame`）。
- **draw=1**：在两个选帧点（真机 `_maybe_feed_omni`、replay `on_video_omni`）**同步**
  判定闸门并推进 `_last_state_ms` / `_last_omni_ms`（避免并发重复触发），然后起后台
  任务 `_feed_vlm_with_box(jpeg, frame_t, need_state, need_omni, frame_ms)` 等待观测、
  画框并送入 VLM；不阻塞 `on_video_face` 与音频循环。
  - `frame_t = now_ms * SR // 1000`，与 `FaceObservation.t` 同一会话采样轴；
  - `need_state` = state 旁路闸到点且 `_state_client` 可用；
  - `need_omni` = Omni 路径可用且 1s 闸到点（replay 的 `on_video_omni` 沿用原语义）。
- **观测缓存**（`run_face_signals` 的 `"obs"` 分支调用 `_note_face_box_obs`）：
  - `_face_box_obs[obs.t] = (valid, box, src_w, src_h)`（最多留 64 条，A 精确配对）；
  - `_latest_box_obs = (arrive_monotonic, valid, box, src_w, src_h)`（B 最新观测）；
  - `src_w/src_h` 取 `face_worker.provider._frame_size`（与现有 `_last_face` 同源）。
- **策略 A（精确配对）**：`ORCH_VLM_BOX_WAIT=1` 时最多轮询 `poll_rounds` 轮、每轮
  sleep `timeout_ms/rounds`，查 `_face_box_obs[frame_t]`：
  - 命中且 `valid & box` → 用该框画；
  - 命中但 `valid=False` / 无框 → **不画，且不退回 B**；
  - 超时未命中 → 进入 B。
- **策略 B（replay 同款近似）**：取 `_latest_box_obs`，要求到达时刻距现在 ≤
  `hold_ms` 且 `valid & box` 才画；不要求 `obs.t <= frame_t`。
  `ORCH_VLM_BOX_WAIT=0` 时跳过 A 直接走 B。
- **同帧双闸复用**：同一帧同时命中 state + Omni 闸时只等一次、只画一次，同一份
  `drawn_bytes` 同时给 `offer_state_frame` 与 `offer_frame`；不同帧各自画一次。
- **画框模块**：新增 `orchestrator/vlm_box.py`：`draw_face_box(jpeg, box, src_wh)` 用
  Pillow 解码 jpeg → 按 `src_w×src_h` 到实际帧尺寸的比例映射 `box=[l,t,r,b]` 画红色
  矩形 → 重新 JPEG 编码返回新字节；无框/坐标未知/解码失败/缺依赖一律返回原字节。
  绘制在 `run_in_executor` 中执行，不占事件循环。
- **只改 VLM 副本**：face_worker 输入、`RawVideoWriter` raw dump、`_dump_face` 保持
  原始字节；`_dump_omni` 在 draw=1 时记录实际送给 Omni 的画框副本。
- **先画框再 resize**：state 路径在 `offer_state_frame` 之前画，`StateClient.post_state`
  的 `_resize_jpeg(max_px=640)` 在后；Omni 路径原图直发画框副本。
- **会话收尾**：`_stop_desc_loop` 会 cancel 并清空未完成的 `_vlm_box_tasks`。

### A.3 state head 题面随画框开关切换

- `orchestrator/omni/state_client.py`：`StateClient` 新增 `box_draw`（缺省
  `False`），`POST /v1/state` 请求体恒带 `"box_draw": self.box_draw`；
  `orchestrator/session.py` 构造时传 `box_draw=self._vlm_box_draw`（取自
  现有 `ORCH_VLM_BOX_DRAW`，编排侧单写者，不会与画框动作漂移）。
- `state_head/app.py`：`StateRequest` 新增 `box_draw: bool = False` 并透传给
  `build_questions`；`GET /v1/questions` 也支持同名查询参数便于排查。
- `state_head/questions.py`：`build_questions(..., box_draw=False)`：
  - `box_draw=False`（未开画框）：题面与旧版**逐字一致**，人物分析仍是
    「主要人物」/「人物」；
  - `box_draw=True`：人物分析题（`attn.orientation`、`attn.gaze`、`act.type`、
    `emo.visual`、`beh.posture`、`beh.motion`、`beh.activity`、`rel.target`、
    `pos.region`）主体改为「被红色人脸框框住的人物」，并附加说明：
    「多帧画面中红色人脸框可能切换到不同人物，只分析在图片帧中被红色人脸框
    框住次数最多的那个人。」
  - 不随开关改变的题：`person_visible`（门控）、`rel.person_count`（全场人数）、
    `rel.interaction`（人物之间）、`env.scene`、`env.lighting`。
- 说明：题面按开关切换，不逐帧检测是否真的画上了框（如某帧无有效观测或
  缺 Pillow 未画框，题面仍按 `box_draw` 走）。

---

## B. `vlm_debug` 调试消息与 `vlm_replay.py`

### B.1 服务端新增 WS 调试消息（`orchestrator/protocol.py`）

仅当客户端在 `session.start` 里显式带 `"vlm_debug": true` 时才下发（与
`record_raw` / `aec_monitor` 的 hello→config 透传模式一致，`main.py` 调用
`sess.enable_vlm_debug(...)`）；默认关，不影响现有客户端。

| type | 字段 | 含义 |
|---|---|---|
| `vlm.state` | `t_ms`, `stage`, `state`, `confidence`, `latency_ms`, `model` | state head 生效后的 E2（合并/白名单/情绪晚融合之后、人物可见性滞回丢弃的拍不发） |
| `vlm.desc` | `t_ms`, `stage`, `text` | 被接受的 Omni 描述原文（空 / “无变化”不发） |
| `vlm.frame` | `t_ms`, `kind`（`state`\|`omni`）, `jpeg_base64` | 实际送 VLM 的帧副本（画框后、resize 前）；`ORCH_VLM_BOX_DRAW=0` 时为该帧原字节 |

- `orchestrator/interaction/downstream.py`：`InteractionDownstream` 新增可选回调
  `on_vlm_state` / `on_vlm_desc`，分别在 `_on_state` 确定生效 E2 后、`_on_vlm_description`
  接受文本后触发（`_emit_vlm_state` / `_emit_vlm_desc`）；仅显示旁路，异常只告警，
  不改 IC / Agent 流程。
- `orchestrator/main.py`：构造 `InteractionDownstream` 时传入上述两个回调，回调内
  检查 `sess._vlm_debug` 后 `_send_display(VlmStateDisplay/VlmDescDisplay)`。
- `orchestrator/session.py`：`_emit_vlm_frame_debug(t_ms, jpeg, kind)` 在
  `vlm_debug` 开启时下发 `VlmFrameDisplay`；调用点在 `offer_frame` /
  `offer_state_frame` 的定稿处（draw=1 为画框后、resize 前；draw=0 为原字节）。
- `vlm.state` 的 `t_ms` 取 `OmniState.t`（已是毫秒）；`vlm.desc` 的 `t_ms` 由
  `OmniDescription.t`（采样轴）换算 `t * 1000 // 16000`。

### B.2 `vlm_replay.py` 用法

入口与 `orchestrator_replay.py` 同款实时回放（复用其客户端、抽帧、音频加载、
`FaceOverlay`、`run_replay` 等），连接 `/v1/orchestrator`，`session.start` 携带
`vlm_debug=true`。

```bash
python vlm_replay.py --video s-xxx-raw.mkv --save-video out_face.mp4 --mode face
python vlm_replay.py --video s-xxx-raw.mkv --save-video out_vlm.mp4  --mode vlm \
    --vlm-frame-kind state
```

CLI 沿用 `orchestrator_replay.py` 的 `--video/--audio/--save-video/--show/--mute/
--face-hold-ms/--overlay-*/--ic-events-out/...`，新增：

- `--mode {face,vlm}`（缺省 `face`）
- `--vlm-frame-kind {state,omni}`（缺省 `state`，仅 `--mode vlm` 使用）

两种模式：

1. **`--mode face`**：同 `orchestrator_replay.py` 按 `--face-fps`（缺省 25）读原视频，
   `FaceOverlay` 用 `face.state` 的 `tracks[0].box` + `latest_face(hold 400ms)` 画框，
   再合成底部信息栏。
2. **`--mode vlm`**：画面来源改为服务端回传的 `vlm.frame`（缺省 `kind=state`，即送
   state head 的画框后、resize 前帧），按 VLM fps（`VLM_FPS=2.0`）播放/写视频；收到
   新帧才出帧（最新帧语义）。该帧已由服务端画框（`ORCH_VLM_BOX_DRAW=1`）时不再本地
   叠框；开关关时即原图。上行发送节奏不变（仍需音频/视频输入驱动服务端产出结果）。

信息栏（两种模式都有，窗口显示与 `--save-video` 保存的 mp4 一致）：

- 原视频帧置于上方，向下扩展黑色信息栏（高度 `bar_h = lh*8 + pad*2`），视频区域
  逐字节保留；
- **左下**：vlm-jev 字段，由 `state_schema.to_vision_strings(state, with_conf=True)`
  渲染八键（ATTENTION/ACTION/EMOTION/FEATURE/BEHAVIOR/RELATION/ENV/POSITION），
  多行显示；无输出时显示占位/无内容；
- **右下**：`vlm.desc` 描述原文，右对齐、限宽折行；无输出时显示占位/无内容；
- 缺 cv2 / 字体时退化为占位或 ASCII 回退，不崩。

回退提示：`--mode vlm` 下若 2s 内未收到 `vlm.frame`（服务端未开 `vlm_debug` /
state head / Omni 视觉）明确打印告警，结束后若全程无帧也会明确提示，不静默。

### B.3 改动文件

- 新增：`orchestrator/vlm_box.py`、`vlm_replay.py`、
  `orchestrator/tests/test_vlm_box_draw.py`、`orchestrator/tests/test_vlm_debug_messages.py`、
  `orchestrator/tests/test_vlm_replay.py`
- 修改：`orchestrator/config.py`、`orchestrator/session.py`、`orchestrator/protocol.py`、
  `orchestrator/interaction/downstream.py`、`orchestrator/main.py`、
  `orchestrator/requirements.txt`、`orchestrator_replay.py`（仅新增 `vlm_debug` hello
  字段与 `FaceWindow._decorate_frame` 钩子，原有逻辑未动）、
  `orchestrator/omni/state_client.py`、`orchestrator/tests/test_state_merge.py`、
  `orchestrator/tests/test_vlm_box_draw.py`、`state_head/questions.py`、
  `state_head/app.py`（红框人物题面切换，见 A.3）

---

## C. 回滚方式

- 关闭 VLM 送帧画框：设 `ORCH_VLM_BOX_DRAW=0`（缺省值）→ 送 VLM 帧逐字节回到原路径，
  `vlm.frame` 调试回传也回到原字节。
- 关闭调试消息：客户端不在 `session.start` 带 `vlm_debug=true`（缺省即不带）→ 服务端
  不发 `vlm.state` / `vlm.desc` / `vlm.frame`，不影响主路径。
- `vlm_replay.py` 为独立脚本，不参与服务端运行。

---

## D. 验证

### D.1 离线单测（在 omni-llm 服务端环境执行）

```bash
python -m orchestrator.tests.test_vlm_box_draw
python -m orchestrator.tests.test_vlm_debug_messages
python -m orchestrator.tests.test_vlm_replay
```

覆盖：

- draw=0 同步路径保持不变；A 精确命中（含等待期间到达）、A 命中 `valid=False` 不画
  也不退回 B；A 超时走 B（含等待期间到达的旧 `t'`、hold 过期/无效不画）；`WAIT=0`
  全走 B；同帧双闸只画一次并复用同一份字节；不同帧各画一次；face/raw 收到原始字节、
  `_dump_omni` 收到画框副本；画框失败退回原字节；replay `on_video_omni` 路径；
  `draw_face_box` 坐标映射与兜底。
- 三个调试消息字段 / `to_json`；downstream 回调只对生效事件触发、`t` 口径正确、
  滞回丢弃不触发；session `enable_vlm_debug` 开关控制 `vlm.frame` 回传。
- CLI 参数缺省/切换；客户端接收三类调试消息与最新值；信息栏画布扩展、视频区域保留、
  左右内容绘制、无输出占位；`VlmFrameWindow` 新帧才出帧与无帧超时告警；
  `FaceWindow._decorate_frame` 钩子与 `VlmFaceWindow` 扩展。

### D.2 104/106 端到端

- 起 orchestrator + state head + Omni，设 `ORCH_VLM_BOX_DRAW=1`：
  用 `ORCH_KEEP_FACE_MJPEG=1` / raw dump 抓 VLM 实际收到的帧，确认框与 face 服务对
  该帧的框重合；确认 raw dump 与 face 输入仍是未画框的原始字节；对比开关前后 VLM
  帧到达时刻（state 500ms 节拍 / Omni 1s 音频块）不回退。
- 跑 `vlm_replay.py --video s-xxx-raw.mkv --save-video out.mp4 --mode face` 与
  `--mode vlm`：确认左下 JEV 字段 / 右下 Omni 描述与日志/IC 一致；`--mode vlm` 画面
  与服务端实际送 VLM 的帧逐帧一致且为 resize 前尺寸；关闭 `ORCH_VLM_BOX_DRAW` 时
  两模式退回原图/无框，`--mode vlm` 无框可画。
- 评测回归：`tools/vlm_jev_eval` / `bench_compare` 在开关前后各跑一遍，确认画框对
  state 输出无明显漂移。
