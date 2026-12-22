#!/usr/bin/env bash
set -euo pipefail

# Emit the optional state-head programs for the main Supervisor configuration.

STATE_MODEL_DIR="${STATE_MODEL_DIR:-onejev-1.6-0.8b}"
STATE_REPLICAS="${STATE_REPLICAS:-1}"
STATE_HEAD_PORT="${STATE_HEAD_PORT:-22520}"
STATE_FLIDE_BASE_PORT="${STATE_FLIDE_BASE_PORT:-22521}"
STATE_BATCH_WINDOW_MS="${STATE_BATCH_WINDOW_MS:-3}"
# flide 的 session cache 默认是 "模型起来后剩下多少就用多少" —— 与 omni 共卡时
# 这会把 GPU0 吃到只剩 1.9GB（实测）。给个上限，把余量留给 omni；
# 我们的每个请求都是新帧、命中不了前缀缓存，所以小值几乎不损失延迟。
# 0 = 不传参（Flide 自动），非 0 = GB 数。
STATE_SESSION_CACHE_GB="${STATE_SESSION_CACHE_GB:-0.5}"
STATE_GATHER_MS="${STATE_GATHER_MS:-2}"
STATE_PLANNERS="${STATE_PLANNERS:-4}"
STATE_FRONTENDS="${STATE_FRONTENDS:-2}"
STATE_NO_CUDA_GRAPHS="${STATE_NO_CUDA_GRAPHS:-1}"
STATE_MAX_MEDIA_MB="${STATE_MAX_MEDIA_MB:-16}"
STATE_MAX_REQUEST_TOKENS="${STATE_MAX_REQUEST_TOKENS:-16384}"
STATE_DEVICE="${STATE_DEVICE:-cuda:0}"
# 0 = 所有副本共用同一张卡（默认：与 omni 共卡，compose 只 pin 了 GPU0）；
# 1 = 每个副本摊到不同卡（要求 compose 放开多张卡）。
STATE_REPLICA_SPREAD="${STATE_REPLICA_SPREAD:-0}"
LOG_DIR="${LOG_DIR:-/app/logs}"

# 模型根：优先镜像内 /app/checkpoints（build-image.sh 打包进来），
# 否则用运行时挂载的 /models。与 entrypoint-cpp-worker-backend.sh 同一口径。
if [ -e "/app/checkpoints/${STATE_MODEL_DIR}" ]; then
    MODEL_ROOT=/app/checkpoints
else
    MODEL_ROOT=/models
fi
MODEL_PATH="${MODEL_ROOT}/${STATE_MODEL_DIR}"
HEAD_LOG="${LOG_DIR}/state-head.log"

{
    echo "=================================================="
    echo "  state head"
    echo "  model      = ${MODEL_PATH}"
    echo "  replicas   = ${STATE_REPLICAS} (ports ${STATE_FLIDE_BASE_PORT}+i)"
    echo "  facade     = 0.0.0.0:${STATE_HEAD_PORT}"
    echo "  batch      = window ${STATE_BATCH_WINDOW_MS}ms / gather ${STATE_GATHER_MS}ms" \
         "/ planners ${STATE_PLANNERS} / frontends ${STATE_FRONTENDS}"
    echo "  cuda graphs= $([ "$STATE_NO_CUDA_GRAPHS" = "1" ] && echo off || echo on)" \
         " / device ${STATE_DEVICE}"
    echo "=================================================="
} >&2

if [ ! -e "$MODEL_PATH" ]; then
    echo "[entrypoint] state-head model missing: $MODEL_PATH" >&2
fi

# ---- 生成 flide 副本命令 + 汇聚 STATE_BACKEND_URLS -------------------------
# ⚠️ supervisord 的 `command=` **不支持反斜杠续行**：行尾的 `\` 会原样留进
#    参数里，换行也会进参数值 ⇒ flide/uvicorn 收到一堆 "unrecognized
#    arguments"。这里一律拼成单行；开关类参数（`--no-cuda-graphs`）只能是
#   有/无，不能带 on|off 的值。
GRAPH_ARGS=""
[ "$STATE_NO_CUDA_GRAPHS" = "1" ] && GRAPH_ARGS="--no-cuda-graphs"
CACHE_ARGS=""
[ -n "$STATE_SESSION_CACHE_GB" ] && [ "$STATE_SESSION_CACHE_GB" != "0" ] \
    && CACHE_ARGS="--session-cache-gb ${STATE_SESSION_CACHE_GB}"

if [[ ! "$STATE_REPLICAS" =~ ^[1-9][0-9]*$ ]]; then
    echo "[entrypoint] STATE_REPLICAS must be a positive integer" >&2
    exit 1
fi

flide_programs=""
program_names=""
backend_urls=""
for ((i = 0; i < STATE_REPLICAS; i++)); do
    port=$((STATE_FLIDE_BASE_PORT + i))
    FLIDE_LOG="${LOG_DIR}/flide-${i}.log"
    program_names+="flide-${i},"
    # Spread within the GPU allocation visible to this container.
    replica_env="HF_HUB_OFFLINE=\"1\",TRANSFORMERS_OFFLINE=\"1\",PYTORCH_CUDA_ALLOC_CONF=\"${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}\""
    device="$STATE_DEVICE"
    if [ "$STATE_REPLICA_SPREAD" = "1" ]; then
        device="cuda:${i}"
    fi
    flide_programs+="
[program:flide-${i}]
command=/opt/state-head-venv/bin/flide serve --model ${MODEL_PATH} --device ${device} --host 127.0.0.1 --port ${port} --batch-window-ms ${STATE_BATCH_WINDOW_MS} --gather-ms ${STATE_GATHER_MS} --planners ${STATE_PLANNERS} --frontends ${STATE_FRONTENDS} ${GRAPH_ARGS} ${CACHE_ARGS} --max-media-mb ${STATE_MAX_MEDIA_MB} --max-request-tokens ${STATE_MAX_REQUEST_TOKENS}
environment=${replica_env}
autostart=false
autorestart=false
startretries=0
startsecs=0
stopasgroup=true
killasgroup=true
priority=30
stopwaitsecs=5
stdout_logfile=${FLIDE_LOG}
stdout_logfile_maxbytes=100MB
stdout_logfile_backups=3
redirect_stderr=true
"
    backend_urls+="${backend_urls:+,}http://127.0.0.1:${port}"
done

STATE_BACKEND_URLS="${STATE_BACKEND_URLS:-$backend_urls}"
echo "[entrypoint] STATE_BACKEND_URLS=${STATE_BACKEND_URLS}" >&2

cat <<EOF
${flide_programs}
[group:state-head]
programs=${program_names}state-head
priority=30

[program:state-head]
command=/opt/state-head-venv/bin/python -m uvicorn state_head.app:app --host 0.0.0.0 --port ${STATE_HEAD_PORT} --log-level info
environment=STATE_BACKEND_URLS="${STATE_BACKEND_URLS}",STATE_MODEL_DIR="${STATE_MODEL_DIR}",HF_HUB_OFFLINE="1",TRANSFORMERS_OFFLINE="1"
autostart=false
autorestart=false
startretries=0
startsecs=0
stopasgroup=true
killasgroup=true
priority=40
stopwaitsecs=5
stdout_logfile=${HEAD_LOG}
stdout_logfile_maxbytes=50MB
stdout_logfile_backups=3
redirect_stderr=true
EOF
