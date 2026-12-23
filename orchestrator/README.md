# Orchestrator

音视频输入 + 多模态感知 + InteractionCore 策略 + Agent/TTS 的会话服务。
每个 WebSocket 会话独立运行：

- 进程内 InteractionCore `Engine`（源码在 `vendor/interactioncore` submodule），
  两个 Sink 只向宿主队列交付事件；IC 不建网络连接。
- 多模态感知后处理由 `vendor/multimodal-state-manager` submodule 完成，宿主只做网络、
  线程与设备 I/O。
- Agent 通过 gRPC 连接独立 AgentService/Interact；完整协议与轮次语义见
  [Agent 接入指南](docs/agent-integration.md)。

## 整体链路

```
浏览器 / 设备 ──WS /v1/orchestrator──▶ Orchestrator
  音频 mic / ref_base64 / pcm8_base64 ─▶ AEC（可选）
                                         ├─ 连续原始音频：转储、Omni、声纹环形缓冲
                                         └─ StateManager ─▶ 仅真实语音送 ASR 上行
  视频 ─▶ 人脸服务（8768 / 8773 / 8775）─▶ StateManager
  ASR / AEC / 人脸事件 ─▶ MultiModalStateManager ─▶ canonical 状态/事件/切分动作
                                  ├─ InteractionCore（进程内）──gRPC──▶ AgentService
                                  └─ TTS ─▶ 客户端播放回执
```

**音频顺序固定为 `mic → AEC → 连续原始音频扇出 + StateManager → ASR 上行`**。
AEC 是可选清洗环节，只调一次；不能两路各自调 AEC。

### 感知状态管理（`vendor/multimodal-state-manager`）

`orchestrator` 通过 [`_vendor.py`](_vendor.py) 把包目录加入 `sys.path`；`omni/{client,describe,state_client,state_schema}.py`、`vlm_box.py`、
`speaker.py`、`asr/lip_cut.py`、`asr/lip_confirm.py`、`asr/spk_cut.py` 都只是兼容导出 shim（真实实现在子模块）。详细说明见
[包 README](../vendor/multimodal-state-manager/README.md)、
[算法文档](../vendor/multimodal-state-manager/docs/algorithm.md) 与
[服务契约](../vendor/multimodal-state-manager/docs/service_contracts.md)。

- **输入**：人脸服务原始响应（旧 `state` + `robot-multi-v2` `faces[]`，经子模块 FaceStateNormalizer 归一化）与每帧 `FaceObservation`（带 `t / box / frame_size`，25fps）、后-AEC 音频块、ASR WebSocket 原始消息、AEC 感知窗口、声纹推理结果。
- **输出**：canonical 事件（`face.*` / `asr.*` / `asr.speaker` / `vlm.*`）、逐块音频路由（`asr` 发送 / `hold` 暂压 / `none` 丢弃）与切分动作（`EndUtterance` / `CutSegment`）。
- **VLM（`ORCH_OMNI_DESCRIBE=1` 默认）**：会话通过子模块 `VlmRunner` 驱动 OneJev state head + Qwen3-Omni；编排侧只把**原始 25fps 视频帧**（`vlm_runner.offer_frame(jpeg, t_sample)`）、post-AEC 音频（`offer_audio`）和触发（`arm_description` / `request_full` / `note_turn_end` / `note_speech`）喂给 Runner。抽帧（state / Omni 均默认 2fps，媒体时间门控）、人脸框按 `t` 对齐与绘制（state 九宫格+红框、Omni 红框，`vlm/box.py`）都在 Runner 内完成；管理器的 `VlmStateUpdate` / `VlmDescriptionUpdate` / `VlmVisionUpdate` 经 `on_emission` 回编排并进 downstream：`VlmVisionUpdate` → IC `apply_vision` 与 Agent 视觉背景（`agent_text`），`VlmStateUpdate` / `VlmDescriptionUpdate` → 调试回传（`vlm.state` / `vlm.desc`）。非描述模式只需 state 时 Runner 只跑 OneJev 链，对话用 `OmniClient` 仍由会话持有并复用同一份画框帧（`omni_sink`）。
- **不向 ASR 发送静音**：非说话音频直接丢弃、不补零；说话结束时宿主发送
  `{"is_speaking": false}` 收句。`AsrTimeline` 维护会话采样轴与 ASR 流局部时间的映射。
