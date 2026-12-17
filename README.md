# Omni-LLM-Server — Qwen3-Omni 全双工流式对话服务

基于 llama.cpp-omni 的 C++ 后端，提供音视频全双工流式对话服务。支持：
- **Qwen3-Omni**（主后端，turn-based VAD+TurnSense 分句回复）
- **MiniCPM-o 4.5**（可选，free-duplex 模型自主判决）
- **OneJev 1.6-0.8B**（可选旁挂 state head，输出带置信度的 E2 结构化状态，见下文）

服务 = **gateway**（网页入口 :8006）+ **worker-backend**（模型推理 :22400/:22500）+
**state-head**（OneJev 状态模型 :22520，按需启用），
镜像构建时自动从 git 拉取 llama.cpp-omni 源码、从 SVN 下载模型到 `checkpoints/`。

---

## 一、模型目录约定

模型统一放项目根 `checkpoints/` 下（三子目录，可从 SVN 下载或用软链指向已有模型）：

```
checkpoints/
├── qwen3omni-gguf/            # Qwen3-Omni 主模型
│   ├── Qwen3-Omni-30B-A3B-Instruct-Q4_K_S.gguf
│   └── mmproj-Qwen3-Omni-30B-A3B-Instruct-Q8_0.gguf
├── fsmn-vad-onnx/             # FSMN-VAD（语音活动检测）
│   └── model_quant.onnx       # 8bit 量化模型
├── TurnSense/                 # TurnSense（语义完整性判定）
│   └── pretrained_models/v1.0/
│       ├── model_int8.onnx    # 8bit 量化模型（默认）
│       └── am.mvn
└── onejev-1.6-0.8b/           # OneJev 状态模型（state head，可选；由 Flide 加载）
```

从 SVN 下载（`svn://svn-local.xmov.ai/repository/AlgModels/OmniLLM/latest`）：
```bash
svn export svn://svn-local.xmov.ai/repository/AlgModels/OmniLLM/latest ./checkpoints
```

> `checkpoints/` 已加入 `.gitignore`（不进 git）；CI 构建时自动从 SVN export。

---

## 二、服务端部署（Docker Compose）

### 前置
- Docker + Compose v2、[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html)
- 一张 ≥24GB 显存的 NVIDIA GPU（Qwen3-Omni 30B-A3B 量化）
- 模型已放好（见上，`checkpoints/`）

### 1. 生成证书 + 配置
```bash
mkdir -p certs data
openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
  -keyout certs/key.pem -out certs/cert.pem -subj "/CN=minicpm-o"
cp .env.example .env   # 或手改 .env
```

`.env` 关键项：
```bash
ACTIVE_MODEL=qwen3omni
MODEL_HOST_PATH=/path/to/your/models   # 默认 ./checkpoints（项目内三子目录）
MTMD_BACKEND_DEVICE=CUDA1              # mmproj 放 GPU1，平衡双卡显存
CPP_GPU_ID=0,1                         # GPU 编号（多卡逗号分隔）
GATEWAY_HOST_PORT=8006
```

### 2. 构建并启动
```bash
# 构建镜像（使用宿主机 ../llama.cpp-omni-dev，可用 LLAMA_SRC 覆盖）。默认打包模型进镜像
./docker/build-image.sh
# 不打包（运行时挂载 /models，适合开发调试）
./docker/build-image.sh --no-bundle
# 打包并推送（需 REGISTRY/IMAGE_TAG）
./docker/build-image.sh --push
# 直接 compose 起
docker compose -f docker-compose.cpp.yml up -d
```

> **模型部署方式**：
> - **默认打进镜像**：构建时把 `checkpoints/` 三子目录（qwen3omni-gguf/fsmn-vad-onnx/TurnSense）
>   拷贝进镜像 `/app/checkpoints`。适合 CI 分发、新机器即拉即用（镜像约 +20G）。
> - **`--no-bundle` 挂载**：模型在宿主机 `checkpoints/`（或 `MODEL_HOST_PATH`），compose 挂 `/models`。
>
> 模型放在独立的 Docker 缓存层中，镜像内只保留一份；worker 只复制所需的运行文件。
> 代码变化时由 Docker 自动复用未变的模型层。首次切换到此布局需要完整构建、上传一次。
>
> 容器内由 **supervisord** 管理两个服务（llama-server + worker），autorestart + 日志落位
> `/app/logs/`（llama 日志、worker.log）。容器 HEALTHCHECK 走 worker `/health`。

