#!/bin/bash
# 106 AGV 编排（移动小车）：每会话进程内 IC + 独立 Agent gRPC。
#
# 与大屏那套（run_orch_screen.sh）的区别只有三处：
#   ① 人脸服务走 106:8773（AGV 专用 CAST-ASD 实例，音频走 WAV）
#   ② Agent 用 103:50051（大屏用 102:50051）
#   ③ 端口 / 转储 / 日志 / 延迟记录全部独立，两套可同机并行
#
# 从哪个目录运行都可以；默认端口 8103。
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
# 8100/8101 = 大屏那套；8102 = 纯语音 omni-llm-server。AGV 用 8103。
PORT="${ORCH_PORT:-8103}"

# AgentService/Interact 是唯一 Agent 通道；每路会话建立独立双向 RPC。
# 与旧 IC gRPC 的 :50051 不同，这个端口现在属于独立 Agent 服务。
export ORCH_IC_MODE=inprocess
export ORCH_AGENT_GRPC="${ORCH_AGENT_GRPC:-192.168.89.103:50051}"
export ORCH_OMNI_URL="${ORCH_OMNI_URL:-wss://127.0.0.1:8006/v1/realtime?mode=video}"

# P05 barge 状态机的打断判据由 DecisionProbe 提供。
# DECISION_BASE_URL 未设时使用 IC 包默认 http://192.168.89.101:8094。
# ORCH_IC_DECISION_PROBE=0 仅用于排障：关闭后缺少探针判据。
export ORCH_IC_DECISION_PROBE="${ORCH_IC_DECISION_PROBE:-1}"
# 暂停/续播的浏览器音量渐变，0 表示关闭渐变。
export ORCH_TTS_PAUSE_FADE_MS="${ORCH_TTS_PAUSE_FADE_MS:-1000}"
export ORCH_TTS_RESUME_FADE_MS="${ORCH_TTS_RESUME_FADE_MS:-300}"

# 人脸走按 session 隔离的远端服务，避免本地 .so 的进程级状态串扰。
# AGV 用 106:8773（CAST-ASD，speaking_contract=joint-v1），大屏仍是 8768。
# 必须用 "-" 保留显式空值；ORCH_FACE_SERVICE_URL= 才会回到本地 .so。
# 本地 .so 仅适合单会话；需要时同时指定 ORCH_FACE_DB / ORCH_FACE_MODELS。
export ORCH_ENABLE_FACE="${ORCH_ENABLE_FACE:-1}"
# 8773 的音频输入是 **wav_base64 + wav_timestamp_us**（40ms 单声道 WAV），
# 不再是 8 声道裸 PCM。编排喂它的是 **AEC 之后**的音频 —— 播报回声已被
# 消掉，唇动不会被 TTS 误触发。
#   回滚：ORCH_FACE_SERVICE_URL=http://192.168.89.106:8769 \
#         ORCH_FACE_AUDIO=pcm8 ORCH_FACE_PCM8=1
export ORCH_FACE_SERVICE_URL="${ORCH_FACE_SERVICE_URL-http://192.168.89.106:8773}"
export ORCH_FACE_SERVICE_TIMEOUT_S="${ORCH_FACE_SERVICE_TIMEOUT_S:-2.0}"
# pcm8 / wav / none（缺省由 ORCH_FACE_PCM8 推导，见 config.face_audio）。
export ORCH_FACE_AUDIO="${ORCH_FACE_AUDIO:-wav}"
# wav 模式下 AEC 断流时的回退：silence = 补静音保持 25Hz（人脸/身份仍
# 工作，speaking=false）；none = 停止发帧。mic 回退会带回 TTS 回声。
export ORCH_FACE_AUDIO_FALLBACK="${ORCH_FACE_AUDIO_FALLBACK:-silence}"
# wav（8773）**流水线**：帧按视频节奏写出，**不等回执**（8773 单帧
# 45~65ms，串行发只能到 15~20Hz 且间隔随回执抖动）。在途上限只用来
# 限制积压；4 ≈ 200ms 余量，服务端慢时最多积 4 帧，不会卡住发送节拍。
export ORCH_FACE_MAX_INFLIGHT="${ORCH_FACE_MAX_INFLIGHT:-4}"
# 8PCM 门控（8768/8769）：wav 模式下**关**。录制仍由 ORCH_DUMP_PCM8 单独
# 决定要不要客户端送 8ch（dump_pcm8 默认 1），两者互不影响。
export ORCH_FACE_PCM8="${ORCH_FACE_PCM8:-0}"
export G1_FACE_DEBUG="${G1_FACE_DEBUG:-0}"

