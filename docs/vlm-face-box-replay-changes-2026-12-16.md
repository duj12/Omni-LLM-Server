# VLM 送帧画人脸框 + vlm_replay（2026-12-16）

> **2026-12-21 补充**：本文 A.2 记录的 session 侧选帧/等待/画框实现已迁移到
> `vendor/multimodal-state-manager`：`VlmRunner.offer_frame()` 接收原始 25fps 帧并按媒体时间
> 2fps 抽帧，`FaceBoxTracker` + `vlm/box.py` 完成按帧 `t` 对齐人脸框、九宫格/红框绘制；
> 编排侧只保留 `orchestrator/vlm_box.py` 兼容 shim。当前契约以
> `vendor/multimodal-state-manager/docs/service_contracts.md` 为准。本文保留作
> 本次功能初始设计与 `vlm_replay.py` 的参考。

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
| `ORCH_VLM_BOX_DRAW` | `0` | 总开关：`1` = 给送 VLM 的帧副本画框，并把 state head 人物分析题面与 Omni 描述提示词切到「红框人物」；`0` = 逐字节保持原路径，题面仍问「主要人物」 |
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

### A.4 Omni 描述提示词随画框开关切换

与 A.3 同口径：`ORCH_VLM_BOX_DRAW=1` 时 Omni（Qwen3-Omni 文本/描述链）改用
画框版 prompt，把红色人脸框语义告诉模型（红框标出的是要分析的人物；多帧中
框可能切换，只取被框次数最多的那个人）；`0` 时所有 prompt 与旧版逐字一致。

- `orchestrator/omni/describe.py` 新增 `BOX_DRAW_HINT` 与 `*_BOX` 变体：
  - `STATE_SYSTEM_PROMPT_BOX`：8 键契约 system prompt，在「输出格式」前插入
    红框语义（注意力/动作/情绪/自身特征/行为/位置/主要交互对象均指红框人物；
    人数与人物之间的互动仍按全场写），其余逐字同原版；
  - `DESC_ONLY_SYSTEM_PROMPT_BOX` / `DESC_ONLY_DESCRIBE_SYSTEM_PROMPT_BOX`
    （desc-only 默认形态）：`FEATURE` 只写被红色人脸框框住的人物，附加
    「次数最多」规则；`ENV` 不变；
  - `DESC_ONLY_INSTRUCTION_BOX`（显式画框指令）与
    `FULL_INSTRUCTION_BOX` / `TURN_INSTRUCTION_BOX` /
    `SHORT_FULL_INSTRUCTION_BOX` / `SHORT_TURN_INSTRUCTION_BOX`
    （原指令末尾追加 `BOX_DRAW_HINT`）；
  - `partial_instruction(stage, slots, box_draw=False)` 新增 `box_draw`
    参数，白名单模式底稿同样切到 `*_BOX` 变体。
- `orchestrator/main.py`：描述模式选 system prompt 时按
  `cfg.omni_vlm_box_draw` 在原版与 `*_BOX` 版之间切换；显式
  `ORCH_OMNI_DESCRIBE_SYSTEM_PROMPT` 覆盖仍最高优先（不追加画框提示）。
- `orchestrator/session.py`：`_do_describe` 选每轮注入指令时按
  `self._vlm_box_draw` 在 `*_BOX` 变体与原版之间切换（desc-only / 短文本 /
  白名单 / 8 键四条路径都覆盖）。
- 说明：与 A.3 一样只按开关切 prompt，不逐帧检测该帧是否真的画上了框；
  `box_draw=False` 路径逐字节不变。
- 验证：`orchestrator/tests/test_vlm_box_draw.py` 新增 [14]：
  原版常量不含「红色人脸框」、`*_BOX` 版含「红色人脸框/次数最多」且与原版
  不同、`STATE_SYSTEM_PROMPT_BOX` 仍点名全部 8 键、`partial_instruction`
  切换底稿、session `_do_describe` 在 desc-only 与 8 键模式下按
  `ORCH_VLM_BOX_DRAW` 注入对应指令。

---

## B. `vlm_debug` 调试消息与 `vlm_replay.py`

### B.1 服务端新增 WS 调试消息（`orchestrator/protocol.py`）

