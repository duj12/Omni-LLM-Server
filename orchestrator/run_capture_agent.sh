#!/bin/bash
# 采集工具 - 设备本机录音代理：直连 AlsaServer 录 8 通道，结束后上传服务器。
# 运行在 AlsaServer 所在设备上，不依赖编排会话/ASR/Agent。
set -eu
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PY="${ORCH_PY:-/home/dujing/miniconda3/envs/py310/bin/python}"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3 || true)"
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  echo "找不到 python，请用 ORCH_PY=... 指定" >&2
  exit 1
fi
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "找不到 ffmpeg（需要用它把 8ch PCM 转成 FLAC）" >&2
  exit 1
fi
if ! "$PY" -c "import fastapi, uvicorn, websockets" >/dev/null 2>&1; then
  echo "缺少依赖（fastapi/uvicorn/websockets）：$PY -m pip install -r $REPO/orchestrator/requirements.txt" >&2
  exit 1
fi

export CAPTURE_AGENT_HOST="${CAPTURE_AGENT_HOST:-127.0.0.1}"
export CAPTURE_AGENT_PORT="${CAPTURE_AGENT_PORT:-8112}"
export CAPTURE_ALSA_URL="${CAPTURE_ALSA_URL:-ws://127.0.0.1:38888}"
export CAPTURE_SERVER_URL="${CAPTURE_SERVER_URL:-http://192.168.89.106:8110}"
export CAPTURE_AGENT_WORK_DIR="${CAPTURE_AGENT_WORK_DIR:-$HOME/.orch_capture_agent}"
mkdir -p "$CAPTURE_AGENT_WORK_DIR"

"$PY" - "$CAPTURE_ALSA_URL" "$CAPTURE_SERVER_URL" <<'PY'
import socket
import sys
from urllib.parse import urlsplit

def host_port(url, default_port):
    u = urlsplit(url)
    return u.hostname or "127.0.0.1", u.port or default_port

alsa_host, alsa_port = host_port(sys.argv[1], 80)
try:
    s = socket.create_connection((alsa_host, alsa_port), timeout=3)
    s.close()
except OSError as exc:
    print("无法连接 AlsaServer %s:%s: %s" % (alsa_host, alsa_port, exc),
          file=sys.stderr)
    sys.exit(1)

srv_host, srv_port = host_port(sys.argv[2], 80)
try:
    s = socket.create_connection((srv_host, srv_port), timeout=3)
    s.close()
except OSError as exc:
    print("警告：暂时连不上服务器 %s:%s: %s（录音仍可进行，结束后重试上传）"
          % (srv_host, srv_port, exc), file=sys.stderr)
PY

echo "capture_agent:"
echo "  本机控制地址  : ws://${CAPTURE_AGENT_HOST}:${CAPTURE_AGENT_PORT}/ws"
echo "  AlsaServer    : ${CAPTURE_ALSA_URL}"
echo "  上传服务器    : ${CAPTURE_SERVER_URL}"
echo "  本机工作目录  : ${CAPTURE_AGENT_WORK_DIR}"
echo "  在设备浏览器打开服务器页面后，页面会连接上面的本机控制地址。"

cd "$REPO"
exec "$PY" -m orchestrator.capture_agent