# ---- 声纹身份（宿主侧旁路；默认关）----
export ORCH_SPEAKER_VERIFY="${ORCH_SPEAKER_VERIFY:-0}"
export ORCH_SPEAKER_THRESHOLD="${ORCH_SPEAKER_THRESHOLD:-0.50}"
export ORCH_SPEAKER_PROVISIONAL="${ORCH_SPEAKER_PROVISIONAL:-0.40}"
export ORCH_SPEAKER_MODEL="${ORCH_SPEAKER_MODEL:-}"
export ORCH_SPEAKER_REGISTRY="${ORCH_SPEAKER_REGISTRY:-}"
export ORCH_SPEAKER_MIN_SPEECH_S="${ORCH_SPEAKER_MIN_SPEECH_S:-1.5}"
export ORCH_SPEAKER_ENROLL_MIN_S="${ORCH_SPEAKER_ENROLL_MIN_S:-3.0}"
# 唇动切分：8773 的多模态结论说「主说话人已停下」时，给 ASR 发一次
# is_speaking=false，把当前 VAD 段提前收尾；后续音频走下一段识别。
# 解决「说完一句、背景有人马上接话 → VAD 把两句合成一段」的问题。
#   off    = 关闭（纯 VAD，行为不变）
#   shadow = 只记「本应切在何时」的日志，不发给 ASR（灰度观察）
#   apply  = 真的切，后续音频走下一段识别
# ⚠️ 2026-12-01 回放实测，8773 的 speaking 结论**随喂帧率变化**（同一段
#    02bf：25Hz 在 11.12s 收；12.5Hz 11.76s；8.3Hz 12.60s），而编排的
#    有效帧率只有 ~10Hz，于是「说完了」晚 ~1s 才到。2026-12-03 在 8104
#    用 s-9c94 回放验证 apply：切点落在主说话人停说之后、背景段被正确
#    挡住，暂定 apply。帧率/结论时延进一步改善后再回来复验。
export ORCH_LIP_CUT="${ORCH_LIP_CUT:-apply}"
export ORCH_LIP_CUT_ARM_MS="${ORCH_LIP_CUT_ARM_MS:-240}"
# 触发静音：**必须持续** 300ms 才算切。40ms 会把用户说完后的尾音
# （呼吸/回声）切成一个新段，模型在那段上会幻觉出 "Hello"/"你。"。
# 背景人立即接话时唇动会持续 False，300ms 仍能切（s-02bf：11.12 停、
# 11.3 背景接话，11.44 切分，背景段被正确丢弃；2026-12-03 实测）。
export ORCH_LIP_CUT_SILENCE_MS="${ORCH_LIP_CUT_SILENCE_MS:-300}"
export ORCH_LIP_CUT_COOLDOWN_MS="${ORCH_LIP_CUT_COOLDOWN_MS:-800}"
# final 之后的归属窗口：这段很短的 speaking=False 归刚刚的 final，不切新段
export ORCH_LIP_CUT_POST_FINAL_MS="${ORCH_LIP_CUT_POST_FINAL_MS:-800}"