仅当客户端在 `session.start` 里显式带 `"vlm_debug": true` 时才下发（与
`record_raw` / `aec_monitor` 的 hello→config 透传模式一致，`main.py` 调用
`sess.enable_vlm_debug(...)`）；默认关，不影响现有客户端。

| type | 字段 | 含义 |
|---|---|---|
| `vlm.state` | `t_ms`, `stage`, `state`, `confidence`, `latency_ms`, `model`, `source_frame_ids`（见 E） | state head 生效后的 E2（合并/白名单/情绪晚融合之后、人物可见性滞回丢弃的拍不发） |
| `vlm.desc` | `t_ms`, `stage`, `text`, `source_frame_id`（见 E） | 被接受的 Omni 描述原文（空 / “无变化”不发） |
| `vlm.frame` | `t_ms`, `kind`（`state`\|`omni`）, `jpeg_base64`, `frame_id`（见 E） | 实际送 VLM 的帧副本（画框后、resize 前）；`ORCH_VLM_BOX_DRAW=0` 时为该帧原字节 |

> `source_frame_ids` / `source_frame_id` / `frame_id` 是后续「对齐回放」
> （见 E 节）追加的 debug-only 配对字段；旧服务端不发这些字段，新客户端
> 遇缺失时报错退出，不静默错位。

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

- `--mode {face,vlm}`（缺省 `vlm`，即对齐回放，见 E 节）
- `--vlm-frame-kind {state,omni}`（缺省 `state`，仅 `--mode vlm` 使用）

两种模式：

1. **`--mode face`**：同 `orchestrator_replay.py` 按 `--face-fps`（缺省 25）读原视频，
   `FaceOverlay` 用 `face.state` 的 `tracks[0].box` + `latest_face(hold 400ms)` 画框，
   再合成底部信息栏。
2. **`--mode vlm`（缺省，对齐回放）**：不再实时播画。会话期间只采集服务端回传的
   `vlm.frame`（缺省 `kind=state`，即送 state head 的画框后、resize 前帧）、
   `vlm.state`、`vlm.desc` 三份日志；会话结束后由渲染器按 `frame_id` 配对的源帧
   时间轴离线合成（hold-forward，见 E 节）写 mp4 / 出窗。该帧已由服务端画框
   （`ORCH_VLM_BOX_DRAW=1`）时不再本地叠框；开关关时即原图。上行发送节奏不变
   （仍需音频/视频输入驱动服务端产出结果）。

信息栏（两种模式都有，窗口显示与 `--save-video` 保存的 mp4 一致）：

- 原视频帧置于上方，向下扩展黑色信息栏（高度 `bar_h = lh*8 + pad*2`），视频区域
  逐字节保留；
- **左下**：vlm-jev 字段，由 `state_schema.to_vision_strings(state, with_conf=True)`
  渲染八键（ATTENTION/ACTION/EMOTION/FEATURE/BEHAVIOR/RELATION/ENV/POSITION），
  多行显示；无输出时显示占位/无内容；
- **右下**：`vlm.desc` 描述原文，右对齐、限宽折行；无输出时显示占位/无内容；
- 缺 cv2 / 字体时退化为占位或 ASCII 回退，不崩。

回退提示：`--mode vlm` 全程未收到 `vlm.frame`（服务端未开 `vlm_debug` / state head /
Omni 视觉）时结束后明确告警、不写出；`vlm.state`/`vlm.desc` 均无配对字段（旧服务端）
时报错退出，不静默错位回放；渲染期的未配对条数、不 mux 原音频、解码丢弃等告警见 E.5。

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

---

## E. vlm_replay 对齐回放（2026-12-16 增补）

> E 节取代 B.2 中「`--mode vlm` 实时播放 `vlm.frame`」的描述：vlm 模式改为
> **会话期间只采集，会话结束后离线按源帧时间轴对齐渲染**。B.1 三条调试消息
> 相应追加配对字段 `frame_id` / `source_frame_ids` / `source_frame_id`，仍仅
> `vlm_debug=true` 下发；非 debug 服务端路径逐字节不变。

### E.1 背景：三条时间轴错位

- `vlm.frame.t_ms` 是帧**送出**时刻；
- `vlm.state.t_ms` 是 state head **推理完成**时刻（n 帧输入 → 1 份结论，天然
  滞后源帧）；