- **切分与重叠**：有人脸时按逐脸 `speaking` 与说话人确认切分，声纹辅助边界；多人持续
  同时说话段内不切分，并向 IC 覆盖 `overlap.detected=true / overlap_prob=1.0`。
- **录制不受影响**：转储、播放、Omni、声纹缓冲消费门控前的连续原始音频。
- **强制依赖**：`xmov-spkv` 已写入 `orchestrator/requirements.txt`；启动脚本会检查两个
  submodule、旧安装遮蔽和 `spkv` 是否可导入。

## 安装

从仓库根目录执行（`xmov-spkv` 来自内部 PyPI）：

```bash
git submodule update --init --recursive
python -m pip install -r orchestrator/requirements.txt
```

## 启动服务

### 生产脚本

默认解释器为 `/home/dujing/miniconda3/envs/py310/bin/python`（`ORCH_PY` 可覆盖）。

| 脚本 | 默认端口 | 用途 | 人脸服务 | Agent gRPC |
|---|---|---|---|---|
| `orchestrator/run_orch_robot.sh` | `8106` | 106 机器人编排（声纹默认开、唇动门控） | `106:8775` | `192.168.89.102:50051` |
| `orchestrator/run_orch_screen.sh` | `8100` | 106 大屏编排（`ORCH_PORT=8101` 为影子实例） | `106:8768` | `192.168.89.102:50051` |
| `orchestrator/run_orch_agv.sh` | `8105` | AGV 编排（声纹默认开、唇动门控+切分、state head 默认开） | `106:8775` | `192.168.89.103:50052` |

```bash
cd /data/megastore/Projects/DuJing/code/omni-llm-server
setsid -f bash orchestrator/run_orch_robot.sh </dev/null >/dev/null 2>&1

ORCH_PORT=8101 bash orchestrator/run_orch_screen.sh
ORCH_AGENT_GRPC=192.168.89.103:50051 ORCH_PY=/path/to/python \
  bash orchestrator/run_orch_screen.sh
```

重启时按端口确认 PID 后 `kill -TERM <PID>`，不要用 `pkill -f` 匹配共享命令行：

```bash
kill -TERM $(ss -ltnp | grep ':8106' | sed -E 's/.*pid=([0-9]+).*/\1/')
setsid -f bash orchestrator/run_orch_robot.sh </dev/null >/dev/null 2>&1
```

默认日志在仓库根目录：`orch-robot-8106.log`、`orch106-8100.log`、
`orch106-agv-8105.log`（`ORCH_LOG_FILE` 可覆盖）。
机器人/大屏默认开启 Omni 视觉描述（`ORCH_OMNI_DESCRIBE=1`）。

### state head（OneJev 带置信度的 E2 状态；机器人/AGV 脚本默认开）

`run_orch_robot.sh` 与 `run_orch_agv.sh` 默认启用（`ORCH_STATE_HEAD=1`），其它启动脚本仍默认关。
开启后由子模块 `VlmRunner` 按独立节拍（默认 1s）请求 `ORCH_STATE_URL` 的
`POST /v1/state`，合并部署时使用后端 Service 的 `22520` 端口。状态帧由 `VlmRunner.offer_frame` 从
25fps 视频流按 `ORCH_STATE_FPS`（默认 2.0）抽帧，并按帧 `t` 对齐人脸框、画 3×3 九宫格（`ORCH_VLM_BOX_DRAW=1` 时再叠红框）。模型为 **OneJev 1.6-0.8B**（Flide），
用 typed-question 回答 13~14 个 closed-enum 问题，输出
`Social_State_Schema_v2_1_Lite` 的 E2（`{label, confidence}`）。部署、接口与 GPU0
共卡约束见根目录 [README](../README.md) 和 [`state_head/README.md`](../state_head/README.md)。

两条链独立、互不等待：state 链按 2fps×1s 节拍刷新；Qwen3-Omni 由 `VlmRunner` 的模板/节拍触发，每轮出完整八键文本描述
（`ORCH_TEXT_DESC_ONLY=1` 时只出 `FEATURE` / `ENV` 两行自由文本）。每次发布合成完整
8 键，E2 覆盖枚举槽位，文本补自由文本槽位；`on_answer` 不等它们。