# 唇动门控（ASR 上行）：主说话人没在说时把送 ASR 的音频换成静音，
# 背景人声根本进不了 ASR（lip_cut 只是让段提前结束，背景仍会被识别）。
# 在线 VAD 是 FireRed，明确忽略 vad_energy/vad_snr —— 实测把
# vad_energy 从 -100 调到 -30，背景段照样 spk=HIGH ev=speech；只能在
# 源头静音。失败开放 + 前导缓冲见 vendor/multimodal-state-manager/multimodal_state_manager/asr/uplink.py。
#   off    = 关闭（默认；事件级门控上线后不再需要）
#   shadow = 音频照发，只统计「本应静音」的时长（灰度观察）
#   apply  = 真的送静音（一键回滚路径，代码与 env 全部保留）
export ORCH_ASR_LIP_GATE="${ORCH_ASR_LIP_GATE:-off}"
export ORCH_ASR_LIP_HOLD_MS="${ORCH_ASR_LIP_HOLD_MS:-1000}"
# 前导缓冲必须**大于唇动起说时延**。2026-12-02 用 s-261768/e1516 两场录制
# 回放实测：CAST-ASD 对这段用户语音的「开始说话」晚了 ~3s（整句 3.2s，
# 只在末尾检测到），600ms 前导会把「给我介绍」切掉，只识出「公司是干什么
# 的？」；4s 前导能补回整句，且闭门期间的背景段不受影响（门不开就不补发）。
export ORCH_ASR_LIP_PREROLL_MS="${ORCH_ASR_LIP_PREROLL_MS:-4000}"
export ORCH_ASR_LIP_STALE_MS="${ORCH_ASR_LIP_STALE_MS:-1500}"

# 事件级唇动确认（ASR VAD 段的「主说话人」归属）：
#   音频始终真实、不缓冲；ASR 自己的 VAD 划段，唇动只回答「这一段是不是
#   主说话人说的」。未确认段压住 partial/final/turnsense，tick 推给 IC 的
#   state 换成静音快照。短句用「用户自己已确认过的电平」兜底。
#   统一旁路：voice_only（没有人脸）/ moving（AGV 运动）与 off 同义 ——
#   全部 ASR 结果直接下发。设计与参数见 orchestrator/asr/lip_confirm.py。
#   off / shadow / apply（2026-12-03 起默认 apply；窗口按 s-9c94 回放收紧）。
#   冷启动（从未收到人脸观测）⇒ 挡住等唇动；曾活过后停摆才失败开放。
export ORCH_LIP_CONFIRM="${ORCH_LIP_CONFIRM:-apply}"
export ORCH_LIP_CONFIRM_HOLD_MS="${ORCH_LIP_CONFIRM_HOLD_MS:-800}"
export ORCH_LIP_CONFIRM_FINAL_HOLD_MS="${ORCH_LIP_CONFIRM_FINAL_HOLD_MS:-300}"
export ORCH_LIP_CONFIRM_GRACE_MS="${ORCH_LIP_CONFIRM_GRACE_MS:-600}"
export ORCH_LIP_CONFIRM_TAIL_MS="${ORCH_LIP_CONFIRM_TAIL_MS:-1500}"
export ORCH_LIP_CONFIRM_STALE_MS="${ORCH_LIP_CONFIRM_STALE_MS:-1500}"
export ORCH_LIP_CONFIRM_LIP_TAIL_MS="${ORCH_LIP_CONFIRM_LIP_TAIL_MS:-300}"
# 短句能量画像（阈值先按实测值给，shadow 回放后用日志校准）
export ORCH_LIP_CONFIRM_SHORT_MS="${ORCH_LIP_CONFIRM_SHORT_MS:-1200}"
export ORCH_LIP_CONFIRM_SHORT_GRACE_MS="${ORCH_LIP_CONFIRM_SHORT_GRACE_MS:-2500}"
# 1 = 短句可按电平画像直接放行；0 = 短句也只看唇动（AGV 默认 0，
# 2026-12-03 实测唇动时间精度已够，能量兜底会把句尾残段一并放行）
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
# ASR 分句：VAD 段尾静音收到 300ms、TurnSense「没说完」等待收到 400ms
# （代码默认 600/1000）。两者都是**每连接参数**，服务端按会话生效：
#   vad_tail_sil=300      —— 更早判定一段结束（final 提前 ~300ms）；
#   turnsense_wait=400    —— incomplete 的 pending 段等 400ms 就放出。
#                            （300ms 时实测尾部碎段/幻觉前缀偏多，放宽到 400）
export ORCH_ASR_VAD_TAIL_SIL="${ORCH_ASR_VAD_TAIL_SIL:-300}"
export ORCH_ASR_TURNSENSE_WAIT_MS="${ORCH_ASR_TURNSENSE_WAIT_MS:-400}"
# snr_db / 突发噪声改由 **AEC 服务在原始近端上** 计算（ASR 吃的是降噪后
# 音频，真实噪声已被抹掉）：
#   off    = 不向 AEC 开感知，继续用 ASR 的值（改动前行为）；
#   shadow = 照常查询并打对照日志，不覆盖（灰度观察）；
#   apply  = 用 AEC 的值覆盖 ASR 的（默认）。
# 出现「正常说话反复请再说」⇒ 设 shadow 重启即可秒级退回。
export ORCH_AEC_PERCEPTION="${ORCH_AEC_PERCEPTION:-apply}"
# 视觉对 Omni 的开关（1=按 1s 推帧，0=**一个视频帧都不发**给 Omni）。
# 纯语音策略设 0：音频照旧推给 Omni（仍可当听觉理解方），只是不发视频。
# ⚠️ 与 ORCH_OMNI_DESCRIBE=1 冲突：不发帧 ⇒ 帧新鲜度闸永久压住描述。
export ORCH_OMNI_VISION="${ORCH_OMNI_VISION:-1}"
# 送 VLM（主流 + state head）的帧**副本**叠画 face 服务的人脸框。
# 0 = 送 VLM 帧逐字节保持原路径；1 = 画框（按帧时间戳对齐 face 观测，
# 需 Pillow，缺了自动跳过画框发原帧）。只改 VLM 副本，face/raw dump 不动。
# 见 docs/vlm-face-box-replay-changes-2026-12-16.md §A。
export ORCH_VLM_BOX_DRAW="${ORCH_VLM_BOX_DRAW:-1}"
# 两阶段描述：起点全量 + 后续断句触发 / 定时触发；经 AgentAction.vlm 发送。
export ORCH_OMNI_DESCRIBE="${ORCH_OMNI_DESCRIBE:-1}"
# state head（带置信度的 E2 状态）—— **旁挂容器** omnillm-state-head:22520。
#   0（默认）= 完全不调，行为与今天逐字节一致（纯文本 E0）。
#   1        = 调；schema §3 的枚举槽位全部由它答（独立 1s 节拍），
#              文本只出两行描述。见下方 ORCH_TEXT_DESC_ONLY。
# 打开前先确认那边确实活着：curl -s http://<host>:22520/health
export ORCH_STATE_HEAD="${ORCH_STATE_HEAD:-0}"
# desc-only 模式下文本只是"人 / 环境"两行，10s 心跳足够；没开
# state head 时保持 1s（老行为：文本自己答全量 8 键）。
if [ "$ORCH_STATE_HEAD" = "1" ]; then
  _DEF_DELTA_INTERVAL=10; _DEF_DELTA_ALWAYS=0