### 3. 健康检查
```bash
docker compose -f docker-compose.cpp.yml ps            # 等 healthy（模型加载 ~1-2min）
curl -sk https://127.0.0.1:8006/                       # gateway
docker logs -f omni-llm-cpp-backend             # worker 日志（VAD/TurnSense 就绪）
```

### 4. 停止
```bash
docker compose -f docker-compose.cpp.yml down
```

---

## 三、OneJev 状态模型（state head，可选）

**OneJev 1.6-0.8B** 是一个轻量视觉语言状态感知模型：输入几帧画面，一次前向回答
13~14 个封闭枚举问题（人是否可见、注视方向、动作、姿态、活动、人数、关系、场景等），
直接输出 `Social_State_Schema_v2_1_Lite` 的 **E2 状态**（每个槽位 `{label, confidence}`）。
它由 `flide` 推理，FastAPI 门面 `state_head` 对外提供 `POST /v1/state`，默认端口 **22520**。

与 Qwen3-Omni 的分工：

- **OneJev state head**：全部枚举槽位 + 置信度（`ATTENTION`/`ACTION`/`EMOTION.visual`/
  `BEHAVIOR`/`RELATION`/`ENV.scene`/`POSITION.region`）；
- **Qwen3-Omni**：自由文本槽位（`FEATURE.appearance`、`ENV.objects`、
  `POSITION.relative_positions` 与一行 `description`）；
- 两条链在编排侧并行、各自约 1Hz 刷新并在状态中合并成完整 8 键；
  OneJev 关闭时编排退回纯文本 E0 状态。

模型目录：`checkpoints/onejev-1.6-0.8b/`（与其它模型一起从 SVN 同步；
`docker/build-image.sh` 单独暂存进 `omnillm-state-head` 镜像）。模型缺失时镜像仍可构建，
容器 `/health` 返回 503，编排自动退回 E0，不影响主对话链路。

### 构建与启动

```bash
# 已包含在全量构建中（docker/build-image.sh 同时构建 cpp-worker-backend 与 state-head）
./docker/build-image.sh

# 106 启动：⚠️ 用 --no-deps，避免 compose 连带 recreate omni 容器
docker compose -f docker-compose.cpp.yml --profile state-head up -d --no-deps state-head
curl -s http://127.0.0.1:22520/health          # {"ok":true,"backend":"onejev",...}
```

**与 omni 共卡 GPU0（默认）的约束**：

- state head 默认 `STATE_GPU_ID=0`，与 `cpp-worker-backend` 共用 GPU0，常驻约 2.6GB；
- `omni` 必须使用 `LLAMA_SERVER_EXTRA_ARGS=-c 200000 --parallel 10`（`.env` 默认值），
  256k KV 会把 GPU0 挤爆导致 state head 加载 OOM；
- **重启 omni 前先 `docker stop omni-llm-state-head`**，等 omni 预分配完 KV 再启动
  state head；直接 `compose up -d state-head` 可能触发 omni 被 recreate，务必带 `--no-deps`；