- `vlm.desc.t_ms` 是 Omni 描述**生成完成**时刻（`OmniDescription.t` 采样轴
  `*1000//16000` 换算），且 desc 所用画面是 Omni 的 pending 帧——真正随音频进
  KV 之前可能已被更新的帧替换。

实时叠加时画面帧 t 显示的却是「上一时刻画面」的结论，迟到结论也会提前出现。
解法：会话内每条 `vlm.frame` 带自增 `frame_id`，state/desc 带产出它的**源帧
id(s)**；客户端全量采集，结束后按帧时间轴对齐渲染。

### E.2 服务端配对机制（全部 debug-only）

**帧身份**（`orchestrator/session.py`）
- `_vlm_frame_seq` 自增；`_emit_vlm_frame_debug` 开启时下发 `vlm.frame` 并返回
  该 id，关闭时直接 `return None`；各调用点（`_feed_state_frame` /
  `_feed_vlm_with_box` / `on_video_omni` / `_maybe_feed_omni`）只在
  `fid is not None` 时才做下面的旁表登记。

**state 链**（`orchestrator/omni/client.py`）
- `note_state_frame_id(fid)`：`vlm.frame(kind=state)` 下发时把 id 追加到
  `_frame_id_history`（与 `_frame_history` 平行、同截断到 8 帧）；
- `recent_frames_id(n)`：取 n 帧输入对应的 id；两表长度不一致（历史被截断）
  时返回 `[]` —— **宁缺不错配**；
- `_run_state` 在 debug 开启时把 `recent_frames_id(client.n_frames)` 传入
  `OmniState.source_frame_ids`，`downstream._on_state` 透传到 `vlm.state`。
  state 的源帧时刻取 `source_frame_ids[-1]`（n 帧输入里最新一帧）。

**desc 链**
- `note_pending_frame_id(fid)`：`vlm.frame(kind=omni)` 下发时记录到
  `OmniClient._pending_frame_id`（与 `_pending_frame` 同步）；
- `OmniClient._send` 只有**真正消费** pending 帧（随音频块发出）时才把
  `_pending_frame_id` 转入 `_last_sent_frame_id` 并清空 pending——中途被替换
  的帧不算源帧；
- `session._do_describe` 起描述时（debug 开启才）捕获
  `omni._last_sent_frame_id` 存入 `_desc_source_frame_id`；
- 四处失效清零，保证 tag 与文本一一对应：`take_omni_stage` 空 stage（该拍是
  对话回复非描述）、`_release_desc_attempt`（尝试释放）、`_desc_loop` 超时
  丢弃、`take_omni_desc_source_frame_id()` 读后即清；
- `main.py` response.done 接受描述时 debug 开启才调用
  `take_omni_desc_source_frame_id()` 取源帧 id 放进
  `OmniDescription.source_frame_id`，`downstream._on_vlm_description` 透传到
  `vlm.desc`。

**协议**（`orchestrator/protocol.py`、`orchestrator/downstream/interface.py`）
- `VlmFrameDisplay.frame_id`、`VlmStateDisplay.source_frame_ids`、
  `VlmDescDisplay.source_frame_id`、`OmniState.source_frame_ids`、
  `OmniDescription.source_frame_id` 均为 dataclass **尾部带缺省值**的追加字段；
  `to_json` 跳 `None`、空列表正常序列化，debug 关闭时消息形态与旧版一致。

### E.3 非 debug 零影响

- 帧 id 分配在 `_emit_vlm_frame_debug` 内部，关闭即 `return None`，所有
  `note_*` / 捕获 / 清零调用点都以 `fid is not None` 或 `_vlm_debug` 为闸门；
- 新字段全部带缺省值，非 debug 路径不写不读，下游回调
  `_emit_vlm_state/_emit_vlm_desc` 以缺省参数透传；
- 不改任何既有函数签名与 IC / Agent / 音频-视频主循环时序。

### E.4 客户端采集（`vlm_replay.py`）

- `VlmReplayClient` 新增三份会话日志：`frame_log`
  （`(frame_id, t_ms, kind, path)`，按收到顺序）、`state_log`、`desc_log`；
