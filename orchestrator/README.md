# Orchestrator 接入概览

每路 `OrchestratorSession` 持有自己的进程内 InteractionCore `Engine`（源码固定在
`vendor/interactioncore` submodule），两个 Sink 只向宿主回调入队，IC 不建网络连接。
多模态感知后处理（人脸/AEC/ASR/声纹 → canonical state 与切分控制）固定在
`vendor/multimodal-state-manager` submodule，宿主只做网络、线程与设备 I/O（见下文
「感知状态管理」）。编排通过 `ORCH_AGENT_GRPC` 连接独立 AgentService/Interact，
完整接入约定与轮次语义见 [Agent 接入指南](docs/agent-integration.md) 和
[决策链路](#决策链路interactioncore--agent默认开)。

从仓库根目录初始化并安装（`xmov-spkv` 为强制依赖，来自内部 PyPI）：

```bash
git submodule update --init --recursive
python -m pip install -r orchestrator/requirements.txt
```

生产脚本与感知层约定见下文；本地联调见「开发/调试：直接起」。

---

# Orchestrator —— 音视频输入 + TTS 输出模块

把浏览器端的**音视频采集**与 **TTS 播报**做成一个可独立部署的服务：
音频经云端 AEC 清洗后扇出给 ASR 与 OmniLLM，视频驱动人脸/唇动，TTS
合成结果回浏览器播放并闭环进 AEC 参考。

交互策略使用每会话进程内 InteractionCore，回复由独立 Agent 服务生成。

```
┌─ Browser ─────────────────────────────────────────────────────────┐
│ ① mic 16k float32, 100ms/块 ─────────────────────┐                 │
│ ② TTS PCM 播放 + playback 回执 ──────────────────┼──┐              │
│ ③ camera ─┬─ 25fps 小图(人脸) ───────────────────┼──┼──┐           │
│           └─ 1fps  大图(OmniLLM) ────────────────┼──┼──┼──┐        │
│ ④ 播放 TTS 音频 ←────────────────────────────────┼──┼──┼──┼────┐   │
└──────────────────────────────────────────────────┼──┼──┼──┼────┼───┘
                    WS /v1/orchestrator
┌──────────────────────────────────────────────────┼──┼──┼──┼────┼───┐
│ Orchestrator                                      │  │  │  │    │   │
│  · SampleClock  16k 采样时钟（唯一时间基准）       │  │  │  │    │   │
│  · RefTrack     TTS PCM 按回执落到 mic 时钟        │  │  │  │    │   │
│  · AecClient ─────────────────────────────────────┼──┘  │  │    │   │
│  · FaceWorker（G1 + FaceService，专用线程）────────┼─────┘  │    │   │
│  · AsrClient / OmniClient / TtsClient ────────────┼────────┼────┘   │
│  · Downstream（IC/Agent 适配）────────────────┼────────┼────────┤
└───┬──────────────┬──────────────┬───────────────┬┴────────┴────────┘
    │              │              │               │
[AEC 服务]      [ASR 服务]    [Qwen3-Omni]    [TTS 服务]
 WebSocket      WebSocket      gateway :8006     gRPC
```

**音频链路顺序：`mic → AEC → {连续原始音频扇出, StateManager → 仅真实语音 ASR 上行}`**。
AEC 只调一次，扇出在其后 —— 绝不两路各自调 AEC（它是有状态流式算法，
状态会被破坏）。

### 感知状态管理（`vendor/multimodal-state-manager`）

感知后处理由独立包 `MultiModalStateManager` 完成（`orchestrator` 通过
[`_vendor.py`](_vendor.py) 把 `vendor/multimodal-state-manager` 挂到 `sys.path`；
`orchestrator/speaker.py`、`asr/lip_cut.py`、`asr/lip_confirm.py`、`asr/spk_cut.py`
保留为兼容导出 shim）。说明见
[包 README](../vendor/multimodal-state-manager/README.md) 与
[算法文档](../vendor/multimodal-state-manager/docs/algorithm.md)。

- **输入**：人脸服务原始响应（旧 `state` + `robot-multi-v2` `faces[]`）、后-AEC 音频块、
  ASR WebSocket 原始消息、AEC 感知窗口、声纹 `xmov-spkv` 推理结果。
- **输出**：canonical 事件（`face.*` / `asr.*` / `asr.speaker`）、逐块音频路由决策
  （`asr` 真实发送 / `hold` 暂压 / `none` 丢弃）与切分动作（`EndUtterance` / `CutSegment`）。
- **不向 ASR 发送静音**：非说话音频直接丢弃，不补零；说话真正结束时宿主根据
  `EndUtterance` 发送 `{"is_speaking": false}` 收句。`AsrTimeline` 维护会话采样轴 ↔
  ASR 流局部时间映射。
- **切分/重叠**：有人脸模式只看逐脸 `speaking`（闭嘴保持 + 新说话人确认）决定换人，
  声纹只做换人边界观察；多人持续同时说话段内粘滞不切分，并向 IC 覆盖
  `overlap.detected=true / overlap_prob=1.0`。
- **录制不受影响**：音视频转储、播放、Omni、声纹环形缓冲都消费门控前的连续原始音频。
- **强制依赖**：`xmov-spkv` 已写入 `orchestrator/requirements.txt`；启动脚本会检查两个
  submodule、旧安装遮蔽和 `spkv` 可导入。

---

## 快速开始

### 依赖

从仓库根目录初始化并安装当前 IC、Agent、感知包和 TTS 所需依赖（`xmov-spkv` 为声纹感知
强制依赖，来自内部 PyPI）：

```bash
git submodule update --init --recursive
python -m pip install -r orchestrator/requirements.txt
```

---

## 启动服务

### 生产：用对应的启动脚本

脚本按自身位置定位仓库，默认解释器为
`/home/dujing/miniconda3/envs/py310/bin/python`（`ORCH_PY` 可覆盖）。运行前先初始化
两个 submodule，并用该解释器安装依赖；脚本会检查子模块存在性、旧 `interaction` 安装
遮蔽和 `xmov-spkv` 可导入，缺失则直接报错退出。

| 脚本 | 默认端口 | 用途 | 人脸服务 | Agent gRPC |
|---|---|---|---|---|
| `orchestrator/run_orch_robot.sh` | `8106` | 106 机器人编排（默认 `ORCH_SPEAKER_VERIFY=1`、`ORCH_ASR_LIP_GATE=apply`、`robot-multi-v2` 多脸） | `106:8775` | `192.168.89.102:50051` |
| `orchestrator/run_orch_screen.sh` | `8100` | 106 大屏生产编排（`ORCH_PORT=8101` 启动影子实例） | `106:8768` | `192.168.89.102:50051` |
| `orchestrator/run_orch_agv.sh` | `8103` | AGV 编排 | `106:8773` | `192.168.89.103:50051` |
| `orchestrator/run_orch_agv_gate.sh` | `8105` | AGV Lip-Gate 实验实例（只开音频门控） | `106:8773` | `192.168.89.103:50051` |

```bash
cd /data/megastore/Projects/DuJing/code/omni-llm-server
setsid -f bash orchestrator/run_orch_robot.sh </dev/null >/dev/null 2>&1

# 大屏影子实例：端口、日志文件名随 ORCH_PORT 变化
ORCH_PORT=8101 bash orchestrator/run_orch_screen.sh
# 使用其他 Agent 服务或解释器
ORCH_AGENT_GRPC=192.168.89.103:50051 ORCH_PY=/path/to/python \
  bash orchestrator/run_orch_screen.sh
```

重启时按监听端口确认 PID 后再 `kill -TERM <PID>`（勿用 `pkill -f` 匹配共享命令行）：

```bash
kill -TERM $(ss -ltnp | grep ':8106' | sed -E 's/.*pid=([0-9]+).*/\1/')
setsid -f bash orchestrator/run_orch_robot.sh </dev/null >/dev/null 2>&1
```

默认日志文件在仓库根目录：机器人 `orch-robot-8106.log`、大屏 `orch106-8100.log`、
AGV `orch106-agv-8103.log` / `orch106-agv-8105.log`（`ORCH_LOG_FILE` 可覆盖）。

IC 始终在宿主进程内，每会话一份 Engine；独立 IC gRPC 模式与 `run_ic_*` 已退役。
Agent 目标必须提供 AgentService/Interact。机器人/大屏脚本默认开启
`ORCH_OMNI_DESCRIBE=1`，用 OmniLLM 提供两阶段描述，
`transcript` 和 `vlm` 通过 canonical gRPC 协议分别传递。
直接运行 Python 时描述功能默认关闭，可按需要显式设置。

### state head（OneJev 带置信度的 E2 状态，默认关）

`ORCH_STATE_HEAD=1` 时，编排**按独立定时器**（默认 1s）请求旁挂容器
`omnillm-state-head:22520`（`POST /v1/state`）：模型为 **OneJev 1.6-0.8B**（Flide 推理），
用 typed-question 一次回答 13~14 个 closed-enum 问题（`stage=full` 含 `env.scene` 共 14 问，
schema §3 的枚举槽位全部在内），直接给出 `Social_State_Schema_v2_1_Lite` 的 E2
（`{label, confidence}`）。模型部署、接口与参数见根目录
[README 的 OneJev 章节](../README.md#三onejev-状态模型state-head可选) 与
[`state_head/README.md`](../state_head/README.md)。

两条链**各自独立、互不等待**：

* **Jev（state head）** —— 定时器触发，1Hz（帧率上限），每拍都是完整读数；
* **Qwen3-Omni** —— 每话轮只出**两行描述**（`FEATURE` / `ENV`，
  ≤50 字），枚举槽位一概不答（`ORCH_TEXT_DESC_ONLY=1`）。

每次发布都把两边合成完整 8 键：E2 覆盖枚举槽位，文本补自由文本槽位
（`ENV` / `POSITION` 是两半拼接）。`on_answer` 永远不等它们。

| 配置 | 默认 | 说明 |
|---|---|---|
| `ORCH_STATE_HEAD` | `0` | 总开关；0 = 与今天逐字节一致的纯文本 E0 |
| `ORCH_STATE_URL` | `http://127.0.0.1:22520` | 跨机跑编排时填 `http://192.168.89.106:22520` |
| `ORCH_STATE_INTERVAL_S` | `1.0` | **Jev 独立节拍**（秒）；`0` = 关，退回跟随文本触发 |
| `ORCH_STATE_STAGE` | `full` | 每拍请求的 stage；`full` 才含 `env.scene` |
| `ORCH_STATE_TIMEOUT_S` | `0.8` | 超时丢弃本轮 state（文本那条不受影响） |
| `ORCH_STATE_N_FRAMES` | 空 | 送几帧；未设/空 = **跟 fps 自动**（`int(fps)+1`，铺满 1s 时间轴：1fps→2 帧、2fps→3 帧）；显式给值才锁死 |
| `ORCH_STATE_FPS` | `2.0` | 帧距的倒数，随请求发给 state head（Flide 按 1/fps 打时间戳）；帧历史供帧间隔 = 1000/fps，1.0 = 回滚旧 1fps 行为 |
| `ORCH_STATE_FEED_DEBUG` | `0` | `1` = state 供帧**调试日志**：每次供帧节拍轮到打一行（会话时刻 / 距上次 Δ / 帧历史长度），`_state_loop`"无新帧跳过这一拍"也打一行；排查节拍/供帧问题用，默认零开销 |
| `ORCH_STATE_MAX_PX` | `640` | 发前缩图长边（延迟/显存旋钮） |
| `ORCH_STATE_CONF_IN_TEXT` | `1` | 渲染成 `label(0.82)` |
| `ORCH_STATE_SLOTS` | 空 | **槽位白名单**：空/`all`/`*` = 问全套（14 题）。非空只作**回滚**用 |
| `ORCH_TEXT_DESC_ONLY` | `1` | Omni 只出两行描述（要求 state head 开且白名单为空） |
| `ORCH_OMNI_DESC_ONLY_MAX_NEW_TOKENS` | `32` | 两行的硬截断 |
| `ORCH_OMNI_DELTA_INTERVAL_S` | `1.0` | 文本定时触发间隔（OCR/视觉描述轮） |
| `ORCH_OMNI_DELTA_ALWAYS` | `1` | 默认定时触发不看语音活动；`0` = 仅在静默时补 |

`ORCH_TEXT_DESC_ONLY=1` 与 `ORCH_STATE_SLOTS` 非空**互斥**：文本已经不答枚举，
白名单留着会出现"E2 没问、文本也没答"的空洞 —— 代码里有护栏（告警 + 按全量问）。

**`ACTION` 语义**：动作是一个 10 选 1 的 `act.type`（8 类 + `other`
+ `none`），一拍最多 1 条事件；`none` ⇒ `events=[]`（人在、确实没动作），人不在
画面 ⇒ `null`。`person_visible` 在编排侧做**两拍滞回**，1Hz 采样不会让 8 键
来回跳。

服务端启动、接口与 GPU0 共卡约束见根目录
[README 的 OneJev 章节](../README.md#三onejev-状态模型state-head可选)；scheduled
请求连续失败 5 次后客户端熔断 30s（期间行为 = `ORCH_STATE_HEAD=0`），半开自动恢复。
离线契约测试：`python -m orchestrator.tests.test_state_merge`。

人脸服务地址按启动脚本区分：机器人 `106:8775`、大屏 `106:8768`、AGV `106:8773`，
由 `ORCH_FACE_SERVICE_URL` 指定（缺省值见各脚本）；按会话隔离。
`ORCH_FACE_SERVICE_URL=` **显式置空**才会回到本地 provider；本地 `.so`
持有进程级状态，仅适合单会话，并需配置 `ORCH_FACE_DB/ORCH_FACE_MODELS`。

脚本同时保留算法 AEC 的设备延迟、音视频转储、HTTPS 证书和运行参数诊断；
`ORCH_SSL_CERT/ORCH_SSL_KEY` 成对覆盖证书。未找到证书时会告警并以 HTTP 启动。

```bash
tail -20 /data/megastore/Projects/DuJing/code/omni-llm-server/orch-robot-8106.log
tail -20 /data/megastore/Projects/DuJing/code/omni-llm-server/orch106-8100.log
# 启动横幅列出 Agent gRPC、人脸、解释器、转储、描述与证书配置
# 期望：能力: aec=True asr=True omni=True tts=True face=True downstream=omni
#       HTTPS 已启用：https://0.0.0.0:8100
```

### 开发/调试：直接起

以下命令分别在对应仓库根目录执行，使用各项目同名 Conda 环境。
先在 `openai-agent-demo` 配好模型凭据，再在独立终端启动 Agent gRPC 服务：

```powershell
# 终端一：openai-agent-demo 仓库根目录
conda activate openai-agent-demo
python app.py
```

编排服务启动时自动读取本仓库根目录的 `.env`，终端中已设置的环境变量优先。
`.env.example` 已提供本地 Agent + 远端感知/TTS 的完整配置；现有 `.env` 请合并
其中的 `ORCH_*` 配置。关键项如下，按实际部署修改地址：

| 配置 | 本地联调示例 |
|---|---|
| `ORCH_AGENT_GRPC` | `127.0.0.1:50051`（本地 Agent gRPC） |
| `ORCH_OMNI_URL` | `wss://192.168.89.106:8006/v1/realtime?mode=video` |
| `ORCH_OMNI_DESCRIBE` | `1`（Omni 生成视觉描述） |
| `ORCH_OMNI_VISION` | `1`；`0` = 一个视频帧都不发给 Omni（音频照旧） |
| `ORCH_ENABLE_FACE` | `1` |
| `ORCH_FACE_SERVICE_URL` | `http://192.168.89.105:8767` |
| `ORCH_ASR_URL` | `ws://192.168.88.101:31366` |
| `ORCH_ASR_PERCEPTION` | `1`；`0` = 只出基础 5 键，服务端不跑感知推理 |
| `ORCH_TTS_HOST / ORCH_TTS_PORT` | `192.168.88.253 / 31058` |
| `ORCH_AEC_MODE` | `browser`（浏览器原生 AEC） |

IC 从初始状态放行语音 ANSWER 需要人脸在场；没有人脸状态时可能一直 HOLD，
即使 ASR 已识别出文本、视觉描述也已发送给 Agent。启动时应看到
“人脸预检通过（远端）”、能力清单 `face=True` 以及本地 Agent 地址。

```powershell
# 终端二：omni-llm-server 仓库根目录
conda activate omni-llm-server
# 已有 .env 时保留，先按上表检查配置。
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
python -m pip install -r orchestrator/requirements.txt
python -m orchestrator.main --host 0.0.0.0 --port 8100
```

Bash 下在同一仓库根目录执行：

```bash
conda activate omni-llm-server
[ -f .env ] || cp .env.example .env
python -m pip install -r orchestrator/requirements.txt
python -m orchestrator.main --host 0.0.0.0 --port 8100
```

本机浏览器打开 **http://localhost:8100/**（或 `http://127.0.0.1:8100/`），允许
摄像头和麦克风权限后开始会话。`0.0.0.0` 仅用于服务监听，不用作浏览器访问地址。
从另一台设备访问时，成对传入 `--ssl-cert certs/cert.pem --ssl-key certs/key.pem`
启用 HTTPS，并使用证书包含的服务器地址访问。

修改 `.env` 后重启编排服务，再重新开始网页会话。若终端保留了旧的 `ORCH_*`
环境变量，需先修改或移除它们；生产启动脚本提前 `export` 的值同样高于 `.env`。
脚本自身的 `ORCH_PY/ORCH_PORT/ORCH_SSL_CERT/ORCH_SSL_KEY` 仍需在调用脚本时设置。

### 参数

| 参数 | 说明 |
|---|---|
| `--host` / `--port` | 监听地址/端口（默认 `0.0.0.0:8100`） |
| `--downstream-mode` | 桩模式：`asr` / `omni`（默认）/ `echo` / `none` |
| `--ssl-cert` / `--ssl-key` | 启用 HTTPS（**成对给**）。见下面「为什么必须 HTTPS」 |
| `--no-aec` / `--no-asr` / `--no-omni` / `--no-tts` | 分开关闭各组件（便于定位问题） |
| `--mock-tts` | 用本地正弦代替 TTS 服务（离线验证链路） |

### 后台排障日志

默认 `INFO` 已记录播放状态边沿、TTS 暂停/续播/取消、IC 的
`YIELD/END` 决策快照和 ASR final。需要查看每条播放回执及 ASR partial 时，
必须以 `DEBUG` **重启服务**。

直接运行 Python 时用 `--log-level debug`（此路径不会直接读取
`ORCH_LOG_LEVEL`）：

```bash
python -u -m orchestrator.main --host 0.0.0.0 --port 8100 \
  --log-level debug 2>&1 | tee /tmp/orchestrator-debug.log
```

使用启动脚本时，脚本会把 `ORCH_LOG_LEVEL` 传给上述参数，并将输出写入日志
文件。以 AGV gate 为例：

```bash
ORCH_LOG_LEVEL=debug \
ORCH_LOG_FILE=/tmp/orch-agv-gate-debug.log \
  bash orchestrator/run_orch_agv_gate.sh

tail -f /tmp/orch-agv-gate-debug.log
```

不指定 `ORCH_LOG_FILE` 时，大屏脚本默认写
`orch106-$PORT.log`，AGV/AGV gate 默认写 `orch106-agv-$PORT.log`。
排查时先按 session id 缩小范围，再看固定前缀：

```bash
rg 'SESSION_ID' /tmp/orch-agv-gate-debug.log
rg '\[(PLAYBACK_EDGE|TTS_CONTROL|IC_DECISION|ASR_FINAL|PLAYBACK_RECEIPT|ASR_PARTIAL)\]' \
  /tmp/orch-agv-gate-debug.log
```

`PLAYBACK_RECEIPT` 与 `ASR_PARTIAL` 仅在 DEBUG 出现；其余四类为常开 INFO。
发生提前停播时，按 `ASR_FINAL/ASR_PARTIAL → IC_DECISION → TTS_CONTROL →
PLAYBACK_EDGE` 的顺序对照同一 session。日志只记录结构化状态，不记录音视频
或 base64；transcript 会转义为单行并截断到 200 字符。

### ⚠️ 为什么必须 HTTPS

浏览器只在**安全上下文**（`https://` 或 `localhost`）里给 `getUserMedia`
（麦克风/摄像头）。用 `http://<局域网IP>:8100` 打开时 `navigator.mediaDevices`
**直接是 undefined** —— 页面看着正常，就是采不到任何音视频。

自签证书（`certs/cert.pem`）的 **SAN 里必须包含你实际访问用的地址**，
否则浏览器不认（**Edge/Chrome 只看 SAN，完全忽略 CN**）：

```
X509v3 Subject Alternative Name:
    IP Address:192.168.89.106, IP Address:127.0.0.1, DNS:localhost, DNS:ubuntu
```

换机器/换 IP 就要重新签（`openssl req -x509 -config ...`，`v3_req` 里带
`subjectAltName`），或者直接用 `mkcert`。首次访问浏览器会拦一次，
点「继续访问」即可。

**Tailscale**：它是以明文回源 `http://127.0.0.1:8100` 的，8100 改 HTTPS
之后要同步改回源，否则那条路会断：

```bash
sudo tailscale serve --bg --https=443 https+insecure://localhost:8100
```

### 环境变量

所有外部服务地址走配置，见 `orchestrator/config.py`：

```bash
export ORCH_AEC_URL="ws://192.168.88.253:30255/ws/asr_frontend"
export ORCH_ASR_URL="ws://192.168.88.101:31366"
export ORCH_TTS_HOST="192.168.88.253"
export ORCH_TTS_PORT="31058"
export ORCH_OMNI_URL="wss://127.0.0.1:8006/v1/realtime?mode=video"
export ORCH_DOWNSTREAM_MODE="omni"
```

### 人脸（默认关，需显式开启）

实现**全部沿用** G1 仓库的官方 Python 包 `board-face-and-cloud-infer/G1/g1face`
（ctypes 绑定、每帧 state 组装、身份识别都在那边）。我们只做一层翻译
（[`face/g1face_provider.py`](face/g1face_provider.py)），**不自己绑 ctypes、
不自己写识别封装** —— 早先抄的那份已经落后上游了。

```bash
export ORCH_ENABLE_FACE=1
# 主旋钮：G1 仓库根。不设则自动探测「与本仓库同级的 board-face-and-cloud-infer/G1」
export ORCH_G1_ROOT="$CODE/board-face-and-cloud-infer/G1"
# 下面三个一般不用设（默认都从 ORCH_G1_ROOT 推导）
export ORCH_FACE_SO="$ORCH_G1_ROOT/lib/x86_64/libsdk_stream.so"   # 按架构分目录
export ORCH_FACE_MODELS="$ORCH_G1_ROOT/models"
export ORCH_FACE_DB="$ORCH_G1_ROOT/models/face_db.npz"

# 唤醒判据：track 连续在场多少毫秒算唤醒（默认 2000）
# ⚠️ 必须与 IC 的 passerby 阈值同值，否则「我们唤醒、IC 判路人」错位
export ORCH_FACE_WAKE_DWELL_MS=2000
export ORCH_FACE_IDENTIFY=1        # =0 只做检测/唇动/唤醒
export ORCH_FACE_NO_ENROLL=1       # 默认关在线注册；开 = 陌生人写进内存库
export G1_FACE_DEBUG=0             # 代码已兜底，显式设置仍生效
```

⚠️ **`ORCH_G1_ROOT` 与 `ORCH_FACE_MODELS` 是两个不同的根，不能合并**：
检测模型（blazeface 等）由 C 侧按 `g1_face_create(model_dir)` 的入参解析，
而身份模型 `models/buffalo_l/` 按 `g1_root` 解析。

⚠️ **`person_id` 只能当参考值**：g1face 从名字正则解析 `person_N`，而线上人脸库
存的是真名 → 解析全失败 → 所有人都落到同一个兜底值。**UI 认人请用 `uid`**。

⚠️ 换机器/换架构要**在目标机器上重编** `.so`（`cd G1 && bash build.sh`）：
开发机编的只能给开发机用，架构不对加载时会直接抛（读 ELF 头判断）。
libsdk_stream.so 的 ABI 版本与 g1face 不符时也会在加载时抛错，不会静默跑出
「state 只出一次」这种怪现象。

### 音视频转储（排障必备）

```bash
export ORCH_DUMP_AUDIO="$CODE/orchdump/s"
```

设了就会在**会话结束时**把输入落盘（不设 = 零开销）。成功收尾后默认保留三件：

| 文件 | 内容 |
|---|---|
| `s-<sid>-raw.mkv` | 原始视频（`-c:v copy`，逐字节等于算法看到的帧）+ 原始音轨（优先 8 声道输入，无 8ch 时退回 AEC 后单声道 / mic）；可直接作为 `orchestrator_replay.py --video` 输入 |
| `s-<sid>-raw8.flac` | 与 mkv 音轨同一份 8 声道原始输入（16k，ch2-5=mic，ch6-7=farend），便于抽通道/量电平（`ORCH_KEEP_RAW8=0` 关闭） |
| `s-<sid>-aec.wav` | AEC 之后的单声道（**ASR/Omni 实际输入**），排查“ASR 听到了什么”播这条（`ORCH_KEEP_AEC=0` 关闭） |

中间文件 `-mic.wav` / `-raw.tsv` / `-raw.mjpeg` 在 mux 成功后自动删除；
`-face.mjpeg` / `-omni.mjpeg` / `-omni.tsv` 默认不写（`ORCH_KEEP_WAV=1`、
`ORCH_KEEP_RAW_MJPEG=1`、`ORCH_KEEP_FACE_MJPEG=1` 可按需保留）。浏览器麦/未送
`pcm8_base64` 的会话没有 8ch，mkv 音轨自动退回 AEC 后单声道（`ORCH_DUMP_MUX_AUDIO`
可显式选 `auto/raw8/aec/mic`）。

`<sid>` 就是网页状态栏显示的**会话 id** —— 网页上看到哪个，就去
`orchdump/` 里找哪个。

⚠️ **会话进行中不会有最终文件**，是 `close()` 时才写（视频转储本身边收边写中间文件）。

---

## 决策链路：InteractionCore + Agent（默认开）

每路会话持有独立的 IC `Engine` 和 Agent 双向 RPC。IC 的同步 AgentSink /
ExpressionSink 只交付事件，宿主负责网络、TTS 和暂停/续播/停播。

```text
ASR / 人脸 / 唇动 / 视觉 / 播放态
       │ 本地 apply_* / tick
       ▼
每会话 InteractionCore Engine
       │ 两个 Sink → 宿主队列
       ▼
orchestrator ── AgentAction ──► AgentService/Interact
       ▲                          │
       └────── AgentEvent ────────┘
       │
       └── ActionExecutor → TTS → 浏览器 → 真实播放回执
```

AgentState 只投影到本会话 IC；FEEDBACK 在终结后整段播报，ANSWER 逐片进入 TTS。
`done/IDLE` 是生成完成信号，`apply_playback_active` 由真实播放回执更新。
每条消息携带 `session_id/ci/epoch`，宿主拒绝其他会话和旧轮次事件。动作语义、
错误恢复及协议字段见 [Agent 接入指南](docs/agent-integration.md)。

### 配置与依赖

```bash
export ORCH_INTERACTION=1
export ORCH_AGENT_GRPC="127.0.0.1:50051"
python -m pip install -r orchestrator/requirements.txt
```

IC 源码由 `vendor/interactioncore` 的 gitlink 固定，通过 `orchestrator/_vendor.py`
把源码目录加入 `sys.path`（不需要 `pip install -e`，旧的 editable 安装若存在需先卸载）；
Agent 协议生成代码随 `agent_protocol/` 分发。gRPC/protobuf 运行库与生成工具
版本由 `orchestrator/requirements.txt` 固定，TTS proto 仍在 `protos/`。

IC 导入/构造失败时，宿主会告警并退回 OmniLLM 回复；描述模式下这一退路可能没有回复，
因此必须查看日志并修复依赖。Agent 断流会停止本轮输出，不重放旧动作；
之后新的真实 ANSWER 可建立新 RPC。主动关闭 IC 使用 `ORCH_INTERACTION=0`，
同时关闭 `ORCH_OMNI_DESCRIBE`，以启用 OmniLLM 直接对话。

每个真实 ANSWER 建新 ci 并递增 epoch；INSERT/YIELD 复用当前轮标识。
YIELD 立即使宿主已排队旧文本失效，保留 Agent 上下文；END 清上下文且保留 RPC。
视觉快照通过空 transcript 的 ANSWER/vlm 更新，活动轮期间复用标识；END 后视觉更新
提高 epoch。断流后当前客户端终止、清本地活动轮，不重放旧动作；下一真实 ANSWER 或新宿主会话创建新 RPC。
协议源与生成命令见 [agent_protocol/README.md](../agent_protocol/README.md)。

### 感知状态与打断探针

ASR 的语种、情绪、事件、SNR、噪声和重叠字段经能力检查后写入 `apply_asr`，
VLM 八键快照写入 `apply_vision`。缺失值不覆盖 IC 原状态，解析失败的视觉快照也不写入。

P05 的 barge 状态机使用 `DecisionProbe` 获取打断判据。宿主默认构造探针，
`DECISION_BASE_URL` 未设时使用 IC 包默认 `http://192.168.89.101:8094`。
`ORCH_IC_DECISION_PROBE=0` 仅供排障，关闭后缺少探针判据。

### VLM 描述随 ASR 进入 Agent

`ORCH_OMNI_DESCRIBE=1` 时，OmniLLM 用作描述器。IC 首次切入 GREET 触发
起点 full 描述；后续每轮输出完整八键快照，ASR 断句点触发，默认 1s 定时触发
（`ORCH_OMNI_DELTA_INTERVAL_S`，`ORCH_OMNI_DELTA_ALWAYS=1` 不限制语音活动）。
描述异步生成，不阻塞当前 ASR 话轮；无新鲜视频帧时不触发，避免旧画面被模型编造续写。

`AgentAction.transcript` 始终为 ASR 字符串，视觉通过独立的 `vlm` 字段发送。
视觉快照对应空 transcript 的 ANSWER，仅更新上下文。

---

## HTTP 接口

| 路径 | 用途 |
|---|---|
| `GET /` | 验证页（`static/orchestrator-test.html`） |
| `GET /healthz` | 健康检查 + 活跃会话数 |
| `GET /stats` | 各活跃会话的原始统计 |
| `GET /metrics` | 全局指标 + 最近会话快照（可接 Prometheus） |
| `POST /v1/speak` | 手工工具：整段播报 |
| `POST /v1/speak/stream` | 手工工具：流式播报 |
| `POST /v1/stop` | 硬打断：立刻停播并丢弃当前那轮 |
| `POST /v1/tts/pause` | **软打断**：音量**淡出**（默认 1s）后再暂停，保留音频与精确已播位置 |
| `POST /v1/tts/resume` | **软打断**：从暂停点接着播，音量**淡入**（默认 300ms） |
| `WS /v1/orchestrator` | 会话主通道 |

### 软打断：`/v1/tts/pause` + `/v1/tts/resume`

宿主执行器支持的两步式打断，也可由手工工具调用。IC 通过本地 Sink 交付表达事件，
不再自行 POST HTTP。语义与 `/v1/stop` 的区别只有一条：

| | `/v1/stop`（硬打断） | `pause` → `resume`（软打断） |
|---|---|---|
| 当前那轮 | 丢掉，不再播 | **封存**，之后从暂停点接着播 |
| 参考轨 | 从缓冲里清掉未播部分 | 只留**已播**部分（等 `resumed` 后重新落位） |
| 用途 | 用户真的抢话 | 先判"可能是误打断"，1s 后再定 |

表达层事件的典型时序：

```text
IC ExpressionSink pause → 宿主执行暂停
  ├─ stop → 宿主硬停，丢弃封存
  └─ speak(prompt=true) → 宿主播提示语 → resume → 续播封存
```

具体何时交付事件由固定版本 IC 的策略决定。手工 HTTP 工具可调用同名操作。

**渐进式音量（不"啪一下断掉"）**：`pause` 默认不立刻静音，而是让浏览器在
`fade_ms`（默认 1000，环境变量 `ORCH_TTS_PAUSE_FADE_MS`）里把音量线性降到 0，
听感是"声音慢慢退出去"；淡出**走完**才真正停稳，所以 `paused` 回执会比请求晚
约 `fade_ms`（服务端的等待上限是 `fade_ms + 300ms`）。淡出期间播放**没停**，
服务端照常推流 —— 那些块是真播了（只是越来越轻），参考轨保留它们，续播位置
也更靠后、更贴近用户实际听到的地方。`resume` 对应淡入（默认 300ms，
`ORCH_TTS_RESUME_FADE_MS`），从 0 渐强接回来。

- 请求体可带 `"fade_ms": 0..5000` 覆盖默认值；`0` = 老行为（立刻停稳 / 立刻回原音量）。
- 淡出期间若来了 `/v1/stop`（IC 判成真抢话），执行器会放弃封存 —— 不会把已经
  不要的那一轮挂起来等续播。
- `pause` / `resume` 在服务端**串行化**（IC 的宽限期和淡出都是 1s，两条指令
  很可能前后脚到）；先到者做完，后者再接上。

要点：

- `prompt: true` 的 `Speak` **不会**冲掉封存内容；普通 `Speak` 会（视作被取代）。
- `resume` 会先等当前那句（提示语）**播完**再续播（最多等 6s），不会把它掐掉同行。
- 暂停期间 TTS 侧仍在合成 —— 服务端只是**不再从队列里取**，所以续播的第一声
  几乎无延迟；代价是暂停期间已合成的音频占内存（一条回复几 MB 量级）。
- 会话关闭时封存的流会被显式丢弃（`drop_parked`），不会泄漏消费任务。
- 前端必须认 `tts.pause` / `tts.resume` 两条消息（`static/orchestrator-test.html`
  已实现）。老页面会忽略它们 → 表现为「暂停没生效，声音继续」。

---

## 客户端怎么用

有两种：**网页**（真人对着麦克风说话）和**离线回放**（喂预录音视频，
可重复、可断言）。排查问题建议两个都用 —— 网页复现、回放复验。

### ① 网页（`static/orchestrator-test.html`）

浏览器打开 `https://<host>:8100/`（**必须 https**，见上面「为什么必须 HTTPS」），
授权麦克风和摄像头，点「开始会话」。

页面上的东西：

| 区域 | 看什么 |
|---|---|
| ASR 字幕 | 流式转写 + 五个状态量 `[说/抢/信/完]` |
| 播报记录 | TTS 文本，**边生成边显示**（流式合成） |
| 音频面板 | `AudioContext` 状态、**TTS 播放中/剩余 Ns**、设备输出延迟 |
| 计数器 | `TTS 帧 / 已调度 / 峰值` —— 判断"有没有声音" |
| 会话 id | **和 `orchdump/` 的文件名对应**，排障时记下它 |

几个开关：

- **回声消除**：默认**浏览器原生 AEC**（开箱可用）。要试算法服务 AEC
  需选它 + **外放 + 离线实测 D**，否则回声消不掉（占位值 D=250 实测
  抑制只有 0.3dB，等于不工作）
- **没有摄像头也能用**：自动降级为纯音频（页面会明确提示），
  OmniLLM 照常对话，只是人脸检测/唇动不可用

### ② 离线回放（`orchestrator_replay.py`）

用 Python 扮演浏览器，把预录音视频按**真实实时节奏**喂给编排服务，
并处理回来的 TTS / ASR / 人脸状态。适合回归验证与复现。

```bash
# 最简：位置参数，按扩展名自动判断音频/视频
python orchestrator_replay.py assets/ref_audio/ref_minicpm_signature.wav \
    --host 192.168.89.106

# 视频（自动抽帧：人脸 320×240 @24fps、Omni 1280×720 @2fps）
python orchestrator_replay.py assets/video/turnbased/121.mp4 --host 192.168.89.106
```

（`assets/video/` 下还有几段更长的，如 `test.mp4` 约 7 分钟 —— 适合跑
「长时间多轮对话」这类场景。）

**默认全开**：播放输入音频、播放 TTS、开窗显示、verbose。通常不用加参数。

| 想要 | 加什么 |
|---|---|
| 静音 | `--mute` |
| 不开窗 | `--no-show` |
| 只播 TTS / 只播输入音频 | `--no-play-audio` / `--no-play-tts` |
| 连老式明文服务 | `--ws`（默认 `wss://`，且**不校验自签证书**） |
| 存服务端回来的 TTS | `--save-tts /tmp/tts` |
| 存带叠加层的视频 | `--save-video out.mp4` |
| 模拟插话 | `--bargein-at 5,12`（在第 5、12 秒打断） |
| 换个播放设备 | `--audio-device <名字或编号>` |
| 安静输出 | `--no-verbose` |
| 指定 Agent gRPC 地址 | `--agent-grpc host:50051` |
| 关掉 IC（走 OmniLLM） | `--no-ic` |
| IC 事件落 JSONL | `--ic-events-out events.jsonl` |

⚠️ **`--replay-speed` 不要乱调**：服务端按实时流设计，加速会让 AEC/ASR
表现失真。默认 1.0 是**慢放**（音频按 100ms/块真实节奏发）。

⚠️ **本工具不模拟声学回声** —— mic 通道就是文件里的干净音频，TTS 播报
不会被"回采"进输入通道。所以它测不了 AEC 的消除效果（要测回声闭环用
`tests/test_duplex_sim.py`，它会合成 `mic = 干净人声 + gain × 喇叭[t−D]`）。

跑完会打印汇总：TTS 段数与总时长、ASR 部分/最终结果、最终配置、墙钟。

---

## WS 协议

### 客户端 → 服务端

```json
{"type":"session.start","identity":{...},"seeded_delay_samples":0,
 "caps":["playback_anchor"]}                          // ← 能力位，缺了会退回预测落位
{"type":"audio","audio_base64":"...","t_ms":0,
 "ctx_time":812.4,"epoch":12345}                      // float32 16kHz + 本块首采样的 ctx 时刻
{"type":"video_face","frame_base64":"...","t_ms":0}   // 25fps 小图
{"type":"video_omni","frame_base64":"...","t_ms":0}   // 大图（replay 缺省 2fps）
{"type":"playback","response_id":"r1","phase":"armed","start_ctx":812.6}      // 承诺起播时刻
{"type":"playback","response_id":"r1","phase":"started","start_ctx":812.6}    // 实际排程时刻
{"type":"playback","response_id":"r1","phase":"ended"}
{"type":"playback","response_id":"r1","phase":"cancelled",
 "sample_offset":48000,"stop_ctx":815.9}              // 实测播出量 + 实际停下时刻
{"type":"session.stop"}
```

`ctx_time` / `epoch` / `start_ctx` / `stop_ctx` 都是**浏览器 AudioContext
时钟**上的量，服务端只经 `SampleClock.ctx_to_sample()` 换算后使用，
**绝不直接当会话采样位置**（早期那么做过，写入位置变成大负数、参考轨
读出来全是 0）。`epoch` 是 context 代号：换了 context 后 `currentTime`
归零，异 epoch 的锚点会被全部作废。

**音频在线保持 float32**（与采集层一致）：云端 AEC 与 OmniLLM 都要
float32，只有 ASR 要 int16 —— 服务端转一次优于浏览器转了再转回来。
带宽：100ms float32 16k 单声道 = 6.4KB → base64 8.5KB × 10/s = **85KB/s**。

### 服务端 → 客户端

```json
{"type":"session.ready","session_id":"...","sample_rate":16000,"lead_ms":200}
{"type":"tts.start","response_id":"r1","text":"...","sample_rate":24000,"lead_ms":200}
{"type":"tts.audio","response_id":"r1","seq":0,"audio_base64":"..."}  // int16 PCM 24k
{"type":"tts.end","response_id":"r1"}
{"type":"tts.cancel","response_id":"r1","reason":"bargein"}
{"type":"asr","phase":"partial|final","text":"...","t_ms":0,"state":{...}}
{"type":"face.state","tracks":[...],"identity":{...}}
{"type":"error","code":"...","message":"..."}
```

**`asr` 消息的 `state`** 是五个状态量的快照，分**两类**（清空时机不同）：

| 类别 | 字段 | 一轮结束后 |
|---|---|---|
| **本轮内** | `说` `user_speaking_confidence`、`抢` `barge_in_confidence` | **立即** `NONE` |
| **本轮结论** | `完` `turn_complete_confidence`、`信` `asr_confidence`、`text` `transcript` | **保留 1s** 供 UI 读 |

取值域统一 `HIGH`/`MEDIUM`/`LOW`/`NONE`。
⚠️ **完整取值表见 [`docs/asr-state.md`](docs/asr-state.md)**（权威）——
这里不重复贴，避免两处漂移。

### ⚠️⚠️ 参考轨的播出时刻必须由浏览器**承诺**（本轮修复的核心）

这是「第一句能消回声、后面就失效」的根因，也是本模块最重要的一条契约。

AEC 的参考信号必须与**实际播出**的时刻对齐到毫秒级。曾经的做法是服务端
**预测**：「送完音频时的 `clock.now()` + 播放提前量」。这个预测有两层误差：

  ① `clock.now()` 由浏览器送来的 100ms mic 块推进，**比真实时刻慢
     0~100ms 且逐块抖动**（浏览器主线程同时在跑 25fps 抓帧）；
  ② 浏览器是收到 `tts.audio` 之后 `ctx.currentTime + 提前量` 才起播，
     中间还隔着网络往返与浏览器处理耗时。

**关键在于这个误差不是常量，而是逐句变化的** —— `test_duplex_sim.py`
实测：同一次会话里，第二句播报的预测误差比第一句**大出 888ms**。而
AEC 的容忍窗只有 ±5ms，固定常量 D 只能吸收"恒定的偏差"，吸收不了"变化的
偏差"，于是会话刚开场时碰巧对上、之后就一路散掉。

**现在的做法**：让浏览器**承诺**播出时刻，而不是让服务端猜。

```
① 服务端发 tts.start（含 lead_ms）
② 浏览器：at = ctx.currentTime + lead      ← 承诺，此时音频还没到
   立刻回 playback{phase:'armed', start_ctx: at}
③ 服务端：T_play = clock.ctx_to_sample(at) ← 精确换算，然后才 place() 参考轨
④ 浏览器按 at 排程播放
⑤ 浏览器回 playback{phase:'started', start_ctx: 实际排程时刻}
   服务端只比对偏差并告警，**不据此修正参考轨**
```

②的往返**完全藏在 TTS 合成的 508ms 首帧延迟里**（`tts.start` 在合成之前
发出），零额外延迟。③的换算靠每个 mic 块自带的 `ctx_time` 拟合出
「浏览器时钟 ↔ 会话采样」的仿射映射 —— 两个时钟域数的是同一路 16kHz 流，
所以这条映射是**精确**的（实测残差 < 0.1ms）。

**副产品**：网络往返、浏览器主线程抖动、mic 在途积压**全部从 D 里剔除**，
D 退化成「扬声器→麦克风的物理延迟 + 设备音频 I/O 缓冲」—— 每台设备一个
**固定常量**，离线测一次即可（见下文）。

#### 为什么是「承诺」而不是「事后上报 + 修正」

事后修正需要在参考轨上提供 `realign()`：重采样器是有状态的、不能重放，
得额外保留每句的 x16、记下 truncate 的切口、理清 realign×truncate×resize
的交互 —— 那是本仓库 bug 历史最重的文件。而且修正到达之前，AEC 拿到的是
**位置错的参考**，它会主动误适配（比不给参考更糟）。用承诺协议把这类状态
直接设计掉。

#### `started` 只告警、不修正

`started` 带回真实排程时刻，服务端算出偏差，超过 5ms 就 `logger.warning`
并在 `session.stats.anchor_delta_ms` 里露出。**不据此重写参考轨**：几毫秒
的对齐误差损失几个 dB 抑制，而"截断重写"一旦时机错位就是整段回声漏进
ASR（正是我们要修的故障）。

#### 降级路径必须可见

客户端没声明 `playback_anchor` 能力位（旧前端）或承诺超时（500ms）时，
服务端退回预测落位，并把 `anchor_source` 标成 `"predicted"`。页面上的
「落位锚点」会显著地显示成红色 —— **它不是个可以忽略的细节**，看到
"服务端预测"就意味着回声对齐已经不可信了。

回归护栏：`tests/test_duplex_sim.py`（`--anchor armed` vs `--anchor legacy`
的对照）、`tests/test_bargein_ref.py`、`tests/test_clock.py`。

#### ⚠️⚠️ 但 `ended` **绝不能**截断参考轨（真机头号故障）

这是真机上「算法 AEC 完全没起作用」的**根本原因**，务必不要退回：

`truncate(rid, from_sample=clock.now())` 的语义是「从**当前会话时刻**
往后清空」，它假定音频已经播到那儿了。而：

  · TTS 是**整段一次性**送达并整段落位的（`executor._speak_inner`）
  · `tts.end` 到达浏览器时，浏览器**才刚开始播**（还有 200ms 提前量）

于是"当前位置"远在整段音频之前 → **整段参考被清掉，只剩到达那一瞬间的
一小截**。真机实测（会话 `s-6d21f3ab5f3c`）：TTS 报 5.85s、ref 写入区间
也正好 5.85s，但实际非零只有 **0.6s**（日志 `非零 6/152 = 4%`）——参考
只剩 10%，AEC 等于没有 farend。用户听到的现象是"ref 里只剩开头几个字、
还被拉得很长"。

**只有 `cancelled` 才截断**。播放是排好程的（WebAudio 按 `nextAt` 连续
排），`ended` 只表示"音频已全部交给播放器"，**不代表已经播完**；没用上
的部分由后续播报覆盖或被环形缓冲淘汰，不需要主动清。
回归护栏：`tests/test_ref_truncate_bug.py`。

修复前后对比（真机）：

| 指标 | 修复前 | 修复后 |
|---|---|---|
| farend 非零占比 | 4% | **43%** |
| ref 写入区间 | 5.85s | **23.6s** |
| ERLE | 8.3 dB | **31.6 dB** |

#### ⚠️ 打断（barge-in）必须由服务端主动做，且要掐掉已排程的音频

现象：上一句还没播完就插话，**新回复的回声完全消不掉**、被 ASR 整段识别。

四个缺陷叠加：

  ① 前端 `PcmPlayer.stop()` 是**空操作**（gain 设 0 又立刻设回 1），而
     WebAudio 里 `node.start()` 排程过的 buffer **无法取消** → 旧句照播；
  ② 前端 `beginResponse` 里 `nextAt = max(nextAt, now+0.2)`，而 `nextAt`
     还停在**旧句末尾** → 新句被排到旧句之后；
  ③ 服务端把新句落位在"当前时刻 + 提前量"，与②的实际排程不符；
  ④ 新句开始时**没人打断旧句** —— `_current_response_id` 被直接覆盖，
     旧句的落位留在轨上。

→ mic 里的回声来自**旧句**，farend 写的是**新句**，两者无关，AEC 失效。

修法：

  · 前端 `stop()`：登记每个已排程的 `AudioBufferSourceNode`，逐个
    `stop(0)` 掐断（这是 WebAudio 里唯一能取消已 start 源的办法），
    并复位 `nextAt` 让下一句从零重排
  · 服务端 `_speak_inner` 开新句前调 `_interrupt_current()`（同步、原子）
  · **截断点 =「已经播到哪」的偏小估计 + 300ms 余量**：
      - 还没起播 → 从 `started` 起清 → 整句清干净
      - 已播到中途 → 保留 `[started, cut)`
      - ⚠️ **偏差方向不能搞反**：`resize`（前端回执到达后的精确校正）
        **只能缩短**参考轨。所以临时截断必须**少清** —— 留多了由
        `resize` 精确剪掉，**留少了永远补不回来**，那就是"有回声、没
        farend"，AEC 直接失效。
      - 估计用 `clock.ctx_now_estimate()`（按锚点算浏览器此刻的播出位置），
        不是 `clock.now()` —— 后者是"已 ingest 的采样数"，系统性落后
        100~300ms。实测：用 `clock.now()` 时打断后的参考轨比实际播出量
        **少 6421 采样（401ms）**，那段回声完全没有参考。
  · `RefTrack.truncate` 按 chunk 求交集，**只清本 response 自己的区间** ——
    早先无差别清 `[from, 末尾)` 会误伤期间落位的其它 response

回归护栏：`tests/test_bargein_ref.py`。

### 声学延迟 D（仅服务端算法 AEC 的旧路径需要）

默认链路不需要测 D：生产 `.env` 为 `ORCH_AEC_MODE=browser`（浏览器原生 AEC）；客户端带 `ref_base64` 回采通道时服务端按 D=0 逐采样对齐。只有 `ORCH_AEC_MODE=service` 且客户端不带 ref、走服务端 TTS 参考轨 `RefTrack` 时，才需按设备离线实测 `ORCH_AEC_DEFAULT_DELAY_MS`（容忍窗约 ±5ms，默认 250ms 不生效；`RefTrack.place()` 已归一化 farend 量纲）。工具保留在 `orchestrator/tests/measure_delay.py`（`--raw8 <dump>-raw8.flac`）和 `orchestrator/tools/delay_estimate.py`。

---

## 下游接口

`orchestrator/downstream/interface.py` 定义了事件与动作契约。IC 只运行本地算法；
`InteractionDownstream` 作为宿主适配层持有 Agent 连接，并将表达动作交给执行器。

```python
class Downstream(Protocol):
    def describe(self) -> dict: ...
    async def on_session_start(self, ctx) -> list[DownstreamAction]: ...
    async def on_event(self, ev: DownstreamEvent) -> list[DownstreamAction]: ...
    async def on_session_end(self, reason: str) -> None: ...
```

默认使用 `InteractionDownstream`。关闭 IC 或本地 IC 不可用时，
`PassthroughDownstream` 可把 ASR 最终结果或 OmniLLM 回复转换为 `Speak`。

**排序契约**：事件按**到达顺序**投递，不保证 `t` 单调 —— Orchestrator
不为排序回压（实时路径上那需要无界重排窗口）。下游须容忍迟到事件，
需要时序推理时用 `Tick` 自建重排窗口。

---

## 运维要点

### ⭐ 更新人脸库（board-face-and-cloud-infer）后的部署流程

**一条命令**（在 106 上）：

```bash
ssh 192.168.89.106
cd /data/megastore/Projects/DuJing/code/omni-llm-server
bash orchestrator/tools/deploy_g1.sh
```

它会：**备份 G1 → 重编 `.so` → 实测验证能加载 → 重启编排服务**。

⚠️ **核心原则：同步源码，但绝不拷 `.so`；在目标机器上重编。**

| 坑 | 说明 |
|---|---|
| **`.so` 是环境产物** | 仓库里那份是在**编译者那台机器**上编的，opencv 版本与 glibc 都编死在里面。实测：仓库里那份要 opencv 4.10 + glibc 2.38，而 106 只有 4.5.4 + glibc 2.35 → `libopencv_imgcodecs.so.410: cannot open shared object file`。G1 的 `build.sh` 自己也写了「Do not copy an OpenCV 4.5 build onto a 4.2 host」 |
| **不能按目录名挑 `.so`** | 「`lib/<arch>/` 是新的」这个直觉**是错的** —— 106 上同时躺着几份产物，加载不了的那份可能恰好在 `lib/<arch>/` 下。`face/g1face_provider.py::pick_g1_lib()` 会**实测**每份候选（真 CDLL + 验 ABI），取第一份能用的；脚本沿用同一判据 |
| **G1 不是 git 仓库** | 它是同步过来的文件，**编坏了没得回退** —— 所以脚本第一步就是备份 |
| **改完必须重启服务** | `.so` 是**进程启动时加载**的。不重启则仍用旧库，表现为「改了参数但行为没变」（实测踩过） |

**改了 C 源码（比如调阈值）的完整流程**：

```bash
# 1) 本地改 board-face → 同步工具推到 106（**排除 .so**）
# 2) 在 106 上跑部署脚本（上面那条命令）—— 它会重编 + 重启
# 3) 浏览器 Ctrl+Shift+R 强制刷新（HTML 会被缓存）
```

> 同步时排除 `.so` 的写法（本地打包用）：
> ```bash
> tar czf /tmp/g1.tgz --exclude='*.so' --exclude='*.so.*' \
>     --exclude='__pycache__' --exclude='.ort_sdk' G1/
> ```

**怎么确认真的生效了**：

```bash
# 看服务端日志里的「人脸=」那行（每 5s 一条）—— 档位应随新阈值变化
grep '人脸=' /data/megastore/Projects/DuJing/code/omni-llm-server/orch106-8100.log | tail -3
# 例：人脸=HIGH(score=0.832, 面积=0.0359, dwell=18800ms, 身份=LOW)
```

⚠️ **`face_present_confidence` 的分档阈值在 C 侧**（`G1/src/face_recognition.cpp`
的 `present_conf_high/mid`），不是 Python。2026-09-22 从 **0.8/0.7 调到 0.65/0.6**
（实测该机型 BlazeFace 的 score 大多落在 0.65 附近，用 0.8 会让框长期是红的）。

### 容量

实测（106，真实 AEC+ASR+OmniLLM+TTS，8s 音频/路）：

| 并发 | 建连中位 | 会话耗时 | 失败 |
|---|---|---|---|
| 4 | 895ms | ~12s | 0/4 |
| 8 | 1549ms | ~14s | 0/8 |
| **16** | **4359ms** | **15~26s** | **1/16** |

**拐点在 8~16 路之间。** 原因是 AEC 服务**每条 WS 连接 = 一个独占
`StreamInference` 实例**，且不能靠 `--workers` 横向扩（会复制多份显存）。
生产扩容需 AEC 服务多实例 + 会话亲和路由。

### 观测

`GET /metrics` 返回全局与会话指标。日志里每次会话结束有一行摘要：

```
指标: up=13s audio_in=95chk/10s aec=48seg(首窗331ms) asr=10p/2f
      omni=223d/1done tts=1call(总171ms) face=0frm drop=0
```

### ⚠️ 排「回声没消掉」：**先看波形，别看指标**

这是本项目最贵的一课。ERLE / 峰比 / 非零占比 / mic_rms 这些间接指标
已经把人带偏过**两次**（一度推出"麦克风里没有回声"这种与"ASR 一直能
识别到播报"**直接矛盾**的结论，浪费了一轮真机验证）。

开启会话级音频转储：

```bash
ORCH_DUMP_AUDIO=/data/.../orchdump/s python -m orchestrator.main ...
```

会话结束时默认保留三件（完整说明见上文「音视频转储」）：

| 文件 | 内容 | 用它能判断 |
|---|---|---|
| `<前缀>-<sid>-raw.mkv` | 原始视频 + 原始音轨（8ch 优先，缺省退回 AEC/mic） | 任意时刻的音画对齐、离线复现 |
| `<前缀>-<sid>-raw8.flac` | 8 声道原始输入（ch2-5=mic，ch6-7=farend） | 浏览器原始麦克风里有没有回声、离线测 D |
| `<前缀>-<sid>-aec.wav` | **AEC 输出**（ASR 听的就是这个） | 回声消掉多少 |

波形一比即可定论；测 D 用 `-raw8.flac`（旧格式仍可用 `--mic` + `--raw` 读）。

### 收尾时序（易踩）

会话结束分两步：

1. **drain（可慢）**：AEC 推完尾部窗口 → OmniLLM 说完整当前这轮 →
   ASR 等最终结果 → 等 TTS 音频真正送达浏览器
2. **close（必须快）**：断开所有连接

收尾放在**独立后台任务**里跑（`SHUTDOWN_TASKS`）—— 客户端断开时处理
协程已被取消，直接在 `finally` 里 await drain 会撞 `CancelledError`，
表现为 uvicorn 的 ASGI 异常 + 尾部数据丢失。

---

## 测试

```bash
# 无外部服务（本地骨架 + MockTTS）
python -m orchestrator.tests.test_e2e_local --no-aec --no-asr --no-omni --mock-tts --downstream-mode none

# 完整链路（需真实服务；⚠️ 验证 ASR final/TTS 闭环**必须**用真实语音，
# 合成信号会被 ASR 判为 invalid，永远不产出最终结果）
python -m orchestrator.tests.test_e2e_local --downstream-mode omni \
  --wav assets/ref_audio/ref_minicpm_signature.wav --expect-tts

# 并发容量
python -m orchestrator.tests.test_concurrent --n 8 --wav assets/ref_audio/ref_minicpm_signature.wav

# 拆除路径（资源泄漏）
python -m orchestrator.tests.test_teardown --rounds 20 --wav assets/ref_audio/ref_minicpm_signature.wav

# 人脸模块（需 G1 仓库；g1_root 自动探测）
python -m orchestrator.tests.test_face \
  --mjpeg board-face-and-cloud-infer/G1/sample/camera_original.mjpeg \
  --tsv   board-face-and-cloud-infer/G1/sample/camera_capture_timestamps.tsv

# 单元测试（无外部依赖）
python -m orchestrator.tests.test_clock         # 含 ctx↔会话采样 锚点映射
python -m pytest orchestrator/tests/test_agent_integration.py -q  # IC + Agent 会话隔离
# 可选：对实际 Agent 服务源码执行可控 Runtime 的独立进程 loopback
AGENT_TEST_SOURCE=../openai-agent-demo AGENT_TEST_PYTHON=/path/to/agent/python \
  python -m pytest orchestrator/tests/test_agent_integration.py -q
# 感知包与编排感知适配测试
PYTHONPATH=vendor/interactioncore:vendor/multimodal-state-manager:. \
  python -m pytest vendor/multimodal-state-manager/tests orchestrator/tests/test_aec_perception_merge.py -q
python -m orchestrator.tests.test_ref_track     # 含 D 恢复 + 量纲回归护栏
python -m orchestrator.tests.test_bargein_ref   # 打断 + armed 承诺落位
python -m orchestrator.tests.check_html         # 前端结构 + 锚点协议发送端

# ⭐⭐ 全双工仿真：**证明**参考轨对齐了（本轮修复的核心验证）
#    armed 应当逐句恒定、legacy 应当抖到几百毫秒 —— 对照着看才说明问题
python -m orchestrator.tests.test_duplex_sim --scenario turn --anchor armed  --mock-tts --no-asr
python -m orchestrator.tests.test_duplex_sim --scenario turn --anchor legacy --mock-tts --no-asr
python -m orchestrator.tests.test_duplex_sim --scenario barge --anchor armed --mock-tts --no-asr
# 接真服务（验证 ASR 不混入 TTS 内容，需真实语音）
python -m orchestrator.tests.test_duplex_sim --scenario turn --anchor armed \
  --wav-a assets/ref_audio/ref_minicpm_signature.wav \
  --wav-b assets/ref_audio/ref_en_dlc_1.wav --d-true-ms 84

# 离线测 D（用 ORCH_DUMP_AUDIO 的 dump；--verify-url 会用真实 AEC 复核）
python -m orchestrator.tests.measure_delay --raw8 <-raw8.flac>

# 视觉两条链同帧对比：Jev（/v1/state 14 问）vs Qwen3-Omni 描述文本
# 默认用**线上**的 desc-only 两行提示词（直接 import 本包 describe.py，
# 改了提示词这里跟着变，不会出现两份不一致的模板）
python -m orchestrator.tools.bench_compare /data/.../s-xxx-raw.mkv --ticks 20 \
  --out /tmp/cmp.jsonl
python -m orchestrator.tools.bench_compare clip.mkv --variant full   # 老 8 键对照
python -m orchestrator.tools.bench_compare clip.mkv --variant none   # 只跑 Jev

# 主动校准通道（**已从验证页移除**，服务端端点保留给离线工具/诊断用）
python -m orchestrator.tests.test_calibrate        # 算法：已知延迟的合成回声
python -m orchestrator.tests.test_calibrate_e2e    # 端点：模拟浏览器走全流程

# ⭐ 保真验证：线上链路重建 vs 离线实验（需 AEC 服务）
#    回答"网页真机调用能否产出与离线模拟实验等价的输出"
python -m orchestrator.tests.test_aec_live_fidelity \
  --far assets/ref_audio/ref_minicpm_signature.wav \
  --near assets/ref_audio/ref_en_dlc_1.wav \
  --out /tmp/aec_live        # ⚠️ 106 的 / 分区已满，用 /data/... 下的路径

# 服务量测（阶段 0 工具）
python -m orchestrator.tests.probe_aec --duration 60
python -m orchestrator.tests.probe_asr --wav <16k.wav> --verbose
python -m orchestrator.tests.probe_tts          # 需在 106（要 grpc；proto 在仓库内 protos/）
```

见 `orchestrator/tests/README.md` 的实测结果记录。

---

## 目录

```
vendor/
  interactioncore/             InteractionCore submodule（每会话进程内策略引擎）
  multimodal-state-manager/    多模态感知状态管理 submodule（MultiModalStateManager）

orchestrator/
  main.py              FastAPI WS 服务（会话装配、收尾编排）
  session.py           OrchestratorSession —— 串起所有流水线，并把感知输入/动作接入 StateManager
  _vendor.py           把两个 vendor submodule 挂到 sys.path
  clock.py             SampleClock / AudioFrame / TrackBuffer
  protocol.py          浏览器 ↔ 服务端的 WS 协议
  config.py            配置（外部服务地址走环境变量；映射为 ManagerConfig）
  metrics.py           指标（延迟滑动窗口 + 计数器）
  audio/
    resample.py        有状态重采样（24k→16k，跨块保相位）
    ref_track.py       TTS 参考轨 + 声学延迟估计（GCC-PHAT）+ 量纲归一化
  calibrate.py         主动校准：双段啁啾 + 起播锚点 + 自洽性校验
  calibrate_endpoint.py /v1/calibrate 独立校准通道
  delay_store.py       D 的持久化（新旧值差 >150ms 直接覆盖，不做滑动平均）
  aec/client.py        AEC WebSocket 客户端
  asr/client.py        ASR WebSocket 传输（真实音频 push + is_speaking=false 收句/切分）
  asr/lip_cut.py       / lip_confirm.py / spk_cut.py：兼容导出 shim（实现在感知包）
  omni/client.py       OmniLLM 客户端（复用 StreamingChatClient）
  tts/client.py        TTS 客户端（同步 stub + 线程池）+ MockTtsClient
  face/
    g1face_provider.py 适配 G1 仓库的官方 g1face 包（不自己绑 ctypes）
    remote_provider.py 远端人脸服务（8775 robot-multi-v2 等），规范化委托感知包
    worker.py          专用线程 + 有界队列
    signals.py         数据契约
  speaker.py           兼容导出 shim（RingBuffer / SpeakerTracker 在感知包，依赖 xmov-spkv）
  downstream/          下游接口契约 + 确定性桩（事件/IC 参数映射委托感知包 IcAdapter）
  actions/executor.py  执行 action（TTS 合成、播放、取消、armed 承诺落位）
  tools/
    delay_estimate.py  声学延迟估计（GCC-PHAT）—— **离线**，实时路径已不用
  tests/               验证脚本与实测记录
    test_duplex_sim.py 全双工仿真（假浏览器 + 合成回声；armed vs legacy 对照）
    measure_delay.py   离线测 D（用 ORCH_DUMP_AUDIO 的 raw8.flac，旧 mic/raw 仍可读）
```