| 配置 | 默认 | 说明 |
|---|---|---|
| `ORCH_STATE_HEAD` | `0`（机器人脚本 `1`） | 总开关；0 = 纯文本 E0 状态 |
| `ORCH_STATE_URL` | `http://127.0.0.1:22520` | state head 地址（机器人/AGV 脚本指向 `104:22520`） |
| `ORCH_STATE_INTERVAL_S` | `1.0` | Jev 独立节拍；0 = 跟随文本触发 |
| `ORCH_STATE_STAGE` | `full` | `full` 含 `env.scene`（14 问） |
| `ORCH_STATE_TIMEOUT_S` | `0.8` | 超时丢弃本轮 state |
| `ORCH_STATE_FPS` / `ORCH_STATE_N_FRAMES` | `2.0` / 自动 | state 抽帧节拍与帧数（自动 = `int(fps*2)`） |
| `ORCH_VLM_FPS` | `2.0` | Qwen3-Omni 主流抽帧率（Runner 媒体时间门控） |
| `ORCH_STATE_MAX_PX` | `640` | 发前缩图长边 |
| `ORCH_STATE_SLOTS` | 空 | 槽位白名单；空 = 全量。非空仅作回滚，且与 `ORCH_TEXT_DESC_ONLY=1` 互斥 |
| `ORCH_TEXT_DESC_ONLY` | `1` | Omni 只出两行自由文本描述（需 state head 开启） |
| `ORCH_OMNI_DELTA_INTERVAL_S` | `1.0` | 文本视觉描述定时触发间隔 |
| `ORCH_OMNI_DELTA_ALWAYS` | `1` | 定时触发不看语音活动；0 = 仅静默时补 |
| `ORCH_VLM_BOX_DRAW` | `0`（机器人/AGV 脚本 `1`） | 送 VLM 帧副本画红框 + 切 `*_BOX` 提示词/题面 |
| `ORCH_VLM_BOX_WAIT` / `ORCH_VLM_BOX_TIMEOUT_MS` / `ORCH_VLM_BOX_POLL_ROUNDS` | `1` / `50` / `5` | A 策略：按帧 `t` 等精确人脸框；`WAIT=0` 直接走 B |
| `ORCH_VLM_BOX_HOLD_MS` | `400` | B 策略：最新有效人脸观测保持窗口 |
| `ORCH_VLM_BOX_MATCH_TOL_MS` | `0` | A 策略最近邻容差（毫秒）；端侧人脸状态/图片时间戳有小抖动时可设 40 |
| `ORCH_VLM_FRAME_GATE` | `1` | `1` = 连续帧输入由 Runner 抽帧；`0` = 端侧已按 2fps 预抽帧上传，Runner 不再二次门控 |
| `ORCH_STATE_FEED_DEBUG` | `0` | 打印 state 供帧/节拍与 `[VLM画框]` 对齐调试日志（传给 `vlm_box_debug`） |

`ORCH_STATE_FEED_DEBUG=1` 用于排查供帧节拍。scheduled 请求连续失败 5 次后客户端熔断
30s，半开自动恢复。离线契约测试：`python -m orchestrator.tests.test_state_merge`。

### 本地开发 / 调试

编排启动时自动读取仓库根目录 `.env`，终端已设置的环境变量优先。完整示例见
`.env.example`。

```powershell
# 另起 Agent 服务（openai-agent-demo 仓库根目录）
conda activate openai-agent-demo
python app.py
```

```powershell
# 本仓库根目录
conda activate omni-llm-server
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
python -m pip install -r orchestrator/requirements.txt
python -m orchestrator.main --host 0.0.0.0 --port 8100
```

Bash 下对应命令为 `conda activate omni-llm-server && [ -f .env ] || cp .env.example .env`。

常用配置：