else
  _DEF_DELTA_INTERVAL=1;  _DEF_DELTA_ALWAYS=1
fi
# VLM 描述定时触发间隔（秒）。主路径是 VAD 断句点触发
# （ORCH_OMNI_DESC_ON_TURN_BOUNDARY=1），这个值管两件事：
# ① 两次生成之间的最小间隔（不重叠，防止请求排队、延迟单调增长）
# ② 定时触发周期 —— 从上一轮完成起算。调小不会让断句触发变快。
export ORCH_OMNI_DELTA_INTERVAL_S="${ORCH_OMNI_DELTA_INTERVAL_S:-$_DEF_DELTA_INTERVAL}"
# 定时触发是否**不看语音活动**（1=开）：用户正在说话也按上面的间隔准时
# 触发一次（与断句点触发叠加）。设 0 只在静默时补心跳 —— desc-only 模式的
# 默认（文本不再负责动作/姿态，说话期间不需要额外 decode）。
export ORCH_OMNI_DELTA_ALWAYS="${ORCH_OMNI_DELTA_ALWAYS:-$_DEF_DELTA_ALWAYS}"

export ORCH_STATE_URL="${ORCH_STATE_URL:-http://192.168.89.104:22520}"
# Jev 的**独立定时器**（秒；0 = 关，退回"跟随文本触发"的老行为）。
# 帧历史本身就是 1Hz（帧跟着 1s 音频块发），1s 已是上限。
export ORCH_STATE_INTERVAL_S="${ORCH_STATE_INTERVAL_S:-1}"
# 每拍请求的 stage：full 才含 env.scene（schema §3 的 ENV.scene 唯一入口）。
export ORCH_STATE_STAGE="${ORCH_STATE_STAGE:-full}"
# 超时即丢弃本轮 state（文本那条不受影响）。0.8s ≈ 目标 P95 的 1.6 倍。
export ORCH_STATE_TIMEOUT_S="${ORCH_STATE_TIMEOUT_S:-0.8}"
# 送给 state head 的帧数（缺省跟 fps 自动：int(fps)+1，铺满 1s 时间轴
# —— fps=2 → 3 帧；显式给值才锁死）
export ORCH_STATE_N_FRAMES="${ORCH_STATE_N_FRAMES:-}"
# 帧距的倒数，随请求发给 state head（Flide 按 1/fps 给 video 帧打时间戳，
# 供帧间隔也由它推导。1.0 = 旧的 1fps 行为；须与 replay --omni-fps 配对）
export ORCH_STATE_FPS="${ORCH_STATE_FPS:-2.0}"
# 发前把帧长边缩到多少像素（显存/延迟的主要旋钮之一）
export ORCH_STATE_MAX_PX="${ORCH_STATE_MAX_PX:-640}"
# 渲染成 `label(0.82)` 形态（0 = 只出标签）
export ORCH_STATE_CONF_IN_TEXT="${ORCH_STATE_CONF_IN_TEXT:-1}"
# Qwen3-Omni 只出自由文本槽位（FEATURE / ENV / POSITION + 一行 DESCRIPTION）。
# **仅在 ORCH_STATE_HEAD=1 时生效** —— 没开 state head 还砍掉 5 个枚举键
# 就什么都不剩了，所以代码里两个条件是"与"关系。
export ORCH_TEXT_SHORT="${ORCH_TEXT_SHORT:-1}"
# **文本只出两行描述**（FEATURE / ENV，每行 ≤10 字）：schema §3 的
# 枚举槽位**全部**交给 state head。同样要求 ORCH_STATE_HEAD=1，且
# ORCH_STATE_SLOTS 必须为空（代码里有护栏，配错会告警并按全量处理）。
export ORCH_TEXT_DESC_ONLY="${ORCH_TEXT_DESC_ONLY:-1}"
# desc-only 的硬截断（两行关键词约 20~30 token）。
export ORCH_OMNI_DESC_ONLY_MAX_NEW_TOKENS="${ORCH_OMNI_DESC_ONLY_MAX_NEW_TOKENS:-32}"
# 槽位白名单：**默认空 = 问全套 14 题**（schema 对齐后的形态）。
# 空 / all / * = 全量；非空只作回滚用，例如
#   ORCH_STATE_SLOTS=attn.gaze,beh.activity,rel.person_count,rel.interaction
# ⚠️ 必须与 state head 容器一致（不一致 = 有槽位没人答）。
export ORCH_STATE_SLOTS="${ORCH_STATE_SLOTS:-}"