- `STATE_SESSION_CACHE_GB` 必须有上限（默认 `0.5`），否则 flide 会吃光剩余显存。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/v1/state` | 主接口：传帧/选项，返回 E2 状态 + 置信度 |
| `GET` | `/health` | 就绪状态、后端数、在途请求与统计（`backend="onejev"`） |
| `GET` | `/v1/questions?stage=turn` | 当前生效的题集（排错用） |

```bash
curl -s http://127.0.0.1:22520/v1/state -H 'Content-Type: application/json' -d '{
  "frames_b64": ["<base64 JPEG>"],
  "fps": 1.0,
  "stage": "full",
  "session_id": "demo"
}'
```

返回示例（节选）：

```json
{
  "schema_version": "2.1",
  "state": {"ATTENTION": {"orientation": {"label": "facing_camera", "confidence": 0.71}}},
  "latency_ms": 220,
  "model": "OneJev1.6-0.8B",
  "backend": "onejev",
  "stage": "full",
  "n_questions": 14
}
```

`stage=turn` 约 13 问，`stage=full` 多 `env.scene` 等共 14 问；`422` 无帧时调用方保留
上一份 E2，`502/504/503` 表示推理失败/超时/后端未就绪。题集与 schema 槽位对应关系及
详细响应格式见 [`state_head/README.md`](state_head/README.md)。

### 关键配置（`.env` / compose）

| 变量 | 默认 | 说明 |
|---|---|---|
| `STATE_MODEL_DIR` | `onejev-1.6-0.8b` | `checkpoints/` 下的模型子目录 |
| `STATE_GPU_ID` | `0` | 运行 GPU（默认与 omni 共用 GPU0） |
| `STATE_HEAD_HOST_PORT` | `22520` | 宿主机映射端口 |
| `STATE_REPLICAS` | `1` | flide 推理副本数（容器内 `22521+i`） |
| `STATE_REPLICA_SPREAD` | `0` | 0=所有副本共用 GPU0；1=按副本摊到不同卡（需放开多卡） |
| `STATE_SESSION_CACHE_GB` | `0.5` | 会话前缀缓存上限，防止共卡挤占 omni 显存 |
| `STATE_MAX_MEDIA_PX` | `640` | 发前缩图长边（延迟旋钮） |
| `STATE_TIMEOUT_S` | `3.0` | state head 到 flide 的请求超时 |
| `STATE_SLOTS` | 空 | 槽位白名单默认值；空=全套 |

---

## 四、Gateway 网页客户端

服务起来后浏览器打开 **`https://<host>:8006/`**（内网机器用 `https://192.168.89.105:8006/`）。
证书是自签的，浏览器需信任/忽略告警。首页按模式选择：

| 页面 | 路径 | 说明 |
|------|------|------|
| 首页 | `/` | 模式选择入口 |
| Turn-based Chat | `/turnbased.html` | 按钮触发回复；支持离线音视频上传理解，低延迟 |
| Omni 全双工 | `/omni/omni.html` | 实时音视频全双工，模型自主发言 |
| Audio 全双工 | `/audio-duplex/audio_duplex.html` | 纯音频全双工对话 |
| Half-duplex (VAD+TurnSense) | `/half-duplex/half_duplex.html` | VAD 检测停顿 + TurnSense 语义完整才回复 |
| 管理 | `/admin.html` | Worker/会话状态 |

> 音视频实时采集页需要麦克风/摄像头，浏览器只在 **https 或 localhost** 下提供
> `navigator.mediaDevices` —— 所以 gateway 默认 HTTPS。

---

## 五、命令行客户端 `streaming_chat_demo.py`

独立 Python 客户端，直连 gateway 的 `/v1/realtime?mode=video` WebSocket，做文件回放 /
并发压力测试。后端类型（qwen3omni/minicpm）由服务端 `session.created` 的 `active_model`
自动判定，`turn_decision` 按后端推导，无需手动指定。

### 单路回放（视频理解）
```bash
python streaming_chat_demo.py --video assets/video/turnbased/121.mp4 \
    --prompt "你是一个多模态助手，请简练回复用户的问题。" \
    --host 192.168.89.105 --port 8006
```

### 纯音频交互（只给音频文件）
```bash
python streaming_chat_demo.py --audio assets/audio/xxx.wav
```

### 并发压力测试（N 路）
```bash
python streaming_chat_demo.py --video assets/video/turnbased/121.mp4 \
    --concurrency 10 --gpu-ids 0,1 --host 192.168.89.105 --port 8006
```

### 实时采集（麦克风 + 摄像头）
```bash
pip install sounddevice
python streaming_chat_demo.py --realtime
```