| 配置 | 本地联调示例 |
|---|---|
| `ORCH_AGENT_GRPC` | `127.0.0.1:50051` |
| `ORCH_OMNI_URL` | `wss://192.168.89.106:8006/v1/realtime?mode=video` |
| `ORCH_OMNI_DESCRIBE` | `1`（Omni 生成视觉描述） |
| `ORCH_OMNI_VISION` | `1`；`0` = 不向 Omni 发视频帧（音频照旧） |
| `ORCH_ENABLE_FACE` | `1` |
| `ORCH_FACE_SERVICE_URL` | `http://192.168.89.106:8775`（空 = 本地 G1） |
| `ORCH_ASR_URL` | `ws://192.168.88.101:31366` |
| `ORCH_ASR_PERCEPTION` | `1`；`0` = 只出基础 5 键 |
| `ORCH_AEC_PERCEPTION` | `apply`（`off` / `shadow` / `apply`） |
| `ORCH_TTS_HOST / ORCH_TTS_PORT` | `192.168.88.253 / 31058` |
| `ORCH_AEC_MODE` | `browser`（浏览器原生 AEC） |

本机浏览器打开 `http://localhost:8100/`。从其他设备访问时成对传
`--ssl-cert certs/cert.pem --ssl-key certs/key.pem` 启用 HTTPS。

### 命令行参数

| 参数 | 说明 |
|---|---|
| `--host` / `--port` | 监听地址/端口（默认 `0.0.0.0:8100`） |
| `--downstream-mode` | 桩模式：`asr` / `omni`（默认）/ `echo` / `none` |
| `--ssl-cert` / `--ssl-key` | 启用 HTTPS（成对给） |
| `--no-aec` / `--no-asr` / `--no-omni` / `--no-tts` | 分开关闭组件 |
| `--mock-tts` | 本地正弦代替 TTS |
| `--log-level` | `info` / `debug` |

### 日志与 HTTPS

默认 `INFO` 已记录播放状态边沿、TTS 暂停/续播/取消、IC 的 `YIELD/END` 决策和 ASR
final。需要每条播放回执及 ASR partial 时用 `--log-level debug`；启动脚本通过
`ORCH_LOG_LEVEL=debug` 和 `ORCH_LOG_FILE` 控制。

```bash
python -u -m orchestrator.main --host 0.0.0.0 --port 8100 \
  --log-level debug 2>&1 | tee /tmp/orchestrator-debug.log
```

日志按 session id 和时间线前缀排查，如
`rg '\[(PLAYBACK_EDGE|TTS_CONTROL|IC_DECISION|ASR_FINAL|PLAYBACK_RECEIPT|ASR_PARTIAL)\]'`。
`PLAYBACK_RECEIPT` 与 `ASR_PARTIAL` 仅在 DEBUG 出现。

浏览器只在安全上下文（`https://` 或 `localhost`）开放 `getUserMedia`。自签证书的 SAN
必须包含实际访问地址（Chrome/Edge 只看 SAN，忽略 CN），换 IP 需重签；首次访问点
「继续访问」即可。

## 人脸与声纹

生产脚本使用远端人脸服务（地址见上表，按会话隔离）。`ORCH_FACE_SERVICE_URL=` 显式置空
才回退本地 `g1face_provider.py`，本地 `.so` 持有进程级状态，仅适合单会话，且需配置
`ORCH_G1_ROOT` / `ORCH_FACE_MODELS` / `ORCH_FACE_DB`。

远端人脸服务的音频模式由 `ORCH_FACE_AUDIO` / `ORCH_FACE_PCM8` 决定：

- `pcm8`：客户端 8 声道原始 PCM（8768，`session.ready.want_pcm8=true` 时客户端才带
  `pcm8_base64`）；
- `wav`：每帧一片 AEC 后单声道 WAV（8773 / 8775）；
- `none`：纯视觉（8767）。

升级 G1 `.so` 的核心原则：**同步源码，不拷 `.so`，在目标机器上重编**。`deploy_g1.sh`
会备份 G1、重编、实测加载并重启本机 8100 实例；远端人脸服务需按其服务流程更新重启。

声纹识别由 `xmov-spkv` 提供（必需依赖）。`ORCH_SPEAKER_VERIFY=1` 开启逐句声纹身份
（机器人默认开，阈值 `ORCH_SPEAKER_THRESHOLD=0.50`；`ORCH_SPEAKER_REGISTRY` 可指定持久
声纹库）。声纹换人切分由 `ORCH_SPEAKER_CUT`（默认 `auto`）控制。

