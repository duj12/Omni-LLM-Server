#!/bin/bash
# 采集工具 - 服务器端：采集页 + 待播音频库 + 录制文件接收/下载。
# 运行在 106（或任何设备能访问到的服务器）上，不依赖编排会话/ASR/Agent。
set -eu
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SHARED="$(dirname "$REPO")"

PY="${ORCH_PY:-/home/dujing/miniconda3/envs/py310/bin/python}"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3 || true)"
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  echo "找不到 python，请用 ORCH_PY=... 指定" >&2
  exit 1
fi
if ! "$PY" -c "import fastapi, uvicorn" >/dev/null 2>&1; then
  echo "缺少依赖（fastapi/uvicorn）：$PY -m pip install -r $REPO/orchestrator/requirements.txt" >&2
  exit 1
fi

export CAPTURE_HOST="${CAPTURE_HOST:-0.0.0.0}"
export CAPTURE_PORT="${CAPTURE_PORT:-8110}"
export CAPTURE_AUDIO_DIR="${CAPTURE_AUDIO_DIR:-$SHARED/capture/audio}"
export CAPTURE_OUT_DIR="${CAPTURE_OUT_DIR:-$SHARED/capture/recordings}"
mkdir -p "$CAPTURE_AUDIO_DIR" "$CAPTURE_OUT_DIR"

IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
echo "capture_web:"
echo "  页面        : http://${IP:-<服务器IP>}:${CAPTURE_PORT}/capture"
echo "  待播音频目录: $CAPTURE_AUDIO_DIR"
echo "  录制输出目录: $CAPTURE_OUT_DIR"
echo "  监听        : ${CAPTURE_HOST}:${CAPTURE_PORT}"

cd "$REPO"
exec "$PY" -m orchestrator.capture_web
