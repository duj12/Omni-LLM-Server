#!/bin/bash
# 106 AGV 编排（移动小车）：每会话进程内 IC + 独立 Agent gRPC。
#
# 默认机制：
#   · Agent 服务走 192.168.89.103:50052
#   · 人脸服务走 106:8777（real-board-asd-mirror，robot-multi-v2，多脸）
#   · 声纹默认开启（ORCH_SPEAKER_VERIFY=1）
#   · 唇动同步：Lip-Gate + Lip-Cut 均默认 apply（沿用机器人参数）
#   · state head 默认开启（OneJev）
#   · 端口 / 转储 / 日志 / 延迟记录独立；默认端口 8105
#
# 从哪个目录运行都可以。
# 更新代码后需重启服务；正在运行的进程不会自动重新导入。
# 重启时按监听端口确认 PID，再 kill -TERM <PID>；勿用 pkill -f 匹配共享命令行。
# IC 固定使用本仓库 vendor/interactioncore，不再启动独立 IC 服务。
# 先在仓库根目录初始化 submodule 并安装 orchestrator/requirements.txt。
set -eu
SHARED=/data/megastore/Projects/DuJing/code
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

PY="${ORCH_PY:-/home/dujing/miniconda3/envs/py310/bin/python}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "找不到 python: $PY（可用 ORCH_PY=... 覆盖）" >&2
  exit 1
fi
if [ ! -f "$REPO/vendor/interactioncore/interaction/runtime.py" ]; then
  echo "未初始化 InteractionCore：请先执行 git submodule update --init --recursive" >&2
  exit 1
fi
if [ ! -f "$REPO/vendor/multimodal-state-manager/multimodal_state_manager/manager.py" ]; then
  echo "未初始化 multimodal-state-manager：请先执行 git submodule update --init --recursive" >&2
  exit 1