## 音视频转储

```bash
export ORCH_DUMP_AUDIO=/data/.../orchdump/s
```

会话结束时落盘，不设则关闭。成功收尾后默认保留三件：

| 文件 | 内容 |
|---|---|
| `s-<sid>-raw.mkv` | 原始视频 + 原始音轨（优先 8 声道；否则 AEC 后单声道 / mic），可直接作为 `orchestrator_replay.py --video` 输入 |
| `s-<sid>-raw8.flac` | 8 声道原始输入（16k，ch2-5=mic，ch6-7=farend），`ORCH_KEEP_RAW8=0` 可关 |
| `s-<sid>-aec.wav` | AEC 之后单声道（ASR/Omni 实际输入），`ORCH_KEEP_AEC=0` 可关 |

中间文件 `-mic.wav` / `-raw.tsv` / `-raw.mjpeg` 在 mux 成功后自动删除；`-face.mjpeg` /
`-omni.mjpeg` / `-omni.tsv` 默认不写（`ORCH_KEEP_WAV=1`、`ORCH_KEEP_RAW_MJPEG=1`、
`ORCH_KEEP_FACE_MJPEG=1` 可按需保留）。无 8ch 时 mkv 音轨退回单声道
（`ORCH_DUMP_MUX_AUDIO=auto/raw8/aec/mic`）。会话进行中只有中间文件，`close()` 后才生成
最终文件。

## 决策链路：InteractionCore + Agent

IC 源码固定在 `vendor/interactioncore` gitlink；不需要 `pip install -e`，若环境里存在旧
editable 安装需先卸载。Agent 协议与生成命令见 [agent-protocol README](../agent_protocol/README.md)，
接入约定见 [Agent 接入指南](docs/agent-integration.md)。

- 每个真实 ANSWER 建新 `ci` 并递增 `epoch`；INSERT/YIELD 复用当前轮标识；YIELD 使已排队
  旧文本失效；END 清上下文且保留 RPC；断流不重放旧动作。
- 感知状态经 `apply_asr` / `apply_vision` 写入 IC；缺失值不覆盖原状态。语种/情绪/事件/
  SNR/噪声/重叠字段契约见 [asr-state.md](docs/asr-state.md)。AEC 感知只覆盖 `snr_db`
  与 `noise.burst`。
- P05 的 barge 状态机通过 `DecisionProbe` 获取打断判据（默认地址由 IC 包提供，
  `ORCH_IC_DECISION_PROBE=0` 仅排障）。
- 视觉描述：`ORCH_OMNI_DESCRIBE=1` 时由子模块 `VlmRunner` 驱动 Omni 描述链；GREET 起点
  `request_full()` 发一次 full，之后每轮发完整八键快照；由 ASR 断句点（`note_turn_end`）和
  定时器（默认 1s，`ORCH_OMNI_DELTA_ALWAYS=1` 不限制语音活动）触发，没有新鲜视频帧时不
  触发。`AgentAction.transcript` 始终是 ASR 字符串，视觉通过独立的 `vlm` 字段发送
  （来自管理器 `VlmVisionUpdate`）。

## HTTP / WebSocket

### HTTP

| 路径 | 用途 |
|---|---|
| `GET /` | 验证页（`static/orchestrator-test.html`） |
| `GET /healthz` / `GET /stats` / `GET /metrics` | 健康检查、会话统计、全局指标 |
| `POST /v1/speak` / `POST /v1/speak/stream` | 手工整段/流式播报 |
| `POST /v1/stop` | 硬打断，丢弃当前轮 |
| `POST /v1/tts/pause`、`/v1/pause` | 软打断：淡出（默认 1s）后暂停并保留音频与已播位置 |
| `POST /v1/tts/resume`、`/v1/resume` | 从暂停点淡入（默认 300ms）续播 |
| `POST /v1/ic/greet`、`/v1/ic/activity`、`/v1/ic/end`、`/v1/ic/ask` | IC 主动入口（按终端能力校验） |
| `WS /v1/orchestrator` | 会话主通道 |
| `WS /v1/calibrate` | 算法 AEC 主动校准通道 |