# ---- 与大屏分开的落盘位置 ----------------------------------------------
# 音频/视频转储各用一个子目录：大屏 = orchdump/s，AGV = orchdump/agv/s。
# 延迟记录也必须分开：DelayStore 是启动时整份读入、每次整份写回，两个
# 进程共用一个文件会互相覆盖对方新测到的 D（按 client_key 分键只在
# 同一个进程内有效）。
export ORCH_LOG_LEVEL="${ORCH_LOG_LEVEL:-info}"
# 一场录制收尾后默认留三个文件（见 raw_dump 模块 docstring）：
#   -raw.mkv     视频 + 8ch 原始音轨（replay 直接吃）
#   -raw8.flac   同一份 8ch，单独成文件方便抽通道/量电平（ORCH_KEEP_RAW8=0 关）
#   -aec.wav     AEC 之后的单声道 = ASR/Omni 的输入（ORCH_KEEP_AEC=0 关）
# 客户端不送 8ch 时 mkv 音轨退回单声道 AEC，仍保留 -aec.wav。
export ORCH_DUMP_AUDIO="${ORCH_DUMP_AUDIO:-$SHARED/orchdump/agv/s}"
export ORCH_DELAY_STORE="${ORCH_DELAY_STORE:-$SHARED/orchdump/agv/delay.json}"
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