- `vlm.frame` 的 jpeg **不落内存**：写临时目录
  （`tempfile.mkdtemp(prefix="vlm_replay_frames_")`），内存只留索引；结束
  渲染后 `cleanup_frames()` 整目录删除；
- `--mode vlm` 不再创建 `VlmFrameWindow`（无实时窗口），`finally` 收尾后由
  `_render_aligned` 起离线渲染：缺 `--video` 或信息栏不可用则跳过；全程无帧
  明确告警；渲染异常打印并计入退出码；成功打印
  `对齐渲染 N 帧（Xs） → out.mp4；已 mux 原音频` 等统计；
- `VlmInfoBar.compose` 新增显式参数 `state_msg` / `desc_msg` / `jev_empty` /
  `desc_empty`，缺省为模块哨兵 `_FROM_CLIENT`（未显式传时仍从 client 取最新
  值——`--mode face` 实时语义不变）；渲染器逐帧传当行生效结论，缺显示
  「JEV/DESC: (尚无对应结果)」；
- `VlmFrameWindow._ensure_writer` 改用 `vlm_aligned.build_ffmpeg_cmd`，实时
  写盘与离线渲染共用同一条 ffmpeg 参数。

### E.5 对齐渲染（`vlm_aligned.py`，新增）

- `build_frame_index(frame_log)` → `(frame_by_id, timeline)`：时间轴按
  `t_ms` 排序去重，同 `t_ms` 优先 `kind="state"` 的画面；`frame_by_id` 保留
  全部 id（desc 的源帧恰为 omni 时仍可解析）；
- `build_aligned_timeline`：**hold-forward**——时间轴帧 F(t) 在
  `源帧时刻 ≤ t` 的事件里取 `(完成时刻, 日志序号)` 最大的一份结论；结论绝不
  早于源帧出现，无新结论沿用上一份；迟到的完成事件仍挂回其源帧时刻生效；同
  源帧多份结论后完成的覆盖。缺 `source_*` 或源帧 id 不在 `vlm.frame` 里的事
  件进 `unpaired` 并告警条数；
- `has_pairing_tags`：state/desc 日志均无配对字段（旧服务端）→
  `RuntimeError` 提示升级，不静默错位回放；
- `should_mux_audio`：对齐时间轴时长与原片音频差 ≤ `AUDIO_MUX_TOL_S`（2s）
  才把原音频 mux 进 mp4，否则输出静音 mp4 并告警；
- `AlignedVlmRenderer.render`：逐行 解码 jpeg → `info_bar.compose` 叠当行
  结论 → `build_ffmpeg_cmd`（rawvideo bgr24 管道 → libx264，可选 mux 原音频）
  写 `--save-video`，`--show` 时同步 cv2 出窗（ESC 退出）；返回
  `{frames, dropped, duration_s, unpaired, muxed, out_path}`。

### E.6 改动文件（本次增量）

- 新增：`vlm_aligned.py`
- 修改：`orchestrator/protocol.py`、`orchestrator/downstream/interface.py`、
  `orchestrator/omni/client.py`、`orchestrator/session.py`、
  `orchestrator/main.py`、`orchestrator/interaction/downstream.py`、
  `vlm_replay.py`、`orchestrator/tests/test_vlm_debug_messages.py`、
  `orchestrator/tests/test_vlm_replay.py`

### E.7 回滚与验证

- 回滚：服务端增量全部是「带缺省值的字段 + debug 闸门」，`vlm_debug` 关闭即
  回到增量前行为；回退 `vlm_replay.py` 并删除 `vlm_aligned.py` 即恢复 B.2 的
  实时播放语义；
- 离线单测：`test_vlm_debug_messages`（配对字段透传 / 滞回与清零 / 开关闸门）、
  `test_vlm_replay`（CLI 采集缺省、三份日志、compose 显式消息、信息栏合成）
  通过；`test_vlm_box_draw` / `test_ic_state_passthrough` 回归不变；
- 端到端（104，待跑）：`python vlm_replay.py --video s-xxx-raw.mkv
  --save-video out_aligned.mp4`（`--mode vlm` 为缺省）确认信息栏 JEV / 描述
  **不早于其源帧出现**、迟到结论不提前；旧服务端连接时明确报错而非错位回放；
  `--mode face` 行为与 B.2 一致。