`pause` / `resume` 由 IC ExpressionSink 或手工工具调用；`prompt:true` 的提示语不覆盖封存
内容，普通 `Speak` 会覆盖；淡出期间若来 `/v1/stop` 则放弃封存。前端需处理
`tts.pause` / `tts.resume` 消息。

### WS 消息要点

客户端 → 服务端：

```json
{"type":"session.start","identity":{...},"caps":["playback_anchor"],
 "aec_mode":"browser","perception_mode":"full","terminal_kind":"large_screen",
 "record_raw":false,"aec_monitor":false,"vlm_debug":false}
{"type":"audio","audio_base64":"...","t_ms":0,"ctx_time":812.4,"epoch":12345,
 "ref_base64":"...","pcm8_base64":"..."}
{"type":"video_face","frame_base64":"...","t_ms":0}
{"type":"video_omni","frame_base64":"...","t_ms":0}
{"type":"playback","response_id":"r1","phase":"armed","start_ctx":812.6}
{"type":"client_stats","...":"..."}
{"type":"set_aec_mode","mode":"browser"}
{"type":"set_motion","moving":true}
{"type":"session.stop"}
```

`audio` 为 16k float32 原始音频。`ctx_time` / `epoch` / `start_ctx` / `stop_ctx` 是浏览器
`AudioContext` 时钟，服务端经 `SampleClock.ctx_to_sample()` 换算。`ref_base64` 是同一帧
采集出的回采通道（可选）；`pcm8_base64` 是 8 声道 interleaved int16（人脸 PCM8 门控或
录制需要时才带）。`playback.phase` 支持 `armed` / `started` / `ended` / `cancelled` /
`paused` / `resumed` / `playing` / `stopped`。协议定义以
[`protocol.py`](protocol.py) 为准。

服务端 → 客户端：

```json
{"type":"session.ready","session_id":"...","sample_rate":16000,"lead_ms":200,
 "face_pcm8":false,"want_pcm8":false,"perception_mode":"full","terminal_kind":"large_screen"}
{"type":"tts.start","response_id":"r1","text":"...","sample_rate":24000}
{"type":"tts.audio","response_id":"r1","seq":0,"audio_base64":"..."}
{"type":"tts.delta","response_id":"r1","text":"..."}
{"type":"tts.end","response_id":"r1"}
{"type":"tts.cancel","response_id":"r1","reason":"bargein"}
{"type":"tts.pause","response_id":"r1"}
{"type":"tts.resume","response_id":"r1"}
{"type":"asr","phase":"partial|final","text":"...","t_ms":0,"state":{...}}
{"type":"face.state","tracks":[...],"identity":{...}}
{"type":"ic","action":"HOLD","t_ms":0,"session":{...}}
{"type":"session.stats","aec_mode":"browser","anchor_source":"ack"}
{"type":"aec.monitor","audio_b64":"...","seq":0}
{"type":"vlm.state|vlm.desc|vlm.frame","...":"..."}
{"type":"error","code":"...","message":"..."}
```

`vlm.*` 仅在 `session.start.vlm_debug=true` 时下发。`asr.state` 的五状态字段权威取值见
[asr-state.md](docs/asr-state.md)。

### AEC 参考轨契约

- 默认生产链路是 `browser` 原生 AEC 或客户端带 `ref_base64`（回采与 mic 逐采样对齐，
  `D=0`）。只有 `ORCH_AEC_MODE=service` 且客户端不带 ref 的旧路径才走服务端 TTS
  `RefTrack` 并按设备离线实测延迟 D；默认 `ORCH_AEC_DEFAULT_DELAY_MS=250` 只是占位值，
  测量工具为 `orchestrator/tests/measure_delay.py --raw8 <dump>-raw8.flac`。
- 浏览器在收到 `tts.start` 后回 `playback{phase:"armed",start_ctx}` 承诺起播时刻，服务端
  据此精确落位参考轨；`started` 只比对偏差告警，不修正。客户端缺少 `playback_anchor`
  能力位时退回预测落位，`session.stats.anchor_source="predicted"`。
- `ended` 只表示音频已交给播放器，**不能**据此截断参考轨；只有 `cancelled` 才按实测
  `sample_offset` 截断。打断时前端逐个 `stop(0)` 已排程的 `AudioBufferSourceNode` 并复位
  `nextAt`，服务端开新句前调用 `_interrupt_current()`。