### 常用参数
| 参数 | 默认 | 说明 |
|------|------|------|
| `--host` / `--port` | `192.168.89.106` / `8006` | gateway 地址（生产入口） |
| `--concurrency N` | `1` | 并发路数，`>1` 进入并发测试并监控 GPU |
| `--gpu-ids` | `0,1` | 并发时监控的 GPU |
| `--video` | 空 | 视频路径（回放模式） |
| `--audio` | 空 | 音频路径（纯音频交互 / 替换视频音轨） |
| `--audio-chunk-ms` | `1000` | 音频块大小（VAD 需 ≥25ms） |
| `--max-audio-s` | 全 | 限制音频时长（长音频约 25 tok/s 注意 KV） |
| `--kv-budget` | `20000` | 单分句视频帧 token 预算 |
| `--tail-silence-s` | `2.0` | 收尾补发静音（VAD 闭合最后一段） |
| `--drain-idle-s` | `5.0` | 收尾空闲兜底（正常靠 response_id 判定不等超时） |
| `--show-reply-text` | 关 | 并发结果打印每轮完整回复文本 |
| `--realtime` | — | 实时采集模式 |

### 输出指标（每轮）
```
turn#1: TTFT=0.23s in_audio=9.0s in_video=9.0s reply=1.2s (120ch, 240ch/s)
```
- **TTFT**：首字延迟（服务端 `turn.turnsense=complete` → 首个文本 token，用服务端时间戳）
- **in_audio_s / in_video_s**：本轮输入音视频时长
- **reply_s**：纯生成耗时（首字 → 本轮结束）
- **speed_cps**：生成速度（字符/秒）

并发汇总输出每路每轮（`--show-reply-text` 显示文本）+ 全体 P50/P90/P99。

---

## 六、CI（GitLab）

`.gitlab-ci.yml` 构建并推送三个镜像：
- **`omnillm-cpp-backend`**（worker + 后端：C++ llama 服务 + worker.py + VAD/TurnSense）
- **`omnillm-gateway`**（gateway 网页入口，不加载模型）
- **`omnillm-state-head`**（OneJev/Flide typed-question 状态模型 + state head 门面，:22520）

流程：
1. `svn export svn://svn-local.xmov.ai/repository/AlgModels/OmniLLM/latest ./checkpoints`（按分支映射；
   含 `qwen3omni-gguf/fsmn-vad-onnx/TurnSense` 与可选的 `onejev-1.6-0.8b/`）
2. `docker/build-image.sh`（git clone llama.cpp-omni + 模型打包进 cpp 镜像，state 模型单独打包进
   state-head 镜像；模型缺失时只告警不失败）
3. `docker build` gateway 镜像
4. push 三个镜像并打 tag（`omnillm-cpp-backend` / `omnillm-gateway` / `omnillm-state-head`）

---

## 七、目录结构（关键）

```
Omni-LLM-Server/
├── checkpoints/              # 模型权重（gitignored，CI/SVN 生成）
│   └── onejev-1.6-0.8b/      # OneJev 状态模型（state head，可选）
├── docker-compose.cpp.yml    # C++ backend + state-head 部署（qwen3omni 推荐）
├── docker/Dockerfile.cpp-worker-backend  # 镜像（llama.cpp-omni git clone）
├── docker/Dockerfile.state-head          # OneJev state head 镜像
├── docker/entrypoint-cpp-worker-backend.sh
├── docker/entrypoint-state-head.sh
├── gateway.py                # gateway（网页入口 :8006）
├── worker.py                 # worker（转发 :22400）
├── state_head/               # OneJev/Flide 状态门面（POST /v1/state :22520）
├── py_backend/               # PyTorch backend（可选）
├── runtime/
│   ├── half_duplex.py        # VAD+TurnSense 分句状态机
│   ├── turnsense/            # TurnSense 运行代码（vendor）
│   └── fsmn_vad_onnx/        # FSMN-VAD 运行代码
├── streaming_chat_demo.py    # 命令行客户端
└── static/                   # 网页前端
```