echo "106 AGV 编排：IC = 进程内 vendor/interactioncore（每会话一份 Engine）" >&2
echo "  端口            = $PORT" >&2
echo "  Agent gRPC      = $ORCH_AGENT_GRPC（每会话独立 Interact）" >&2
echo "  Omni            = $ORCH_OMNI_URL" >&2
echo "  人脸            = ${ORCH_FACE_SERVICE_URL:-本地 .so（仅单会话）}（音频 = $ORCH_FACE_AUDIO，回退 = $ORCH_FACE_AUDIO_FALLBACK，流水线在途 = $ORCH_FACE_MAX_INFLIGHT）" >&2
echo "  唇动切分        = $ORCH_LIP_CUT（武装 ${ORCH_LIP_CUT_ARM_MS}ms / 静音 ${ORCH_LIP_CUT_SILENCE_MS}ms / 冷却 ${ORCH_LIP_CUT_COOLDOWN_MS}ms / final 归属 ${ORCH_LIP_CUT_POST_FINAL_MS}ms）" >&2
echo "  唇动门控(ASR)   = $ORCH_ASR_LIP_GATE（保持 ${ORCH_ASR_LIP_HOLD_MS}ms / 前导 ${ORCH_ASR_LIP_PREROLL_MS}ms / 过期 ${ORCH_ASR_LIP_STALE_MS}ms）" >&2
echo "  事件唇动确认    = $ORCH_LIP_CONFIRM（起点前 ${ORCH_LIP_CONFIRM_HOLD_MS}ms / 段末前 ${ORCH_LIP_CONFIRM_FINAL_HOLD_MS}ms / 宽限 ${ORCH_LIP_CONFIRM_GRACE_MS}ms / 尾 ${ORCH_LIP_CONFIRM_TAIL_MS}ms / 过期 ${ORCH_LIP_CONFIRM_STALE_MS}ms）" >&2
echo "  短句能量兜底    = ${ORCH_LIP_CONFIRM_SHORT_LEVEL}（0=只看唇动）短句 ${ORCH_LIP_CONFIRM_SHORT_MS}ms / 宽限 ${ORCH_LIP_CONFIRM_SHORT_GRACE_MS}ms / 偏差 ${ORCH_LIP_CONFIRM_LEVEL_TOL_DB}dB / 冷启动 ${ORCH_LIP_CONFIRM_COLD_DBFS}dBFS" >&2
echo "  AGV 运动信号    = ${ORCH_AGV_MOTION:-动态}（运动 = 同 voice_only 的旁路语义：不依赖人脸，全部 ASR 结果下发）" >&2
echo "  声纹身份        = $ORCH_SPEAKER_VERIFY（threshold=$ORCH_SPEAKER_THRESHOLD provisional=$ORCH_SPEAKER_PROVISIONAL enroll_min=${ORCH_SPEAKER_ENROLL_MIN_S}s registry=${ORCH_SPEAKER_REGISTRY:-会话内}）" >&2
echo "  python          = $PY" >&2
echo "  音视频转储      = $ORCH_DUMP_AUDIO" >&2
echo "  延迟记录        = $ORCH_DELAY_STORE" >&2
echo "  Omni 视觉       = $ORCH_OMNI_VISION（0=不发视频帧，音频照旧）" >&2
echo "  VLM 送帧画框    = $ORCH_VLM_BOX_DRAW（1=送 VLM 帧副本叠人脸框，需 Pillow）" >&2
echo "  VLM 描述        = $ORCH_OMNI_DESCRIBE（0=关，omni 当对话方）" >&2
echo "  描述阶段        = 起点 full + 每轮 turn，AgentAction.vlm 单独传递" >&2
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