## 客户端

### 网页验证页（`static/orchestrator-test.html`）

打开 `https://<host>:8100/`（或本机 `http://localhost:8100/`），授权麦克风和摄像头后开始
会话。页面支持浏览器麦克风、Android/外接 ALSA（含 ch2-5 mic + ch6-7 farend 与 PCM8）、
AEC 模式切换、人脸/ASR/IC/VLM 调试显示。ASR 字幕显示流式文本与 `[说/抢/信/完]` 状态，
会话 id 与 `orchdump/` 文件名对应。没有摄像头时自动降级为纯音频。

### 离线回放（`orchestrator_replay.py`）

```bash
python orchestrator_replay.py --audio input.wav --host 192.168.89.106 --port 8106
python orchestrator_replay.py --video clip.mp4 --host 192.168.89.106 --port 8106

# 播放服务端 AEC 后的音频（调试 AEC/分句）
python orchestrator_replay.py --video clip.mp4 --host 192.168.89.106 --port 8106 --play-aec
```

常用参数：`--mute` / `--no-show` / `--no-play-audio` / `--no-play-tts` / `--ws`（明文）/
`--save-tts` / `--save-video` / `--bargein-at 5,12` / `--audio-device` / `--agent-grpc` /
`--no-ic` / `--ic-events-out` / `--face-fps` / `--omni-fps` / `--pcm8 auto|on|off` /
`--aec-mode auto|browser|service|off`。`--replay-speed` 默认 1.0，加速会让 AEC/ASR 失真。
回放器不模拟声学回声；测回声闭环用 `tests/test_duplex_sim.py`。

## 运维要点

- 排查回声「先看波形，不看指标」：打开 `ORCH_DUMP_AUDIO` 后对比 `-raw8.flac`（原始 mic）
  与 `-aec.wav`（ASR 实际输入）。
- 会话收尾分两步：drain（等待 AEC/ASR/Omni/TTS 尾部）与 close（断开连接），收尾在独立
  后台任务中执行，避免客户端断开时被协程取消。
- 共享树 106 的健康检查：`curl -sk https://127.0.0.1:8106/healthz`。

## 测试

```bash
# 感知包 + 编排感知适配（无外部服务）
PYTHONPATH=vendor/interactioncore:vendor/multimodal-state-manager:. \
  python -m pytest vendor/multimodal-state-manager/tests \
  orchestrator/tests/test_aec_perception_merge.py orchestrator/tests/test_clock.py \
  orchestrator/tests/test_asr_state.py orchestrator/tests/test_face_v2_state.py -q

# IC + Agent 会话隔离；可选对 Agent 源码 loopback
python -m pytest orchestrator/tests/test_agent_integration.py -q
AGENT_TEST_SOURCE=../openai-agent-demo AGENT_TEST_PYTHON=/path/to/agent/python \
  python -m pytest orchestrator/tests/test_agent_integration.py -q

# 本地端到端（MockTTS，无外部服务）
python -m orchestrator.tests.test_e2e_local --no-aec --no-asr --no-omni --mock-tts --downstream-mode none

# 全双工仿真（armed vs legacy 参考轨落位对照）
python -m orchestrator.tests.test_duplex_sim --scenario turn --anchor armed --mock-tts --no-asr
python -m orchestrator.tests.test_duplex_sim --scenario barge --anchor armed --mock-tts --no-asr

# 前端结构与锚点协议检查
python -m orchestrator.tests.check_html

# 人脸模块（需 G1 仓库）
python -m orchestrator.tests.test_face \
  --mjpeg board-face-and-cloud-infer/G1/sample/camera_original.mjpeg \
  --tsv board-face-and-cloud-infer/G1/sample/camera_capture_timestamps.tsv

# 离线测 D（仅算法 AEC 旧路径需要；用 -raw8.flac）
python -m orchestrator.tests.measure_delay --raw8 /path/to/s-xxx-raw8.flac

# 视觉两条链同帧对比：OneJev vs Qwen3-Omni
python -m orchestrator.tools.bench_compare /path/to/s-xxx-raw.mkv --ticks 20 --out /tmp/cmp.jsonl

# 外部服务探针
python -m orchestrator.tests.probe_aec --duration 60
python -m orchestrator.tests.probe_asr --wav <16k.wav> --verbose
python -m orchestrator.tests.probe_tts
```