fi
export PYTHONPATH="$REPO/vendor/interactioncore:$REPO/vendor/multimodal-state-manager:$REPO${PYTHONPATH:+:$PYTHONPATH}"
# ⚠️ 环境里若装着旧的 editable `interaction`（老部署常见，指向共享树），
#    它的 `__editable__` finder 位于 sys.meta_path，**优先于**上面的
#    PYTHONPATH —— 不卸掉会静默跑成旧 IC。这里先拦下来。
IC_ORIGIN="$("$PY" -c "import importlib.util as u; s=u.find_spec('interaction'); print(s.origin if s else '')" 2>/dev/null || true)"
case "$IC_ORIGIN" in
  "$REPO/vendor/interactioncore"/*|"") ;;
  *)
    echo "⚠️ 环境里有旧的 interaction 安装：$IC_ORIGIN" >&2
    echo "   它会盖过 $REPO/vendor/interactioncore；请先执行：" >&2
    echo "   $PY -m pip uninstall -y interaction" >&2
    exit 1
    ;;
esac
SM_ORIGIN="$("$PY" -c "import importlib.util as u; s=u.find_spec('multimodal_state_manager'); print(s.origin if s else '')" 2>/dev/null || true)"
case "$SM_ORIGIN" in
  "$REPO/vendor/multimodal-state-manager"/*|"") ;;
  *)
    echo "⚠️ 环境里有旧的 multimodal_state_manager 安装：$SM_ORIGIN" >&2
    echo "   它会盖过 $REPO/vendor/multimodal-state-manager；请先执行：" >&2
    echo "   $PY -m pip uninstall -y multimodal-state-manager" >&2
    exit 1
    ;;
esac
if ! "$PY" -c "import spkv" >/dev/null 2>&1; then
  echo "缺少强制依赖 xmov-spkv：请先安装 $REPO/vendor/multimodal-state-manager/requirements.txt" >&2
  exit 1
fi
# 8100/8101 = 大屏那套；8102 = 纯语音 omni-llm-server。AGV 用 8105。
PORT="${ORCH_PORT:-8105}"

# AgentService/Interact 是唯一 Agent 通道；每路会话建立独立双向 RPC。
# 与旧 IC gRPC 的 :50051 不同，这个端口现在属于独立 Agent 服务。
export ORCH_IC_MODE=inprocess
export ORCH_AGENT_GRPC="${ORCH_AGENT_GRPC:-192.168.89.103:50052}"
export ORCH_OMNI_URL="${ORCH_OMNI_URL:-wss://127.0.0.1:8006/v1/realtime?mode=video}"

# P05 barge 状态机的打断判据由 DecisionProbe 提供。
# DECISION_BASE_URL 未设时使用 IC 包默认 http://192.168.89.101:8094。
# ORCH_IC_DECISION_PROBE=0 仅用于排障：关闭后缺少探针判据。
export ORCH_IC_DECISION_PROBE="${ORCH_IC_DECISION_PROBE:-1}"
# 暂停/续播的浏览器音量渐变，0 表示关闭渐变。
export ORCH_TTS_PAUSE_FADE_MS="${ORCH_TTS_PAUSE_FADE_MS:-1000}"
export ORCH_TTS_RESUME_FADE_MS="${ORCH_TTS_RESUME_FADE_MS:-300}"

# 人脸走按 session 隔离的远端服务，避免本地 .so 的进程级状态串扰。
# AGV 用 106:8777（real-board-asd-mirror，robot-multi-v2，max_faces=4 / max_tracks=2）。
# 必须用 "-" 保留显式空值；ORCH_FACE_SERVICE_URL= 才会回到本地 .so。
# 本地 .so 仅适合单会话；需要时同时指定 ORCH_FACE_DB / ORCH_FACE_MODELS。
export ORCH_ENABLE_FACE="${ORCH_ENABLE_FACE:-1}"
export ORCH_FACE_SERVICE_URL="${ORCH_FACE_SERVICE_URL-http://192.168.89.106:8777}"
export ORCH_FACE_SERVICE_TIMEOUT_S="${ORCH_FACE_SERVICE_TIMEOUT_S:-2.0}"
# 8777 是 robot-multi-v2 协议，不是 8768 的 8PCM 门控变体，默认不带 PCM。
export ORCH_FACE_PCM8="${ORCH_FACE_PCM8:-0}"
# 8777（robot-multi-v2，speaking_contract=joint-v1）的 /face/detect
# **必须带 wav_base64**，否则 422。
# 用的就是 AEC 之后的单声道（回声已消，TTS 不会误触发唇动）。
export ORCH_FACE_AUDIO="${ORCH_FACE_AUDIO:-wav}"
export ORCH_FACE_AUDIO_FALLBACK="${ORCH_FACE_AUDIO_FALLBACK:-silence}"
export ORCH_FACE_MAX_INFLIGHT="${ORCH_FACE_MAX_INFLIGHT:-4}"
export G1_FACE_DEBUG="${G1_FACE_DEBUG:-0}"

# ---- 声纹身份（宿主侧旁路；与机器人一致默认开）----
export ORCH_SPEAKER_VERIFY="${ORCH_SPEAKER_VERIFY:-1}"
export ORCH_SPEAKER_THRESHOLD="${ORCH_SPEAKER_THRESHOLD:-0.50}"
# 0.40 会把跨人上尾（实测 0.396~0.415）并进同一 ID；AGV 243 场统计：
# 同人相似度中位 0.65（p10 0.515）、不同人中位 0.26（p95 0.505）、
# EER 最佳阈值中位 0.515。provisional 取 0.47 落在重叠带里，主阈值 0.50 不动。
export ORCH_SPEAKER_PROVISIONAL="${ORCH_SPEAKER_PROVISIONAL:-0.47}"
export ORCH_SPEAKER_MODEL="${ORCH_SPEAKER_MODEL:-}"
export ORCH_SPEAKER_REGISTRY="${ORCH_SPEAKER_REGISTRY:-}"
export ORCH_SPEAKER_MIN_SPEECH_S="${ORCH_SPEAKER_MIN_SPEECH_S:-1.5}"
# 新建 ID 最短时长；与机器人一致放宽到识别下限 1.5s。
export ORCH_SPEAKER_ENROLL_MIN_S="${ORCH_SPEAKER_ENROLL_MIN_S:-1.5}"
# 声纹换人切分（没有人脸时）：auto = 有脸模式 off（人脸切换负责）、voice_only 自动 apply。
export ORCH_SPEAKER_CUT="${ORCH_SPEAKER_CUT:-auto}"
export ORCH_SPEAKER_CUT_WIN_MS="${ORCH_SPEAKER_CUT_WIN_MS:-800}"
export ORCH_SPEAKER_CUT_HOP_MS="${ORCH_SPEAKER_CUT_HOP_MS:-250}"
export ORCH_SPEAKER_CUT_THRESHOLD="${ORCH_SPEAKER_CUT_THRESHOLD:-0.35}"
export ORCH_SPEAKER_CUT_CONFIRM="${ORCH_SPEAKER_CUT_CONFIRM:-2}"
export ORCH_SPEAKER_CUT_MIN_SEG_MS="${ORCH_SPEAKER_CUT_MIN_SEG_MS:-1500}"
export ORCH_SPEAKER_CUT_COOLDOWN_MS="${ORCH_SPEAKER_CUT_COOLDOWN_MS:-1500}"
export ORCH_SPEAKER_CUT_MIN_RMS_DBFS="${ORCH_SPEAKER_CUT_MIN_RMS_DBFS:--55}"
# ---- 唇动门控 + 唇动切分（默认机制，沿用机器人参数）------------------
# Lip-Gate：主说话人没在说时把送 ASR 的音频换成静音，背景人声进不了 ASR。
export ORCH_ASR_LIP_GATE="${ORCH_ASR_LIP_GATE:-apply}"
export ORCH_ASR_LIP_HOLD_MS="${ORCH_ASR_LIP_HOLD_MS:-500}"
export ORCH_ASR_LIP_PREROLL_MS="${ORCH_ASR_LIP_PREROLL_MS:-300}"
export ORCH_ASR_LIP_STALE_MS="${ORCH_ASR_LIP_STALE_MS:-1500}"
# 唇动切分（多脸/静音）：按逐脸 speaking 判换人，上一张脸停说、下一张脸接说
# 时收尾；同一个人停顿时长不受影响。
export ORCH_LIP_CUT="${ORCH_LIP_CUT:-apply}"
export ORCH_LIP_CUT_ARM_MS="${ORCH_LIP_CUT_ARM_MS:-240}"
export ORCH_LIP_CUT_SILENCE_MS="${ORCH_LIP_CUT_SILENCE_MS:-600}"
export ORCH_LIP_CUT_COOLDOWN_MS="${ORCH_LIP_CUT_COOLDOWN_MS:-800}"
export ORCH_LIP_CUT_POST_FINAL_MS="${ORCH_LIP_CUT_POST_FINAL_MS:-800}"
export ORCH_LIP_CUT_SWITCH_MS="${ORCH_LIP_CUT_SWITCH_MS:-0}"
export ORCH_LIP_CUT_LOOKAHEAD_MS="${ORCH_LIP_CUT_LOOKAHEAD_MS:-0}"
# 换人判定窗口：闭嘴后重新开口先压住 preroll 音频，判是否换人。
export ORCH_LIP_HOLD_DECIDE_MS="${ORCH_LIP_HOLD_DECIDE_MS:-800}"
export ORCH_LIP_HOLD_FACE_CONFIRM_MS="${ORCH_LIP_HOLD_FACE_CONFIRM_MS:-160}"
export ORCH_LIP_FACE_CLOSE_HOLD_MS="${ORCH_LIP_FACE_CLOSE_HOLD_MS:-160}"
export ORCH_FACE_OVERLAP_CONFIRM_MS="${ORCH_FACE_OVERLAP_CONFIRM_MS:-160}"
# 声纹换人边界候选出现后暂压 ASR 上行，等人脸确认换人再按候选点切分。
export ORCH_VOICE_BOUNDARY_HOLD_MS="${ORCH_VOICE_BOUNDARY_HOLD_MS:-1600}"
export ORCH_VOICE_BOUNDARY_LEAD_MS="${ORCH_VOICE_BOUNDARY_LEAD_MS:-400}"
export ORCH_VOICE_BOUNDARY_FACE_WAIT_MS="${ORCH_VOICE_BOUNDARY_FACE_WAIT_MS:-800}"
# 声纹候选点落后于已上送音频时不硬切，先等 ASR 自然收句；超时才切。
export ORCH_VOICE_BOUNDARY_LATE_GRACE_MS="${ORCH_VOICE_BOUNDARY_LATE_GRACE_MS:-400}"
# 事件级唇动确认（Lip-Confirm）：默认关闭（与机器人一致），参数保留供回滚。
export ORCH_LIP_CONFIRM="${ORCH_LIP_CONFIRM:-off}"
export ORCH_LIP_CONFIRM_HOLD_MS="${ORCH_LIP_CONFIRM_HOLD_MS:-800}"
export ORCH_LIP_CONFIRM_FINAL_HOLD_MS="${ORCH_LIP_CONFIRM_FINAL_HOLD_MS:-300}"
export ORCH_LIP_CONFIRM_GRACE_MS="${ORCH_LIP_CONFIRM_GRACE_MS:-600}"
export ORCH_LIP_CONFIRM_TAIL_MS="${ORCH_LIP_CONFIRM_TAIL_MS:-1500}"
export ORCH_LIP_CONFIRM_STALE_MS="${ORCH_LIP_CONFIRM_STALE_MS:-1500}"
export ORCH_LIP_CONFIRM_LIP_TAIL_MS="${ORCH_LIP_CONFIRM_LIP_TAIL_MS:-300}"
export ORCH_LIP_CONFIRM_SHORT_MS="${ORCH_LIP_CONFIRM_SHORT_MS:-1200}"
export ORCH_LIP_CONFIRM_SHORT_GRACE_MS="${ORCH_LIP_CONFIRM_SHORT_GRACE_MS:-2500}"
export ORCH_LIP_CONFIRM_SHORT_LEVEL="${ORCH_LIP_CONFIRM_SHORT_LEVEL:-0}"
export ORCH_LIP_CONFIRM_LEVEL_TOL_DB="${ORCH_LIP_CONFIRM_LEVEL_TOL_DB:-6.0}"
export ORCH_LIP_CONFIRM_COLD_DBFS="${ORCH_LIP_CONFIRM_COLD_DBFS:--45.0}"
export ORCH_LIP_CONFIRM_FLOOR_MARGIN_DB="${ORCH_LIP_CONFIRM_FLOOR_MARGIN_DB:-10.0}"
export ORCH_LIP_CONFIRM_PROFILE_N="${ORCH_LIP_CONFIRM_PROFILE_N:-5}"
# AGV 运动信号：1 = 会话初始即旁路（回放/没接信号时验证用）；
# 空 = 由客户端 set_motion / client_stats.moving 动态给。
export ORCH_AGV_MOTION="${ORCH_AGV_MOTION:-}"

# 算法 AEC 的 D 必须按设备实测；250ms 只是占位，默认仍为浏览器 AEC。
# AGV 设备首次接入后会自己测出 D 并写进下面的独立延迟记录文件。
export ORCH_AEC_DEFAULT_DELAY_MS="${ORCH_AEC_DEFAULT_DELAY_MS:-250}"
# ASR 新语音感知（语种/情绪/事件/噪声/交叠/SNR）总开关。
# 0 = 服务端不跑感知推理，state 回到原来的 5 个基础字段（省算力）。
export ORCH_ASR_PERCEPTION="${ORCH_ASR_PERCEPTION:-1}"
# ASR 分句：VAD 段尾静音收到 400ms、TurnSense「没说完」等待收到 400ms
# （代码默认 600/1000）。两者都是**每连接参数**，服务端按会话生效：
#   vad_tail_sil=400      —— 延长静音容忍，避免短停顿被提前断句；
#   turnsense_wait=400    —— incomplete 的 pending 段等 400ms 就放出。
export ORCH_ASR_VAD_TAIL_SIL="${ORCH_ASR_VAD_TAIL_SIL:-400}"
export ORCH_ASR_TURNSENSE_WAIT_MS="${ORCH_ASR_TURNSENSE_WAIT_MS:-400}"
# snr_db / 突发噪声改由 **AEC 服务在原始近端上** 计算（ASR 吃的是降噪后
# 音频，真实噪声已被抹掉）：
#   off    = 不向 AEC 开感知，继续用 ASR 的值（改动前行为）；
#   shadow = 照常查询并打对照日志，不覆盖（灰度观察）；
#   apply  = 用 AEC 的值覆盖 ASR 的（默认）。
export ORCH_AEC_PERCEPTION="${ORCH_AEC_PERCEPTION:-apply}"
# 视觉对 Omni 的开关（1=按 1s 推帧，0=**一个视频帧都不发**给 Omni）。
export ORCH_OMNI_VISION="${ORCH_OMNI_VISION:-1}"
# 送 VLM（主流 + state head）的帧**副本**叠画 face 服务的人脸框。
# 0 = 送 VLM 帧逐字节保持原路径；1 = 画框（按帧时间戳对齐 face 观测，
# 需 Pillow，缺了自动跳过画框发原帧）。只改 VLM 副本，face/raw dump 不动。
# 见 docs/vlm-face-box-replay-changes-2026-12-16.md §A。
export ORCH_VLM_BOX_DRAW="${ORCH_VLM_BOX_DRAW:-1}"
# 两阶段描述：起点全量 + 后续断句触发 / 定时触发；经 AgentAction.vlm 发送。
export ORCH_OMNI_DESCRIBE="${ORCH_OMNI_DESCRIBE:-1}"
# state head（带置信度的 E2 状态）—— 合并后端容器的 :22520。
#   0 = 完全不调，行为与今天逐字节一致（纯文本 E0）。
#   1（默认）= 调；schema §3 的枚举槽位全部由它答（独立 1s 节拍）。
export ORCH_STATE_HEAD="${ORCH_STATE_HEAD:-1}"
if [ "$ORCH_STATE_HEAD" = "1" ]; then
  _DEF_DELTA_INTERVAL=10; _DEF_DELTA_ALWAYS=0
else
  _DEF_DELTA_INTERVAL=1;  _DEF_DELTA_ALWAYS=1
fi
# VLM 描述定时触发间隔（秒）。
export ORCH_OMNI_DELTA_INTERVAL_S="${ORCH_OMNI_DELTA_INTERVAL_S:-$_DEF_DELTA_INTERVAL}"
# 定时触发是否**不看语音活动**（1=开）。
export ORCH_OMNI_DELTA_ALWAYS="${ORCH_OMNI_DELTA_ALWAYS:-$_DEF_DELTA_ALWAYS}"

export ORCH_STATE_URL="${ORCH_STATE_URL:-http://192.168.89.104:22520}"
# Jev 的**独立定时器**（秒；0 = 关，退回"跟随文本触发"的老行为）。
export ORCH_STATE_INTERVAL_S="${ORCH_STATE_INTERVAL_S:-1}"
# 每拍请求的 stage：full 才含 env.scene（schema §3 的 ENV.scene 唯一入口）。
export ORCH_STATE_STAGE="${ORCH_STATE_STAGE:-full}"
# 超时即丢弃本轮 state（文本那条不受影响）。0.8s ≈ 目标 P95 的 1.6 倍。
export ORCH_STATE_TIMEOUT_S="${ORCH_STATE_TIMEOUT_S:-0.8}"
# 送给 state head 的帧数（缺省跟 fps 自动：int(fps*2)，铺满 2s 时间轴
# —— fps=2 → 4 帧；显式给值才锁死）
export ORCH_STATE_N_FRAMES="${ORCH_STATE_N_FRAMES:-}"
# 帧距的倒数，随请求发给 state head（Flide 按 1/fps 给 video 帧打时间戳，
# 供帧间隔也由它推导。1.0 = 旧的 1fps 行为；须与 replay --omni-fps 配对）
export ORCH_STATE_FPS="${ORCH_STATE_FPS:-2.0}"
# 发前把帧长边缩到多少像素
export ORCH_STATE_MAX_PX="${ORCH_STATE_MAX_PX:-640}"
# 渲染成 `label(0.82)` 形态（0 = 只出标签）
export ORCH_STATE_CONF_IN_TEXT="${ORCH_STATE_CONF_IN_TEXT:-1}"
# Qwen3-Omni 只出自由文本槽位（FEATURE / ENV / POSITION + 一行 DESCRIPTION）。
export ORCH_TEXT_SHORT="${ORCH_TEXT_SHORT:-1}"
# **文本只出两行描述**（FEATURE / ENV，每行 ≤10 字）。
export ORCH_TEXT_DESC_ONLY="${ORCH_TEXT_DESC_ONLY:-1}"
# desc-only 的硬截断（两行关键词约 20~30 token）。
export ORCH_OMNI_DESC_ONLY_MAX_NEW_TOKENS="${ORCH_OMNI_DESC_ONLY_MAX_NEW_TOKENS:-32}"
# 槽位白名单：**默认空 = 问全套 14 题**。
export ORCH_STATE_SLOTS="${ORCH_STATE_SLOTS:-}"

# ---- 落盘位置 ----------------------------------------------------------
# 音频/视频转储在 orchdump/agv/s；DelayStore 按端口分文件，避免多实例互相覆盖。
export ORCH_LOG_LEVEL="${ORCH_LOG_LEVEL:-info}"
export ORCH_DUMP_AUDIO="${ORCH_DUMP_AUDIO:-$SHARED/orchdump/agv/s}"
export ORCH_DELAY_STORE="${ORCH_DELAY_STORE:-$SHARED/orchdump/agv/delay-$PORT.json}"
LOG_FILE="${ORCH_LOG_FILE:-$REPO/orch106-agv-$PORT.log}"
mkdir -p "$(dirname "$LOG_FILE")"
exec >>"$LOG_FILE" 2>&1
echo "=== $(date "+%F %T") 启动（pid $$，port $PORT）—— 日志 $LOG_FILE ===" >&2

SSL_CERT="${ORCH_SSL_CERT:-$REPO/certs/cert.pem}"
SSL_KEY="${ORCH_SSL_KEY:-$REPO/certs/key.pem}"
SSL_ARGS=()
if [ -f "$SSL_CERT" ] && [ -f "$SSL_KEY" ]; then
  SSL_ARGS=(--ssl-cert "$SSL_CERT" --ssl-key "$SSL_KEY")
else
  echo "⚠️ 未找到证书（$SSL_CERT）—— 将以 HTTP 启动，别的机器访问时采不到音视频" >&2
fi

echo "106 AGV 编排：IC = 进程内 vendor/interactioncore" >&2
echo "  端口            = $PORT" >&2
echo "  Agent gRPC      = $ORCH_AGENT_GRPC（每会话独立 Interact）" >&2
echo "  Omni            = $ORCH_OMNI_URL" >&2
echo "  人脸            = ${ORCH_FACE_SERVICE_URL:-本地 .so（仅单会话）}（音频 = $ORCH_FACE_AUDIO，回退 = $ORCH_FACE_AUDIO_FALLBACK，流水线在途 = $ORCH_FACE_MAX_INFLIGHT）" >&2
echo "  唇动切分        = $ORCH_LIP_CUT（武装 ${ORCH_LIP_CUT_ARM_MS}ms / 静音 ${ORCH_LIP_CUT_SILENCE_MS}ms / 冷却 ${ORCH_LIP_CUT_COOLDOWN_MS}ms / final 归属 ${ORCH_LIP_CUT_POST_FINAL_MS}ms）" >&2
echo "  唇动门控(ASR)   = $ORCH_ASR_LIP_GATE（前导 ${ORCH_ASR_LIP_PREROLL_MS}ms / 尾部 ${ORCH_ASR_LIP_HOLD_MS}ms / 链路失效 ${ORCH_ASR_LIP_STALE_MS}ms）" >&2
echo "  事件唇动确认    = $ORCH_LIP_CONFIRM（默认关闭；参数保留供回滚）" >&2
echo "  AGV 运动信号    = ${ORCH_AGV_MOTION:-动态}（运动 = 同 voice_only 的旁路语义）" >&2
echo "  声纹身份        = $ORCH_SPEAKER_VERIFY（threshold=$ORCH_SPEAKER_THRESHOLD provisional=$ORCH_SPEAKER_PROVISIONAL enroll_min=${ORCH_SPEAKER_ENROLL_MIN_S}s registry=${ORCH_SPEAKER_REGISTRY:-会话内}）" >&2
echo "  python          = $PY" >&2
echo "  音视频转储      = $ORCH_DUMP_AUDIO" >&2
echo "  延迟记录        = $ORCH_DELAY_STORE" >&2
echo "  Omni 视觉       = $ORCH_OMNI_VISION（0=不发视频帧，音频照旧）" >&2
echo "  VLM 送帧画框    = $ORCH_VLM_BOX_DRAW（1=送 VLM 帧副本叠人脸框，需 Pillow）" >&2
echo "  VLM 描述        = $ORCH_OMNI_DESCRIBE（0=关，omni 当对话方）" >&2
if [ "$ORCH_OMNI_DELTA_ALWAYS" = "0" ]; then _ALWAYS_TXT="仅静默时"; else _ALWAYS_TXT="不看语音活动"; fi
echo "  描述定时触发    = 每 ${ORCH_OMNI_DELTA_INTERVAL_S}s（${_ALWAYS_TXT}）+ 断句点各一次" >&2
echo "  ASR 分句        = VAD 尾静音 ${ORCH_ASR_VAD_TAIL_SIL}ms / TurnSense 等待 ${ORCH_ASR_TURNSENSE_WAIT_MS}ms" >&2
echo "  ASR 感知        = $ORCH_ASR_PERCEPTION（0=只出基础 5 键）" >&2
echo "  AEC 感知        = $ORCH_AEC_PERCEPTION（snr/突发噪声来源：off=AEC 关 / shadow=只记日志 / apply=覆盖 ASR）" >&2
if [ "$ORCH_STATE_HEAD" = "1" ]; then
  echo "  state head      = $ORCH_STATE_URL（超时 ${ORCH_STATE_TIMEOUT_S}s，${ORCH_STATE_N_FRAMES:-跟fps自动} 帧 @${ORCH_STATE_FPS}fps，节拍 ${ORCH_STATE_INTERVAL_S}s，stage=$ORCH_STATE_STAGE）" >&2
  echo "  E2 槽位白名单   = ${ORCH_STATE_SLOTS:-（空 = 全量 14 题）}" >&2
  echo "  文本侧          = desc-only=$ORCH_TEXT_DESC_ONLY（两行描述，上限 ${ORCH_OMNI_DESC_ONLY_MAX_NEW_TOKENS} token）" >&2
else
  echo "  state head      = 关（纯文本 E0 状态）" >&2
fi
echo "  暂停/续播渐变   = 淡出 ${ORCH_TTS_PAUSE_FADE_MS}ms / 淡入 ${ORCH_TTS_RESUME_FADE_MS}ms" >&2
echo "  打断探针        = $ORCH_IC_DECISION_PROBE" >&2
echo "  HTTPS 证书      = $SSL_CERT" >&2

exec "$PY" -u -m orchestrator.main \
  --host "${ORCH_HOST:-0.0.0.0}" --port "$PORT" \
  --downstream-mode "${ORCH_DOWNSTREAM_MODE:-omni}" \
  --log-level "$ORCH_LOG_LEVEL" "${SSL_ARGS[@]}"