更多量测记录与说明见 [`tests/README.md`](tests/README.md)。

## 8 通道自播自录工具

独立于编排会话的采集工具：服务器放待播音频和页面，设备本机只跑录音代理直连
AlsaServer，录完把 8 通道 FLAC 传回服务器。

1. 把待测音频文件放到服务器待播目录（默认 `/data/megastore/Projects/DuJing/code/capture/audio/`，
   本地共享树对应 `d:\work\code\capture\audio\`）。
2. 在服务器启动页面与音频库：

   ```bash
   bash orchestrator/run_capture_web.sh
   ```

3. 在 AlsaServer 所在设备启动录音代理：

   ```bash
   CAPTURE_SERVER_URL=http://192.168.89.106:8110 \
     bash orchestrator/run_capture_agent.sh
   ```

4. 在**设备本机浏览器**打开脚本打印的 `http://<服务器>:8110/capture`，选择音频，
   点「录制并播放」。页面本地地址默认 `ws://127.0.0.1:8112/ws`。

产物在服务器 `capture/recordings/`：每次录音只有一个 `16k/s16le/8ch` 的 FLAC
（ch2-5 为 mic、ch6-7 为回采）。录音代理直接收 AlsaServer 原始交错帧并按 seq
检查连续性；有缺口的文件以 `.INVALID.flac` 命名，页面红色告警，不能当作有效
AEC 数据。端口、目录、AlsaServer 地址都可用环境变量覆盖（见两个脚本顶部）。

## 目录

```
vendor/
  interactioncore/             InteractionCore submodule
  multimodal-state-manager/    多模态感知状态管理 submodule

orchestrator/
  main.py                      FastAPI WS 服务（会话装配、收尾编排）
  session.py                   会话流水线，把感知输入/动作接入 StateManager
  _vendor.py                   把两个 vendor submodule 挂到 sys.path
  clock.py                     SampleClock / AudioFrame / TrackBuffer
  protocol.py                  浏览器 ↔ 服务端 WS 协议
  config.py                    配置与环境变量解析
  perception.py                感知模式 / 终端能力判定
  metrics.py                   指标与计数器
  audio/
    resample.py                有状态重采样
    ref_track.py               TTS 参考轨 + 声学延迟（仅旧算法 AEC 路径）
  aec/client.py                AEC WebSocket 客户端
  asr/client.py                ASR WebSocket 传输（真实音频 push + is_speaking=false）
  asr/{lip_cut,lip_confirm,spk_cut}.py  兼容导出 shim
  omni/client.py               兼容 shim（Qwen3-Omni 客户端实现在子模块 vlm/omni_client.py）
  omni/describe.py             兼容 shim（提示词/解析实现在子模块 vlm/text.py）
  omni/state_client.py         兼容 shim（OneJev 客户端实现在子模块 vlm/state_client.py）
  omni/state_schema.py         兼容 shim（E2 schema 实现在子模块 vlm/schema.py）
  vlm_box.py                   兼容 shim（画框/框对齐实现在子模块 vlm/box.py）
  tts/client.py                TTS 客户端 + MockTtsClient
  face/
    g1face_provider.py         本地 G1 g1face 适配（单会话）
    remote_provider.py         远端人脸服务（8768 / 8773 / 8775）
    worker.py                  专用线程 + 有界队列
    signals.py                 数据契约
  speaker.py                   兼容导出 shim（实现在感知包）
  downstream/                  下游接口契约与适配
  interaction/                 IC 进程内 Engine / Agent gRPC / 下游
  actions/executor.py          执行 action（TTS、播放、取消、暂停/续播）
  raw_dump.py                  音视频转储
  capture_web.py               8 通道采集页 + 音频库 + 录制接收（服务器）
  capture_agent.py             设备本机录音代理（直连 AlsaServer）
  run_capture_web.sh / run_capture_agent.sh  采集工具启动脚本
  tools/                       deploy_g1.sh、bench_compare、delay_estimate 等
  tests/                       单测、回放与探针脚本
```
