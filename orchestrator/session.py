"""会话编排 —— 把所有流水线串在一条时间轴上。

一个 ``OrchestratorSession`` 对应一路浏览器连接。它拥有：

  · SampleClock       —— 唯一时间基准（mic ingest 是唯一写入者）
  · AecClient         —— 音频清洗
  · AsrClient         —— 语音识别（结果给 downstream）
  · OmniClient        —— 音视频理解（原生音频 + 1fps 视频）
  · RefTrack          —— TTS 参考轨（AEC 的 farend）
  · TtsClient         —— 文本转语音
  · FaceWorker        —— 人脸/唇动（独立线程）
  · Downstream        —— 决策接口（本阶段用 passthrough 桩）

**音频链路顺序**：``mic → AEC → {ASR, OmniLLM}``。
AEC 只调一次，扇出在其后；**绝不两路各自调 AEC**（它是有状态流式算法，
状态会被破坏）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional

import numpy as np

from .clock import SR, AudioFrame, SampleClock
from .diagnostic_logging import (log_asr_event, log_playback_edge,
                                 log_playback_receipt)
from .protocol import MIC_CHUNK, PCM8_CHANNELS

#: 是否额外保留散装视频转储（``-face.mjpeg`` / ``-omni.mjpeg`` + tsv）。
#:
#: 默认 **关**：两者都与 ``-raw.mkv`` 里的视频**逐字节相同**（前端单路抓帧，
#: ``-c:v copy`` 原样进容器），``omni`` 那路还是 ``face`` 的子集。留着只是
#: 让视频翻倍占盘，而且 ``_dump_face`` 是整场驻留内存（133KB×20fps）。
#: 只在要做逐帧取证、且不信任容器封装时打开（`ORCH_KEEP_FACE_MJPEG=1`）。
_KEEP_FACE_MJPEG = os.environ.get("ORCH_KEEP_FACE_MJPEG", "0") == "1"

logger = logging.getLogger(__name__)

#: 事件循环看门狗：探测间隔（秒）与告警阈值（秒）。
#: 阈值取 0.5s —— 正常抖动在几十 ms 量级，真卡一下就远超这个数；
#: 定太高会漏掉「卡 1~2s 又恢复」这种（它已经足以让 ASR 丢字、Omni 断连）。
_LOOP_LAG_INTERVAL = 0.5
_LOOP_LAG_WARN = 0.5

#: `omni.last_frame_at` **不存在**时的哨兵（与"存在但为 None"区分开：
#: 前者 = 这个 client 不报帧时刻，不设闸；后者 = 一帧都没发过，按过期处理）。
_NO_FRAME_CLOCK = object()


class OrchestratorSession:
    """一路会话的编排器。

    ⚠️ 本阶段的实现边界：downstream 用 deterministic 桩（把 ASR 最终结果
    直接作为 Speak 文本），让「说话 → ASR → TTS → 播放 → AEC」能端到端
    验证。Policy/Agent 接入时只替换 downstream 实例。
    """

    def __init__(self, session_id: str, config: Dict[str, Any]) -> None:
        self.session_id = session_id
        self.config = config
        #: 感知模式（full / face_voice / voice_only），由 session.start 或环境变量决定。
        self.perception_mode: str = "full"
        #: 终端形态（large_screen / agv / desktop_screen），由会话声明或环境变量决定。
        self.terminal_kind: str = "large_screen"
        #: 当前活动（idle / navigating），由外部控制接口声明。
        self.activity: str = "idle"
        self.clock = SampleClock(SR)
        self.closed = False
        self.error: Optional[str] = None

        # 各组件由 main.py 注入（便于测试时替换）
        self.aec = None
        self.asr = None
        self.omni = None
        self.tts = None
        self.ref_track = None
        self.face_worker = None
        #: 最近一帧人脸观测（voice_only 下永远为 None；段快照会读它）
        self._last_face: Optional[dict] = None
        self.downstream = None
        #: 声纹旁路（orchestrator/speaker.py）；None = 未启用。
        self.speaker = None
        self._last_final_text = ""
        self.executor = None
        self.send_to_client = None   # Callable[[Any], Awaitable[None]]
        #: 上一次已记录/写入 IC 的实际播放状态。仅用于边沿日志去重；
        #: 不参与播放或决策逻辑。
        self._last_playback_active: Optional[bool] = None
        # 客户端能力位（session.start 的 caps）。有 ``playback_anchor`` 才
        # 会等浏览器的 armed 承诺 —— 旧客户端/存量测试没有这一位，因此
        # 完全走原来的预测路径，零回归。
        self.client_caps: set = set()

        # 音频扇出队列（AEC 输出 → ASR / OmniLLM）
        self._aec_out_q: asyncio.Queue = asyncio.Queue(maxsize=64)

        # downstream 事件队列（有界，满时按优先级丢弃）
        self._down_q: asyncio.Queue = asyncio.Queue(maxsize=512)

        # UI 显示消息队列（纯展示，满则丢；不影响控制流正确性）
        self._display_q: asyncio.Queue = asyncio.Queue(maxsize=128)

        # AEC 监听（调试/回放用）：客户端显式请求后，把 AEC 输出按块回传。
        # 有界、满则丢 —— 绝不能因为调试监听拖慢 ASR 扇出。
        self._aec_monitor = False
        self._aec_monitor_q: asyncio.Queue = asyncio.Queue(maxsize=64)
        self._aec_monitor_seq = 0
        self._aec_monitor_dropped = 0

        # 人脸信号队列（人脸线程 → asyncio，解耦同步回调）
        self._face_q: asyncio.Queue = asyncio.Queue(maxsize=256)

        # 统计
        self.stats: Dict[str, Any] = {
            "audio_chunks_in": 0,
            "audio_samples_in": 0,
            "video_face_frames": 0,
            "video_omni_frames": 0,
            "video_raw_frames": 0,
            "video_raw_dropped": 0,
            "aec_segments_out": 0,
            "aec_samples_out": 0,
            "down_dropped": 0,
            "speaker_results": 0,
            "speaker_new_ids": 0,
            "ticks": 0,
        }
        self._t_wall0 = time.monotonic()
        # 供 barge-in 用的原始 mic 旁路（不经过 AEC 的环形缓冲）
        self._raw_recent: Deque[float] = deque(maxlen=8)

        # 指标（生产环境没有观测就是瞎子）
        from .metrics import SessionMetrics
        self.metrics = SessionMetrics(session_id)
        self._mark_audio_t0: Optional[float] = None
        #: 诊断用：会话建立时刻。用来在「一直没收到音频块」时给出等待时长
        #: （见 ``_periodic_diag``）—— 那是「web 端没有 ASR 结果」的头号根因。
        self._t_audio_wait_start = time.monotonic()

        # 音频转储（仅在 ORCH_DUMP_AUDIO 设置时开启；默认零开销）
        import os as _os
        # `_dump_path` = **落在哪**（环境变量给的前缀）；`_dump_on` = **要不要落**。
        #
        # ⚠️ 这两个必须分开。早先只有 `_dump_path`，于是**任何**连进来的客户端
        #    都会触发转储 —— 包括 replay 工具。实测踩过：在 105 上跑一轮
        #    replay 验证，共享的 `orchdump/` 里就多出 `s-<sid>-mic.wav`
        #    （该会话只有音频、没有视频，所以是纯垃圾）。
        #    多人共用一台服务时，这些噪声文件会越积越多，还容易和真实
        #    录制产物混淆。
        #
        # 现在 `_dump_on` 默认 **False**，只有客户端在 `session.start` 里
        # 显式带 `record_raw=true` 才打开（见 `enable_raw_record`）。
        # 转储是"为复现而录制"，应当由**需要它的人**主动发起。
        self._dump_path = _os.environ.get("ORCH_DUMP_AUDIO") or None
        #: 总开关。环境变量 `ORCH_DUMP_FORCE=1` 可强制全开（排障用，
        #: 比如想在 replay 会话上抓一份对照数据）。
        self._dump_on = bool(_os.environ.get("ORCH_DUMP_FORCE") == "1") \
            and self._dump_path is not None
        self._dump_mic: list = []
        self._dump_aec: list = []
        #: 8 声道原始输入（``pcm8_base64``）直接**流式写盘**，不攒内存 ——
        #: 16k×8ch×int16 = 256KB/s，攒 5 分钟就是 77MB。
        #: 收尾时 ffmpeg 转 FLAC 再删 pcm 中间文件。
        self._pcm8_fh = None
        self._pcm8_path: Optional[str] = None
        self._pcm8_samples = 0
        self._pcm8_warned_len = False
        self._pcm8_task = None
        # 视频帧转储：**原样存收到的 JPEG 字节**，不做任何转码 —— 发给
        # Omni/face 的就是这些字节，存 mp4 反而有损、且丢掉逐帧时间对应。
        # 每项 (t_ms, jpeg_bytes)，会话结束时写 .mjpeg + .tsv。
        self._dump_face: list = []
        self._dump_omni: list = []
        # 原始视频转储（**边收边写盘**，见 raw_dump.py 的说明）：
        # 前端 `record_raw=true` 时启用，会话结束时与 mic.wav 合成单文件
        # 供 `orchestrator_replay.py --video` 离线复现。
        self._raw_writer = None
        self._raw_wanted = False
        #: 上一次转给 Omni 的会话时刻（毫秒）—— 见 `_maybe_feed_omni`
        self._last_omni_ms = -10 ** 9
        #: 是否把视频帧转给 OmniLLM（`ORCH_OMNI_VISION=0` 关）。
        #: 关掉后**一个帧都不发**，音频照旧 —— 见 config 的说明。
        self._omni_vision = bool(config.get("omni_vision", True))
        # ASR 触发的在途任务（turn_trigger="asr"）
        self._trigger_task: Optional[asyncio.Task] = None

        # ---- VLM 描述（起点全量 + 每轮全量）--------------------------------
        #
        # `ORCH_OMNI_DESCRIBE=1` 时 OmniLLM 不再当"对话方"，而是当**描述
        # 助手**：起点那份带细节的全量挂 IC 的 GREET（见
        # `interaction/downstream.py`，只发一次作为 Agent 的视觉背景）；
        # 之后**每一轮**（VAD 断句点 / 10s 心跳）也发**全量 8 键**，只是
        # 值压到最短。产出的文本经 `OmniDescription` 事件落进下游的
        # `_vlm` 缓存，断句时随 `on_answer` 发给 Agent。
        #
        # 为什么每轮都发全量而不是"只报变化"：增量不报的字段会一直沿用旧值
        # （`ATTENTION` 卡在「面向屏幕」就是这么来的），且模型跟不上"只报
        # 变化"这条抽象元指令。详见 `omni/describe.py` 模块文档。
        #
        # ⚠️ 这里**不持有**描述文本 —— 缓存归 `InteractionDownstream`
        #    （它才是读方，且 sink 的 getter 从它那儿取）。session 只负责
        #    "什么时候请求一次描述"。
        self._desc_enabled = bool(config.get("omni_describe", False))
        #: 在途的描述任务（与 `_trigger_task` 分开：对话触发与描述触发是
        #: **两种**触发，混在一个槽里会互相吞掉对方）
        self._desc_task: Optional[asyncio.Task] = None
        #: 每轮描述的**定时触发**间隔（秒）—— 断句触发是另一条路径，见
        #: `_on_vad_segment_end` 与 config 的说明。间隔从上一轮**完成**起算。
        self._desc_interval = float(config.get("omni_delta_interval_s", 1.0) or 1.0)
        #: 定时触发是否**不看语音活动**（默认开）：开时用户正在说话也照常按
        #: 间隔触发；关掉则只有静默时才发（2026-10-28 的旧口径）。
        self._desc_always = bool(config.get("omni_delta_always", True))
        #: 断句点是否触发一次每轮描述（默认开）。关掉即回到纯定时轮询。
        self._desc_on_turn_boundary = bool(
            config.get("omni_desc_on_turn_boundary", True))
        #: 每轮描述的 token 上限（0 = 不限）。全量 8 键约 90~120 字，给 192
        #: 留出余量；键值契约下截断只影响最后一行。
        self._desc_delta_max_new_tokens = int(
            config.get("omni_delta_max_new_tokens", 0) or 0)
        #: **帧新鲜度闸**（秒，0 = 关）。没有新鲜画面就不触发描述 ——
        #: 空画面下模型会按 8 键格式**编造**（见 config 里
        #: `omni_desc_stale_s` 的实测证据），比"保留上一份真实快照"更糟。
        _stale = config.get("omni_desc_stale_s", 5.0)
        self._desc_stale_s = 5.0 if _stale is None else float(_stale)
        #: 起点 full 因「还没帧」被压住了 —— 等第一次有新鲜帧时补发。
        #: ⚠️ 不补的话，开场摄像头还没出图的那批会话**永远没有**视觉背景轮
        #: （full 是"只发一次"的，被闸吃掉就没了）。
        self._desc_pending_full = False
        #: 闸的告警只打一次（每次"从有帧→无帧"的转变打一条，恢复后复位）
        self._desc_stale_warned = False
        #: 两段模板的 config 覆盖（空 = 用 `omni/describe.py` 的默认）。
        #: 这让 prompt 调优不用改代码 —— 见 config 的说明。
        self._desc_full_instruction = str(
            config.get("omni_describe_full_instruction", "") or "")
        self._desc_delta_instruction = str(
            config.get("omni_describe_delta_instruction", "") or "")
        # ---- state head（带置信度的 E2）----------------------------------
        #
        # 与描述**同一拍**、**并行**触发：两条链谁也不等谁，谁先到谁先写
        # 状态。`on_answer` 永远不等待它们中的任何一条。
        self._state_enabled = bool(config.get("omni_state_head", False))
        self._state_client = None
        self._state_tasks: set = set()
        #: 文本侧**只出两行描述**（FEATURE / ENV），schema 的枚举
        #: 槽位全部交给 state head。没有 state head 时强制关闭 —— 否则枚举
        #: 槽位就没人答了（与 `_desc_text_short` 同一条护栏）。
        self._desc_only = (self._state_enabled
                           and bool(config.get("omni_text_desc_only", True)))
        #: desc-only 的硬截断（0 = 不限）。
        self._desc_only_max_new_tokens = int(
            config.get("omni_desc_only_max_new_tokens", 32) or 0)
        #: state head 的**独立定时器**（秒；0 = 关，退回"跟随文本触发"）。
        self._state_interval = float(
            config.get("omni_state_interval_s", 1.0) or 0.0)
        #: 每拍用哪个 stage —— `full` 才含 `env.scene`。
        self._state_stage = str(config.get("omni_state_stage", "full") or "full")
        self._state_loop_task: Optional[asyncio.Task] = None
        #: 独立于文本的**在途**标记：state 链不再被 `_desc_inflight` 挡住。
        self._state_inflight = False
        self._state_inflight_at = 0.0
        self._state_last_done_at = 0.0
        #: 上一次请求时 `omni.last_state_frame_at` 的值 —— 帧没更新就跳过
        #: （interval 内重跑同一对帧只是白烧 GPU）。
        self._state_last_frame_at: Any = _NO_FRAME_CLOCK
        #: state head 的帧历史供帧率 —— 也是随请求发给服务端的 `fps` 字段。
        #: 旁路供帧间隔由它推导（1000/fps 毫秒），"实际帧距"与"声明 fps"
        #: 天然一致（错配 = motion 判断静默偏差，见 `omni_state_fps`）。
        self._state_fps = max(1.0, float(
            config.get("omni_state_fps", 2.0) or 2.0))
        self._state_feed_ms = int(round(1000.0 / self._state_fps))
        #: 上一次旁路供帧的会话时刻（毫秒，帧自己的时间轴）。
        self._last_state_ms: int = -self._state_feed_ms
        #: state 供帧**调试日志**（`ORCH_STATE_FEED_DEBUG=1`，默认关）。
        self._state_feed_debug = bool(
            config.get("omni_state_feed_debug", False))
        # ---- VLM 送帧画人脸框（配置见 config.py）--------------------------
        self._vlm_box_draw = bool(config.get("omni_vlm_box_draw", False))
        _vlm_wait = config.get("omni_vlm_box_wait", True)
        self._vlm_box_wait = True if _vlm_wait is None else bool(_vlm_wait)
        _vlm_timeout = config.get("omni_vlm_box_timeout_ms", 50)
        self._vlm_box_timeout_ms = max(
            0, int(50 if _vlm_timeout is None else _vlm_timeout))
        _vlm_rounds = config.get("omni_vlm_box_poll_rounds", 5)
        self._vlm_box_poll_rounds = max(
            1, int(5 if _vlm_rounds is None else _vlm_rounds))
        _vlm_hold = config.get("omni_vlm_box_hold_ms", 400)
        self._vlm_box_hold_ms = max(
            0, int(400 if _vlm_hold is None else _vlm_hold))
        #: `obs.t`（采样轴）→ `(valid, box, src_w, src_h)` 小缓存（A 精确配对）
        self._face_box_obs: Dict[int, tuple] = {}
        #: `(arrive_monotonic, valid, box, src_w, src_h)`（B 近似兜底）
        self._latest_box_obs: Optional[tuple] = None
        #: 最近一次 VLM 送帧等待人脸框的耗时（ms；画框关闭时恒 0）。
        #: 供 state/omni 返回日志随行上报 —— 请求前捕获，与这组帧最接近。
        self._last_box_wait_ms: float = 0.0
        self._vlm_box_tasks: set = set()
        #: 客户端在 session.start 显式带 vlm_debug=true 时才回传调试消息
        self._vlm_debug = False
        #: 仅 vlm_debug：vlm.frame 的自增 frame_id（对齐回放的帧身份）
        self._vlm_frame_seq = 0
        #: 触发本轮描述时最后真正进 Omni KV 的帧 id（仅 vlm_debug；读走即清）
        self._desc_source_frame_id: Optional[int] = None
        #: 本轮描述触发时最近一次送帧等框耗时（ms；随「描述完成」日志上报）
        self._desc_box_wait_ms: float = 0.0
        from .omni.state_schema import parse_slots
        _slots_raw = str(config.get("omni_state_slots", "") or "")
        if self._desc_only and parse_slots(_slots_raw):
            # 文本已经不答枚举了，白名单留着就会出现"E2 没问、文本也没答"
            # 的空洞。以全量为准并告警（配置错了要看得见）。
            logger.warning("[%s] ORCH_TEXT_DESC_ONLY=1 时 ORCH_STATE_SLOTS 必须为空 "
                           "—— 已忽略 %r，按全量问", self.session_id, _slots_raw)
            _slots_raw = ""
        self._state_slots = parse_slots(_slots_raw)
        if self._state_enabled:
            from .omni.state_client import StateClient
            self._state_client = StateClient(
                config.get("omni_state_url", "http://127.0.0.1:22520"),
                timeout_s=float(config.get("omni_state_timeout_s", 0.8) or 0.8),
                n_frames=config.get("omni_state_n_frames"),
                max_px=int(config.get("omni_state_max_px", 640) or 0),
                fail_threshold=int(config.get("omni_state_fail_threshold", 5) or 5),
                cooldown_s=float(config.get("omni_state_cooldown_s", 30.0) or 30.0),
                # 白名单**每次请求都带给服务端**（见 `StateClient.slots`）：
                # 只有编排侧知道"文本省掉了哪几项"，服务端照它问即可。
                slots=_slots_raw,

                fps=self._state_fps,
                box_draw=self._vlm_box_draw,
            )
            logger.info("[%s] state head 已启用（%s，超时 %.2fs，%d 帧，"
                        "fps=%.1f（供帧 %dms），节拍 %s，stage=%s，槽位=%s）",
                        self.session_id, self._state_client.url,
                        self._state_client.timeout_s, self._state_client.n_frames,
                        self._state_fps, self._state_feed_ms,
                        ("%.2fs" % self._state_interval
                         if self._state_interval > 0 else "跟随文本"),
                        self._state_stage,
                        ",".join(sorted(self._state_slots)) or "全量")
        #: 文本侧只出自由文本槽位（`FEATURE` / `ENV` / `POSITION` + 一行
        #: `DESCRIPTION`），枚举槽位交给 state head。**必须两个条件都成立**：
        #: `ORCH_TEXT_SHORT` 是"想短"，state head 是"有人补那 5 个键"。
        #: `_desc_full_instruction` 显式给了值时优先用显式的（调 prompt 用）。
        self._desc_text_short = (
            self._state_enabled
            and bool(config.get("omni_text_short", True)))
        #: 已经为哪个 VAD 段发过断句触发的描述。段关闭的证据今天只有
        #: `2pass-offline` 到达，但同一次关闭可能来多条 offline（`is_final`
        #: 之外还有收尾帧），所以要去重 —— 否则一次断句发两次 decode。
        self._desc_last_segment_id = -1
        #: 滚动循环的任务（对话开始后常驻，会话结束时取消）
        self._desc_loop_task: Optional[asyncio.Task] = None
        #: 滚动是否已经启动（GREET 那次起点描述是起点 —— 见
        #: `request_omni_description`）
        self._desc_started = False
        #: 是否有一轮描述**正在生成**（`response.done` 到之前为 True）。
        #: 滚动循环靠它保证**不重叠**（不重叠 = 不自激，见 `_desc_loop`）
        self._desc_inflight = False
        #: 在途那一轮的发出时刻（算"在途超时"用）
        self._desc_inflight_at = 0.0
        #: 上一轮描述**结束**的时刻 —— 下一轮的间隔从这里算
        self._desc_last_done_at = 0.0
        #: 最近一次**检测到用户在说话**的时刻（monotonic，0 = 还没说过）。
        #: 心跳只在**静默**时才发：有语音输入时主路径（VAD 断句点）已经在
        #: 触发描述，再叠一条定时心跳纯属重复 decode —— 见 `_desc_loop`。
        self._last_speech_at = 0.0
        #: **本轮**（我们主动触发的这一轮）是不是描述轮。
        #:
        #: `main.py` 的 `on_omni_event` 靠它把 `response.done` 分流成
        #: `OmniDescription` 而不是 `OmniResponseDone` —— 我们只能从
        #: "是我们请求的"推出这一轮是描述（服务端不区分，见 plan）。
        self._omni_stage = ""

        # 回声消除模式：browser | service | off（可被 session.start 覆盖）
        self.aec_mode = str(config.get("aec_mode") or "browser")
        # 声学延迟：优先用该设备的历史记录，没有则用配置默认值
        self._delay_store = None
        self._client_key = "default"
        # ⚠️ 只在**键缺失**时兜底，不用 `or`：`or` 会把合法的 0 变成 250
        # （0 是 falsy），让 config 里显式设的 0 失效。
        _dd = config.get("aec_default_delay_ms")
        self.delay_default_ms = float(250.0 if _dd is None else _dd)
        self.delay_source = "default"
        self._last_stats_push = 0.0
        # 参考轨落位锚点：response_id → 浏览器**承诺**的起播会话采样位置。
        # 浏览器在 tts.start 之后立刻回 ``playback{phase:'armed'}``，
        # 执行器等这个值来 place()。等不到就退回预测（见 _resolve_play_at）。
        self._armed: Dict[str, int] = {}
        self._armed_evt: Dict[str, asyncio.Event] = {}
        # 暂停回执：response_id → 浏览器实测**已播**采样数（16k 基准）。
        # 软打断（tts.pause）后用它把参考轨裁到"真正播出过"的位置，
        # 续播时再从这里接着落位。
        self._paused_played: Dict[str, int] = {}
        self._paused_evt: Dict[str, asyncio.Event] = {}
        self.anchor_source = "none"      # ack | predicted | none
        self.anchor_delta_ms = 0.0
        # 视频帧时刻是否已经退到宽松映射（每会话只记一次 INFO，避免刷屏）
        self._ts_loose_logged = False
        # 播放提前量（前端起播预留的时间）—— 校准时要从中扣除
        _pd = config.get("playback_delay_ms")
        self.playback_delay_ms = int(200 if _pd is None else _pd)
        # 进行中的校准会话
        self._cal = None
        # ASR 流式文本的累积缓冲。
        # 2pass-online 给的是**增量片段**（"今天"/"吃饭"/"了吗"），必须自己
        # 拼接；2pass-offline 到达时用它覆盖并清空。
        self._asr_online_text = ""
        #: 上次**推给 IC** 的 ASR 状态快照 —— 「变化才推」的去重键。
        #: ⚠️ 没有它，归零那一刻就没人通知 IC：ASR 消息只在说话时才有，
        #:    静音时状态被 tick 清了，却没有任何推送 → IC 的 `说`/`抢`
        #:    永远停在最后一帧（比如 HIGH），SOP 06 判定跟着错。
        self._last_asr_pushed: Optional[dict] = None
        #: 上次**推给 UI** 的 ASR 文字。UI 要保留最后一句字幕（不随内部
        #: `transcript` 归零而消失），直到下一句开始才被替换。
        self._last_asr_text = ""

        # ---- 唇动切分（多模态「主说话人已停下」→ 强制 ASR 段收尾）----
        #
        # 纯 VAD 只管「能量停了多久」：说完一句、背景有人马上接话时会把
        # 两句话合成一段（转写串话、turn_complete 打在错的地方）。8773 的
        # joint-v1 speaking 是**主说话人**的音视频结论，用它补一刀。
        # 三档：off（默认，行为不变）/ shadow（只记「本应切在何时」）/
        # apply（真发 is_speaking=false）。规则与实测见 asr/lip_cut.py。
        from .asr.lip_cut import (
            FaceSpeakerArbiter, FaceSwitchVerdict, LipCutGate,
            SpeakingFaceTracker,
        )
        self._lip_cut_mode = str(
            config.get("lip_cut") or "off").strip().lower()
        if self._lip_cut_mode not in ("off", "shadow", "apply"):
            self._lip_cut_mode = "off"
        # ⚠️ 用「键缺失才兜底」而不是 `or`：显式的 0（=收到第一帧静音就切）
        #    是合法配置，`or` 会把它变成默认值。
        def _lc(key: str, default):
            v = config.get(key)
            return default if v is None else v
        self._lip_cut_gate = LipCutGate(
            arm_ms=int(_lc("lip_cut_arm_ms", 240)),
            silence_ms=int(_lc("lip_cut_silence_ms", 40)),
            cooldown_s=float(_lc("lip_cut_cooldown_ms", 800)) / 1000.0,
            post_final_ms=int(_lc("lip_cut_post_final_ms", 800)),
            switch_ms=int(_lc("lip_cut_switch_ms", 200)),
        )
        #: 逐脸 speaking → 换人判定（不看静音时长）。见
        #: ``asr/lip_cut.SpeakingFaceTracker``：同一个人停顿/抖动不切，
        #: 换成另一张脸在说才切。
        self._speaker_face = SpeakingFaceTracker()
        #: 换人判定窗口：门重新打开时先压住 preroll，人脸/声纹投票后
        #: 再决定「先切后发」还是「直接接上」。
        self._lip_hold_decide_ms = int(_lc("lip_hold_decide_ms", 0))
        self._lip_face_confirm_ms = int(
            _lc("lip_hold_face_confirm_ms", 160))
        self._lip_face_close_hold_ms = int(
            _lc("lip_face_close_hold_ms", 160))
        self._face_overlap_confirm_ms = int(
            _lc("face_overlap_confirm_ms", 160))
        #: 多脸协议（robot-multi-v2）：逐脸 speaking 仲裁换人 / 重叠。
        self._face_arbiter = FaceSpeakerArbiter(
            overlap_confirm_ms=self._face_overlap_confirm_ms,
            close_hold_ms=self._lip_face_close_hold_ms,
            switch_confirm_ms=self._lip_face_confirm_ms,
        )
        #: 当前 ASR 段是否出现过确认的多人重叠（段级粘滞，final 后清）。
        self._seg_overlap = False
        #: 判定窗口外确认的换人 verdict：等窗口打开再消费。
        self._pending_face_switch: Optional[str] = None
        self._decide_active = False
        self._decide_deadline = 0.0
        self._decide_face = False
        self._decide_face_track: Optional[str] = None
        self._decide_prev: Optional[str] = None
        self._face_verdict = FaceSwitchVerdict(
            confirm_ms=self._lip_face_confirm_ms)
        self.stats["decide_switch"] = 0
        self.stats["decide_same"] = 0
        #: 当前 ASR 段是否活跃（收到过 2pass-online、尚未 offline）。
        #: 段已经关了还发 is_speaking=false 会得到空 final，把状态清零。
        self._asr_seg_active = False
        #: 人脸/声纹两路切分共用：切一次后的冷却，防止 200ms 内连切两刀。
        self._last_cut_wall = float("-inf")
        self._cut_cooldown_s = 0.8
        #: 本段的起始人脸快照（段开始时记录，final 时带进 AsrDisplay）。
        self._seg_face: Optional[dict] = None
        #: 段号 → 人脸快照（声纹结果晚到，补 display 时用）。只留最近 16 段。
        self._asr_face_by_seq: Dict[int, dict] = {}
        #: 宿主侧 ASR 段序号（服务端切分后 index 可能重置，display/声纹
        #: 回填不能依赖它）。
        self._asr_seq = 0
        #: 声纹换人切分（没有人脸时用；见 asr/spk_cut.py）。
        self._voice_cut = None
        self._voice_cut_mode = "off"
        #: 最近一次声纹换人候选时刻（会话采样轴），供人脸确认换人时做切点。
        self._voice_boundary_t: Optional[int] = None
        self._voice_boundary_sim: Optional[float] = None
        self._voice_boundary_hold_ms = int(
            _lc("voice_boundary_hold_ms", 1600))
        self._voice_boundary_lead_ms = int(
            _lc("voice_boundary_lead_ms", 250))
        self._voice_boundary_face_wait_ms = int(
            _lc("voice_boundary_face_wait_ms", 800))
        #: 声纹候选切点暂压：发现候选后先扣住后续 ASR 上行，等人脸裁决
        #: 换人/重叠；确认换人时在候选样本点切分并把扣住的音频归下一段。
        self._vb_hold = False
        self._vb_boundary = 0
        self._vb_deadline = 0.0
        #: 人脸已确认换人、正等声纹候选补到时记录新 track（否则为 None）。
        self._vb_face_track: Optional[str] = None
        self._vb_buf: Deque[np.ndarray] = deque()
        self._vb_buffered = 0
        self.stats["voice_boundary_cut"] = 0
        self.stats["voice_boundary_release"] = 0
        #: 切分补偿的前瞻缓冲（见 ``_push_asr``）。只在有人脸/声纹**真**
        #: 切分时启用：换人事件总比真实边界晚 0.3~0.8s，而 ASR 不能撤回
        #: 已发送的音频；扣住最近 lookahead_ms 不发，切分点就落在边界上，
        #: 扣住的尾音进入下一段（「上一句把最后 300ms 让给下一句」）。
        self._cut_la_target_ms = int(_lc("lip_cut_lookahead_ms", 300))
        self._cut_la_samples = 0
        self._cut_la_buf: Deque[np.ndarray] = deque()
        self._cut_la_buffered = 0
        if self._lip_cut_mode == "apply":
            self._cut_la_samples = max(
                0, self._cut_la_target_ms) * SR // 1000
        self.stats["lip_cut_fired"] = 0
        self.stats["lip_cut_shadow"] = 0
        self.stats["segment_cut_fired"] = 0
        self.stats["voice_cut_shadow"] = 0

        # ---- 唇动门控（ASR 上行：主说话人没在说 → 送静音）----------------
        #
        # 背景人声的根本问题是「不该被 ASR 看到」：在线 VAD 是 FireRed，
        # 明确忽略 vad_energy/vad_snr（实测 -100→-30 背景段照样
        # spk=HIGH ev=speech），段级能量门只抹文本、不动感知状态。
        # 所以把「主说话人没在说」的音频在送 ASR 前换成静音。
        # 三档见 asr/lip_gate.py；默认 off（其他部署行为不变）。
        from .asr.lip_gate import LipAsrGate
        self._lip_gate = LipAsrGate(
            mode=str(config.get("asr_lip_gate") or "off"),
            hold_ms=int(_lc("asr_lip_hold_ms", 1000)),
            preroll_ms=int(_lc("asr_lip_preroll_ms", 600)),
            stale_ms=int(_lc("asr_lip_stale_ms", 1500)),
            decide_ms=int(_lc("lip_hold_decide_ms", 0)),
        )
        if self._lip_gate.mode == "off":
            self._lip_gate = None

        # ---- 事件级唇动确认（ASR 段归属；与上面的音频门控互补）------------
        #
        # 音频始终真实、不缓冲；ASR 自己的 VAD 划段，唇动只回答「这一段
        # 是不是主说话人说的」。未确认段的 partial/final/turnsense 不下发，
        # tick 推给 IC 的 state 换成静音快照。默认 off（其他部署不变）。
        # 统一旁路：off / voice_only（没有人脸）/ moving 是同一条路径。
        from .asr.lip_confirm import LipConfirmGate
        self._lip_confirm_mode = str(
            config.get("lip_confirm") or "off").strip().lower()
        self._lip_confirm: Optional[LipConfirmGate] = None
        if self._lip_confirm_mode in ("shadow", "apply"):
            self._lip_confirm = LipConfirmGate(
                mode=self._lip_confirm_mode,
                hold_ms=int(_lc("lip_confirm_hold_ms", 2500)),
                final_hold_ms=int(_lc("lip_confirm_final_hold_ms", 800)),
                grace_ms=int(_lc("lip_confirm_grace_ms", 600)),
                tail_ms=int(_lc("lip_confirm_tail_ms", 1500)),
                stale_ms=int(_lc("lip_confirm_stale_ms", 1500)),
                lip_tail_ms=int(_lc("lip_confirm_lip_tail_ms", 1000)),
                short_ms=int(_lc("lip_confirm_short_ms", 1200)),
                short_grace_ms=int(_lc("lip_confirm_short_grace_ms", 2500)),
                short_level=(str(_lc("lip_confirm_short_level", True)).strip()
                             .lower() not in ("0", "false", "off", "")),
                level_tol_db=float(_lc("lip_confirm_level_tol_db", 6.0)),
                cold_dbfs=float(_lc("lip_confirm_cold_dbfs", -45.0)),
                floor_margin_db=float(
                    _lc("lip_confirm_floor_margin_db", 10.0)),
                profile_n=int(_lc("lip_confirm_profile_n", 5)),
                tag=self.session_id,
            )
        #: 暂挂中的 final（等迟到唇动 / 短句宽限）；放行或丢弃时清空。
        self._asr_pending_final: Optional[Dict[str, Any]] = None
        #: AGV 运动状态：true ⇒ 完全不依赖人脸（与 off 同义）。
        self._agv_moving = False
        _am = config.get("agv_motion")
        if _am not in (None, "", False, 0):
            _mv = bool(_am) if isinstance(_am, bool) else (
                str(_am).strip().lower() not in ("", "0", "false", "off", "no"))
            if _mv:
                self._agv_moving = True
                if self._lip_confirm is not None:
                    self._lip_confirm.set_motion(True)
                if self._lip_gate is not None:
                    self._lip_gate.set_motion(True)

        # ---- AEC 感知（snr_db / noise.burst 的权威来源）------------------
        #
        # ASR 服务吃的是**降噪后**的音频，那里算出的 SNR 天然偏乐观、突发
        # 噪声也被 SE 抹掉。AEC 服务能在**原始近端**上算同样的两项（协议见
        # docs/web_service_protocol.md「流中感知查询」），所以改由它提供。
        # 三档见 config.aec_perception（off / shadow / apply）。
        self.aec_perception_mode = str(
            config.get("aec_perception") or "off").strip().lower()
        if self.aec_perception_mode not in ("off", "shadow", "apply"):
            self.aec_perception_mode = "off"
        #: 查询游标（AEC 送样时间轴，毫秒）——**只增**，成功才推进。
        self._perc_cursor_ms = 0
        self._perc_win_ms = 300       # 与服务的批次阈值一致
        self._perc_guard_ms = 400     # 300ms 批次 + 推理余量
        #: 最近的窗口结果：{start_ms, end_ms, snr_db, burst, burst_type, gated}
        self._perc_windows: Deque[Dict[str, Any]] = deque()
        self._perc_fail_streak = 0
        self._perc_stuck_since: Optional[float] = None
        self._perc_done = 0
        self._perc_bad = 0
        #: 自适应噪底（dBFS）与最近 10s 的 100ms 块电平：既用于「静音窗
        #: 剔除」（近端没语音的窗口 SNR 天然低），也用于事件门控的短句
        #: 能量画像（final 到达时段内音频往往已 2~3s 旧）。
        #: 直接采纳低 SNR 静音窗会被 IC 当成「话被噪声盖住」。
        self._perc_noise_floor_db: Optional[float] = None
        self._perc_rms: Deque[tuple] = deque()
        self._perc_log_key = None
        self._perc_logged_at = 0.0

        # ---- 实时 ERLE：**按每次播报独立统计** ----
        # ⚠️ 早先的实现有 bug：mic 能量只在播放窗口累加，而 AEC 输出能量
        # 无条件累加 —— 两者的门控条件不同，比值根本不是"回声消除了多少"，
        # 而是"播放期能量 / 全程能量"。空闲时间一长分母无限增长，ERLE 会
        # 一路漂到 -40dB 并卡住，且新配置的影响被历史累积稀释到看不见。
        #
        # 现在：一次播报 = 一个测量窗口。窗口开始时清零，结束时结算。
        self._erle_active = False      # 当前是否处于测量窗口
        self._erle_windows = []        # 已完成窗口的 ERLE(dB)
        self._erle_cur_mic = 0.0
        self._erle_cur_aec = 0.0
        self._erle_idle_since = 0.0    # 播放结束后的静默起点（用于收窗）

    # ------------------------------------------------------------------ #
    #  感知模式 / 运动信号（统一旁路的两个入口）
    # ------------------------------------------------------------------ #

    def bind_perception_mode(self) -> None:
        """感知模式解析完成后调用一次（main.build_session）。

        统一开关的落点：``voice_only`` 等没有脸的模式 ⇒ 与
        ``ORCH_LIP_CONFIRM=off`` 逐项一致 —— 全部 ASR 结果直接下发。
        即使共享 env 里误配了 ``apply`` 也不会生效。
        """
        from .perception import uses_face

        if uses_face(self.perception_mode):
            return
        if self._lip_confirm is not None:
            self._lip_confirm.disable(
                f"perception_mode={self.perception_mode}")
        if self._lip_gate is not None:
            # 音频门控回滚路径同样旁路（运动时可能没有人脸）。
            self._lip_gate.set_motion(True)
        logger.info("[%s] 感知模式 %s 没有人脸 ⇒ 唇动确认旁路，"
                    "全部 ASR 结果直接下发", self.session_id,
                    self.perception_mode)

    def setup_voice_cut(self, cfg) -> None:
        """按配置启用声纹换人切分（必须在 ``self.speaker`` 建好之后调用）。

        ``auto`` 的语义：**没有人脸的模式（voice_only）**自动 apply；
        有脸的模式保持 off —— 那边由人脸切换/静音切分负责，声纹只做 ID。
        """
        from .perception import uses_face

        mode = str(getattr(cfg, "speaker_cut", "off") or "off").lower()
        if mode not in ("off", "shadow", "apply", "auto"):
            mode = "off"
        face_mode = uses_face(self.perception_mode)
        if face_mode:
            # 有人脸模式：换人裁决只认人脸逐脸 speaking；声纹检测器只做
            # **换人边界观察员**（记录候选时刻/相似度，不直接切句）。
            if mode == "apply":
                logger.warning(
                    "[%s] 有人脸模式 %s 不直接用声纹切分（apply 降为观察）",
                    self.session_id, self.perception_mode)
            self._voice_cut_mode = "boundary"
            mode = "boundary"
        else:
            if mode == "auto":
                mode = "apply"
            self._voice_cut_mode = mode
            # 声纹切分同样受益于前瞻缓冲：检测到换人时音频已越过边界。
            if mode == "apply" and self._cut_la_target_ms > 0:
                self._cut_la_samples = max(
                    self._cut_la_samples, self._cut_la_target_ms * SR // 1000)
            if mode == "off":
                return
        try:
            ext = self.speaker.ext if self.speaker is not None else None
            if ext is None:
                from .speaker import _SERVICE
                ext = _SERVICE.extractor(cfg.speaker_model,
                                         cfg.speaker_threads)
            from .asr.spk_cut import VoiceChangeDetector
            loop = asyncio.get_running_loop()

            def _on_change(t_sample: int) -> None:
                try:
                    loop.call_soon_threadsafe(
                        lambda: asyncio.ensure_future(
                            self._on_voice_change(int(t_sample))))
                except RuntimeError:
                    pass

            self._voice_cut = VoiceChangeDetector(
                cfg, extractor=ext, on_change=_on_change,
                session_id=self.session_id)
            if face_mode:
                logger.info(
                    "[%s] 声纹换人边界观察已启用（不直接切分）",
                    self.session_id)
            self._cut_cooldown_s = max(
                self._cut_cooldown_s,
                float(cfg.speaker_cut_cooldown_ms) / 1000.0)
        except Exception as exc:  # noqa: BLE001
            logger.error("[%s] 声纹切分启用失败，已禁用: %s",
                         self.session_id, exc)
            self._voice_cut = None
            self._voice_cut_mode = "off"

    async def _on_voice_change(self, t_sample: int) -> None:
        if self._voice_cut_mode == "shadow":
            self._voice_boundary_t = int(t_sample)
            sim = None
            if self._voice_cut is not None:
                sim = self._voice_cut.gate.last_sim
            self._voice_boundary_sim = sim
            self.stats["voice_cut_shadow"] += 1
            logger.info(
                "[%s] 声纹换人边界(shadow)：t=%.2fs sim=%s（本应在此刻收尾 "
                "ASR 段，未执行）", self.session_id, t_sample / SR,
                "-" if sim is None else f"{sim:.2f}")
            if self._voice_cut is not None:
                self._voice_cut.resume()
            return
        if self._voice_cut_mode == "boundary":
            await self._on_voice_boundary(t_sample)
            return
        ok = await self._fire_segment_cut("voice-change", t_sample)
        if not ok and self._voice_cut is not None:
            # 被段状态/冷却拒绝：继续观察，别把本段剩下的换人也漏掉。
            self._voice_cut.resume()

    async def _on_voice_boundary(self, t_sample: int) -> None:
        """有人脸模式：声纹只提供换人候选**切点**，等逐脸 speaking 确认。

        候选点出现时立刻压住后续上行音频（不丢样本、不改时间轴），
        等人脸仲裁给出换人 verdict：
          · 确认换人 → 先把候选点之前的音频送完，再 cut_segment（切点
            精确落在声纹候选点），候选点之后的音频作为下一段开头；
          · 判出重叠/超时未确认 → 把压住的音频原样接回当前段，不切分。
        """
        sim = None
        if self._voice_cut is not None:
            sim = self._voice_cut.gate.last_sim
        self._voice_boundary_t = int(t_sample)
        self._voice_boundary_sim = sim
        if self._voice_cut is not None:
            self._voice_cut.resume()
        lead_s = max(0, self._voice_boundary_lead_ms) * SR // 1000
        if self._vb_hold and self._vb_face_track is not None:
            # 人脸已经先确认了换人，这里候选补到：立刻按候选点切分。
            self._vb_boundary = max(0, int(t_sample) - lead_s)
            logger.info(
                "[%s] 人脸已确认换人（%s），声纹边界候选补到：检测=%.2fs "
                "切点=%.2fs（提前 %dms） sim=%s → 立即切分",
                self.session_id, self._vb_face_track, t_sample / SR,
                self._vb_boundary / SR, self._voice_boundary_lead_ms,
                "-" if sim is None else f"{sim:.2f}")
            await self._finish_voice_boundary_switch(self._vb_face_track)
            return
        if (self._vb_hold or not self._asr_seg_active
                or self._lip_cut_mode != "apply" or self._seg_overlap
                or self.asr is None):
            logger.info(
                "[%s] 声纹换人边界(观察)：t=%.2fs sim=%s（跳过：hold=%s "
                "段活跃=%s overlap=%s）", self.session_id, t_sample / SR,
                "-" if sim is None else f"{sim:.2f}", self._vb_hold,
                self._asr_seg_active, self._seg_overlap)
            return
        gate = self._lip_gate
        # 判定窗口里压住的音频先收进暂压队列，并取消窗口（改由声纹候选
        # 切点 + 人脸 verdict 决定归属）。
        if gate is not None:
            self._decide_active = False
            self._decide_face = False
            self._decide_face_track = None
            for c in gate.flush_pending():
                x = np.asarray(c, dtype=np.float32)
                self._vb_buf.append(x)
                self._vb_buffered += int(x.size)
            # 暂压期间强制开门，避免门控再进判定窗扣住块（会脱离暂压队列）。
            gate.set_force_open(True)
        self._vb_hold = True
        self._vb_face_track = None
        self._vb_boundary = max(0, int(t_sample) - lead_s)
        self._vb_deadline = time.monotonic() + (
            max(0, self._voice_boundary_hold_ms) / 1000.0)
        logger.info(
            "[%s] 声纹换人边界候选：检测=%.2fs 切点=%.2fs（提前 %dms）"
            " sim=%s → 暂压 ASR 上行 %dms，等人脸确认换人",
            self.session_id, t_sample / SR, self._vb_boundary / SR,
            self._voice_boundary_lead_ms,
            "-" if sim is None else f"{sim:.2f}",
            self._voice_boundary_hold_ms)

    async def _begin_wait_voice_boundary(self, track: Optional[str]) -> None:
        """人脸先确认换人、声纹候选尚未到达：暂压音频等候选补到。

        声纹滑窗检测有固有滞后（典型 300ms），人脸确认常先到；不能因为
        候选还没出现就永久放弃切分。暂压期间候选到达 → 按候选点切分；
        超时/重叠 → 原样释放回当前段，不切分。
        """
        self._pending_face_switch = None
        if (not self._asr_seg_active or self._seg_overlap
                or self.asr is None):
            logger.info(
                "[%s] 人脸换人确认（%s），但段不可用/重叠 → 暂不切分",
                self.session_id, track or "-")
            return
        gate = self._lip_gate
        if gate is not None:
            self._decide_active = False
            self._decide_face = False
            self._decide_face_track = None
            for c in gate.flush_pending():
                x = np.asarray(c, dtype=np.float32)
                self._vb_buf.append(x)
                self._vb_buffered += int(x.size)
            gate.set_force_open(True)
        self._vb_hold = True
        self._vb_face_track = track
        self._vb_boundary = int(self.asr.samples_sent)
        self._vb_deadline = time.monotonic() + (
            max(0, self._voice_boundary_face_wait_ms) / 1000.0)
        logger.info(
            "[%s] 人脸换人确认（%s），等待声纹边界候选 %dms"
            "（暂压 ASR 上行，候选到达后按候选点切分）",
            self.session_id, track or "-",
            self._voice_boundary_face_wait_ms)

    async def _route_asr_chunks(self, chunks) -> None:
        """送往 ASR 的音频统一入口：声纹候选暂压期间先入缓冲。"""
        for c in chunks:
            x = np.asarray(c, dtype=np.float32)
            if x.size == 0:
                continue
            if self._vb_hold:
                self._vb_buf.append(x)
                self._vb_buffered += int(x.size)
            else:
                await self._push_asr(x)

    async def _release_voice_boundary(self, reason: str) -> None:
        """撤销候选切点：压住的音频按原顺序接回当前段。"""
        if not self._vb_hold:
            return
        self._vb_hold = False
        self._vb_face_track = None
        self._vb_deadline = 0.0
        self.stats["voice_boundary_release"] += 1
        logger.info("[%s] 声纹候选切点撤销（%s）：暂压 %.2fs 音频接回当前段",
                    self.session_id, reason, self._vb_buffered / SR)
        buf = list(self._vb_buf)
        self._vb_buf.clear()
        self._vb_buffered = 0
        if self._lip_gate is not None:
            self._lip_gate.set_force_open(
                bool(self._seg_overlap and self._asr_seg_active))
        for c in buf:
            await self._push_asr(c)

    async def _finish_voice_boundary_switch(self, track: Optional[str]) -> None:
        """人脸确认顺序换人：在声纹候选样本点切分。

        ASR 已发送到 ``asr.samples_sent``；暂压缓冲从该点开始。把
        ``samples_sent..vb_boundary`` 这一段送出去后立刻 cut_segment，
        剩余暂压音频成为下一段开头 —— 切点 = 声纹候选点，不受人脸
        speaking 识别滞后影响。
        """
        if not self._vb_hold:
            return
        if track is None:
            track = self._vb_face_track
        self._vb_hold = False
        self._vb_face_track = None
        self._vb_deadline = 0.0
        if self._lip_gate is not None:
            self._lip_gate.set_force_open(
                bool(self._seg_overlap and self._asr_seg_active))
        if self.asr is None or not self._asr_seg_active:
            logger.info("[%s] 声纹候选切点：ASR 段不活跃，接回音频", self.session_id)
            buf = list(self._vb_buf)
            self._vb_buf.clear()
            self._vb_buffered = 0
            for c in buf:
                await self._push_asr(c)
            return
        sent = int(self.asr.samples_sent)
        boundary = max(sent, int(self._vb_boundary))
        # 从暂压队列取出 prefix_n 个样本（可拆分块）先送当前段。
        prefix_n = min(boundary - sent, self._vb_buffered)
        prefix_chunks = []
        while prefix_n > 0 and self._vb_buf:
            head = self._vb_buf[0]
            if head.size <= prefix_n:
                prefix_chunks.append(self._vb_buf.popleft())
                self._vb_buffered -= head.size
                prefix_n -= head.size
            else:
                prefix_chunks.append(head[:prefix_n])
                self._vb_buf[0] = head[prefix_n:]
                self._vb_buffered -= prefix_n
                prefix_n = 0
        for c in prefix_chunks:
            await self._push_asr(c)
        try:
            ok = await self.asr.cut_segment()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 声纹候选切分发送失败：%s", self.session_id, exc)
            ok = False
        if ok:
            now = time.monotonic()
            self._last_cut_wall = now
            self._lip_cut_gate.fired(now)
            if self._voice_cut is not None:
                self._voice_cut.fired()
            self.stats["voice_boundary_cut"] += 1
            self.stats["segment_cut_fired"] += 1
            self._decide_prev = track or self._decide_prev
            logger.info(
                "[%s] 声纹候选切点切分：track=%s 切点 %.2fs（人脸确认换人）",
                self.session_id, track or "-", boundary / SR)
        else:
            logger.warning("[%s] 声纹候选切分被拒：暂压音频接回当前段",
                           self.session_id)
        # 剩余暂压音频：切成功 → 下一段开头；失败 → 接回当前段。
        rest = list(self._vb_buf)
        self._vb_buf.clear()
        self._vb_buffered = 0
        for c in rest:
            await self._push_asr(c)

    async def _maybe_timeout_voice_boundary(self) -> None:
        if self._vb_hold and time.monotonic() >= self._vb_deadline:
            reason = ("等待声纹候选超时" if self._vb_face_track is not None
                      else "等待人脸确认超时")
            await self._release_voice_boundary(reason)

    # ------------------------------------------------------------------ #
    #  换人判定窗口（门重新打开后先压住，人脸/声纹投票后再决定归属）
    # ------------------------------------------------------------------ #

    @property
    def _decide_enabled(self) -> bool:
        """判定窗口是否可用：要配了时长，且唇动门控真的在跑。"""
        return self._lip_hold_decide_ms > 0 and self._lip_gate is not None

    def _sync_decision(self) -> None:
        """门控刚进入判定窗口 → 初始化窗口状态。

        压住的音频由 ``LipAsrGate`` 保管；这里只维护人脸 verdict 状态。
        如果换人 verdict 在窗口打开前就已确认（多脸仲裁），在这里消费。
        """
        gate = self._lip_gate
        if self._vb_hold:
            return
        if gate is None or not gate.decision_active or self._decide_active:
            return
        self._decide_active = True
        self._decide_deadline = gate.decision_deadline
        self._decide_face = False
        self._decide_face_track = None
        self._face_verdict.reset()
        if self._pending_face_switch is not None:
            self._decide_face = True
            self._decide_face_track = self._pending_face_switch
            self._pending_face_switch = None
        logger.info(
            "[%s] 进入换人判定窗口 %dms（人脸=%s，参考=%s）",
            self.session_id, self._lip_hold_decide_ms,
            self._lip_cut_mode != "off",
            self._decide_prev or self._face_arbiter.current or "-")

    async def _abort_decision(self, reason: str) -> None:
        """取消判定窗口（不切分），把压住的音频直接接回当前段。"""
        gate = self._lip_gate
        gate_deciding = bool(gate is not None and gate.decision_active)
        if not self._decide_active and not gate_deciding:
            return
        self._decide_active = False
        self._decide_face = False
        self._decide_face_track = None
        self._pending_face_switch = None
        logger.info("[%s] 取消换人判定（%s）→ 不切分，直接补发",
                    self.session_id, reason)
        if gate is not None and self.asr is not None:
            for c in gate.flush_pending():
                await self._route_asr_chunks([c])

    async def _maybe_finish_decision(self) -> None:
        """投票有结果或窗口到期 → 切/不切，然后把压住的音频发出去。

        ⚠️ 顺序必须是**先切后发**：``cut_segment`` 的切点是门关时的
        ``samples_sent``；压住的音频此前从未发送，切完再 push 就成为
        下一段的开头。
        """
        if not self._decide_active:
            return
        now = time.monotonic()
        switch = self._decide_face
        if not switch and now < self._decide_deadline:
            return
        self._decide_active = False
        gate = self._lip_gate
        cut_ok = False
        if switch and self.asr is not None and self._asr_seg_active:
            try:
                cut_ok = await self.asr.cut_segment()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 判定窗口切分发送失败：%s",
                               self.session_id, exc)
                cut_ok = False
        if cut_ok:
            self._last_cut_wall = now
            self._lip_cut_gate.fired(now)
            self.stats["decide_switch"] += 1
            if self._decide_face_track is not None:
                self._decide_prev = self._decide_face_track
            logger.info(
                "[%s] 换人判定：切！face=True（%s）→ 压住的"
                "音频改发下一段", self.session_id,
                self._decide_face_track or "-")
        elif switch:
            logger.warning(
                "[%s] 换人判定：判出换人但切分被拒（段未活跃/未连接），"
                "压住的音频接回当前段", self.session_id)
        else:
            self.stats["decide_same"] += 1
            logger.info("[%s] 换人判定：同一人/超时 → 不切，直接补发",
                        self.session_id)
        self._pending_face_switch = None
        if gate is not None and self.asr is not None:
            for c in gate.flush_pending():
                await self._route_asr_chunks([c])

    def _snapshot_seg_face(self) -> Optional[dict]:
        """当前主说话人的轻量快照（段开始时记一次）。"""
        lf = self._last_face or {}
        if not lf:
            return None
        return {
            "uid": lf.get("uid"),
            "track_id": lf.get("primary_track_id") or lf.get("track_id"),
            "score": lf.get("score"),
        }

    def set_agv_motion(self, moving: bool, source: str = "client") -> None:
        """AGV 运动信号：``true`` ⇒ 完全不依赖人脸（与 off 同义）。

        客户端在 ``set_motion`` / 每 5s 的 ``client_stats.moving`` 里给；
        ``moving=false`` 时当前段保持已确认，**下一段**起重新要求唇动。
        """
        from .asr.lip_confirm import ACT_RELEASE

        moving = bool(moving)
        if moving == self._agv_moving:
            return
        self._agv_moving = moving
        logger.info("[%s] AGV 运动状态 -> %s（来源=%s）：%s",
                    self.session_id, "运动" if moving else "停止", source,
                    "不依赖人脸，全部 ASR 结果直接下发" if moving
                    else "恢复唇动确认")
        if self._lip_confirm is not None:
            act = self._lip_confirm.set_motion(moving)
            if act == ACT_RELEASE:
                self._emit_held_final("进入运动模式")
        if self._lip_gate is not None:
            self._lip_gate.set_motion(moving)
        self._push_asr_state_if_changed()

    # ------------------------------------------------------------------ #
    #  浏览器侧输入
    # ------------------------------------------------------------------ #

    async def on_audio(self, x: np.ndarray, t_ms: int = 0,
                       ctx_time: float = 0.0, epoch: int = 0,
                       ref: Optional[np.ndarray] = None,
                       pcm8: Optional[bytes] = None) -> None:
        """收到一段麦克风音频（float32 (1,T)，16kHz）。

        mic ingest 是**唯一**推进时钟的地方。时钟因此跟踪真实音频流，
        所有其他流都在它上面表达。

        ``ctx_time`` 是本块首采样在浏览器 ``AudioContext`` 上的时刻 ——
        登记成锚点后，服务端就能把浏览器承诺的起播时刻精确换算到会话
        采样轴上（见 ``SampleClock.record_anchor``）。

        ``ref`` 是**可选的客户端 farend**（多通道设备把自己的播报回采
        通道和 mic 一起送上来）。它与 ``x`` 是同一帧切出来的，**逐采样
        对齐** —— 直接当 AEC 参考即可，D=0，既不依赖服务端 TTS 参考轨，
        也不需要测声学延迟。``ref=None`` 时行为与改动前完全一致。

        ``pcm8`` 是**可选**的原始 8 声道交错 int16 字节（16kHz，ch0..ch7），
        给 8768 的 8PCM 门控用。它与 ``x`` 同一时间窗，这里只做一次
        「登记」，由人脸工作线程拼块发出 —— **不阻塞音频路径**。
        """
        if self.closed:
            return
        if x.shape[1] != MIC_CHUNK:
            # 容忍非标准块：重采样/补齐，但绝不崩
            x = self._normalize_chunk(x)
        frame = self.clock.frame_of(x)
        if ctx_time > 0:
            self.clock.record_anchor(ctx_time, frame.t0, epoch)
        # 8PCM 门控：把这一块的 8 声道原始字节交给远端人脸（8768）。
        # 🚨 必须**非阻塞**：这里只是 append 到一个列表，真正的拼块+HTTP
        #    在 face 工作线程里做。没开 pcm8 / 没装人脸时这一步零开销。
        if pcm8:
            self._feed_face_pcm8(pcm8, frame.n_samples)
            # 转储与人脸**解耦**：没有人脸（或人脸是 8767）时，8ch 一样要存。
            self._dump_pcm8(pcm8, frame.n_samples)
        self.stats["audio_chunks_in"] += 1
        self.stats["audio_samples_in"] += frame.n_samples
        self.metrics.inc("audio_chunks")
        self.metrics.inc("audio_samples", frame.n_samples)
        # 实时 ERLE 的输入侧：只在**测量窗口**内累加（见 _erle_window）
        if self._erle_active:
            self._erle_cur_mic += float(np.mean(frame.data ** 2)) * frame.n_samples

        # 原始 mic 旁路：barge-in 检测用，零额外延迟
        self._raw_recent.append(float(np.sqrt(np.mean(x ** 2))))
        # AEC 感知的「静音窗剔除」需要原始近端的逐块电平（见 _perc_step）；
        # 事件唇动确认的**短句能量画像**也复用这条历史（见 asr/lip_confirm.py）。
        # 所以只要 AEC 在场就记，不再要求感知模式非 off。
        # 必须在 aec.push 之前记：此时 samples_sent 正好是本块在 AEC
        # 时间轴上的**起点**，与后续查询窗口同轴。
        if self.aec is not None:
            self._perc_note_mic(x)

        # 校准中：优先喂校准器（它要的是原始 mic，且需要连续采集）
        self._feed_calibration(frame)
        # ERLE 测量窗口维护（开窗/收窗）
        self._update_erle_window(frame)
        # 周期性链路诊断（每 5s）+ 状态推送（每 2s，供 UI 显示延迟）
        self._periodic_diag(frame)
        self.push_stats()

        # 送去清洗：有 AEC 走 AEC，否则直接扇出。
        # AEC 是**可选**的清洗环节，不是链路的一环 —— 缺它不影响正确性。
        #
        # ⚠️ **转储要在这里做，不能塞进 AEC 分支**。早先 `_dump_audio` 只在
        #    `if self.aec is not None` 里调 —— 于是用**浏览器原生 AEC**
        #    （前端不连云端 AEC，`self.aec is None`）时根本不转储，
        #    跑完整场一个文件都没有。转储是排查手段，不该依赖 AEC 模式。
        # ---- farend：客户端回采优先，其次才是服务端 TTS 参考轨 ----
        #
        # 客户端送来的 ref 是**同一帧里切出来的回采通道**（设备自己的
        # 播报），与 mic 逐采样对齐。用它就不存在 D 的估计误差 —— 而 D
        # 一旦错，回声就永远消不掉（这正是之前"播报被识别成用户说话"的
        # 根因）。只有没送 ref 的老路径才走 RefTrack + D 补偿。
        client_ref = None
        if ref is not None and self.aec is not None:
            r = np.asarray(ref, dtype=np.float32).reshape(1, -1)
            if r.shape[1] != frame.n_samples:
                # 契约上必须等长。不等长时对齐并只告警一次（不崩）。
                if not getattr(self, "_client_ref_warned", False):
                    self._client_ref_warned = True
                    logger.warning(
                        "[%s] 客户端 farend 长度 %d ≠ mic %d —— 已截断/补零对齐",
                        self.session_id, r.shape[1], frame.n_samples)
                r = r[:, :frame.n_samples]
                if r.shape[1] < frame.n_samples:
                    r = np.pad(r, ((0, 0),
                                   (0, frame.n_samples - r.shape[1])))
            client_ref = np.ascontiguousarray(r, dtype=np.float32)
            self._using_client_ref = True
            if not getattr(self, "_client_ref_logged", False):
                self._client_ref_logged = True
                logger.info("[%s] AEC farend = 客户端回采通道（D=0，"
                            "逐采样对齐；不再使用 TTS 参考轨）",
                            self.session_id)

        ref_arr = (client_ref if client_ref is not None
                   else (self._ref_for(frame) if self.aec is not None else None))
        self._dump_audio(frame.data)

        if self.aec is not None:
            self._trace_ref(ref_arr, frame)
            await self.aec.push(frame.data, ref_arr)
        else:
            await self._fanout_direct(frame.data)

    def _dump_audio(self, mic: np.ndarray) -> None:
        """攒 mic / AEC 输出两路（仅在开启转储时）。

        ``-aec.wav`` 是会话结束时**默认保留**的产物 —— 它就是 ASR / Omni
        实际吃的音频（``ORCH_KEEP_AEC=0`` 可关）；``-mic.wav`` 只有没有
        8ch 转储时才有意义（当兜底音轨），默认删（8ch 的 ch2-5 能还原它）。

        开启：``ORCH_DUMP_AUDIO=/path/prefix`` + 客户端 ``record_raw=true``。
        默认关闭，零开销；8 声道那一路是单独的流式写盘（见 `_dump_pcm8`）。
        """
        if not self._dump_on:
            return
        self._dump_mic.append(mic.reshape(-1).copy())
        # ⚠️ `ref` / `raw` 两路**不再单独落盘**：
        #    * ref（AEC 参考）就是 8ch 的 ch6/7，能从 `-raw8.flac` 离线还原；
        #    * raw（服务端 TTS 参考轨未补偿版）只在旧 D 估计路径用，客户端
        #      回采取代它之后已无用途。
        #    转储只保留「算法真正吃进去的 mic」和「AEC 输出」两路 ——
        #    后者进 mkv 音轨，前者只在没有 AEC 时当兜底音轨，都属中间文件。

    def _dump_aec_out(self, seg: np.ndarray) -> None:
        if not self._dump_on:
            return
        self._dump_aec.append(np.asarray(seg).reshape(-1).copy())

    def flush_audio_dump(self) -> None:
        """会话结束时落两路 wav：``-mic.wav`` / ``-aec.wav``。

        mux 成功后 ``raw_dump.mux_raw_video`` 默认**保留 ``-aec.wav``**
        （= ASR/Omni 的输入，排查识别问题要单独听）、删掉 ``-mic.wav``；
        没有 8ch 时 mic 可能作为兜底音轨进 mkv。``ORCH_KEEP_WAV=1`` 全留。

        farend / 未补偿参考轨不再落盘：前者 = 8ch 的 ch6/7，后者已无用途
        （见 `_dump_audio` 的说明）。
        """
        if not self._dump_on or not self._dump_mic:
            return
        import wave
        from pathlib import Path
        base = Path(self._dump_path)
        base.parent.mkdir(parents=True, exist_ok=True)
        for name, chunks in (("mic", self._dump_mic), ("aec", self._dump_aec)):
            if not chunks:
                continue
            x = np.concatenate(chunks)
            # mic/ref 是 [-1,1] float32；aec 输出同为 float32
            peak = float(np.abs(x).max()) if x.size else 0.0
            path = f"{base}-{self.session_id}-{name}.wav"
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SR)
                w.writeframes(
                    np.clip(x * 32767.0, -32768, 32767).astype(np.int16).tobytes())
            logger.info("[%s] 音频转储 %s：%.1fs 峰值=%.5f",
                        self.session_id, path, x.size / SR, peak)

    def flush_video_dump(self) -> None:
        """会话结束时把视频帧写成 ``.mjpeg`` + ``.tsv``。

        **为什么不是 mp4**：发给 Omni/face 的就是**收到的原始 JPEG 字节**，
        中间没有任何转码。存 mp4 要重编码 —— 有损、而且丢掉"哪一帧对应哪个
        时刻"的精确关系，出问题时没法逐帧复现。MJPEG 就是 JPEG 首尾相接，
        `ffmpeg -i x.mjpeg out.mp4` 随时能转来看，但**验证要用原文件**。

        格式对齐 G1 库自己 debug 的落盘方式（它也是 mjpeg + tsv），
        以及 ``assets/video/test.mp4`` 那类素材。

        ``.tsv`` 列：``frame_index`` / ``t_ms``（会话采样轴，毫秒）/ ``bytes``。
        """
        if not self._dump_on:
            return
        from pathlib import Path
        for name, frames in (("face", self._dump_face),
                             ("omni", self._dump_omni)):
            if not frames:
                continue
            mjpeg = Path(f"{self._dump_path}-{self.session_id}-{name}.mjpeg")
            tsv = Path(f"{self._dump_path}-{self.session_id}-{name}.tsv")
            mjpeg.parent.mkdir(parents=True, exist_ok=True)
            with open(mjpeg, "wb") as f:
                for _, jpeg in frames:
                    f.write(jpeg)
            with open(tsv, "w", encoding="utf-8") as f:
                f.write("frame_index\tt_ms\tbytes\n")
                for i, (t_ms, jpeg) in enumerate(frames):
                    f.write(f"{i}\t{t_ms}\t{len(jpeg)}\n")
            total = sum(len(j) for _, j in frames)
            logger.info("[%s] 视频转储 %s：%d 帧 / %.1fMB（+ %s）",
                        self.session_id, mjpeg, len(frames),
                        total / 1e6, tsv.name)

    def _normalize_chunk(self, x: np.ndarray) -> np.ndarray:
        """把任意长度的块规整成 MIC_CHUNK 长度（必要时应改造为环形缓冲）。"""
        n = x.shape[1]
        if n > MIC_CHUNK:
            return x[:, :MIC_CHUNK]
        pad = np.zeros((x.shape[0], MIC_CHUNK - n), dtype=np.float32)
        return np.concatenate([x, pad], axis=1)

    async def _push_asr(self, x: np.ndarray) -> None:
        """推音频给 ASR；启用切分补偿时扣住最近 ``lookahead_ms``。

        只延后**发送时刻**，不丢样本：被扣住的音频在下一次 push 时按
        先进先出补发，会话收尾时由 ``_flush_asr_lookahead`` 送完。ASR
        的时间轴仍从会话第 0 个样本开始（``stream_t0=0``），但
        ``samples_sent`` 比真实音频晚 lookahead —— 触发切分时
        ``cut_segment()`` 恰好落在真实换人边界上，扣住的尾音进入下一段。
        """
        if self._cut_la_samples <= 0:
            await self.asr.push(x)
            return
        x = np.asarray(x, dtype=np.float32)
        self._cut_la_buf.append(x)
        self._cut_la_buffered += x.size
        while self._cut_la_buffered > self._cut_la_samples:
            head = self._cut_la_buf[0]
            excess = self._cut_la_buffered - self._cut_la_samples
            if head.size <= excess:
                self._cut_la_buf.popleft()
                self._cut_la_buffered -= head.size
                await self.asr.push(head)
            else:
                # 切开队首，只发多出来的部分，使延迟严格等于 lookahead。
                self._cut_la_buf[0] = head[excess:]
                self._cut_la_buffered -= excess
                await self.asr.push(head[:excess])

    async def _flush_asr_lookahead(self) -> None:
        """会话收尾：把前瞻缓冲里剩下的尾音送完（否则会丢最后 300ms）。"""
        while self._cut_la_buf:
            chunk = self._cut_la_buf.popleft()
            self._cut_la_buffered -= chunk.size
            await self.asr.push(chunk)
        self._cut_la_buffered = 0

    async def _fanout_direct(self, x: np.ndarray) -> None:
        """无 AEC 时的直接扇出（AEC 未启用，或连接失败降级）。

        架构上 ASR/OmniLLM 的数据源不该强依赖 AEC 存在 —— AEC 是**可选
        的清洗环节**，不是链路的一环。缺少它时链路的正确性不受影响，
        只是回声没被消除。
        """
        seg = x.reshape(-1)
        if self.speaker is not None:
            self.speaker.push_audio(seg)
        # 无 AEC 时唇动吃上游 mic（浏览器原生 AEC 已消过回声）。
        self._feed_face_mono(seg)
        if self.asr is not None:
            # 声纹判定吃**门控前**的真实音频：判定窗口里门控返回空
            # （压住不发），不能靠它喂样本。
            if self._voice_cut is not None:
                self._voice_cut.push_audio(seg)
            chunks = (self._lip_gate.process(seg)
                      if self._lip_gate is not None else (seg,))
            try:
                for c in chunks:
                    await self._route_asr_chunks([c])
            except Exception as exc:  # noqa: BLE001
                logger.warning("ASR push 失败: %s", exc)
            self._sync_decision()
            await self._maybe_finish_decision()
        if self.omni is not None:
            try:
                await self.omni.push_audio(seg)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Omni push 失败: %s", exc)

    def _trace_ref(self, ref: np.ndarray, frame: AudioFrame) -> None:
        """追踪送进 AEC 的 farend 是否真的非零。

        「回声消不掉」的第一件事就是看这里：如果 ``ref_nonzero`` 恒为 0，
        说明参考轨没送到，AEC 压根没得消 —— 而不是 AEC 算法不行。
        """
        self.stats["ref_push_total"] = self.stats.get("ref_push_total", 0) + 1
        rms = float(np.sqrt(np.mean(ref ** 2))) if ref.size else 0.0
        if rms > 1e-6:
            prev = self.stats.get("ref_push_nonzero", 0)
            self.stats["ref_push_nonzero"] = prev + 1
            if rms > self.stats.get("ref_rms_max", 0.0):
                self.stats["ref_rms_max"] = round(rms, 5)
            if prev == 0:
                # 首次出现非零参考 —— 最关键的转折点，必须打日志
                if getattr(self, "_using_client_ref", False):
                    src = "客户端回采 ch6/7（D=0）"
                else:
                    src = ("服务端参考轨(写入区间=%s D=%d)" % (
                        self.ref_track.buf.written_span()
                        if self.ref_track else None,
                        self.ref_track.delay_samples
                        if self.ref_track else -1))
                logger.info(
                    "[%s] 首次送出非零 farend（%s）：t0=%d rms=%.4f",
                    self.session_id, src, frame.t0, rms,
                )
            elif self.stats["ref_push_nonzero"] % 100 == 0:
                logger.info(
                    "[%s] 已送出 %d 个非零 farend 块（峰值 rms=%.4f）",
                    self.session_id, self.stats["ref_push_nonzero"],
                    self.stats.get("ref_rms_max", 0.0),
                )

    # ------------------------------------------------------------------ #
    #  AEC 模式与声学延迟
    # ------------------------------------------------------------------ #

    def apply_delay_seed(self, client_key: str, store=None) -> float:
        """用该设备的**离线实测**延迟作为初值。

        D 是每台设备一个固定常量（见 ``config.aec_default_delay_ms`` 的
        说明），不再运行时自适应，所以这里就是"取历史记录，没有则用配置
        默认值"，没有收敛过程。

        返回采用的延迟（ms）。``source`` 记在 ``self.delay_source``：
        ``stored``（有历史记录）/ ``default``（配置默认值 —— **未实测，
        AEC 大概率不生效**，UI 会显著提示）。
        """
        self._client_key = client_key or "default"
        self._delay_store = store
        ms, source = self.delay_default_ms, "default"
        if store is not None:
            ms, source = store.get(self._client_key)
        self.delay_source = source
        if self.ref_track is not None:
            self.ref_track.delay_samples = int(ms * SR / 1000.0)
        logger.info(
            "[%s] 声学延迟 %.0fms（来源=%s，client=%s）"
            "%s",
            self.session_id, ms, source, self._client_key,
            "" if source == "stored" else
            " ⚠️ 该设备尚未离线实测 D —— 算法 AEC 大概率不生效，"
            "请跑 tests/measure_delay.py",
        )
        return ms

    def set_aec_mode(self, mode: str) -> None:
        """运行时切换回声消除模式。

        ``browser`` 时不连云端 AEC（省一次云往返）；``service`` 时启用并
        按延迟预对齐。会话中途切换是允许的 —— 前端可以两个都试听再决定。
        """
        if mode not in ("browser", "service", "off"):
            logger.warning("[%s] 未知 AEC 模式 %r，忽略", self.session_id, mode)
            return
        if mode == self.aec_mode:
            return
        old, self.aec_mode = self.aec_mode, mode
        logger.info("[%s] AEC 模式切换: %s → %s", self.session_id, old, mode)
        if mode == "service" and self.aec is None:
            self._want_aec_client = True       # main.py 的任务会拉起连接
        self.push_stats(force=True)

    async def start_calibration(self) -> bool:
        """开始一次声学延迟校准（播放双段啁啾 + 采集回声）。

        与自适应的区别：**主动**发起，不依赖 TTS 播放窗口，用户点一下
        按钮即可；用的是宽带啁啾，互相关峰值比语音尖锐得多。

        ⚠️ 浏览器页面用的是**独立通道** ``/v1/calibrate``（见
        calibrate_endpoint.py），那条路径让前端直接复用 PcmPlayer，
        播放行为与 TTS 完全一致。本方法是会话内的备用路径，同样走
        ``tts.*`` 消息通道，并**由服务端自己算起播锚点**（它知道发送
        时刻 + 约定的播放提前量）。
        """
        from .calibrate import CalibrationSession
        if getattr(self, "_cal", None) is not None and not self._cal.done:
            logger.info("[%s] 校准已在进行中", self.session_id)
            return False
        self._cal = CalibrationSession(sr=SR)
        signal, _starts = self._cal.start()
        # 采集起点 = 会话当前采样位置（之后每帧都喂给它）
        self._cal_t0 = self.clock.now()
        # 走**与 TTS 相同的播放通道** —— 否则测的是另一条链路的延迟
        rid = f"cal_{int(time.monotonic())}"
        from .protocol import TtsAudio, TtsEnd, TtsStart
        await self.send_to_client(TtsStart(
            response_id=rid, text="（正在校准回声延迟…）", sample_rate=24000))
        # 分块送，与 TTS 一致
        chunk = 24000 // 2
        seq = 0
        for i in range(0, len(signal), chunk):
            await self.send_to_client(TtsAudio.from_int16(
                signal[i:i + chunk], rid, seq))
            seq += 1
        await self.send_to_client(TtsEnd(response_id=rid))
        # 校准信号也进参考轨（这样 AEC 期间不会把啁啾当回声残留）
        if self.ref_track is not None:
            at = self.clock.now() + int(
                self.playback_delay_ms * SR / 1000.0)
            self.ref_track.place(rid, 0, signal, at)
            # 浏览器按同一约定起播 → 起播位置相对采集起点就是这段偏移
            self._cal.set_play_anchor(at - self._cal_t0)
        logger.info("[%s] 校准信号已发出（%.1fs）", self.session_id,
                    len(signal) / 24000)
        return True

    def _feed_calibration(self, frame: AudioFrame) -> None:
        """把原始麦克风喂给进行中的校准。"""
        cal = getattr(self, "_cal", None)
        if cal is None or cal.done:
            return
        cal.feed(frame.data.reshape(-1))
        if cal.ready():
            self._finish_calibration()

    def _finish_calibration(self) -> None:
        from .protocol import ErrorMsg
        cal = getattr(self, "_cal", None)
        if cal is None:
            return
        res = cal.finish()
        if res is None or not res.get("ok"):
            reason = (res or {}).get("reason") or (res or {}).get("error") \
                or "校准失败，请重试"
            logger.warning("[%s] 校准失败：%s", self.session_id, reason)
            self._send_display(ErrorMsg(code="calibrate_failed",
                                        message=reason))
            self._cal = None
            return
        d_ms = res["delay_ms"]
        if self.ref_track is not None:
            self.ref_track.delay_samples = int(d_ms * SR / 1000.0)
        self.stats["delay_measured"] = 1
        self.delay_source = "calibrated"
        if self._delay_store is not None:
            self._delay_store.put(self._client_key, d_ms, n_samples=10)
        logger.info("[%s] 校准完成：D=%.0fms（已保存，下次自动使用）",
                    self.session_id, d_ms)
        self.push_stats(force=True)
        self._cal = None

    def set_delay_ms(self, ms: float) -> None:
        """手动设置声学延迟 D（**离线测完之后写回**用）。

        正常情况下 D 来自 ``ORCH_AEC_DEFAULT_DELAY_MS`` 或 DelayStore，
        不需要走这里。保留它是为了：离线脚本还没把值写进配置时，可以先
        在会话里临时试一个数并观察 ERLE —— 抑制最强的那个就是对的。
        """
        if self.ref_track is None:
            return
        self.ref_track.delay_samples = int(max(0.0, ms) * SR / 1000.0)
        self.delay_source = "manual"
        self.stats["delay_measured"] = 1
        # 清空历史窗口 —— 之后**下一次播报**的 ERLE 就是新配置的独立测量值。
        # 不清的话中位数会被旧配置的结果拖住，看不出变化。
        self._erle_windows.clear()
        self._erle_active = False
        self._erle_cur_mic = 0.0
        self._erle_cur_aec = 0.0
        logger.info("[%s] 手动设置声学延迟 = %.0f ms（ERLE 历史已清空，"
                    "请触发一次新播报来看效果）", self.session_id, ms)
        self.push_stats(force=True)

    def current_delay_ms(self) -> float:
        if self.ref_track is None:
            return 0.0
        return self.ref_track.delay_samples / SR * 1000.0

    def push_stats(self, force: bool = False) -> None:
        """定期把链路状态推给前端（含声学延迟，供 UI 显示）。"""
        now = time.monotonic()
        if not force and now - self._last_stats_push < 2.0:
            return
        self._last_stats_push = now
        from .protocol import SessionStats
        total = self.stats.get("ref_push_total", 0)
        nz = self.stats.get("ref_push_nonzero", 0)
        d_ms = self.current_delay_ms()
        erle = self.current_erle_db()
        self._send_display(SessionStats(
            aec_mode=self.aec_mode,
            delay_ms=round(d_ms, 1),
            delay_source=self.delay_source,
            delay_measured=bool(self.stats.get("delay_measured")),
            delay_samples=self.ref_track.delay_samples if self.ref_track else 0,
            aec_active=(self.aec_mode == "service" and self.aec is not None),
            ref_nonzero_ratio=round(nz / total, 3) if total else 0.0,
            erle_db=round(erle, 1) if erle is not None else None,
            anchor_source=self.anchor_source,
            anchor_delta_ms=round(self.anchor_delta_ms, 2),
            anchor_residual_ms=round(self.clock.anchor_residual_ms(), 2),
        ))

    def _periodic_diag(self, frame: AudioFrame) -> None:
        """每 5 秒打一条链路诊断 —— 排查"回声没消掉"时这是第一现场。

        包含四件事：
          · 参考轨送出情况（ref_push_nonzero / 总数）→ 参考有没有到 AEC
          · 声学延迟 D → 远超 20ms 说明设备没测过或测错了
          · **落位锚点来源** → ack（浏览器承诺，准）还是 predicted（服务端
            猜，误差逐句变化，是回声消不掉的根因）
          · 送出的 farend 近期 RMS → 是静音还是真有信号
        """
        now = time.monotonic()
        if now - getattr(self, "_last_diag_at", 0.0) < 5.0:
            return
        self._last_diag_at = now

        total = self.stats.get("ref_push_total", 0)
        nz = self.stats.get("ref_push_nonzero", 0)
        rt = self.ref_track
        d = rt.delay_samples if rt else -1
        lo, hi = rt.buf.written_span() if rt else (None, None)
        erle = self.current_erle_db()
        # ⚠️ **人脸档位必须打出来**。IC 的迎宾门禁要求
        #    `face_present_confidence == HIGH`，不满足就**一直 HOLD、永不
        #    迎宾、永不回复**—— 而这条链路（ASR 正常、转写也送进 IC 了）在
        #    服务端日志里**完全看不出问题**。实测排查「语音没回复」时绕了
        #    很多弯，最后是从 IC 侧快照才看到 `face=NONE/LOW`（根因是前端
        #    抓帧尺寸太小，人脸像素不够 → 检测分掉档）。
        #    这里每 5s 打一次，看一眼就知道门禁能不能过。
        f = getattr(self, "_last_face", None) or {}
        fs = getattr(self, "_last_face_state", None) or {}
        face_info = (
            f"人脸={fs.get('face_present_confidence', '-')}"
            f"(score={f.get('score', '-')}, 面积={fs.get('bbox_area_ratio', '-')}, "
            f"dwell={fs.get('dwell_ms', '-')}ms, "
            f"身份={fs.get('identity_confidence', '-')})"
        )
        logger.info(
            "[%s] 诊断: 音频块=%d ref推送=%d(非零 %d, %.0f%%) D=%d采样(%.0fms) "
            "锚点=%s(偏差 %.1fms, 残差 %.1fms, %d 个) "
            "ERLE=%s 写入区间=[%s,%s] now=%d omni触发=%d %s",
            self.session_id,
            self.stats.get("audio_chunks_in", 0), total, nz,
            (100.0 * nz / total) if total else 0.0,
            d, (d / SR * 1000) if d >= 0 else -1,
            self.anchor_source, self.anchor_delta_ms,
            self.clock.anchor_residual_ms(), self.clock.anchor_count(),
            f"{erle:.1f}dB" if erle is not None else "n/a",
            lo, hi, self.clock.now(),
            self.stats.get("omni_triggers", 0),
            face_info,
        )

    def _update_erle_window(self, frame: AudioFrame) -> None:
        """维护「一次播报 = 一个测量窗口」的 ERLE 统计。

        窗口语义（这很关键，早先实现没有窗口概念导致指标失真）：
          · 参考轨开始有内容 → **开窗**，清零累加器
          · 播放结束且静默 >0.5s → **收窗**，结算本次 ERLE 入列表
          · 下次播报重新开窗

        这样每次改配置后的**下一次播报**给出的就是该配置的独立测量值，
        不受历史累积影响。
        """
        if self.ref_track is None or self.aec is None:
            return
        playing = self.ref_track.is_active(frame.t0, lookahead=int(0.3 * SR))
        now = time.monotonic()
        if playing:
            if not self._erle_active:
                self._erle_active = True
                self._erle_cur_mic = 0.0
                self._erle_cur_aec = 0.0
                logger.debug("[%s] ERLE 测量窗口开启", self.session_id)
            self._erle_idle_since = 0.0
        elif self._erle_active:
            # 播放结束：等 0.5s 让 AEC 的尾部输出也收进来，再结算
            if self._erle_idle_since == 0.0:
                self._erle_idle_since = now
            elif now - self._erle_idle_since > 0.5:
                self._close_erle_window()

    def _close_erle_window(self) -> None:
        self._erle_active = False
        self._erle_idle_since = 0.0
        if self._erle_cur_mic <= 0 or self._erle_cur_aec <= 0:
            return
        erle = 10.0 * np.log10(self._erle_cur_mic / self._erle_cur_aec)
        self._erle_windows.append(erle)
        if len(self._erle_windows) > 20:
            self._erle_windows.pop(0)
        logger.info(
            "[%s] 本轮播报 ERLE = %.1f dB（D=%d 采样/%.0fms，累计 %d 轮）",
            self.session_id, erle, self.ref_track.delay_samples if self.ref_track else -1,
            (self.ref_track.delay_samples / SR * 1000) if self.ref_track else -1,
            len(self._erle_windows),
        )
        self.push_stats(force=True)

    def current_erle_db(self) -> Optional[float]:
        """最近若干次播报的 ERLE 中位数（dB）。

        ``10·log10(mic能量 / AEC输出能量)``。含近端语音，故绝对值偏低；
        看**改配置前后的变化**才有意义 —— 抑制变强说明方向对了。
        """
        if self._erle_active and self._erle_cur_mic > 0 and self._erle_cur_aec > 0:
            # 窗口进行中：给个实时值（播报未结束时的粗略参考）
            return 10.0 * np.log10(self._erle_cur_mic / self._erle_cur_aec)
        if not self._erle_windows:
            return None
        return float(np.median(self._erle_windows[-5:]))

    def _ref_for(self, frame: AudioFrame) -> np.ndarray:
        """取该帧对应的 AEC 参考信号。

        决策 3：**始终传 farend**（空闲传等长静音），理由：
          1. 分支不切换 → 时间轴无跳变，时间基准是常量偏移
          2. 给静音是物理上诚实的 —— 确实没在播
        """
        if self.ref_track is None:
            return np.zeros_like(frame.data)
        ref = self.ref_track.read(frame.t0, frame.n_samples)
        return ref.reshape(1, -1).astype(np.float32)

    def _frame_time_ms(self, ctx_time: float = 0.0, epoch: int = 0) -> int:
        """一帧视频的会话时刻（毫秒）。

        ⚠️ **优先用 `ctx_to_sample` 换算，不要用 `clock.now()`**：
        `clock.now()` 只由 **100ms 的音频块**推进，而视频现在跑 25fps
        （40ms 一帧）—— 连续 2~3 帧会拿到**同一个** `clock.now()`，
        录制的时间轴就退化成 100ms 粒度了。

        `ctx_time` 是抓帧**此刻**的浏览器 AudioContext 时刻，经 AEC 那套
        锚点拟合（`record_anchor` / `ctx_to_sample`）换算到会话采样轴，
        精度是**采样级**的，不受音频块粒度影响。

        严格拟合不成形时先退**宽松映射**（标称斜率 + 偏移中位数，仍是采样
        级粒度）；连锚点都没有（会话刚开头的几十毫秒、音频断流）才退回
        `clock.now()` —— 此时音频也才刚开始，两者差别在 100ms 以内。
        """
        s = None
        if ctx_time > 0:
            try:
                s = self.clock.ctx_to_sample(ctx_time, epoch)
            except Exception:  # noqa: BLE001
                s = None
            if s is None:
                # ⚠️ **严格拟合被拒时不能退回 `clock.now()`**：它只由 100ms
                #    的音频块推进，2~4 帧会拿到同一个时刻 —— 录制退化成
                #    10fps，人脸线程的单调保护还会丢掉一半以上的帧。
                #    AlsaServer 路径的 ctx 有几十 ms 网络抖动，残差门
                #    永远过不了（`锚点=predicted, 残差=-1.0ms`），正是
                #    这台 AGV 的症状。退回宽松映射：标称斜率 + 偏移中位数，
                #    便宜且单调（见 `SampleClock.ctx_to_sample_loose`）。
                try:
                    s = self.clock.ctx_to_sample_loose(ctx_time, epoch)
                except Exception:  # noqa: BLE001
                    s = None
                if s is not None and not self._ts_loose_logged:
                    self._ts_loose_logged = True
                    logger.info(
                        "[%s] 视频帧时刻改用宽松映射（标称斜率+偏移中位数）—— "
                        "ctx 严格拟合残差超门，否则会退化成 100ms 粒度",
                        self.session_id)
        if s is None:
            s = self.clock.now()
        # ⚠️ **别让负数溜进去**：早于第一个锚点的 `ctx_time` 会被拟合直线
        #    **外推**到负采样位置（例如首块音频 t0=0.1s、而某帧 ctx=0.04s
        #    时会算出 -60ms）。会话时间轴的定义是「0 = 首块音频首采样」，
        #    负值会让 tsv 和 mux 的 tick 网格失去意义。夹到 0 即可 ——
        #    这几帧本来就早于音频起点，归到 0 是正确语义。
        return int(max(0, s) * 1000 // SR)

    def _feed_face_pcm8(self, pcm8: bytes, mic_samples: int) -> None:
        """把 8 声道 PCM 登记给远端人脸（8768 门控）。

        **同步、非阻塞**：只 append 到 provider 的字节缓冲，真正的切片 +
        HTTP 在 face 工作线程里（每帧切 40ms，视频拍 25fps ⇒ 人脸 25Hz）。
        没开 8PCM（或人脸降级）时只告警一次。

        ``pcm8`` 与该 mic 块是同一时间窗切出来的，采样数理应相等；不等时
        只告警一次 —— 远端按**自己的**采样游标记账（不依赖 mic 时钟），
        所以不会崩，只是两条轴会慢慢错开。
        """
        fw = self.face_worker
        prov = getattr(fw, "provider", None) if fw is not None else None
        if prov is not None and getattr(prov, "audio_mode", "") == "wav":
            # wav 模式（8773）下 8ch 只用于**录制**，人脸吃 AEC mono
            # （见 `_feed_face_mono`）。这是预期路径，别报警。
            return
        if prov is None or not getattr(prov, "pcm8_enabled", False):
            if not getattr(self, "_pcm8_warned_noch", False):
                self._pcm8_warned_noch = True
                logger.warning("[%s] 收到 pcm8，但本会话人脸未启用 / 未开 "
                               "8PCM 模式 —— 已忽略（检查 ORCH_FACE_PCM8）",
                               self.session_id)
            return
        n = len(pcm8) // 16
        if n != mic_samples and not getattr(self, "_pcm8_warned_len", False):
            self._pcm8_warned_len = True
            logger.warning("[%s] pcm8 与 mic 块长度不一致（%d vs %d 采样）"
                           "—— 按 pcm8 自身长度记账",
                           self.session_id, n, mic_samples)
        if not getattr(self, "_pcm8_logged", False):
            self._pcm8_logged = True
            logger.info("[%s] 8PCM 已接入远端人脸（%d 采样/块，8 声道）",
                        self.session_id, n)
        prov.set_pcm8(pcm8)

    def _feed_face_mono(self, seg: np.ndarray) -> None:
        """把一段**单声道**音频登记给远端人脸（8773 WAV 门控）。

        源是 **AEC 之后**的音频（``run_aec_recv`` 的输出）—— 播报回声已被
        消掉，8773 的 CAST-ASD 不会把喇叭声当成用户在说话。没有 AEC 时
        （浏览器原生 AEC / AEC 未启用）由 ``_fanout_direct`` 喂上游 mic，
        那一份也已经是浏览器消过回声的，语义一致。

        同步、非阻塞；真正的 WAV 封装 + HTTP 在人脸线程里做。
        """
        fw = self.face_worker
        prov = getattr(fw, "provider", None) if fw is not None else None
        if prov is None or getattr(prov, "audio_mode", "") != "wav":
            return
        if not getattr(self, "_face_mono_logged", False):
            self._face_mono_logged = True
            logger.info("[%s] 唇动音频 = AEC 后单声道（wav 模式："
                        "每帧带走自上次发送以来累积的音频，≤1s/帧）",
                        self.session_id)
        prov.set_wav_mono(seg)

    # ------------------------------------------------------------------ #
    #  8 声道原始输入转储（``-raw8.flac``）
    # ------------------------------------------------------------------ #
    def _dump_pcm8(self, pcm8: bytes, mic_samples: int) -> None:
        """把 8 声道原始块**流式**写进 ``-raw8.pcm``（收尾转 FLAC）。

        为什么与人脸解耦：8ch 是**原始输入音频**，算法侧（8767）要不要它
        与"我们想不想复现"是两件事。录制一开就存，客户端没给 8ch 就什么
        都不写（手机/浏览器麦的会话只有单声道 mic）。
        """
        if not self._dump_on:
            return
        if self._pcm8_fh is None:
            from pathlib import Path
            base = f"{self._dump_path}-{self.session_id}-raw8"
            Path(base).parent.mkdir(parents=True, exist_ok=True)
            self._pcm8_path = base + ".pcm"
            self._pcm8_fh = open(self._pcm8_path, "wb")
            logger.info("[%s] 8 声道原始音频转储开始：%s（16k/s16le/8ch）",
                        self.session_id, self._pcm8_path)
        n = len(pcm8) // (PCM8_CHANNELS * 2)
        # 与 mic 块对齐是**硬要求**：视频/单声道音频都以 mic 采样轴为准，
        # 8ch 一旦比它长或短，三者就错轴了。
        if n != mic_samples:
            if n > mic_samples:
                pcm8 = pcm8[:mic_samples * PCM8_CHANNELS * 2]
            else:
                pcm8 = pcm8 + b"\x00" * (
                    (mic_samples - n) * PCM8_CHANNELS * 2)
            if not self._pcm8_warned_len:
                self._pcm8_warned_len = True
                logger.warning("[%s] 8ch 块 %d 采样 ≠ mic 块 %d —— 已按 mic "
                               "块补零/截断，保证与视频同轴",
                               self.session_id, n, mic_samples)
        try:
            self._pcm8_fh.write(pcm8)
        except OSError as exc:  # noqa: BLE001
            logger.warning("[%s] 8 声道写盘失败（已停止该路转储）：%s",
                           self.session_id, exc)
            try:
                self._pcm8_fh.close()
            except OSError:
                pass
            self._pcm8_fh = None
            self._pcm8_path = None
            return
        self._pcm8_samples += mic_samples

    def _finish_pcm8_dump(self) -> None:
        """收尾：关文件 → 后台转 FLAC → 删中间 pcm。**失败不影响收尾。**"""
        if self._pcm8_path is None:
            return
        if self._pcm8_fh is not None:
            try:
                self._pcm8_fh.close()
            except OSError:
                pass
            self._pcm8_fh = None
        pcm = self._pcm8_path
        self._pcm8_path = None
        if not self._pcm8_samples:
            try:
                import os as _os2
                _os2.unlink(pcm)
            except OSError:
                pass
            return
        from .raw_dump import pcm8_to_flac
        loop = asyncio.get_event_loop()
        fut = loop.run_in_executor(None, pcm8_to_flac, pcm,
                                   self._pcm8_samples)
        self._pcm8_task = asyncio.ensure_future(fut)

    async def on_video_face(self, jpeg: bytes, t_ms: int = 0,
                            ctx_time: float = 0.0, epoch: int = 0) -> None:
        """收到人脸用视频帧（25fps，独立于音频块）。**绝不阻塞音频路径。**

        ⚠️ 这一路同时也是**原始录制**的来源 —— 前端只抓一路帧，同一份字节
        既喂人脸、又喂 Omni、又落盘，所以录下来的就是算法实际看到的
        （见 `raw_dump.py` 的模块说明）。
        """
        if self.closed:
            return
        self.stats["video_face_frames"] += 1
        now_ms = self._frame_time_ms(ctx_time, epoch)
        # ⚠️ 默认**不**再攒 face.mjpeg：视频最终只留 mkv 一份（`-c:v copy`
        #    的同一份字节），再存一路只是翻倍占盘 + 整场驻留内存。
        #    要逐帧取证时设 `ORCH_KEEP_FACE_MJPEG=1`。
        if self._dump_on and _KEEP_FACE_MJPEG:
            # 原样存 —— 与喂给 face_worker 的是同一份字节
            self._dump_face.append((now_ms, jpeg))
        if self._raw_wanted:
            w = self._raw_writer
            if w is None:
                # 懒建：没摄像头 / 没开开关的会话**零开销**
                from .raw_dump import RawVideoWriter
                w = self._raw_writer = RawVideoWriter(self._dump_path,
                                                      self.session_id)
                w.start()
            w.offer(now_ms, jpeg)
            self.stats["video_raw_frames"] += 1
        if self.face_worker is not None:
            # put_nowait：队列满则丢最旧帧（新帧对唇动状态更有价值）
            # ⚠️ t 必须是**音频采样轴**（FaceWorker 用 `t // 1600` 聚合 100ms
            #    唇动窗）。早先传 `clock.now()`（秒，且只有音频块推进 ⇒ 100ms
            #    粒度）—— 视频 25fps 时多帧拿到同一个 t，wav 配对会重复/跳变。
            self.face_worker.offer(jpeg, now_ms * SR // 1000)
        # Omni 的 1s 帧：**复用同一份字节**，前端不再单独发一条
        self._maybe_feed_omni(jpeg, now_ms)

    async def on_video_omni(self, jpeg: bytes, t_ms: int = 0) -> None:
        """收到 OmniLLM 用视频帧。

        ⚠️ **现在只有 replay 工具会走这里**。真机前端**不再发 `video_omni`**
        —— 它的 1s 帧与 `video_face` 是**同一份字节**（单路抓帧），
        再发一遍纯属浪费上行（1s 的那一帧上行翻倍）。
        真机路径改由 `on_video_face` 到点**直接把同一份字节转发**给 Omni，
        Omni 看到的帧**一模一样**（见那里的 `_maybe_feed_omni`）。
        """
        if self.closed:
            return
        if not self._omni_vision:
            # 视觉对 Omni 关闭：这一路的意义就是"给 Omni 看"，不发就没必要
            # 计数/落盘（否则 dump 里会出现 Omni 根本没看到的帧）。
            return
        self.stats["video_omni_frames"] += 1
        now_ms = int(self.clock.now() * 1000 // SR)
        if self._vlm_box_draw:
            need_state = False
            if self._state_client is not None and self.omni is not None:
                if now_ms - self._last_state_ms >= self._state_feed_ms:
                    prev_ms = self._last_state_ms
                    self._last_state_ms = now_ms
                    need_state = True
                    self._log_state_feed(now_ms, prev_ms)
            need_omni = self.omni is not None
            if need_state or need_omni:
                self._schedule_vlm_feed(
                    jpeg, now_ms * SR // 1000, need_state, need_omni,
                    now_ms, count_omni_stat=False)
            return
        if self._dump_on and _KEEP_FACE_MJPEG:
            self._dump_omni.append((now_ms, jpeg))
        if self.omni is not None:
            self.omni.offer_frame(jpeg)
            fid = self._emit_vlm_frame_debug(now_ms, jpeg, "omni")
            if fid is not None:
                self.omni.note_pending_frame_id(fid)
        # replay 只有这一路：state 帧历史的旁路供帧也要接上
        # （replay 按自身 `--omni-fps` 发帧，须与 ORCH_STATE_FPS 配对，
        # 见 docs/jev-state-changes-2026-12-15.md §5）
        self._feed_state_frame(jpeg, now_ms)

    #: Omni 抽帧间隔（毫秒）—— 与旧前端 `frameCounter === 0`（10 块 = 1s）同义
    OMNI_INTERVAL_MS = 1000

    def _log_state_feed(self, frame_ms: int, prev_ms: int) -> None:
        """state 供帧节拍的调试日志（`ORCH_STATE_FEED_DEBUG=1`；关着零开销）。

        Δ 是"距上次节拍"的实际间隔 —— 配置 500ms 时真机（25fps）会落在
        ~520ms（帧网格向上取整），看这条日志就能确认节拍有没有轮到。
        """
        if not self._state_feed_debug:
            return
        hist = getattr(self.omni, "_frame_history", None)
        logger.info("[%s] [state供帧] 节拍轮到 t=%dms Δ=%dms 历史=%d帧 fps=%.1f",
                    self.session_id, frame_ms, frame_ms - prev_ms,
                    len(hist) if hist is not None else 0, self._state_fps)

    def _feed_state_frame(self, jpeg: bytes, now_ms: int) -> None:
        """state head 的旁路供帧：按 1000/fps 间隔直接进帧历史。

        与 Omni 主流的 1s 节拍互不干扰：这条路径**不进 Omni KV**（fps=2 时
        一半的帧 Omni 没见过，可比性以 1s 档帧为交集）。state head 关闭时
        直接返回 —— 帧历史没有别的读者，关着就不该有开销。
        """
        if self._state_client is None or self.omni is None:
            return
        if now_ms - self._last_state_ms < self._state_feed_ms:
            return
        prev_ms = self._last_state_ms
        self._last_state_ms = now_ms
        self.omni.offer_state_frame(jpeg)
        self._log_state_feed(now_ms, prev_ms)
        fid = self._emit_vlm_frame_debug(now_ms, jpeg, "state")
        if fid is not None:
            self.omni.note_state_frame_id(fid)

    def _maybe_feed_omni(self, jpeg: bytes, now_ms: int) -> None:
        """按 1s 边界把**同一份字节**转给 OmniLLM。

        ⚠️ 用**帧自己的会话时刻** `now_ms` 判断，不是墙上时钟 —— 这样
        抽帧节奏与音频时间轴一致，且与旧行为（每 10 个音频块一次）等价。
        ⚠️ 只在真机路径（`on_video_face`）调用；replay 走 `on_video_omni`。
        """
        if self.omni is None or not self._omni_vision:
            return
        if self._vlm_box_draw:
            # 闸门同步判定并推进（避免多帧并发重复触发），等待+画框放后台
            need_state = False
            if self._state_client is not None:
                if now_ms - self._last_state_ms >= self._state_feed_ms:
                    prev_ms = self._last_state_ms
                    self._last_state_ms = now_ms
                    need_state = True
                    self._log_state_feed(now_ms, prev_ms)
            need_omni = False
            if now_ms - self._last_omni_ms >= self.OMNI_INTERVAL_MS:
                self._last_omni_ms = now_ms
                need_omni = True
            if not need_state and not need_omni:
                return
            self._schedule_vlm_feed(
                jpeg, now_ms * SR // 1000, need_state, need_omni, now_ms)
            return
        # 500ms/fps 档旁路（state 帧历史）**必须**排在 1s 闸的 early-return
        # 之前，否则 1s 边界之间的帧进不了历史
        self._feed_state_frame(jpeg, now_ms)
        if now_ms - self._last_omni_ms < self.OMNI_INTERVAL_MS:
            return
        self._last_omni_ms = now_ms
        self.omni.offer_frame(jpeg)
        fid = self._emit_vlm_frame_debug(now_ms, jpeg, "omni")
        if fid is not None:
            self.omni.note_pending_frame_id(fid)
        # 不再单独落 omni 这一路：它是 face 那一路的子集（同一份字节），
        # mkv 里已经有了（见 `_KEEP_FACE_MJPEG` 的说明）。
        if self._dump_on and _KEEP_FACE_MJPEG:
            self._dump_omni.append((now_ms, jpeg))
        self.stats["video_omni_frames"] += 1

    def _note_face_box_obs(self, ev, fs) -> None:
        """记录人脸观测的框（按 `obs.t` 精确配对 + 按到达时刻记最新）。"""
        if not self._vlm_box_draw:
            return
        try:
            t = int(ev.t)
            valid = bool(ev.valid)
            box = tuple(float(v) for v in ev.box) if ev.box else None
            sw = int(fs[0]) if fs else None
            sh = int(fs[1]) if fs else None
            self._face_box_obs[t] = (valid, box, sw, sh)
            if len(self._face_box_obs) > 64:
                for old in list(self._face_box_obs)[:-64]:
                    self._face_box_obs.pop(old, None)
            self._latest_box_obs = (time.monotonic(), valid, box, sw, sh)
        except Exception:  # noqa: BLE001 —— 缓存失败不影响人脸主路径
            logger.debug("记录人脸框观测失败", exc_info=True)

    def _box_debug_log(self, frame_t: int, outcome: str, waited_ms: float,
                       detail: str = "") -> None:
        """画框对齐的调试日志（复用 `ORCH_STATE_FEED_DEBUG`；关着零开销）。"""
        if not self._state_feed_debug:
            return
        logger.info("[%s] [VLM画框] t=%dms %s 等%.0fms%s",
                    self.session_id, frame_t * 1000 // SR, outcome,
                    waited_ms, (" " + detail) if detail else "")

    async def _select_vlm_face_box(self, frame_t: int):
        """选这一帧要画的框。返回 `(valid, box, src_w, src_h)` 或 None。

        A：按 `obs.t == frame_t` 轮询（总超时 `_vlm_box_timeout_ms`）；
        B：A 超时 / 关闭等待 ⇒ 取最新观测（到达时刻在 hold 窗口内且有效）。
        A 命中 `valid=False` 返回该无效观测（调用方不画，且不退回 B）。
        """
        t0 = time.monotonic()
        if self._vlm_box_wait:
            rounds = max(1, self._vlm_box_poll_rounds)
            per_round = max(0.0, (self._vlm_box_timeout_ms / 1000.0)
                            / rounds)
            for i in range(rounds):
                obs = self._face_box_obs.get(frame_t)
                if obs is not None:
                    self._last_box_wait_ms = (time.monotonic() - t0) * 1000
                    self._box_debug_log(
                        frame_t, "A精确命中", (time.monotonic() - t0) * 1000,
                        f"第{i + 1}/{rounds}轮 valid={obs[0]}")
                    return obs
                if per_round > 0:
                    await asyncio.sleep(per_round)
        waited_ms = (time.monotonic() - t0) * 1000
        self._last_box_wait_ms = waited_ms
        latest = self._latest_box_obs
        if latest is None:
            self._box_debug_log(frame_t, "无任何观测→发原帧", waited_ms)
            return None
        arrived, valid, box, sw, sh = latest
        age_ms = (time.monotonic() - arrived) * 1000
        if age_ms > self._vlm_box_hold_ms:
            self._box_debug_log(frame_t, "B hold过期→发原帧", waited_ms,
                                f"obs龄={age_ms:.0f}ms")
            return None
        if not valid or not box or not sw or not sh:
            self._box_debug_log(frame_t, "B观测无效→发原帧", waited_ms,
                                f"valid={valid}")
            return None
        self._box_debug_log(
            frame_t, "B兜底命中" if self._vlm_box_wait else "B直取(WAIT=0)",
            waited_ms, f"obs龄={age_ms:.0f}ms")
        return (True, box, sw, sh)

    def _schedule_vlm_feed(self, jpeg: bytes, frame_t: int, need_state: bool,
                           need_omni: bool, frame_ms: int,
                           *, count_omni_stat: bool = True) -> None:
        task = asyncio.create_task(self._feed_vlm_with_box(
            jpeg, frame_t, need_state, need_omni, frame_ms,
            count_omni_stat=count_omni_stat))
        self._vlm_box_tasks.add(task)
        task.add_done_callback(self._vlm_box_tasks.discard)

    async def _feed_vlm_with_box(self, jpeg: bytes, frame_t: int,
                                 need_state: bool, need_omni: bool,
                                 frame_ms: int, *,
                                 count_omni_stat: bool = True) -> None:
        """等 face 观测 →（有框时）在副本上画框 → 交 state/Omni 路径。"""
        drawn = jpeg
        try:
            obs = await self._select_vlm_face_box(frame_t)
            if obs is not None and obs[0] and obs[1] and obs[2] and obs[3]:
                try:
                    from . import vlm_box
                    loop = asyncio.get_running_loop()
                    drawn = await loop.run_in_executor(
                        None, vlm_box.draw_face_box, jpeg, obs[1],
                        (obs[2], obs[3]))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[%s] VLM 画框失败，发原帧: %s",
                                   self.session_id, exc)
                    drawn = jpeg
            if self.closed or self.omni is None:
                return
            if need_state:
                self.omni.offer_state_frame(drawn)
                fid = self._emit_vlm_frame_debug(frame_ms, drawn, "state")
                if fid is not None:
                    self.omni.note_state_frame_id(fid)
            if need_omni:
                self.omni.offer_frame(drawn)
                fid = self._emit_vlm_frame_debug(frame_ms, drawn, "omni")
                if fid is not None:
                    self.omni.note_pending_frame_id(fid)
                if self._dump_on and _KEEP_FACE_MJPEG:
                    self._dump_omni.append((frame_ms, drawn))
                if count_omni_stat:
                    self.stats["video_omni_frames"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] VLM 送帧任务异常: %s", self.session_id, exc)

    def _emit_vlm_frame_debug(self, t_ms: int, jpeg: bytes,
                              kind: str) -> Optional[int]:
        """仅当客户端显式请求 vlm_debug 时回传实际送 VLM 的帧副本。

        返回本帧分配的 debug-only ``frame_id``；未开启时返回 ``None``。
        """
        if not self._vlm_debug:
            return None
        import base64 as _b64
        from .protocol import VlmFrameDisplay
        self._vlm_frame_seq += 1
        fid = self._vlm_frame_seq
        self._send_display(VlmFrameDisplay(
            t_ms=int(t_ms), kind=kind, frame_id=fid,
            jpeg_base64=_b64.b64encode(jpeg).decode("ascii")))
        return fid

    @property
    def recording(self) -> bool:
        """本次会话是否在转储（`session.ready` 据此决定要不要 8ch）。"""
        return bool(self._dump_on)

    def enable_raw_record(self, on: bool) -> None:
        """客户端在 `session.start` 里带 `record_raw=true` 时开转储。

        ⚠️ 这是**唯一**打开转储的入口。设计意图：录制是"为离线复现而抓
        数据"，应当由**需要它的人**主动发起 —— 而不是所有连进来的客户端
        （尤其 replay 工具）都在共享的 `orchdump/` 里留一堆垃圾。

        实测踩过：105 上跑一轮 replay 验证，就在共享目录里多出
        `s-<sid>-mic.wav`（该会话只有音频、没有视频）。
        多人共用一台服务时这类噪声会越积越多，还容易和真实录制混淆。
        """
        if on and self._dump_path is None:
            logger.info("[%s] 请求录制，但未设置 ORCH_DUMP_AUDIO "
                        "—— 不知道往哪落，忽略", self.session_id)
            return
        if on:
            self._dump_on = True
            self._raw_wanted = True
            logger.info("[%s] 客户端请求录制 —— 转储已开（前缀 %s）",
                        self.session_id, self._dump_path)

    def enable_aec_monitor(self, on: bool) -> None:
        """客户端在 `session.start` 里带 `aec_monitor=true` 时开监听。

        每块 AEC 输出（10Hz/100ms）以 ``aec.monitor`` 回传，供回放工具
        播放"ASR 实际听到的音频"。**只影响调试回路**：ASR/Omni 仍走原
        路径；队列满直接丢块，不会反压音频扇出。
        """
        self._aec_monitor = bool(on)
        if on:
            logger.info("[%s] 客户端请求 AEC 监听 —— 回传 AEC 输出", self.session_id)

    def enable_vlm_debug(self, on: bool) -> None:
        """客户端在 `session.start` 里带 `vlm_debug=true` 时开调试回传。

        只影响调试回路：回传 `vlm.frame`（实际送 VLM 的帧副本）以及
        downstream 的 `vlm.state` / `vlm.desc`；不改变 VLM 主路径。
        """
        self._vlm_debug = bool(on)
        if on:
            logger.info("[%s] 客户端请求 VLM 调试 —— 回传 vlm.frame/"
                        "vlm.state/vlm.desc", self.session_id)

    def _finish_raw_record(self) -> None:
        """收尾：停写线程 → 合成单文件。**失败不影响会话收尾。**"""
        w = self._raw_writer
        if w is None:
            return
        self._raw_writer = None
        self.stats["video_raw_dropped"] = w.dropped
        try:
            w.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 原始视频收尾失败：%s", self.session_id, exc)
            return
        # 合成放到后台任务，**不 await** —— ffmpeg 再慢也不能拖住收尾。
        # 音轨优先用 8ch 原始输入（要等它的 FLAC 转码完），见 `_mux_after_pcm8`。
        self._mux_task = asyncio.ensure_future(self._mux_after_pcm8())

    async def _mux_after_pcm8(self) -> None:
        """等 8ch 转 FLAC 完成后 mux —— 音轨优先 8ch（见 raw_dump 说明）。

        ``close()`` 里 `_finish_pcm8_dump()` 先于本方法被调用，所以
        ``_pcm8_task`` 已经存在。**不在 executor 里等另一个 executor
        future**（默认线程池会被饿死），改在事件循环里等。

        ⚠️ 超时/失败只告警：本次 mux 退回单声道音轨，flac 稍后出现时
        留在盘上（不会被删）—— 数据不丢，只差"没进容器"。
        """
        from functools import partial

        from .raw_dump import mux_raw_video

        raw8, n = None, 0
        if self._pcm8_task is not None:
            # 转码是后台线程池干活，这里只等结果。给 4× 实时余量
            # （30s 对长会话不够：30 分钟录音的 flac 可能要几十秒）。
            budget = max(30.0, self._pcm8_samples / 16000.0 / 4.0)
            try:
                raw8 = await asyncio.wait_for(
                    asyncio.shield(self._pcm8_task), budget)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 8ch 转码未在 %.0fs 内完成/失败（%s）—— "
                               "本次 mux 只用单声道音轨；flac 若稍后生成会保留",
                               self.session_id, budget, exc)
                raw8 = None
        if raw8:
            n = self._pcm8_samples
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(
                None, partial(mux_raw_video, self._dump_path,
                              self.session_id, raw8=raw8, raw8_samples=n))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 合成复现文件失败：%s", self.session_id, exc)

    async def on_playback_receipt(self, response_id: str,
                                  phase: str, ctx_time: float,
                                  seq: int = 0,
                                  sample_offset: int = 0,
                                  *, start_ctx: float = 0.0,
                                  stop_ctx: float = 0.0,
                                  epoch: int = 0,
                                  client_remaining_s: float | None = None,
                                  client_paused: bool | None = None,
                                  audio_ctx_state: str | None = None,
                                  audio_ctx_time: float | None = None) -> None:
        """播放回执。

        ⚠️ 浏览器的 ``ctx_time``（AudioContext 秒）与我们的会话采样时钟
        是**两个时钟域**，绝不能直接混用。换算必须走
        ``clock.ctx_to_sample()``（它靠 mic 块自带的锚点拟合，是精确的）。

        早期实现直接把 ``ctx_time`` 当采样位置用，导致写入位置变成大负数、
        参考轨读出来全是 0（AEC 的 farend 恒为静音）。不要退回那种做法。
        """
        log_playback_receipt(
            logger,
            session_id=self.session_id,
            phase=phase,
            response_id=response_id,
            ctx_time=ctx_time,
            seq=seq,
            sample_offset=sample_offset,
            start_ctx=start_ctx,
            stop_ctx=stop_ctx,
            epoch=epoch,
            remaining_s=client_remaining_s,
            paused=client_paused,
            audio_ctx_state=audio_ctx_state,
            audio_ctx_time=audio_ctx_time,
        )
        if self.closed or self.ref_track is None:
            return

        # ---- 实际出声边沿（playing / stopped）----
        # ⚠️ **只有这两个 phase 能定义 playback_active**。它们由浏览器按
        #    `player.remaining()`（读 AudioContext 音频时钟）算出、边沿触发，
        #    和 tts.start/tts.end 无关。
        #
        #    早先用 `armed`（承诺起播，还带 200ms 提前量）当"开始出声"、
        #    用 `ended`（音频送完）当"停止"，两头都不准：开头早报 200ms+，
        #    结尾早报几百 ms（耳朵里尾巴还在响）。PRD 要的是表达层事实，
        #    那就只能由表达层按真实播放进度写。
        #
        #    多句连播时浏览器一路报 playing（后一句紧接着排上），中间不会
        #    掉到 stopped —— 正是"前一句播完立即播下一句"该有的表现。
        if phase in ("playing", "stopped"):
            self._notify_playback_active(
                phase == "playing",
                source="client",
                phase=phase,
                response_id=response_id,
                client_remaining_s=client_remaining_s,
                client_paused=client_paused,
                audio_ctx_state=audio_ctx_state,
                audio_ctx_time=audio_ctx_time,
            )
            return

        if phase == "armed":
            # 浏览器**承诺**的起播时刻 —— 执行器正等着它去 place() 参考轨。
            # ⚠️ 这里**不再**置 playback_active（它只表示"排程好了"，不是
            #    "在出声"，见上）。
            self._note_armed(response_id, start_ctx, epoch)
            self._post_downstream_playback(response_id, phase, ctx_time, seq)
            return

        if (phase == "started" and start_ctx > 0.0
                and response_id in self._armed):
            # 校验：实际排程时刻 vs 承诺。**只告警，不修正** ——
            # 此时参考轨已按承诺落位、AEC 已在读它，重新对齐意味着
            # 一段"位置错的参考"要被回滚，而 realign 需要保留每句的
            # 重采样结果并理清它与 truncate/resize 的交互，代价远大于收益。
            # 几毫秒的偏差损失几个 dB 抑制，但"截断重写"一旦时机错位就是
            # 整段回声漏进 ASR（正是我们要修的故障）。
            actual = self.clock.ctx_to_sample(start_ctx, epoch)
            if actual is not None:
                delta = actual - self._armed[response_id]
                self.anchor_delta_ms = delta / SR * 1000.0
                if abs(delta) > int(0.005 * SR):
                    logger.warning(
                        "[%s] 起播承诺未兑现：response=%s 承诺与实测差 "
                        "%.1fms —— 参考轨会有同等错位（容忍窗仅 ±5ms）",
                        self.session_id, response_id, delta / SR * 1000.0,
                    )
            self._post_downstream_playback(response_id, phase, ctx_time, seq)
            return
        if phase == "paused":
            # 软打断：浏览器**保留**了缓冲与精确的已播位置，只是把源掐了。
            # ``sample_offset`` = 已播采样数（16k 基准）—— 执行器据此裁剪
            # 参考轨，并在这里等着它（见 `wait_paused`）。
            #
            # ⚠️ 这里**只记录、不动参考轨** —— 裁剪由执行器在**打包封存时**
            #    一次性做完（它还要顺带把流停掉），两边各裁一刀会互相打架。
            played = int(sample_offset) if sample_offset > 0 else 0
            self._paused_played[response_id] = played
            w = self._paused_evt.get(response_id)
            if w is not None:
                w.put(played)
            self._post_downstream_playback(response_id, phase, ctx_time, seq)
            return

        if phase == "resumed":
            # 续播已开始。落位由执行器按随后的 ``armed`` 承诺做，这里只转发
            # 给下游（IC 可据此继续维持"在说"的判定）。
            self._post_downstream_playback(response_id, phase, ctx_time, seq)
            return

        # ⚠️ **回执一律不截断参考轨**（`started` / `ended` / `cancelled` 都不）。
        #
        # 这是踩过两次的地方，两次都是"在回执里按 clock.now() 截断"惹的祸：
        #
        # ① `ended` 也截（早先的 bug）：`tts.end` 到达时浏览器**才刚开始播**
        #    （TTS 是整段一次性送完的，还有 200ms 提前量），于是"当前时刻"
        #    远在整段音频之前 → **整段参考被清掉**。真机实测：TTS 报 5.85s、
        #    ref 写入区间也正好 5.85s，但非零只有 0.6s（`非零 6/152 = 4%`）。
        #
        # ② `cancelled` 也截（本轮）：服务端在打断时已经**精确**截断过了
        #    （见 `ActionExecutor._interrupt_current`，它用
        #    `max(now, started)` 区分"还没起播"与"已播到中途"）。等浏览器的
        #    回执绕一圈回来时，**新句往往已经开始落位** —— 此时再按
        #    `clock.now()` 截一刀，会**把新句的参考切掉一截**
        #    （实测：新句 3.0s → 1.98s），新回复的回声又对不上了。
        #
        # ⚠️ 唯一的例外：`cancelled` 带回 `sample_offset`（前端报的
        # **实际播出**采样数）时，用**观测值**校正参考轨。
        #
        # 为什么这个例外是安全的（而"按 clock.now() 截断"不安全）：
        # 它**锚在本 response 自己的落位起点上**，与"会话现在跑到哪了"
        # 无关 —— 所以新句有没有开始落位都不影响它，不会误伤。
        #
        # 服务端的 `_interrupt_current` 已按预测做过一次截断；这里用真实
        # 观测值再校一次，把"预测与实际"的偏差抹平（这正是用户指出的：
        # 只要参考轨严格跟随**实际播出**，打断后它自然就是对的）。
        if phase == "cancelled":
            # 两个**独立**的实测观测：前端报的实际播出采样数（sample_offset）
            # 与"实际停下的 ctx 时刻 - 落位起点"（stop_ctx）。取**保守**的
            # 那个（更小 = 保留更少）。`resize` 只能缩短，所以取小是安全的；
            # 取大则会留下没播出去的音频当参考，AEC 去追一个不存在的回声。
            keep = int(sample_offset) if sample_offset > 0 else 0
            if stop_ctx > 0.0 and self._armed.get(response_id) is not None:
                span_start = self.ref_track.started_at(response_id)
                stop_at = self.clock.ctx_to_sample(stop_ctx, epoch)
                if span_start is not None and stop_at is not None:
                    by_ctx = max(0, stop_at - span_start)
                    keep = min(keep, by_ctx) if keep > 0 else by_ctx
            if keep > 0:
                n = self.ref_track.resize(response_id, keep)
                if n:
                    logger.info(
                        "按前端**实测**播出量校正 %s：保留 %.2fs，"
                        "清掉其后 %d 采样（%.2fs）—— 预测!=实际 时以此为准",
                        response_id, keep / SR, n, n / SR,
                    )
        self._post_downstream_playback(response_id, phase, ctx_time, seq)
        # ⚠️ 这里**不再**置 playback_active：
        #    `ended`   = 音频**送**完了（流式下一次推完几十秒，送到时往往才刚
        #                起播）—— 拿它当"停止"会在开播两秒后就报停，而耳朵里
        #                还在响。
        #    `cancelled` = 被打断，但浏览器随后会按真实进度报 `stopped`。
        #    两种情况都由浏览器的 playing/stopped 收口（见本函数开头）。
        #
        #    `ended`/`cancelled` 本身**不能删** —— 参考轨的截断与
        #    `sample_offset` 校正还靠它们。

    # ------------------------------------------------------------------ #
    #  播放锚点（armed 承诺）
    # ------------------------------------------------------------------ #

    class _ArmedEvent:
        """一个可被 set 多次的等待点（armed 可能比执行器的等待先到）。"""
        __slots__ = ("evt", "value")

        def __init__(self) -> None:
            self.evt = asyncio.Event()
            self.value: Optional[int] = None

        def put(self, value: Optional[int]) -> None:
            self.value = value
            self.evt.set()

    def _note_armed(self, response_id: str, start_ctx: float,
                    epoch: int = 0) -> None:
        """记录浏览器承诺的起播时刻，唤醒等待中的执行器。

        ⚠️ 换算不出来（锚点还不够、context 换了）也要唤醒 —— 否则执行器
        会一直干等到超时，白白给每句话加 500ms 延迟。此时 value 为 None，
        执行器退回预测路径。
        """
        at: Optional[int] = None
        if start_ctx > 0.0:
            at = self.clock.ctx_to_sample(start_ctx, epoch)
        if at is not None:
            self._armed[response_id] = at
            self.anchor_source = "ack"
        wait = self._armed_evt.get(response_id)
        if wait is not None:
            wait.put(at)

    def arm_waiter(self, response_id: str) -> "_ArmedEvent":
        """为某个 response 注册等待点（执行器在发 tts.start 之后调用）。"""
        w = self._ArmedEvent()
        if response_id in self._armed:
            # 回执先到了（本地回环/极快网络）—— 直接给值，别让它等超时
            w.put(self._armed[response_id])
        self._armed_evt[response_id] = w
        return w

    def release_waiter(self, response_id: str) -> None:
        self._armed_evt.pop(response_id, None)

    def clear_armed(self, response_id: str) -> None:
        """丢掉某 response 的**旧**起播承诺与等待点。

        续播专用：暂停前那次 ``armed`` 承诺指向的是暂停前的时刻，早已过期。
        不清掉的话 `arm_waiter` 会把它当成"回执先到了"直接返回，参考轨就被
        落位到过去，续播那一段的回声完全对不上。
        """
        self._armed.pop(response_id, None)
        self._armed_evt.pop(response_id, None)

    # ---- 暂停回执（软打断）----

    def pause_waiter(self, response_id: str) -> "_OrchestratorSession._ArmedEvent":  # type: ignore[name-defined]
        """为某 response 注册「暂停已生效」等待点（执行器在发 tts.pause 前调用）。"""
        w = self._ArmedEvent()
        # ⚠️ 每次暂停都要**新读数**：把上一轮的已播量清掉，否则同一句被暂停
        #    两次时第二次会立刻拿到第一次的值（相当于没停）。
        #    这里不做「回执先到」的预填 —— 等待点是在发 `tts.pause` **之前**
        #    注册的，回执不可能更早。
        self._paused_played.pop(response_id, None)
        self._paused_evt[response_id] = w
        return w

    def release_pause_waiter(self, response_id: str) -> None:
        self._paused_evt.pop(response_id, None)

    async def wait_paused(self, response_id: str,
                          timeout: float) -> Optional[int]:
        """等浏览器回报「已停 + 已播多少」；超时返回 None（→ 用估算回退）。"""
        w = self._paused_evt.get(response_id)
        if w is None:
            return None
        try:
            await asyncio.wait_for(w.evt.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        return w.value

    async def wait_armed(self, response_id: str,
                         timeout: float) -> Optional[int]:
        """等浏览器承诺的起播时刻；超时或换算不出返回 None（→ 预测回退）。"""
        w = self._armed_evt.get(response_id)
        if w is None:
            return None
        try:
            await asyncio.wait_for(w.evt.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        return w.value

    def _post_downstream_playback(self, response_id: str, phase: str,
                                  ctx_time: float, seq: int) -> None:
        from .downstream.interface import PlaybackReceipt
        self.post_downstream(PlaybackReceipt(
            t=self.clock.now(), response_id=response_id,
            phase=phase, ctx_time=ctx_time, seq=seq,
        ))

    # ------------------------------------------------------------------ #
    #  AEC 输出扇出
    # ------------------------------------------------------------------ #

    async def run_aec_recv(self) -> None:
        """AEC 接收循环：把清洗后的音频入队，供 ASR / OmniLLM 消费。"""
        if self.aec is None:
            return
        loop = asyncio.get_running_loop()

        def on_audio(seg: np.ndarray) -> None:
            self._dump_aec_out(seg)
            # 唇动（8773 wav 模式）吃这段**已消回声**的单声道 —— 与入队
            # 并列登记，不改变音频路径延迟。
            self._feed_face_mono(np.asarray(seg).reshape(-1))
            self.stats["aec_segments_out"] += 1
            self.stats["aec_samples_out"] += int(np.asarray(seg).size)
            self.metrics.inc("aec_segments")
            # 实时 ERLE 的输出侧：只看**测量窗口内**的输出。
            # （早先无条件累加 → 分母被空闲时段的输出灌大，比值失真）
            if self._erle_active:
                a = np.asarray(seg)
                self._erle_cur_aec += float(np.mean(a ** 2)) * a.size
            # 首窗延迟（相对会话开始收音频）
            lat = self.aec.first_result_latency_ms() if self.aec else None
            if lat is not None and self.metrics.aec_first_window.count == 0:
                self.metrics.aec_first_window.record(lat)
            # 从非 asyncio 上下文回投
            try:
                self._aec_out_q.put_nowait(np.asarray(seg).reshape(-1))
            except asyncio.QueueFull:
                self.stats["down_dropped"] += 1

        # AecClient.recv_loop 是 async，直接在 loop 里跑
        await self.aec.recv_loop(on_audio)

    # ---- AEC 感知（snr_db / noise.burst）-------------------------------- #

    async def run_aec_perception(self) -> None:
        """AEC 感知查询循环：逐 300ms 窗查 ``snr_db`` / ``noise.burst``。

        为什么要单独一路：ASR 的感知吃的是**降噪后**音频，真实环境的噪声
        已被 SE 抹掉（SNR 偏高、突发噪声被平滑）；AEC 服务能在原始近端
        上算同样的指标。查询是旁路能力 —— 任何失败都只是「这一窗没有」，
        永远回退到 ASR 的值。

        时间轴：查询时间原点 = 本轮近端首样本，而 AEC 样本守恒，所以
        ``aec.sent_ms`` 就是「已可查」的上界（减去批次+推理余量 400ms）。
        """
        if self.aec is None or self.aec_perception_mode == "off":
            return
        if not getattr(self.aec, "perception_enabled", False):
            logger.info("[%s] AEC 服务未提供感知（enable_perception 未生效）"
                        "—— snr/突发噪声仍用 ASR 的值", self.session_id)
            return
        logger.info("[%s] AEC 感知已启用（mode=%s，窗=%dms，护栏=%dms）",
                    self.session_id, self.aec_perception_mode,
                    self._perc_win_ms, self._perc_guard_ms)
        while not self.closed:
            try:
                await self._perc_step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # 感知是旁路：任何异常都不许把会话带下水
                logger.warning("[%s] AEC 感知步骤异常: %s: %s",
                               self.session_id, type(exc).__name__, exc)
            await asyncio.sleep(0.1)

    async def _perc_step(self) -> None:
        """查一个窗口（能查多少查多少，游标只增）。"""
        aec = self.aec
        avail = aec.sent_ms - self._perc_guard_ms
        if self._perc_cursor_ms + self._perc_win_ms > avail:
            return
        a = self._perc_cursor_ms
        b = a + self._perc_win_ms
        state = await aec.query_perception(a, b, timeout=1.0)
        if state is None:
            self._perc_bad += 1
            self._perc_fail_streak += 1
            now = time.monotonic()
            if self._perc_stuck_since is None:
                self._perc_stuck_since = now
            if self._perc_fail_streak == 10:
                logger.warning("[%s] AEC 感知连续 %d 次查询失败（游标 %dms）"
                               "—— 继续重试；查得太多时说明服务端缓存已滚动"
                               "出界", self.session_id,
                               self._perc_fail_streak, a)
            # 兜底：缓存是滚动的（服务端只留最近几秒），一直失败会让游标
            # 永久卡在同一个起点、感知整体失效。超过 5s 就跳过这窗。
            if now - self._perc_stuck_since > 5.0:
                logger.warning("[%s] AEC 感知卡在 %dms 超过 5s —— 跳过该窗口",
                               self.session_id, a)
                self._perc_cursor_ms = b
                self._perc_fail_streak = 0
                self._perc_stuck_since = None
            return
        self._perc_fail_streak = 0
        self._perc_stuck_since = None
        self._perc_cursor_ms = b
        self._perc_done += 1

        snr = state.get("snr_db")
        try:
            snr = float(snr) if snr is not None else None
        except (TypeError, ValueError):
            snr = None
        nz = state.get("noise")
        nz = nz if isinstance(nz, dict) else {}
        burst = nz.get("burst")
        burst = burst if isinstance(burst, dict) else {}
        detected = bool(burst.get("detected"))
        # ---- 静音窗剔除（**只对 snr**）----
        # 近端没语音的窗口 SNR 天然很低，采纳它会让 IC 的
        # `hearing_doubt()` 判「没听清」→ 用户正常说话却反复「请再说」。
        # 突发噪声则相反：它典型就发生在静音里（有语音时被掩蔽），
        # 用语音能量门去筛会把唯一能检到的窗口剔掉 —— 所以 burst 不筛。
        rms_db = self._perc_window_rms(a, b)
        gated = (rms_db is not None
                 and self._perc_noise_floor_db is not None
                 and rms_db >= self._perc_noise_floor_db + 6.0)
        if not gated:
            snr = None
        self._perc_windows.append({
            "start_ms": a, "end_ms": b,
            "snr_db": snr, "burst": detected,
            "burst_type": burst.get("type"),
            "burst_prob": burst.get("prob"),
            "gated": gated,
        })
        self._perc_trim()

    def _perc_note_mic(self, x: np.ndarray) -> None:
        """记一块原始近端的电平（100ms 块），维护自适应噪底。"""
        n = x.shape[-1]
        rms = float(np.sqrt(np.mean(x ** 2))) + 1e-9
        db = 20.0 * float(np.log10(rms))
        t_end = int((self.aec.samples_sent + n) * 1000 // SR)
        self._perc_rms.append((t_end, db))
        # 噪底：快降慢升（每块最多 +0.05dB ≈ 0.5dB/s）。这样长时间的
        # 稳态噪声会被当成底，而偶尔的咳嗽/关门不会把底抬高。
        if self._perc_noise_floor_db is None or db < self._perc_noise_floor_db:
            self._perc_noise_floor_db = db
        else:
            self._perc_noise_floor_db = min(db, self._perc_noise_floor_db + 0.05)
        # 保留 10s：2pass-offline 到达时段内音频往往已 2~3s 旧，2.5s 会
        # 把要查的电平裁掉（短句能量画像用）。
        while self._perc_rms and self._perc_rms[0][0] < t_end - 10000:
            self._perc_rms.popleft()

    def _perc_window_rms(self, start_ms: int, end_ms: int) -> Optional[float]:
        """窗口内 100ms 块的**最大**电平（dBFS）。含语音的窗必然过门。"""
        vals = [db for (t_end, db) in self._perc_rms
                if start_ms < t_end <= end_ms]
        return max(vals) if vals else None

    def _perc_trim(self) -> None:
        if self.aec is None:
            return
        keep_from = self.aec.sent_ms - 2500
        while self._perc_windows and self._perc_windows[0]["end_ms"] < keep_from:
            self._perc_windows.popleft()

    def _perc_values(self) -> Optional[Dict[str, Any]]:
        """近 2.5s 的聚合值；没有任何窗口时返回 None（保留 ASR 原值）。"""
        if self.aec_perception_mode == "off" or self.aec is None:
            return None
        if not self._perc_windows:
            return None
        now_ms = self.aec.sent_ms
        wins = [w for w in self._perc_windows if w["end_ms"] >= now_ms - 2500]
        if not wins:
            return None
        snrs = [w["snr_db"] for w in wins if w["snr_db"] is not None]
        # 中位数：单窗抖动（服务端只在跨「静音→语音」的窗口给 snr，值本身
        # 也有 ±5dB 的跳变）会把 snr 压到 5dB 以下误触发 hearing_doubt。
        snr = float(np.median(snrs)) if snrs else None
        burst_wins = [w for w in wins if w["burst"]]
        last_burst = burst_wins[-1] if burst_wins else None
        return {
            "snr_db": snr,
            "burst": bool(burst_wins),
            "burst_type": last_burst["burst_type"] if last_burst else None,
            "burst_prob": last_burst["burst_prob"] if last_burst else None,
            "n_win": len(wins),
            "n_snr": len(snrs),
            "n_gated": sum(1 for w in wins if w["gated"]),
        }

    def _log_aec_perception(self, asr_snr: Any,
                            perc: Dict[str, Any]) -> None:
        """感知对照日志（值变化或每 5s 一条，避免刷屏）。"""
        key = (perc["snr_db"], perc["burst"], perc["burst_type"])
        now = time.monotonic()
        if key == self._perc_log_key and now - self._perc_logged_at < 5.0:
            return
        self._perc_log_key = key
        self._perc_logged_at = now
        logger.info(
            "[%s] AEC 感知: snr=%s burst=%s/%s 窗口=%d(含snr=%d,过门=%d) "
            "| 原ASR snr=%s%s",
            self.session_id,
            "-" if perc["snr_db"] is None else f"{perc['snr_db']:.1f}dB",
            perc["burst"], perc["burst_type"] or "-",
            perc["n_win"], perc["n_snr"], perc["n_gated"],
            "-" if asr_snr is None else asr_snr,
            "" if self.aec_perception_mode == "apply" else "（未生效）")

    async def run_asr_recv(self) -> None:
        """ASR 接收循环：原始 JSON → downstream 事件。

        时间戳换算：ASR 的毫秒时间戳原点是**其流起点**，``asr.stream_t0``
        标注该起点在会话采样轴上的位置。
        """
        if self.asr is None:
            return
        from .asr.client import extract_turnsense, parse_final

        def on_message(msg: dict) -> None:
            mode = str(msg.get("mode") or "")
            # ---- 唇动切分的「段活跃」跟踪 ----
            # 只有段活跃时才允许切（段已关还发 false 会得到空 final，把刚
            # 推出的高置信快照清掉）。切分之后服务端**不再补发 vad
            # speech_start**（实测），所以不能靠 VAD 事件判断段是否活跃 ——
            # 以 2pass-online 置位、2pass-offline / is_final 清零。
            if mode == "2pass-online":
                if not self._asr_seg_active:
                    self._asr_seg_active = True
                    # 上一段的 host overlap 粘滞到这里清掉；若重叠仍在持续
                    # （逐脸多 speaking），保留并让仲裁器重新确认。
                    if self._seg_overlap and not self._face_arbiter.overlap_now:
                        self._seg_overlap = False
                        if self._lip_gate is not None:
                            self._lip_gate.set_force_open(False)
                        logger.info("[%s] 多人重叠段结束（新段开始）",
                                    self.session_id)
                    self._lip_cut_gate.segment_started()
                    self._face_arbiter.reset()
                    self._pending_face_switch = None
                    self._seg_face = self._snapshot_seg_face()
                    if self._voice_cut is not None:
                        self._voice_cut.segment_started()
                    if self._lip_confirm is not None:
                        _sid, _pa = self._lip_confirm.on_segment_start(
                            self.clock.now(), time.monotonic())
                        if _pa == "release":
                            self._emit_held_final("新段开始前确认")
                        elif _pa == "drop":
                            self._drop_held_final("新段开始前到期")
            elif mode == "2pass-offline" or msg.get("is_final"):
                if self._asr_seg_active:
                    self._asr_seg_active = False
                    self._lip_cut_gate.segment_closed()
                    if self._voice_cut is not None:
                        self._voice_cut.segment_closed()
                    if self._vb_hold:
                        asyncio.ensure_future(
                            self._release_voice_boundary("ASR 段自然结束"))
            # state 由 AsrClient.recv_loop 在本回调之前归纳好，这里直接取。
            st = self.asr.state.to_dict() if self.asr else None
            if st is not None and self._seg_overlap:
                st = self._apply_host_overlap(st)
            # ⚠️ 「UI 上没有 ASR 文字」有两种完全不同的原因：服务端**没收到**
            #    结果，和收到了但**没下发 UI**。这条日志把两者分开 —— 它记录
            #    服务端回来的每一条原始消息的关键字段（默认关闭，零开销；
            #    开 ORCH_LOG_LEVEL=DEBUG 即可）。
            #    ⚠️ 往这里加日志必须放在**各 return 之前**，否则会漏掉其中
            #    一类（turnsense 那条就走 early return）。
            # ⚠️ 拉置信度必须走 `parse_online_confidence`（先标量、后对象），
            #    **不能只看 `msg["confidence"]`** —— 两个服务端字段形态不同：
            #    asr-2pass(C++) 流式走标量 `online_confidence`，
            #    Fun-ASR(Python) 走 `confidence` 对象。
            #    早先这里只打对象，于是 C++ 的帧在日志里全显示 conf=None，
            #    看起来像"这批帧没带置信度"，实际有值 —— 把人带偏过。
            from .asr.client import parse_online_confidence as _poc
            logger.debug("[%s] ASR<- mode=%r text=%r is_final=%s "
                         "conf=%s（原始 online_conf=%s obj=%s）ts=%s",
                         self.session_id, mode, (msg.get("text") or "")[:60],
                         msg.get("is_final"), _poc(msg),
                         msg.get("online_confidence"),
                         (msg.get("confidence") or {}).get("avg")
                         if isinstance(msg.get("confidence"), dict) else None,
                         (msg.get("turnsense") or {}).get("label")
                         if isinstance(msg.get("turnsense"), dict) else None)

            if mode == "turnsense":
                ts = extract_turnsense(msg)
                if ts is not None and not self._asr_masked():
                    self._post_turnsense(ts)
                return

            if mode == "2pass-online":
                delta = msg.get("text", "")
                # ⚠️ 2pass-online 是**增量片段**（"今天" / "吃饭" / "了吗"），
                # 不是累积文本 —— 官方客户端也是自己 += 拼起来显示的
                # （funasr_wss_client.py: `text_print_2pass_online += text`）。
                # 必须自己累积，否则 UI 上只剩最后一个词。
                #
                # ⚠️ 空文本帧**也要下发**：低置信度被服务端过滤掉时文本就是空的，
                # 那恰恰是「用户在出声但没识别出来」的信号，state 里能看出来。
                # 早先这里有 `if delta:` 守卫，把这类帧整条丢了。
                self._asr_online_text += delta
                # 未确认段：文本照常累积，但**不下发** partial / 描述点火 /
                # 心跳刷新 —— 背景人声不能影响 IC 与描述链路。
                # 空文本帧也要下发（那是"在出声但没识别出来"的信号）。
                if not self._asr_masked():
                    self._emit_asr_partial(msg, st, force=True)
                return

            # ---- 独立 TurnSense 帧（服务端当前形态：没有 mode）----
            # 服务端把 TurnSense 判决挂在一条**只有 turnsense 字段、无文本、
            # mode 为空**的消息上（`handle_result` 只在有文本时才写 mode）。
            # ⚠️ 不能改服务端去加 `mode="turnsense"`（asr-api 只认既有 mode
            # 值），所以这里按**字段**识别。它不是一段 final —— 走下面的
            # final 路径会下发空 AsrFinal 并清空 `_asr_online_text`，现象是
            # 同一句话在 TurnSense 判决点被切成两句、后半句从判决点重新显示。
            ts = extract_turnsense(msg)
            if (ts is not None and not mode
                    and not str(msg.get("text") or "").strip()):
                if not self._asr_masked():
                    self._post_turnsense(ts)
                return

            # 2pass-offline（最终结果）。⚠️ turnsense 也可能**嵌在这条消息里**
            # （流结束的收尾帧走这条路径，没有独立的 mode=turnsense 消息）——
            # 早先只认独立消息，漏掉了它。
            fin = parse_final(msg)
            t0 = self.asr.ms_to_sample(fin["start_ms"])
            t1 = self.asr.ms_to_sample(fin["end_ms"])
            if t1 <= t0:
                t1 = max(t0 + 1, self.clock.now())
            # 唇动切分：这句 final 之后的短暂 speaking=False 归它，不切新段
            self._lip_cut_gate.final_seen(t1, time.monotonic())

            # ---- 事件级唇动确认：这一段是不是主说话人说的？----
            # 能量证据同步取自觉察好的原始 mic 电平历史（零网络开销）。
            verdict = None
            if self._lip_confirm is not None:
                level = None
                if self.aec is not None:
                    # ±200ms：100ms 块与 ASR 的段边界不同步，留一块对齐余量。
                    level = {
                        "peak_db": self._perc_window_rms(
                            t0 * 1000 // SR - 200, t1 * 1000 // SR + 200),
                        "floor_db": self._perc_noise_floor_db,
                    }
                verdict = self._lip_confirm.on_final(
                    t0, t1, time.monotonic(), level=level)
            if verdict is not None and verdict.action == "hold":
                # 暂挂：文本先清空，下一段从零累积；放行/丢弃由 tick 决定。
                self._asr_pending_final = {
                    "fin": fin, "t0": t0, "t1": t1, "st": st,
                    "embedded_ts": extract_turnsense(msg),
                }
                self._asr_online_text = ""
                return
            if verdict is not None and verdict.action == "ignore":
                # 重复 offline（cut_segment 等的补发）：不重复下发。
                self._asr_online_text = ""
                return
            embedded_ts = extract_turnsense(msg)
            if embedded_ts is not None:
                self._post_turnsense(embedded_ts)
            if verdict is not None and verdict.shadow_drop:
                logger.info(
                    "[%s] 事件门控(shadow)：本应丢弃段 [%.2f,%.2f]s "
                    "dur=%dms peak=%s 用户电平=%s 噪底=%s text=%r",
                    self.session_id, t0 / SR, t1 / SR, verdict.dur_ms,
                    "-" if verdict.peak_db is None
                    else f"{verdict.peak_db:.1f}",
                    "-" if verdict.user_level_db is None
                    else f"{verdict.user_level_db:.1f}",
                    "-" if verdict.floor_db is None
                    else f"{verdict.floor_db:.1f}",
                    fin["text"][:40])
            self._emit_asr_final(fin, t0, t1, st)

        # 接收循环（阻塞直到 is_final 或连接关闭）
        await self.asr.recv_loop(on_message)

    # ------------------------------------------------------------------ #
    #  ASR 下发（事件唇动确认共用）
    # ------------------------------------------------------------------ #

    def _asr_masked(self) -> bool:
        """当前是否应压住 ASR 事件（只有 apply 且段未确认时为真）。"""
        return (self._lip_confirm is not None
                and self._lip_confirm.enforcing_mask())

    def _post_turnsense(self, ts: dict) -> None:
        from .downstream.interface import AsrTurnSense
        self.post_downstream(AsrTurnSense(
            t=self.clock.now(),
            label=ts["label"] or "invalid",
            probabilities=ts["probabilities"],
            segment_start_ms=ts["segment_start_ms"],
            segment_end_ms=ts["segment_end_ms"],
            speech_duration_s=ts["speech_duration_s"],
        ))

    def _emit_asr_partial(self, msg: Optional[dict], st, *,
                          force: bool = False) -> None:
        """下发当前累积的 partial（含描述点火与 UI 字幕）。

        ``force=True`` 用于 2pass-online 的**空文本帧**：它是「在出声但没
        识别出来」的信号，必须下发；段中确认后的补发只在有文本时发。
        """
        if self.asr is None:
            return
        if not force and not self._asr_online_text:
            return
        from .asr.client import parse_confidence
        from .downstream.interface import AsrPartial
        from .protocol import AsrDisplay
        # 用户在说话 ⇒ 心跳让位给断句点触发（见 `_desc_loop`）。
        self._last_speech_at = time.monotonic()
        log_asr_event(
            logger,
            session_id=self.session_id,
            phase="partial",
            t_ms=int(self.clock.seconds() * 1000),
            text=self._asr_online_text,
            state=st,
            confidence=(msg or {}).get("confidence"),
        )
        self._start_desc_on_asr(self._asr_online_text)
        self.post_downstream(AsrPartial(
            t=self.clock.now(), text=self._asr_online_text,
            confidence=parse_confidence(msg) if msg else None,
            segment_id=self.asr.partials,
            state=st,
        ))
        self._send_display(AsrDisplay(
            phase="partial", text=self._asr_online_text,
            t_ms=int(self.clock.seconds() * 1000),
            state=st,
        ))

    @staticmethod
    def _host_overlap_payload() -> dict:
        return {
            "detected": True,
            "prob": 1.0,
            "regions": [],
            "source": "face",
        }

    def _apply_host_overlap(self, st: Dict[str, Any]) -> Dict[str, Any]:
        """多人重叠段：用编排层（逐脸 speaking）的 overlap 覆盖 ASR 结果。"""
        out = dict(st or {})
        out["overlap"] = self._host_overlap_payload()
        return out

    def _clear_seg_overlap(self) -> None:
        if not self._seg_overlap:
            return
        self._seg_overlap = False
        if self._lip_gate is not None:
            self._lip_gate.set_force_open(False)
        logger.info("[%s] 多人重叠段结束（ASR 自然断句）", self.session_id)

    def _emit_asr_final(self, fin: dict, t0: int, t1: int, st) -> None:
        """真正把一段 final 推给下游（未确认段永远不会走到这里）。"""
        from .downstream.interface import AsrFinal
        from .protocol import AsrDisplay
        if st is not None and self._seg_overlap:
            st = self._apply_host_overlap(st)
        # 宿主侧段号：服务端在强制切分后会把自己的 index 重置，display 与
        # 声纹回填不能依赖它（否则第二段会覆盖第一段的声纹行）。
        seq = self._asr_seq
        self._asr_seq += 1
        face = self._seg_face or {}
        self._asr_face_by_seq[seq] = face
        if len(self._asr_face_by_seq) > 16:
            for k in sorted(self._asr_face_by_seq)[:-16]:
                self._asr_face_by_seq.pop(k, None)
        # 断句点也是一次语音活动 —— 心跳从这一刻起重新计时（下面那次
        # 断句触发的描述结束时会再推一次 `_desc_last_done_at`）。
        self._last_speech_at = time.monotonic()
        log_asr_event(
            logger,
            session_id=self.session_id,
            phase="final",
            t_ms=int(self.clock.seconds() * 1000),
            text=fin["text"],
            state=st,
            asr_index=fin.get("index"),
            confidence=fin.get("confidence"),
        )
        self.post_downstream(AsrFinal(
            t0=t0, t1=t1, text=fin["text"],
            confidence=fin["confidence"],
            tokens=fin["tokens"],
            token_times_ms=fin["token_times"],
            is_final=fin["is_final"],
            # 服务端消息顶层的原始 index（per-VAD 段号）；IC 用它推导话轮身份。
            asr_index=fin["index"],
            state=st,
        ))
        # ---- 声纹旁路（宿主侧）--------------------------------------- #
        # 只提交，不等待：worker 完成后 post `AsrSpeakerUpdate` 补一条。
        text_now = fin["text"] or ""
        if text_now.strip():
            self._last_final_text = text_now
        if self.speaker is not None and text_now.strip():
            overlap_prob = 0.0
            overlap = st.get("overlap") if isinstance(st, dict) else None
            if isinstance(overlap, dict):
                try:
                    overlap_prob = float(overlap.get("prob") or 0.0)
                except (TypeError, ValueError):
                    overlap_prob = 0.0
            try:
                self.speaker.submit(
                    t0, t1, seq, overlap_prob)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 声纹提交失败: %s", self.session_id, exc)
        # 兜底：万一这段**一个部分结果都没有**（低置信度被服务端整段
        # 过滤），上面的部分结果路径就没点着火。此时至少把链路启起来，
        # 让**后续**几句有描述可发 —— 本句的 VLM 已经来不及，认了。
        self._start_desc_on_asr(fin["text"])
        # ---- 断句点触发（主路径）----
        # `2pass-offline` 到达 = VAD 关掉了一个语音段。这里立刻发一次
        # 增量描述，**不等待**（它服务的是下一轮，见 `_on_vad_segment_end`）。
        # ⚠️ 放在 `_start_desc_on_asr` **之后**：首句那一次是"点火"，
        #    不该在同一拍再补一条增量。
        # ⚠️ 只有**说出字**的段才算一次话轮：纯噪音段关掉也要 decode，
        #    在嘈杂环境里会白白烧算力，而它没有任何 `on_answer` 可服务。
        if fin["text"] and fin["text"].strip():
            self._on_vad_segment_end()
        # 最终结果到达：用它覆盖流式累积文本，并**清空缓冲**为下一段
        # 做准备（服务端也是这么做的：text_print_2pass_online = ""）
        self._asr_online_text = ""
        if fin["text"]:
            self._send_display(AsrDisplay(
                phase="final", text=fin["text"],
                t_ms=int(self.clock.seconds() * 1000),
                state=st,
                asr_index=seq,
                face_uid=face.get("uid"),
                face_track_id=face.get("track_id"),
            ))
            # ---- ASR 断句触发（turn_trigger="asr"）----
            # OmniLLM 一直在以 force_listen 累积视听上下文（"边听边看"），
            # 这里补一个触发 push 让它开口。视觉上下文是**连续流入**的，
            # 所以回复能带上截止到此刻的画面理解。
            if (self.omni is not None
                    and getattr(self.omni, "turn_trigger", "") == "asr"):
                self._trigger_omni(fin["text"])
        # ASR 已经自然断句：停止为本段强制开门，但 host overlap 状态保留到
        # 下一段开始（让 final 之后的「安静下来」快照仍带 overlap=True）。
        if self._lip_gate is not None and not self._asr_seg_active:
            self._lip_gate.set_force_open(False)
        self._push_asr_state_if_changed()

    def _emit_held_final(self, reason: str) -> None:
        """放行暂挂 final（宽限内唇动确认 / 失败开放 / 运动 / 会话收尾）。"""
        p = self._asr_pending_final
        if p is None:
            return
        self._asr_pending_final = None
        logger.info("[%s] 事件门控：放行暂挂 final（%s）[%.2f,%.2f]s text=%r",
                    self.session_id, reason, p["t0"] / SR, p["t1"] / SR,
                    (p["fin"].get("text") or "")[:40])
        if p.get("embedded_ts") is not None:
            self._post_turnsense(p["embedded_ts"])
        self._emit_asr_final(p["fin"], p["t0"], p["t1"], p["st"])
        self._push_asr_state_if_changed()

    def _drop_held_final(self, reason: str) -> None:
        """丢弃暂挂 final（宽限到期仍未确认）—— 背景段不下发。"""
        p = self._asr_pending_final
        if p is None:
            return
        self._asr_pending_final = None
        logger.info("[%s] 事件门控：丢弃暂挂 final（%s）[%.2f,%.2f]s text=%r",
                    self.session_id, reason, p["t0"] / SR, p["t1"] / SR,
                    (p["fin"].get("text") or "")[:40])
        self._clear_seg_overlap()
        self._push_asr_state_if_changed()

    @staticmethod
    def _silent_asr_snapshot() -> Dict[str, Any]:
        """未确认段的「静音快照」：键集与 ASR 过期态一致，值全空。"""
        return {
            "user_speaking_confidence": "NONE",
            "barge_in_confidence": "NONE",
            "transcript": "",
            "asr_confidence": "NONE",
            "turn_complete_confidence": "NONE",
            "asr_index": 0,
            "language": None,
            "language_prob": None,
            "language_switch": None,
            "emotion": None,
            "emotion_prob": None,
            "speech_event": None,
            "noise": None,
            "overlap": None,
            "snr_db": None,
        }

    def _trigger_omni(self, text: str) -> None:
        """按 ASR 文本触发一次 OmniLLM 回复（异步，不阻塞 ASR 回调）。"""
        if self._desc_enabled:
            # ⚠️ 描述模式下 **OmniLLM 不是对话方**：它的人设是"描述助手"
            #    （见 `omni/describe.py`），拿 ASR 文本去触发它只会得到一段
            #    "对用户说的话"。那段话在 IC 模式下**没有任何出口**
            #    （`InteractionDownstream` 不消费 `OmniResponseDone`，回复由
            #    Agent 产生）—— 纯白烧一次 GPU，还和滚动描述抢同一个共享
            #    decode 队列，把描述本身的延迟推高。
            #
            #    所以这里直接不触发。要恢复对话式触发：关掉
            #    `ORCH_OMNI_DESCRIBE`（那时 persona 也一起回到对话型）。
            logger.debug("描述模式：跳过对话式 OmniLLM 触发（%r）", text[:20])
            return
        if self._trigger_task is not None and not self._trigger_task.done():
            # 上一次触发还没送出去 —— 排队即可（同一话轮内多次 final
            # 通常意味着 VAD 切段，合并成一次触发更自然）
            logger.debug("已有触发在途，合并本次 ASR final")
            return
        self.stats["omni_triggers"] = self.stats.get("omni_triggers", 0) + 1

        async def _do():
            try:
                ok = await self.omni.trigger_reply(text)
                if not ok:
                    # ⚠️ **必须报出来**。早先这里忽略返回值，于是连接断掉后
                    #    ASR 照常识别、触发却静默失败 —— 用户看到的现象是
                    #    "能识别但永远不回复"，很难定位（真机实测）。
                    self.stats["omni_trigger_failed"] = \
                        self.stats.get("omni_trigger_failed", 0) + 1
                    logger.warning(
                        "[%s] ASR 触发未能送出（OmniLLM 连接可能已断）—— "
                        "本轮不会有回复", self.session_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("触发 OmniLLM 回复失败: %s", exc)

        self._trigger_task = asyncio.create_task(_do())

    # ------------------------------------------------------------------ #
    #  VLM 描述（起点全量 + 每轮全量）
    # ------------------------------------------------------------------ #

    #: 滚动循环的轮询步长（秒）。**不追求精确**：循环只需判「上一轮完了没、
    #: 距上一轮完成够久没」，250ms 的粒度对 2s 量级的间隔足够了。用轮询而
    #: 不是"done 之后再排一个 sleep"，是为了**自愈** —— 万一看不到
    #: `response.done`，链子也不会断（见 `_desc_loop` 的超时分支）。
    _DESC_POLL_S = 0.25

    async def request_omni_description(self, stage: str = "turn") -> None:
        """让 OmniLLM 产一次描述（下游派的 `Describe` 动作）。

        目前只有一个调用方：IC 判**切入 GREET** 时派 `Describe("full")`
        —— 见 `interaction/downstream.py` 的 `_dispatch`。每轮的 `turn`
        由 `_desc_loop` / 断句点自己调度，不走这里。

        首次调用同时**接管**滚动循环：GREET 之前不该有任何描述轮
        （画面里还没人，纯浪费 GPU），GREET 之后才开始滚动刷新。

        另一条点火路径是 `_start_desc_on_asr`（IC 直判 ANSWER、跳过 GREET）。
        """
        if not self._desc_enabled:
            logger.debug("收到 Describe(%s) 但描述模式已关 —— 忽略", stage)
            return
        if stage == "full":
            self._arm_desc_loop(reason="切入 GREET")
        await self._do_describe(stage)

    def _arm_desc_loop(self, *, reason: str) -> bool:
        """首次点火：置 `_desc_started` 并起滚动循环。**幂等**。

        返回本次是否真正点火（已启动过 ⇒ False）。同步完成置位，调用方
        可以直接用它防重。
        """
        if self._desc_started:
            return False
        self._desc_started = True
        # 起始时刻先记上：万一这次全量的 done 没回来，超时分支也要能
        # 把滚动增量接上（否则"首份描述丢了 ⇒ 永远不再描述"）。
        self._desc_last_done_at = time.monotonic()
        self._ensure_desc_loop()
        logger.info("[%s] 开始滚动描述（间隔 %.1fs，首次为全量）—— 点火：%s",
                    self.session_id, self._desc_interval, reason)
        return True

    #: 描述链路的**第二条点火路径**：IC 直判 ANSWER、跳过 GREET 时用。
    #:
    #: 为什么必须补这一条：全量的唯一触发点是「切入 GREET」（见
    #: `interaction/downstream.py::_dispatch`）。但**人一开口就进画**时，
    #: IC 会直接判 ANSWER，`GREET` 这一拍根本不出现 ⇒ `_desc_started` 永远
    #: 是 False ⇒ 整个描述链路（含滚动循环）此后再也不启动，`on_answer`
    #: 的 VLM 恒为空。而现象只是"VLM 是空的"，看不出因果。
    #:
    #: 为什么挂在 **ASR 文本**上、而不是人脸：IC 判 ANSWER 本身就意味着
    #: 「真有人在说话」，语义与 GREET 等价，且画面里站着人但没人开口时
    #: 不必烧 omni 算力。
    #:
    #: 为什么来得及（实测 `orch-dumps/105/replay-121d10.log`）：首个**有文本**
    #: 的部分结果 t=12.1s，`2pass-offline` 最终结果 t=28.9s 才到 —— 中间
    #: **17s**，而全量描述实测 ~1.25s。所以挂部分结果（而非最终结果）是
    #: 关键：挂最终结果等于在 `on_answer` 那一刻才开始生成，必然空。
    def _start_desc_on_asr(self, text: str) -> None:
        """首个带文本的 ASR 结果 ⇒ 若无 GREET 也已发生，补一次全量描述。"""
        if not self._desc_enabled or not text or not text.strip():
            return
        if not self._arm_desc_loop(reason="首个 ASR 文本（IC 未判 GREET）"):
            return
        logger.info("[%s] 首个 ASR 文本（%d 字）⇒ 无 GREET 也点火的全量 VLM 描述",
                    self.session_id, len(text))
        self._desc_task = asyncio.create_task(self._do_describe("full"))

    def _on_vad_segment_end(self) -> None:
        """**VAD 关掉一个语音段** ⇒ 立刻发一次每轮描述，**不等待**。

        ## 为什么挂在"段关闭"而不是 TurnSense

        TurnSense 是**条件触发**的 —— 真实语音里可能一次都不发
        （`asr/client.py:16`）。段关闭是更基础的信号；今天唯一的证据是
        `2pass-offline` 到达（`asr/client.py:_on_offline` → `_mark_closed()`），
        将来外部下发 VAD 断句事件时**从同一个钩子进**，调度链路不动。

        ## 为什么"不等待"

        触发点与 IC 判 ANSWER 是**同一拍**（`_mark_closed()` 与
        `post_downstream(AsrFinal)` 在同一条消息的处理里），而 VLM decode
        是秒级、这个窗口只有几十毫秒 ⇒ 这次 decode **必然晚于本句的
        `on_answer`**。所以它服务的是**下一轮**：本句用缓存里已有的描述，
        结果落在缓存里随下一次 `on_answer` 走。两边谁都不等谁。

        ## 在途时**不排队、不补发**

        一次只允许一条 decode 在飞（与 `_desc_loop` 同一个不变量）。断句点
        正好撞上在途那一轮时直接放弃 —— 那一轮抓的帧比断句还新，沿用即可。
        """
        if not (self._desc_enabled and self._desc_on_turn_boundary):
            return
        if not self._desc_started or self.omni is None:
            return
        seg = int(getattr(self.asr, "finals", 0))
        if seg == self._desc_last_segment_id:
            # 同一段关闭可能来多条 offline（收尾帧）—— 只算一次
            return
        self._desc_last_segment_id = seg
        # ⚠️ 还要看**已排进队列但还没跑起来**的任务：`_start_desc_on_asr`
        #    在首句时刚 `create_task` 了一个全量，而它在真正执行前不会置
        #    `_desc_inflight` —— 只看那个标记会在这里再补发一条增量。
        if self._desc_inflight or (self._desc_task is not None
                                   and not self._desc_task.done()):
            self.stats["omni_desc_skipped_busy"] = \
                self.stats.get("omni_desc_skipped_busy", 0) + 1
            logger.debug("[%s] 断句（段 %d）撞上在途描述 —— 跳过，不排队",
                         self.session_id, seg)
            return
        self.stats["omni_desc_on_boundary"] = \
            self.stats.get("omni_desc_on_boundary", 0) + 1
        logger.info("[%s] VAD 断句（段 %d）⇒ 触发每轮描述（不等待）",
                    self.session_id, seg)
        # 同步占位：`create_task` 只是排队，同一拍再来一次断句会双发
        self._desc_inflight = True
        self._desc_inflight_at = time.monotonic()
        self._desc_task = asyncio.create_task(self._do_describe("turn"))

    def take_omni_stage(self, text: str = "") -> str:
        """读走「当前这一轮是不是我们请求的描述轮」，并清零。

        `main.py` 的 `on_omni_event` 在 `response.done` 时调它：
        非空 ⇒ 这一轮是描述 ⇒ 发出 `OmniDescription`；空 ⇒ 是对话回复 ⇒
        照旧发 `OmniResponseDone`。**读走即清零**，两条路互斥。

        ``text`` 是这一轮的完整文本（`response.done.text`），只用来算成本
        （耗时 / 字数）与打日志。空 / 「无变化」的描述由下游过滤，不在这里管。

        ⚠️ 这里**必须**顺手清 `_desc_inflight` —— 它是滚动循环"上一轮完了"
        的唯一信号。漏了它，循环会一直以为有生成在途，描述再也不会刷新
        （而日志里只有超时告警，看不出因果）。
        """
        stage = self._omni_stage
        self._omni_stage = ""
        self._desc_inflight = False
        self._desc_last_done_at = time.monotonic()
        if stage:
            # ---- 单次描述成本（计划 §4.2D 的埋点）----
            # 触发 → done 的耗时 + 输出字数。没有它，"降开销"只是体感。
            # 累计值用来算均值；`_last_*` 是给日志/验收直接看的那一条。
            _ms = int((self._desc_last_done_at - self._desc_inflight_at) * 1000)
            _chars = len(text or "")
            self.stats["omni_desc_last_ms"] = _ms
            self.stats["omni_desc_last_chars"] = _chars
            self.stats["omni_desc_total_ms"] = self.stats.get("omni_desc_total_ms", 0) + _ms
            self.stats["omni_desc_total_chars"] = \
                self.stats.get("omni_desc_total_chars", 0) + _chars
            if self._state_feed_debug:
                logger.info("[%s] [描述全文] stage=%s %s",
                            self.session_id, stage, text or "")
            # 描述看的是整个 KV 上下文 ⇒ 帧数报 KV 累计；主流固定 1s 一帧
            meta = (f" box_draw={int(self._vlm_box_draw)}"
                    f" KV累计帧={self.stats.get('video_omni_frames', 0)}"
                    f" fps=1")
            if self._vlm_box_draw:
                meta += f" 等框={self._desc_box_wait_ms:.0f}ms"
            logger.info("[%s] 描述完成 stage=%s 耗时 %dms、%d 字%s",
                        self.session_id, stage, _ms, _chars, meta)
        else:
            if self._vlm_debug:
                # 对话回复轮：旧 tag 不能粘到下一轮描述
                self._desc_source_frame_id = None
        return stage

    def take_omni_desc_source_frame_id(self) -> Optional[int]:
        """读走本轮描述的源帧 id 并清零（仅 vlm_debug 有效）。"""
        fid = self._desc_source_frame_id
        self._desc_source_frame_id = None
        return fid

    def _seconds_since_last_frame(self) -> Optional[float]:
        """距最近一次**真正发出**的视频帧有多少秒。

        三种返回值，别混：

        * ``None`` —— 这个 client **不报**帧时刻（测试替身、老接口）⇒
          **不设闸**（fail-open）。否则所有不关心画面的用例都会被闸掉；
        * ``inf``  —— 连接建好了但**一帧都没发过** ⇒ 按"已过期"处理。
          这正是开场摄像头没出图的情形，同样会编；
        * 其它     —— 正常秒数。

        ⚠️ 判据是"发出去"不是"offer 过"：帧要等下一块音频才真正进 KV
        （`omni/client.py:_send`）。用 offer 时刻的话，恢复推帧后的第一拍
        会出现"闸已放开、帧还没进 KV"的空窗。
        """
        if self.omni is None:
            return None
        t = getattr(self.omni, "last_frame_at", _NO_FRAME_CLOCK)
        if t is _NO_FRAME_CLOCK:
            return None
        if t is None:
            return float("inf")
        return time.monotonic() - float(t)

    async def _do_describe(self, stage: str) -> None:
        """真的发一次描述触发（异步任务，不阻塞调用方）。"""
        if self.omni is None:
            logger.warning("[%s] 描述请求被跳过：OmniLLM 未装配", self.session_id)
            return
        # ---- 帧新鲜度闸：没有画面就别让模型编 ----
        #
        # 触发源有三条（GREET 的 full / VAD 断句 / 10s 心跳），全部收口
        # 在这里，所以闸放一处就够。
        #
        # ⚠️ 跳过时**必须**推进 `_desc_last_done_at`：滚动循环的判据是
        #    「距上一轮结束 ≥ interval」，不推进的话它每 250ms 重试一次，
        #    日志被"跳过描述"刷成每拍一条 —— 与 `_release_desc_attempt`
        #    防的是同一类自激。
        if self._desc_stale_s > 0:
            age = self._seconds_since_last_frame()
            if age is not None and age > self._desc_stale_s:
                if stage == "full":
                    # full 只发一次：压住它，等有帧时补发（见 `_do_describe`
                    # 开头的补发分支），不能把额度吃在这儿
                    self._desc_pending_full = True
                if not self._desc_stale_warned:
                    self._desc_stale_warned = True
                    logger.info(
                        "[%s] 无新视频帧已 %s ⇒ 跳过描述（stage=%s）—— "
                        "空画面下模型会按 8 键格式编造，保留上一份真实快照",
                        self.session_id,
                        "从未收到" if age == float("inf") else "%.1fs" % age,
                        stage)
                self._desc_last_done_at = time.monotonic()
                return
            self._desc_stale_warned = False
        else:
            self._desc_stale_warned = False
        # 起点 full 被压住过 ⇒ 第一次有新鲜帧时补发（值更详细，正好当背景）
        if self._desc_pending_full and stage != "full":
            stage = "full"
            logger.info("[%s] 有新鲜帧了 ⇒ 补发起点全量描述", self.session_id)
        if stage == "full":
            self._desc_pending_full = False
        from .omni.describe import (
            DESC_ONLY_INSTRUCTION, DESC_ONLY_INSTRUCTION_BOX,
            FULL_INSTRUCTION, FULL_INSTRUCTION_BOX,
            SHORT_FULL_INSTRUCTION, SHORT_FULL_INSTRUCTION_BOX,
            SHORT_TURN_INSTRUCTION, SHORT_TURN_INSTRUCTION_BOX,
            TURN_INSTRUCTION, TURN_INSTRUCTION_BOX, partial_instruction)
        # config 覆盖（`ORCH_OMNI_DESCRIBE_*_INSTRUCTION`）—— 调 prompt 不用
        # 改代码；空则用 `omni/describe.py` 的默认。
        #
        # 两段都是**全量 8 键**，差别只在详细程度：起点那份要当 Agent 的
        # 视觉背景，允许展开；每轮那份只求快，值压到最短。
        #
        # `ORCH_TEXT_SHORT=1` **且** state head 开着时改用短版：枚举槽位
        # 由 typed-question 模型作答，文本侧只留 FEATURE / ENV / POSITION
        # 三个自由文本槽位 + 一行 DESCRIPTION。两个条件缺一不可 —— 没有
        # state head 还砍掉 5 个键，状态就直接丢了。
        box = self._vlm_box_draw
        if self._desc_only:
            # 两行描述（FEATURE / ENV）：枚举槽位全归 state head，
            # 文本只说"人什么样、环境有什么、站在哪儿"。full / turn 同一套
            # —— 起点那份也不需要更长的版本。
            default_instruction = (DESC_ONLY_INSTRUCTION_BOX if box
                                   else DESC_ONLY_INSTRUCTION)
        elif self._desc_text_short:
            if self._state_slots:
                # 白名单：E2 只答 4 个槽位 ⇒ 文本保留全量 8 行、只省掉这 4 项。
                # 不能走短文本版（那样 ATTENTION/ACTION/EMOTION/BEHAVIOR/
                # RELATION 的其余部分就没人答了）。
                default_instruction = partial_instruction(
                    stage, self._state_slots, box_draw=box)
            else:
                default_instruction = (
                    (SHORT_FULL_INSTRUCTION_BOX if box
                     else SHORT_FULL_INSTRUCTION) if stage == "full"
                    else (SHORT_TURN_INSTRUCTION_BOX if box
                          else SHORT_TURN_INSTRUCTION))
        else:
            default_instruction = (
                (FULL_INSTRUCTION_BOX if box else FULL_INSTRUCTION)
                if stage == "full"
                else (TURN_INSTRUCTION_BOX if box else TURN_INSTRUCTION))
        if stage == "full":
            instruction = self._desc_full_instruction or default_instruction
        else:
            instruction = self._desc_delta_instruction or default_instruction
        # 起点全量不设上限；每轮给上限（0 = 不限）。键值契约下截断只影响
        # 最后一行，不会污染合并后的快照。
        if self._desc_only:
            # 两行关键词 ≈ 20~30 token；32 留余量。截断只可能砍到最后一行
            # （ENV），FEATURE 先出。
            max_new_tokens = self._desc_only_max_new_tokens or None
        elif stage == "full" or self._desc_delta_max_new_tokens <= 0:
            max_new_tokens = None
        else:
            max_new_tokens = self._desc_delta_max_new_tokens
        self.stats["omni_desc_triggers"] = self.stats.get("omni_desc_triggers", 0) + 1
        # 标记在途**必须在 create_task 之前** —— 循环下一次轮询要看它
        self._desc_inflight = True
        self._desc_inflight_at = time.monotonic()
        self._omni_stage = str(stage)
        self._desc_box_wait_ms = self._last_box_wait_ms
        if self._vlm_debug:
            self._desc_source_frame_id = getattr(
                self.omni, "_last_sent_frame_id", None)

        async def _do():
            try:
                ok = await self.omni.trigger_reply(
                    instruction, max_new_tokens=max_new_tokens)
                if not ok:
                    self.stats["omni_desc_failed"] = \
                        self.stats.get("omni_desc_failed", 0) + 1
                    logger.warning("[%s] 描述触发未能送出（OmniLLM 连接可能已断）"
                                   "—— stage=%s", self.session_id, stage)
                    self._release_desc_attempt()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 触发描述失败（stage=%s）: %s",
                               self.session_id, stage, exc)
                self._release_desc_attempt()

        logger.info("[%s] 触发%s描述", self.session_id,
                    "起点全量" if stage == "full" else "每轮")
        self._desc_task = asyncio.create_task(_do())

        # ---- state head：**同一拍**并行起一条，两条互不等待 ----
        # 放这里（而不是 `_do()` 里面）是为了两者真正同时出发：`_do()` 里
        # 第一件事就是 `trigger_reply`，把状态请求排在它后面会白等一个网络
        # 往返。也**不要** await 它 —— 文本那轮失败与状态无关，反之亦然。
        # ⚠️ 只在 `ORCH_STATE_INTERVAL_S=0`（关掉独立定时器）时才在文本触发点
        #    跟调一次 —— 那是 2026-11-19 的老行为，用于回滚。默认（>0）由
        #    `_state_loop` 自己按节拍跑，不跟文本同步。
        if self._state_client is not None and self._state_interval <= 0:
            task = asyncio.create_task(self._run_state(stage))
            self._state_tasks.add(task)
            task.add_done_callback(self._state_tasks.discard)

    async def _run_state(self, stage: str) -> None:
        """调一次 state head，成功则投 `OmniState` 给下游。

        三条不变量：

        * **永不抛** —— `StateClient.post_state` 已经把异常吃干净了，这里
          只兜住"帧访问器是测试替身"这类 AttributeError；
        * **不阻塞任何东西** —— 由 `_do_describe` 起成独立 task；
        * **拿到的是帧历史的帧** —— fps=2 时一半的帧 Omni 没见过（旁路
          供帧，见 `_feed_state_frame`）；两条链结论的可比性以 1s 档帧为
          交集（见 `OmniClient._frame_history` 的说明）。
        """
        from .downstream.interface import OmniState

        client = self._state_client
        if client is None or self.omni is None:
            return
        getter = getattr(self.omni, "recent_frames_b64", None)
        if not callable(getter):
            # 测试替身 / 老接口不带帧访问器 ⇒ 这一轮没有状态，不是错误
            return
        try:
            frames = getter(client.n_frames)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] 取帧失败（跳过本轮 state）: %s", self.session_id, exc)
            return
        if not frames:
            return
        ids: List[int] = []
        if self._vlm_debug:
            ids_getter = getattr(self.omni, "recent_frames_id", None)
            if callable(ids_getter):
                try:
                    ids = list(ids_getter(client.n_frames))
                except Exception:  # noqa: BLE001
                    ids = []
            if len(ids) != len(frames):
                ids = []
        box_wait_ms = self._last_box_wait_ms  # 请求前捕获：await 期间新送帧会覆盖
        res = await client.post_state(
            frames, stage=stage, session_id=self.session_id,
            transcript=self._transcript_of_state(),
        )
        if not res:
            return
        self.stats["omni_state_ok"] = self.stats.get("omni_state_ok", 0) + 1
        self.stats["omni_state_last_ms"] = int(res.get("latency_ms") or 0)
        if self._state_feed_debug:
            logger.info("[%s] [state完整结果] %s", self.session_id,
                        json.dumps({"state": res["state"],
                                    "confidence": res.get("confidence") or {}},
                                   ensure_ascii=False))
        self.post_downstream(OmniState(
            t=int(self.clock.seconds() * 1000),
            stage=stage,                      # type: ignore[arg-type]
            state=res["state"],
            confidence=res.get("confidence") or {},
            latency_ms=int(res.get("latency_ms") or 0),
            model=str(res.get("model") or ""),
            source_frame_ids=ids,
            box_draw=self._vlm_box_draw,
            n_frames=min(len(frames), client.n_frames),
            fps=float(client.fps),
            box_wait_ms=(box_wait_ms if self._vlm_box_draw else None),
        ))

    def _transcript_of_state(self) -> str:
        """给 state head 的转写（V1 只回显、不参与推断，见其 `app.py`）。

        ⚠️ 别在这里塞语音情绪：情绪的晚融合在
        `interaction/downstream.py::_on_state` 做，只有那里知道 ASR 段末的
        时序。把半份证据从两条路送进去会让"融合发生在哪"变得说不清。
        """
        return str(getattr(self, "_last_asr_text", "") or "")

    def _release_desc_attempt(self) -> None:
        """这一轮描述**没送出去**（连接断了/抛异常）：收尾并**照常计时**。

        ⚠️ 两件事必须一起做，缺一个都会出问题：

        * 放掉 `_desc_inflight` —— 否则滚动循环以为还有一轮在途，要空等满
          超时（10s）才恢复；
        * **推进 `_desc_last_done_at`** —— 否则间隔判据（`now -
          _desc_last_done_at < interval`）永远成立，循环会以轮询步长
          （250ms）疯狂重试。真机实测（2026-10-08，omni 连接断掉时）：
          日志被 `触发每轮描述` + `触发未能送出` 刷成每 250ms 一对，
          四秒上百行，把真正有用的信息冲掉了。

        推进之后重试频率就等于配置的 `ORCH_OMNI_DELTA_INTERVAL_S` ——
        连接真断了也只是一条告警/间隔，而不是热循环。
        """
        self._desc_inflight = False
        self._omni_stage = ""
        if self._vlm_debug:
            self._desc_source_frame_id = None
        self._desc_last_done_at = time.monotonic()

    def _ensure_desc_loop(self) -> None:
        """起滚动循环与 state 定时循环（各自幂等）。"""
        if self._desc_loop_task is None or self._desc_loop_task.done():
            self._desc_loop_task = asyncio.create_task(self._desc_loop())
        self._ensure_state_loop()

    def _ensure_state_loop(self) -> None:
        """起 state head 的独立定时循环（幂等）。

        与描述链路**解耦**：``ORCH_OMNI_DESCRIBE=0`` 时 `_arm_desc_loop`
        永不触发，但 Jev 的节拍仍要按帧跑 —— 否则状态链会静默地一直不启动。
        """
        if (self._state_client is not None and self._state_interval > 0
                and (self._state_loop_task is None
                     or self._state_loop_task.done())):
            self._state_loop_task = asyncio.create_task(self._state_loop())

    async def _state_loop(self) -> None:
        """state head 的**独立定时器** —— 目标刷新周期就是 `interval`。

        ## 为什么要独立

        `_desc_inflight` 只在文本 `response.done` 时放掉，而文本一轮 ~1s；
        与 state 共用这个闸，实际周期会变成 `文本耗时 + interval`（实测
        ~1.05s + 1s ≈ 2.05s），Jev 的 185ms 优势全被吃掉。

        ## 判据

        依次是：没启用 / 关了 → 跳过；在途未超时 → 跳过；距上一拍结束不够
        `interval` → 跳过；**`omni.last_state_frame_at` 没变** → 跳过（帧是
        按 1000/fps 供进历史的，interval 内重跑同一组帧只是白烧 GPU）；
        否则跑一次。
        最后一拍失败不会让循环停 —— `_run_state` 永不抛。
        """
        stale_s = max(5.0, self._state_interval * 3)
        while not self.closed:
            await asyncio.sleep(self._DESC_POLL_S)
            client = self._state_client
            if client is None or self._state_interval <= 0 or self.omni is None:
                continue
            now = time.monotonic()
            if self._state_inflight:
                if now - self._state_inflight_at <= stale_s:
                    continue
                # 超时 = 请求挂住了（网络/服务端卡死）。显式告警并放掉，
                # 下一拍自己接回来 —— 与 `_desc_loop` 同一套自愈思路。
                logger.warning("[%s] state 请求在途超过 %.0fs —— "
                               "放掉在途标记，恢复定时刷新",
                               self.session_id, stale_s)
                self._state_inflight = False
                self._state_last_done_at = now
            if now - self._state_last_done_at < self._state_interval:
                continue
            frame_at = getattr(self.omni, "last_state_frame_at", _NO_FRAME_CLOCK)
            if frame_at is not _NO_FRAME_CLOCK:
                if frame_at is not None and frame_at == self._state_last_frame_at:
                    # 没有新帧：重跑同一组帧既不会变好，还占着共享 GPU0
                    if self._state_feed_debug:
                        logger.info(
                            "[%s] [state供帧] 节拍轮到但无新帧，跳过这一拍"
                            "（距最后供帧 %.1fs）",
                            self.session_id, now - frame_at)
                    continue
                self._state_last_frame_at = frame_at
            self._state_inflight = True
            self._state_inflight_at = now

            try:
                await self._run_state(self._state_stage)
            finally:
                self._state_inflight = False
                self._state_last_done_at = time.monotonic()

    async def _desc_loop(self) -> None:
        """滚动刷新每轮描述 —— 目标是 `AsrFinal` 一到就有非空缓存可发。

        ## 为什么用"轮询 + 在途标记"而不是"done 之后 sleep 一次"

        done 之后再排一次 sleep 看着更优雅，但**链断在哪没人知道**：少一个
        `response.done`（连接抖动、服务端异常），后续描述就永远不再产生，
        缓存停在旧描述上，而现象是"Agent 收到的 VLM 越来越旧"，没人会往
        循环上想。轮询版里"在途超时"是一个**显式分支**，恢复动作就写在
        那里（打日志 + 放掉标记），链子自己接回来。

        ## 绝不能自激

        只在「上一轮**已结束**」且「距上一轮结束已过 `interval`」时才发下
        一次。若不等结束就按固定周期发，生成慢于间隔时请求会在服务端排队，
        延迟单调增长，同时把共享 decode 队列占满、**反而让每次描述更慢**
        —— 恰好摧毁本循环要保的那个指标。
        """
        import time as _time
        stale_s = max(10.0, self._desc_interval * 5)
        while not self.closed:
            await asyncio.sleep(self._DESC_POLL_S)
            if not self._desc_started or self.omni is None:
                continue
            now = _time.monotonic()
            if self._desc_inflight:
                if now - self._desc_inflight_at <= stale_s:
                    continue
                # 生成迟迟不结束 = `response.done` 丢了（或连接断了）。
                # **必须显式放掉并告警** —— 否则循环会一直在这里 continue，
                # 描述永不刷新，而唯一的症状是"VLM 很旧"。
                logger.warning("[%s] 描述在途超过 %.0fs 未见 done —— "
                               "放掉在途标记，恢复滚动"
                               "（若反复出现，查 OmniLLM 连接）",
                               self.session_id, stale_s)
                self._desc_inflight = False
                self._omni_stage = ""
                if self._vlm_debug:
                    self._desc_source_frame_id = None
                self._desc_last_done_at = now
            if now - self._desc_last_done_at < self._desc_interval:
                continue
            # ⚠️ 定时触发默认**不看语音活动**（`omni_delta_always`，
            #    2026-11-07 用户口径）：VAD 断句点各触发一次之外，再按固定
            #    间隔准时触发 —— 用户一边说话一边走动、换姿态时，描述才跟得
            #    上画面。不重叠由上面的在途判断保证，间隔从上一轮**完成**
            #    起算 ⇒ 生成慢于间隔时只是周期变长，不会在服务端排队。
            #    `ORCH_OMNI_DELTA_ALWAYS=0` 回到旧口径：心跳只服务**静默**
            #    （判据用"最近一次检测到语音活动"，partial / offline 都算；
            #    说不出字的噪音段同样不算静默）。
            if self._desc_always:
                logger.info("[%s] 定时描述（距上次完成 %.0fs，不看语音活动）",
                            self.session_id, now - self._desc_last_done_at)
            else:
                if now - self._last_speech_at < self._desc_interval:
                    continue
                logger.info("[%s] 静默 %.0fs 无新的语音输入 ⇒ 心跳描述",
                            self.session_id, now - self._last_speech_at)
            await self._do_describe("turn")

    def _stop_desc_loop(self) -> None:
        """停掉滚动循环与在途描述任务（会话收尾用）。"""
        for task in (self._desc_loop_task, self._desc_task,
                     self._state_loop_task):
            if task is not None and not task.done():
                task.cancel()
        self._desc_loop_task = None
        self._desc_task = None
        self._state_loop_task = None
        self._desc_inflight = False
        # state head 的在途请求也一起收掉；连接池随会话释放
        for task in list(self._state_tasks):
            if not task.done():
                task.cancel()
        self._state_tasks.clear()
        for task in list(self._vlm_box_tasks):
            if not task.done():
                task.cancel()
        self._vlm_box_tasks.clear()
        if self._state_client is not None:
            try:
                asyncio.get_running_loop().create_task(self._state_client.aclose())
            except RuntimeError:
                pass          # 没有运行中的 loop（收尾在同步上下文里）—— 无妨
            self._state_client = None

    def _send_display(self, msg, *, critical: bool = False) -> bool:
        """投递 UI 消息。返回**是否入队成功**。

        ASR 的回调是同步的，不能在里面 await；入队后由 ``run_display``
        异步取出发送。

        ``critical=True`` 的消息（**IC 动作**）**不允许丢** —— 队列满时
        腾掉最旧的**可丢**消息给它让位。

        ⚠️ 为什么 IC 动作必须特殊对待：离线判题（D16/D18）**只看客户端
        收到的 `ic` 消息**。`GREET` 这类动作**一瞬就过去**（下一拍就变
        `HOLD`），一旦这条显示消息被丢，判题侧永远看不到 —— 而播报其实
        正常发生了（走的是另一条路：`_dispatch` 返回 `Speak`）。现象是
        「喇叭响了、dump 里没有 GREET」，极难定位（实测踩过）。

        早先所有消息同等对待、满了就丢、且**丢弃只记一个从没被暴露过的
        计数器** —— 所以丢了也无人知晓。
        """
        try:
            self._display_q.put_nowait(msg)
            return True
        except asyncio.QueueFull:
            if not critical:
                self.stats["display_dropped"] = \
                    self.stats.get("display_dropped", 0) + 1
                return False
            # 关键消息：腾掉最旧的一条**非关键**消息让位。
            # 直接丢队首风险太大（可能又丢了一条关键消息），所以从队首
            # 找到第一条非关键的丢掉。
            return self._force_enqueue_critical(msg)

    def _force_enqueue_critical(self, msg) -> bool:
        """队列满时为关键消息腾位：丢掉最早的**非关键**消息。

        关键消息带 ``_critical`` 标记；非关键的（人脸/ASR 字幕/SessionStats）
        丢一条不影响正确性 —— 它们下一拍还会再来（或被下游容忍缺失）。
        """
        q = self._display_q
        kept: list = []
        dropped_one = False
        while True:
            try:
                old = q.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not dropped_one and not getattr(old, "_critical", False):
                dropped_one = True          # 丢掉它，给新消息腾位
                self.stats["display_evicted"] = \
                    self.stats.get("display_evicted", 0) + 1
                continue
            kept.append(old)
        # 把保留的放回去，再放新的关键消息
        for m in kept:
            try:
                q.put_nowait(m)
            except asyncio.QueueFull:
                break
        try:
            q.put_nowait(msg)
            return True
        except asyncio.QueueFull:
            # 全队列都是关键消息 —— 这种情况不该发生（关键消息很少），
            # 真发生了就记下来，别静默丢。
            self.stats["display_dropped_critical"] = \
                self.stats.get("display_dropped_critical", 0) + 1
            logger.error("[%s] 显示队列全是关键消息，无法腾位 —— "
                         "这条 IC 动作会丢（判题侧可能漏记）", self.session_id)
            return False

    async def run_face_signals(self) -> None:
        """把人脸线程的回调转成 downstream 事件 + UI 消息。

        ``FaceWorker`` 在专用线程里跑，回调是同步的 —— 这里用队列解耦，
        绝不阻塞人脸线程。
        """
        if self.face_worker is None:
            return
        # 上次投给下游的 face state_seq（去重用，见下面的 obs 分支）
        self._last_face_state_seq = -1
        from .downstream.interface import (
            FaceIdentity, FaceLipState, FaceState, FaceWake,
        )
        from .protocol import FaceDisplay

        while not self.closed:
            try:
                item = await asyncio.wait_for(self._face_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            kind, ev = item
            if kind == "obs":
                # 每帧的人脸观测 → UI 叠加显示（人脸框/置信度/唇动/
                # 身份/唤醒）。**不进 downstream** —— 那是控制流，
                # 每帧 25Hz 投递会把下游淹没。控制信号走 wake/lip/identity。
                # 带上 G1 输入帧的**实际尺寸** —— 前端必须用它把框坐标
                # 映射到视频显示区。写死分辨率会导致框错位（实测踩过）。
                fs = getattr(self.face_worker.provider, "_frame_size", None) \
                    if self.face_worker else None
                self._note_face_box_obs(ev, fs)
                # 主说话人 key：robot-multi-v2 的 primary_track_id 优先，
                # 退化用 track_id。identity 只在 state 刷新帧上出现，未刷新
                # 的帧沿用上一条 —— 但换 track 时必须清掉（不能把 A 的 uid
                # 贴到 B 身上）。
                _prev = self._last_face or {}
                _key = ev.primary_track_id or ev.track_id
                _prev_key = _prev.get("primary_track_id") or _prev.get("track_id")
                _uid = (ev.state or {}).get("identity_id")
                if _uid is None and _key is not None and _key == _prev_key:
                    _uid = _prev.get("uid")
                self._last_face = {
                    "valid": bool(ev.valid),
                    "box": [round(v, 1) for v in ev.box] if ev.box else None,
                    "score": round(ev.score, 3),
                    "speaking": bool(ev.speaking),
                    "lip": ev.lip_state,
                    "interacting": bool(ev.interacting),
                    # ⚠️ person_id 只是**参考值** —— 上游从名字正则解析
                    #    `person_N`，而线上人脸库存的是真名，解析全失败 →
                    #    所有人都是同一个兜底值。**认人请用 uid**。
                    "person_id": int(ev.person_id),
                    "uid": _uid,
                    "identity_state": ev.identity_state,
                    "track_id": ev.track_id,
                    "primary_track_id": ev.primary_track_id,
                    "faces": ev.faces,
                    "src_w": fs[0] if fs else None,
                    "src_h": fs[1] if fs else None,
                }
                # 换人切分：多脸协议（robot-multi-v2）走逐脸仲裁
                # （FaceSpeakerArbiter）：A True→False 保持住、另一张脸
                # False→True 才判换人；多张脸同时 speaking 判多人重叠，
                # 整段不切分。旧的 primary 投票/静音切分只在单人脸旧协议
                # （ev.faces is None）下保留。
                _face_spk_all = [
                    f["track_id"] for f in (ev.faces or ())
                    if f.get("speaking") and f.get("track_id")]
                _spk_tracks = _face_spk_all if ev.speaking else []
                if not _spk_tracks and ev.speaking and _key is not None:
                    _spk_tracks = [_key]
                # 诊断：逐脸信息有变化才打（换人时刻对齐用）。
                _sig = (tuple(sorted(_face_spk_all)), ev.primary_track_id,
                        bool(ev.speaking), bool(ev.valid))
                if _sig != getattr(self, "_face_sig", None):
                    self._face_sig = _sig
                    logger.debug(
                        "[%s] 人脸逐脸 t=%.2fs speaking=%s tracks=%s "
                        "primary=%s valid=%s", self.session_id, ev.t / SR,
                        ev.speaking, list(_face_spk_all),
                        ev.primary_track_id, ev.valid)
                if ev.faces is not None:
                    _arb = self._face_arbiter.update(
                        ev.t, ev.valid, _face_spk_all, ev.primary_track_id)
                    if _arb.overlap_seen:
                        if _arb.overlap_started or not self._seg_overlap:
                            logger.info(
                                "[%s] 多人重叠：tracks=%s t=%.2fs → 本段不切分，"
                                "等 ASR 自然断句（编排层覆盖 overlap=True）",
                                self.session_id, sorted(_face_spk_all),
                                ev.t / SR)
                        if self._vb_hold:
                            await self._release_voice_boundary("多人重叠")
                        self._seg_overlap = True
                        await self._abort_decision("多人重叠")
                    elif _arb.switch is not None:
                        _sw = _arb.switch
                        if self._vb_hold:
                            # 声纹已发现候选切点、音频暂压中；人脸这里确认
                            # 换人 → 直接按声纹候选点切，不等判定窗口。
                            self._decide_prev = _sw
                            await self._finish_voice_boundary_switch(_sw)
                        elif self._voice_cut is not None:
                            # 声纹边界观察在跑。若门控判定窗口正压着「A 闭嘴
                            # 之后保留的音频」，人脸确认换人即可直接先切后发
                            # （压住的那段归下一段开头），无需等声纹候选；
                            # 否则（没有判定窗口可扣）暂压音频等声纹候选补
                            # 到再按候选点切，超时仍无候选则不切分。
                            self._decide_prev = _sw
                            if not self._decide_active:
                                self._sync_decision()
                            if self._decide_active:
                                self._decide_face = True
                                self._decide_face_track = _sw
                                await self._maybe_finish_decision()
                            else:
                                await self._begin_wait_voice_boundary(_sw)
                        elif self._decide_enabled:
                            self._decide_prev = _sw
                            if self._decide_active:
                                self._decide_face = True
                                self._decide_face_track = _sw
                                await self._maybe_finish_decision()
                            elif self._lip_cut_mode != "off":
                                # 判定窗口没开（8775 换人时 A 停/B 起之间
                                # 没有闭门间隙，门一直开着）——不能只挂
                                # pending 等一个永远不会打开的窗口，直接切。
                                self._pending_face_switch = None
                                if self._lip_cut_mode == "shadow":
                                    self.stats["lip_cut_shadow"] += 1
                                    logger.info(
                                        "[%s] 换人切分(shadow)：新说话人 %s，"
                                        "t=%.2fs（应在此刻收尾 ASR 段）",
                                        self.session_id, _sw, ev.t / SR)
                                else:
                                    await self._fire_segment_cut(
                                        "face-switch", ev.t)
                        elif self._lip_cut_mode != "off":
                            if self._lip_cut_mode == "shadow":
                                self.stats["lip_cut_shadow"] += 1
                                logger.info(
                                    "[%s] 换人切分(shadow)：新说话人 %s，"
                                    "t=%.2fs（应在此刻收尾 ASR 段）",
                                    self.session_id, _sw, ev.t / SR)
                            else:
                                await self._fire_segment_cut(
                                    "face-switch", ev.t)
                    _overlap_open = bool(self._seg_overlap and self._asr_seg_active)
                    if self._lip_gate is not None:
                        self._lip_gate.set_force_open(_overlap_open)
                else:
                    if self._decide_enabled:
                        # 单人脸旧协议：判定窗口模式，人脸只投票。
                        _cand = None
                        if _face_spk_all:
                            _prim = (str(ev.primary_track_id)
                                     if ev.primary_track_id not in (None, "")
                                     else None)
                            if _prim is not None and _prim in _face_spk_all:
                                _cand = _prim
                            elif len(_face_spk_all) == 1:
                                _cand = _face_spk_all[0]
                        if self._decide_prev is None and _cand is not None:
                            self._decide_prev = _cand
                        if self._decide_active:
                            _fv = self._face_verdict.update(
                                ev.t, _face_spk_all, ev.primary_track_id,
                                self._decide_prev)
                            if _fv is not None:
                                self._decide_face = True
                                self._decide_face_track = _fv
                                await self._maybe_finish_decision()
                    else:
                        _switched = self._speaker_face.update(
                            _spk_tracks, ev.primary_track_id)
                        if (_switched is not None
                                and self._lip_cut_mode != "off"):
                            if self._lip_cut_mode == "shadow":
                                self.stats["lip_cut_shadow"] += 1
                                logger.info(
                                    "[%s] 换人切分(shadow)：新说话人 %s，"
                                    "t=%.2fs（应在此刻收尾 ASR 段）",
                                    self.session_id, _switched, ev.t / SR)
                            else:
                                await self._fire_segment_cut(
                                    "face-speaker-change", ev.t)
                    # 唇动切分：多模态判定主说话人已停下 / 主说话人换人。
                    if not self._decide_enabled:
                        _speaking = bool(ev.speaking)
                        _cut_key = _key
                        if not _speaking:
                            for _f in (ev.faces or ()):
                                if _f.get("speaking") and _f.get("track_id"):
                                    _speaking = True
                                    _cut_key = str(_f["track_id"])
                                    break
                        if (self._lip_cut_mode != "off"
                                and self._lip_cut_gate.step(
                                    ev.t, ev.valid, _speaking,
                                    speaker_key=_cut_key)):
                            await self._fire_lip_cut(ev)
                # 唇动门控（ASR 上行）：记录最新「主说话人是否在说」。
                # 重叠段强制开门（set_force_open），音频持续进 ASR。
                _overlap_open = bool(
                    ev.faces is not None and self._seg_overlap
                    and self._asr_seg_active)
                _eff_speaking = bool(ev.speaking or _overlap_open)
                if self._lip_gate is not None:
                    self._lip_gate.observe(ev.valid, _eff_speaking)
                # 事件级唇动确认：主说话人一开口，未确认段立刻解除屏蔽；
                # 暂挂的 final 在宽限内被迟到唇动确认也能当场放行。
                if self._lip_confirm is not None:
                    from .asr.lip_confirm import (
                        ACT_CONFIRMED_ACTIVE, ACT_CONFIRMED_PENDING,
                    )
                    _act = self._lip_confirm.observe(
                        ev.t, ev.valid, _eff_speaking,
                        wall=time.monotonic())
                    if _act == ACT_CONFIRMED_ACTIVE:
                        if self._lip_confirm.release_pending():
                            self._emit_held_final("段中确认时一并放行暂挂")
                        if self._asr_online_text:
                            self._emit_asr_partial(
                                None, self.asr.state.to_dict()
                                if self.asr is not None else None)
                        self._push_asr_state_if_changed()
                    elif _act == ACT_CONFIRMED_PENDING:
                        if self._lip_confirm.release_pending():
                            self._emit_held_final("宽限内唇动确认")
                        self._push_asr_state_if_changed()
                # G1 每帧 state 快照（≈208ms 一次）。挂在观测上随 face.state
                # 一起发 —— 前端不必为它单开一条通道。
                if ev.state is not None:
                    self._last_face_state = ev.state
                    # provider 只在刷新帧给 `state`，所以「有就给」即是去重，
                    # 25Hz 的观测不会把下游淹掉。InteractionCore 需要这些档位
                    # 来判 SOP（face_present / bbox / track / dwell / identity）。
                    #
                    # ⚠️ **不要按 `state_seq` 去重**：身份结果回来时 seq 可能
                    #    不 +1，按 seq 比会丢掉带身份的那一帧。
                    seq = int(ev.state_seq)
                    self._last_face_state_seq = seq
                    face_state = dict(ev.state)
                    box = ev.box
                    if box and fs and fs[0] and fs[1]:
                        left, top, right, bottom = box
                        face_state["box_cx"] = ((left + right) / 2) / fs[0]
                        face_state["box_cy"] = ((top + bottom) / 2) / fs[1]
                    self.post_downstream(FaceState(
                        t=self.clock.now(), state=face_state,
                        state_seq=seq,
                    ))
                self._push_face_display()
            elif kind == "wake":
                self.post_downstream(FaceWake(
                    t=ev.t, phase=ev.phase, track_id=ev.track_id,
                    dwell_ms=ev.dwell_ms, mean_confidence=ev.mean_confidence,
                ))
                self._last_wake = {
                    "phase": ev.phase,
                    "dwell_ms": int(ev.dwell_ms),
                    "score": round(ev.mean_confidence, 3),
                }
                self._push_face_display()
            elif kind == "lip":
                self.post_downstream(FaceLipState(
                    t0=ev.t0, t1=ev.t1, track_id=ev.track_id,
                    speaking=ev.speaking, lip_state=ev.lip_state,
                    confidence=ev.confidence,
                ))
            elif kind == "identity":
                self.post_downstream(FaceIdentity(
                    t=ev.t, track_id=0, person_id=ev.person_id,
                    uid=ev.uid, name=ev.name, similarity=ev.similarity,
                    is_enrolled=ev.is_enrolled,
                ))
                # 记住识别结果，后续每帧的 face.state 都带上（否则前端
                # 只在识别那一瞬间能看到名字，之后又变回"未知"）
                #
                # ⚠️ 必须记下这是**哪条轨迹**的识别结果。上游对「认不出来
                #    了」是静默的（`remote_provider` 在 uid 为空时直接不发
                #    identity 事件），这份缓存**没有任何外部失效信号** ——
                #    不绑轨迹，换人后上一个人的姓名/uid 会一直挂在新的人脸
                #    框上（badcase s-282cef8565b1）。
                #    `IdentityEvent.track_id` 是恒 0 的占位（provider 手里
                #    只有那一帧的缓存身份），只能就近取当前观测的 track ——
                #    worker 是「先投观测、后 poll_identity」，所以此刻
                #    `_last_face` 就是产出这条身份的那一帧。
                self._last_identity = {
                    "name": ev.name, "uid": ev.uid, "person_id": ev.person_id,
                    "similarity": round(ev.similarity, 3),
                    "enrolled": bool(ev.is_enrolled),
                    "identity_state": ev.identity_state,
                    "track_id": (getattr(self, "_last_face", None)
                                 or {}).get("track_id"),
                }
                self._push_face_display()

    async def _fire_lip_cut(self, ev) -> None:
        """执行一次人脸侧切分（静音/换人；shadow 只记日志）。

        三档语义见 config.lip_cut。切分之后音频**继续送**，服务端从下一段
        重新识别；``AsrClient`` 负责吞掉这次收尾的 is_final（不当作流结束），
        并把服务端归零的时间轴加回切点偏移。
        """
        if self._lip_cut_mode == "off":
            # ⚠️ off 必须在这里挡住：`LipCutGate.step()` 不知道模式，
            #    早先只对 shadow 提前 return，off 会一路走到 cut_segment()
            #    —— 横幅写着 off、实际仍在切（2026-12-04 实测踩过）。
            return
        reason = self._lip_cut_gate.last_reason or "silence"
        self.stats["lip_cut_fired"] += 1
        if self._lip_cut_mode == "shadow":
            self._lip_cut_gate.fired()
            self.stats["lip_cut_shadow"] += 1
            logger.info(
                "[%s] 唇动切分(shadow)：t=%.2fs 原因=%s，本应在此刻收尾 "
                "ASR 段（未执行）", self.session_id, ev.t / SR, reason)
            return
        ok = await self._fire_segment_cut(f"face-{reason}", ev.t)
        if not ok:
            # 被段状态/冷却拒绝：把门状态机推进冷却，避免每帧都返回 True。
            self._lip_cut_gate.fired()

    async def _fire_segment_cut(self, reason: str,
                                t_sample: Optional[int] = None) -> bool:
        """人脸/声纹两路共用的切句入口。

        - 只在 ASR 段活跃时发 ``is_speaking=false``（段已关会得到空 final，
          把高置信快照清掉）；
        - 人脸/声纹共用冷却，避免两路在同一时刻各切一刀；
        - 成功后同时复位两个检测器，等下一段 ``2pass-online`` 重新武装。
        """
        if self.asr is None or not self._asr_seg_active:
            return False
        now = time.monotonic()
        if now - self._last_cut_wall < self._cut_cooldown_s:
            return False
        # 换人/声纹切分：检测事件总比真实边界晚，靠前瞻缓冲把切点拉回
        # 边界。静音切分相反 —— 检测本身就等了几百毫秒静音，再扣
        # lookahead 会切进说话人最后几个字；先把缓冲送完，让切点落在
        # 当前（静音）位置。
        if reason not in ("face-switch", "voice-change",
                          "face-speaker-change"):
            try:
                await self._flush_asr_lookahead()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 切分前 flush 前瞻缓冲失败：%s",
                               self.session_id, exc)
        try:
            ok = await self.asr.cut_segment()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 切分(%s)发送失败（忽略）：%s",
                           self.session_id, reason, exc)
            return False
        if not ok:
            return False
        self._last_cut_wall = now
        self._lip_cut_gate.fired(now)
        if self._voice_cut is not None:
            self._voice_cut.fired()
        self.stats["segment_cut_fired"] += 1
        key = "segment_cut_" + reason.replace("-", "_")
        self.stats[key] = self.stats.get(key, 0) + 1
        t_txt = "" if t_sample is None else f"，t={t_sample / SR:.2f}s"
        logger.info("[%s] 切分(%s)%s → ASR is_speaking=false"
                    "（本会话第 %d 次）", self.session_id, reason, t_txt,
                    self.asr.cuts)
        return True

    def _notify_playback_active(
        self,
        active: bool,
        *,
        source: str = "server",
        phase: str = "",
        response_id: str = "",
        client_remaining_s: float | None = None,
        client_paused: bool | None = None,
        audio_ctx_state: str | None = None,
        audio_ctx_time: float | None = None,
    ) -> None:
        """告诉 InteractionCore「TTS 在不在出声」。

        ⚠️ PRD §3.2 明确：表达层事实（播完 / 已开口 / 是否在播）**由表达层写**
        —— 我们就是表达层，且只有我们知道真实播放状态。IC 的 SOP 07（抢话
        停播）/ 23 / 39 全靠它。
        """
        active = bool(active)
        if active != self._last_playback_active:
            log_playback_edge(
                logger,
                session_id=self.session_id,
                active=active,
                source=source,
                phase=phase,
                response_id=response_id,
                remaining_s=client_remaining_s,
                paused=client_paused,
                audio_ctx_state=audio_ctx_state,
                audio_ctx_time=audio_ctx_time,
            )
            self._last_playback_active = active
        ic = getattr(self, "interaction", None)
        if ic is None:
            return
        try:
            ic.ic.apply("apply_playback_active", playback_active=active)
        except Exception as exc:  # noqa: BLE001
            logger.debug("回写 playback_active 失败: %s", exc)

    def _live_identity(self) -> dict | None:
        """只把身份挂给**它被识别时的那条轨迹**；人换了/出画了就撤下。

        ⚠️ 上游对「这个人认不出来」是**静默**的：`remote_provider` 在 uid
        为空时根本不发 identity 事件，所以 `_last_identity` 不会被人换了这件
        事覆盖，也没有任何一条消息来清它 —— 前端于是把上一个人的姓名/uid
        顶在新的人脸框旁边（badcase s-282cef8565b1）。

        判据两级，够用即止：先比 track（最强的「同一张脸」证据）；没有
        track 可比的实现再退回比 uid；两级都比不了就**不显示** —— 宁可让
        前端回到「未知」，也不能显示另一个人的名字。
        """
        ident = getattr(self, "_last_identity", None)
        face = getattr(self, "_last_face", None) or {}
        if not ident:
            return None
        if not face.get("valid"):
            return None                      # 人不在画里 —— 身份一并撤下
        tid = ident.get("track_id")
        if tid not in (None, 0, "0"):
            return ident if face.get("track_id") == tid else None
        uid = ident.get("uid")
        return ident if (uid and face.get("uid") == uid) else None

    def _push_face_display(self) -> None:
        """把最新的观测/唤醒/身份合成一条 face.state 发给 UI。

        节流到 ~10Hz（人脸是 25fps，UI 不需要那么细）—— 每帧发会白占
        带宽且前端画不过来。
        """
        now = time.monotonic()
        if now - getattr(self, "_last_face_push", 0.0) < 0.1:
            return
        self._last_face_push = now
        from .protocol import FaceDisplay
        self._send_display(FaceDisplay(
            # 与会话采样轴对齐（0 = 首块音频）—— 与 AsrDisplay.t_ms 同一口径
            t_ms=int(self.clock.seconds() * 1000),
            tracks=[self._last_face] if getattr(self, "_last_face", None) else [],
            # 身份**不当全局缓存发** —— 见 `_live_identity`
            identity=self._live_identity(),
            wake=getattr(self, "_last_wake", None),
            state=getattr(self, "_last_face_state", None),
        ))

    def _face_cb(self, kind: str):
        """构造人脸线程用的同步回调（入队，不阻塞）。"""
        def cb(ev) -> None:
            try:
                self._face_q.put_nowait((kind, ev))
            except asyncio.QueueFull:
                self.stats["face_dropped"] = self.stats.get("face_dropped", 0) + 1
        return cb

    async def run_display(self) -> None:
        """UI 消息发送循环。"""
        while not self.closed:
            try:
                msg = await asyncio.wait_for(self._display_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if self.send_to_client is not None:
                try:
                    await self.send_to_client(msg)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("发送 UI 消息失败: %s", exc)

    async def run_aec_monitor(self) -> None:
        """把 AEC 输出按块回传给客户端（仅供调试/回放监听）。"""
        import base64 as _b64
        from .protocol import AecMonitor

        while not self.closed:
            try:
                seg = await asyncio.wait_for(
                    self._aec_monitor_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if self.send_to_client is None:
                continue
            pcm = np.clip(seg * 32767.0, -32768, 32767).astype("<i2")
            self._aec_monitor_seq += 1
            try:
                await self.send_to_client(AecMonitor(
                    audio_b64=_b64.b64encode(pcm.tobytes()).decode("ascii"),
                    seq=self._aec_monitor_seq,
                    sample_rate=int(SR),
                ))
            except Exception as exc:  # noqa: BLE001
                logger.debug("发送 AEC 监听失败: %s: %s",
                             type(exc).__name__, exc)

    async def run_fanout(self) -> None:
        """把 AEC 输出扇出给 ASR 与 OmniLLM。

        **AEC 只调一次，扇出在其后** —— 绝不两路各自调 AEC。
        """
        while not self.closed:
            try:
                seg = await asyncio.wait_for(self._aec_out_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if self.speaker is not None:
                self.speaker.push_audio(seg)
            if self._aec_monitor:
                try:
                    self._aec_monitor_q.put_nowait(
                        np.array(seg, dtype=np.float32, copy=True))
                except asyncio.QueueFull:
                    self._aec_monitor_dropped += 1
            if self.asr is not None:
                # 唇动门控只作用于 ASR 上行：主说话人没在说时送静音，
                # 音频时钟与采样数严格守恒（见 asr/lip_gate.py）。
                # OmniLLM 不收门控影响 —— 它另有自己的上下文。
                # 声纹判定吃**门控前**的真实音频（判定窗口里门控返回
                # 空列表，不能靠它喂样本）。
                if self._voice_cut is not None:
                    self._voice_cut.push_audio(seg)
                chunks = (self._lip_gate.process(seg)
                          if self._lip_gate is not None else (seg,))
                try:
                    for c in chunks:
                        await self._route_asr_chunks([c])
                except Exception as exc:  # noqa: BLE001
                    logger.warning("ASR push 失败: %s", exc)
                self._sync_decision()
                await self._maybe_finish_decision()
            if self.omni is not None:
                try:
                    await self.omni.push_audio(seg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Omni push 失败: %s", exc)

    # ------------------------------------------------------------------ #
    #  downstream
    # ------------------------------------------------------------------ #

    def on_speaker_result(self, res) -> None:
        """声纹 worker 完成回调（在事件循环里执行）。"""
        from .downstream.interface import AsrSpeakerUpdate
        from .protocol import AsrDisplay

        self.stats["speaker_results"] = self.stats.get("speaker_results", 0) + 1
        if res.is_new:
            self.stats["speaker_new_ids"] = self.stats.get("speaker_new_ids", 0) + 1
        face = self._asr_face_by_seq.get(int(res.asr_index)) or {}
        logger.info(
            "[%s] 声纹 asr_index=%s speaker=%s score=%.3f new=%s prov=%s "
            "dur=%.2fs rms=%.1f orig_rms=%s gain=%.1fdB reason=%s face=%s",
            self.session_id, res.asr_index, res.speaker_id, res.score,
            res.is_new, res.provisional, res.duration_s, res.rms_dbfs,
            res.original_rms_dbfs, res.gain_db, res.reason,
            face.get("uid") or face.get("track_id") or "-",
        )
        self.post_downstream(AsrSpeakerUpdate(
            t=self.clock.now(),
            asr_index=res.asr_index,
            speaker_id=res.speaker_id,
            score=res.score,
            is_new=res.is_new,
            provisional=res.provisional,
            duration_s=res.duration_s,
            rms_dbfs=res.rms_dbfs,
            reason=res.reason,
        ))
        # 补发一条 display（文本不变，带声纹字段）。纯 UI 旁路。
        # speaker_id 为 None 也发：UI/回放需要在视频上标出"这句没有 ID"。
        if self._last_final_text:
            self._send_display(AsrDisplay(
                phase="final",
                text=self._last_final_text,
                t_ms=int(self.clock.seconds() * 1000),
                asr_index=int(res.asr_index),
                speaker_id=res.speaker_id,
                speaker_score=float(res.score),
                speaker_new=bool(res.is_new),
                speaker_provisional=bool(res.provisional),
                speaker_duration_s=float(res.duration_s),
                speaker_reason=res.reason,
                face_uid=face.get("uid"),
                face_track_id=face.get("track_id"),
            ))

    def post_downstream(self, ev) -> None:
        """投递事件给下游。满时丢弃并计数（本阶段用无界策略：丢最旧）。"""
        # 指标：按事件类型统一计数（比在各回调里散着打点更不易漏）
        k = getattr(ev, "kind", None)
        if k == "asr.partial":
            self.metrics.inc("asr_partials")
        elif k == "asr.final":
            self.metrics.inc("asr_finals")
        elif k == "asr.turnsense":
            self.metrics.inc("asr_turnsense")
        elif k == "omni.delta":
            self.metrics.inc("omni_deltas")
        elif k == "omni.done":
            self.metrics.inc("omni_dones")
        elif k == "omni.description":
            # 与 omni.done **分开计数** —— 混在一起就分不清"这一轮到底是
            # 描述还是对话回复"，而两者的期望产出完全不同（前者进 VLM 载荷，
            # 后者在 IC 模式下无出口）。
            self.metrics.inc("omni_descriptions")
        elif k == "omni.turnsense":
            self.metrics.inc("omni_turnsense")
        elif k == "face.wake":
            self.metrics.inc("face_wakes")
        elif k == "face.lip":
            self.metrics.inc("face_lips")
        elif k == "face.identity":
            self.metrics.inc("face_identities")
        elif k == "playback":
            self.metrics.inc("playback_receipts")
        try:
            self._down_q.put_nowait(ev)
        except asyncio.QueueFull:
            try:
                self._down_q.get_nowait()   # 丢最旧
                self._down_q.put_nowait(ev)
            except Exception:  # noqa: BLE001
                pass
            self.stats["down_dropped"] += 1

    async def run_downstream(self) -> None:
        """下游事件循环：取事件 → 调 downstream → 执行返回的 action。"""
        if self.downstream is None:
            return
        while not self.closed:
            try:
                ev = await asyncio.wait_for(self._down_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            try:
                actions = await self.downstream.on_event(ev)
            except Exception as exc:  # noqa: BLE001
                logger.exception("downstream.on_event 异常: %s", exc)
                continue
            for act in actions or []:
                await self.execute_action(act)

    async def execute_action(self, act) -> None:
        """执行下游返回的 action。"""
        if self.executor is not None:
            await self.executor.execute(act, self)
        else:
            logger.debug("无 executor，忽略 action: %s", act)

    async def run_tick(self, interval: float = 0.05) -> None:
        """心跳循环。下游在此实现超时逻辑。"""
        from .downstream.interface import Tick
        while not self.closed:
            await asyncio.sleep(interval)
            self.stats["ticks"] += 1
            self._check_audio_watchdog()
            await self._maybe_timeout_voice_boundary()
            # ASR「本轮结论」的过期检查 —— **必须周期性地推**。
            #
            # ⚠️ 「说完一句就静音」时**没有任何新 ASR 消息**，而清空逻辑
            #    （`expire_if_idle`）只在收到消息或读快照时才会被调用 ——
            #    两者在静音下永不相遇，于是 `完`/`信`/`transcript` 会**永远
            #    挂着**（实测：静音后 `完` 恒为 HIGH）。tick 是唯一与
            #    ASR 消息无关的时钟，所以挂这里。
            #
            #    这与 `_check_audio_watchdog` 是**同一类坑**：那个也不能挂在
            #    `_periodic_diag`（由 on_audio 调用，收不到音频时自己就不跑）。
            if self.asr is not None:
                if self._lip_confirm is not None:
                    from .asr.lip_confirm import ACT_DROP, ACT_RELEASE
                    act = self._lip_confirm.poll(time.monotonic())
                    if act == ACT_RELEASE:
                        self._emit_held_final("宽限内确认")
                    elif act == ACT_DROP:
                        self._drop_held_final("宽限到期")
                # 暂挂期间冻结两拍清空：状态快照要跟最终判定一起落地，
                # 否则用户段 final 放行时 `完`/`信` 已被清成 NONE。
                if not (self._lip_confirm is not None
                        and self._lip_confirm.has_pending()):
                    self.asr.expire_if_idle()
                self._push_asr_state_if_changed()
            self.post_downstream(Tick(t=self.clock.now()))

    def _push_asr_state_if_changed(self) -> None:
        """ASR 状态**变了就推**（IC 忠实内部；UI 文字单独保留）。

        ⚠️ **为什么必须在 tick 里推**：`AsrDisplay` / `apply_vad` 原先只在
        `on_message`（收到 ASR 消息）里发。而「说完一句就静音」时**没有新
        消息** —— 状态被 tick 清成 NONE 了，却没人告诉 IC / UI，它们永远
        停在最后一条消息的快照上（实测现象：一轮结束后页面 `说`/`抢` 仍是
        HIGH、`完`/`信` 也一直是 HIGH）。
        这与「清空逻辑绑在读快照上」是同一类毛病，只是发生在**推送**环节。

        去重比对整份快照（5 个字段），变了才推 —— 静音时只在归零那一刻推
        一次，之后每拍比对的成本可忽略。
        """
        if self.asr is None:
            return
        cur = self.asr.state.to_dict()
        if self._asr_masked():
            # ---- 未确认段：推「静音快照」，IC 只看到静音 ----
            # 保留 14 个键（与 ASR 过期态同形），说/抢/信/完 = NONE、
            # transcript 空、感知字段全 None。AEC 感知覆盖一并跳过。
            cur = self._silent_asr_snapshot()
        else:
            # ---- AEC 感知覆盖（只动 snr_db / noise.burst）----
            #
            # 合并进 ASR 快照而**不发独立事件**：IC 的 `apply_asr` 对感知
            # 字段有旁路闸门（`aux_ok = turn_complete ≥ MEDIUM`），独立事件
            # 在「用户没说完」时会被静默吞掉，而感知是连续产生的。合进
            # 快照后语义正确：与 turn 同一次落地、`content_changed` 清空
            # 逻辑照常生效，下游 `_asr_perception_kwargs` 一行不用改。
            asr_snr = cur.get("snr_db")
            perc = self._perc_values()
            if perc is not None:
                if self.aec_perception_mode == "apply":
                    if perc["snr_db"] is not None:
                        cur["snr_db"] = round(perc["snr_db"], 1)
                    nz = dict(cur.get("noise") or {})
                    burst = dict(nz.get("burst") or {})
                    burst["detected"] = perc["burst"]
                    if perc["burst"]:
                        if perc["burst_type"]:
                            burst["type"] = perc["burst_type"]
                        if perc["burst_prob"] is not None:
                            burst["prob"] = perc["burst_prob"]
                    else:
                        # 没突发时把**上一段的**类型/概率一起清掉，否则
                        # 下游会读到「detected=false 但 type=pop」的矛盾组合。
                        burst.pop("type", None)
                        burst.pop("prob", None)
                    nz["burst"] = burst
                    cur["noise"] = nz
                    # ⚠️ floor_dbfs / overlap / 语种情绪事件**不覆盖**：
                    #    AEC 的 floor_dbfs 是逐窗瞬时电平（不是全局噪声底），
                    #    其余几项 AEC 根本不产出 —— 保留 ASR 的原值。
                self._log_aec_perception(asr_snr, perc)
            # 多人重叠段：编排层（逐脸 speaking）的结果覆盖 ASR 的
            # overlap（ASR 只看到被切后的单段音频时会误报 False）。
            if self._seg_overlap:
                cur = self._apply_host_overlap(cur)
        if cur == self._last_asr_pushed:
            return
        self._last_asr_pushed = cur
        # ⚠️ 排查用：这条日志能直接回答「静音后到底推没推」。
        #    （默认 DEBUG；前面几次排查都因为看不到这一步而只能推断）
        logger.debug("[%s] ASR 状态变化 → 推下游: 说=%s 抢=%s 信=%s 完=%s text=%r",
                     self.session_id, cur.get("user_speaking_confidence"),
                     cur.get("barge_in_confidence"), cur.get("asr_confidence"),
                     cur.get("turn_complete_confidence"),
                     (cur.get("transcript") or "")[:20])
        # 感知字段只在那一条 2pass-offline 的快照里非空 —— 打出来就能确认
        # 「编排层真的拿到了」，而不是靠猜（它们不参与任何判定）。
        # AEC 感知 apply 时 snr 是**连续值**，会随每窗中位数小幅变化而反复
        # 触发这条 INFO —— 那种情况下已由 `_log_aec_perception` 出对照日志。
        if (cur.get("language") is not None or (
                cur.get("snr_db") is not None
                and self.aec_perception_mode != "apply")):
            _nz = cur.get("noise") or {}
            _burst = _nz.get("burst") or {}
            logger.info("[%s] 感知字段: lang=%s(%.2f) emo=%s(%.2f) ev=%s "
                        "snr=%s overlap=%s 噪底=%s 突发=%s",
                        self.session_id, cur.get("language"),
                        cur.get("language_prob") or 0.0, cur.get("emotion"),
                        cur.get("emotion_prob") or 0.0, cur.get("speech_event"),
                        cur.get("snr_db"),
                        (cur.get("overlap") or {}).get("detected"),
                        _nz.get("floor_dbfs"),
                        _burst.get("type") if _burst.get("detected") else None)

        from .downstream.interface import AsrStateUpdate
        from .protocol import AsrDisplay

        # ---- ① IC：**与内部状态完全一致**（transcript 归零后就是空串）----
        self.post_downstream(AsrStateUpdate(t=self.clock.now(), state=cur))

        # ---- ② UI：state 用当前的（已归零），text 保留最后一句 ----
        # 文字不随内部 `transcript` 归零而消失 —— 用户要一直看得到刚才说了
        # 什么，直到下一句开始才被替换（那时 `text` 又非空，自然覆盖）。
        if cur.get("transcript"):
            self._last_asr_text = cur["transcript"]
        self._send_display(AsrDisplay(
            phase="partial", text=self._last_asr_text,
            t_ms=int(self.clock.seconds() * 1000), state=cur,
        ))

    async def _loop_lag_probe(self) -> None:
        """事件循环卡顿看门狗：每 0.5s 唤醒一次，测**实际**被推迟了多久。

        为什么需要：本服务所有活儿都在**同一个事件循环**里 —— mic 收流、
        扇出给 ASR/Omni（都是 await 网络发送）、TTS、UI 推送、人脸信号转投。
        任何一处跑了个**同步阻塞**调用（GIL 下的重活、第三方库的阻塞 IO、
        大数组在 C 里跑很久），整个循环就会停摆：
        ASR 不再收音频、人脸不再出框、ping 不再回应（→ gateway 20s 后
        以 `1011 keepalive ping timeout` 断开 Omni）—— 现象就是
        「几十秒后整个卡住，ASR 和视频都没反应」，而**日志里什么都看不到**
        （因为打日志本身也要靠循环）。真机踩过。

        光看"最后一次心跳在什么时候"分不出「循环卡住」和「没有事件」，
        所以这里测的是 ``sleep`` 的**实际延迟**：它是循环健康度的直接测量，
        与有没有业务事件无关。超阈值时顺带把最可能阻塞的那几项计数打出来。
        """
        while not self.closed:
            t0 = time.monotonic()
            await asyncio.sleep(_LOOP_LAG_INTERVAL)
            lag = time.monotonic() - t0 - _LOOP_LAG_INTERVAL
            if lag < _LOOP_LAG_WARN:
                self._loop_lag_max = max(getattr(self, "_loop_lag_max", 0.0), lag)
                continue
            self._loop_lag_max = max(getattr(self, "_loop_lag_max", 0.0), lag)
            logger.warning(
                "[%s] ⚠️ 事件循环卡顿 %.0fms（阈值 %.0fms，本会话最大 %.0fms）"
                "—— ASR/人脸/Omni 都会同时停摆。当时计数：音频块=%d 下游积压=%d"
                " 人脸帧=%d 人脸丢帧=%d ASR发=%s",
                self.session_id, lag * 1000, _LOOP_LAG_WARN * 1000,
                self._loop_lag_max * 1000,
                self.stats.get("audio_chunks_in", 0),
                self._down_q.qsize() if getattr(self, "_down_q", None) else -1,
                self.stats.get("video_face_frames", 0),
                self.stats.get("face_dropped", 0),
                getattr(getattr(self, "asr", None), "chunks_sent", "?"))

    def _check_audio_watchdog(self) -> None:
        """会话建立后一直没收到音频 → 告警（每 10s 一次，不刷屏）。

        ⚠️ **必须挂在 tick 上，不能挂在 ``_periodic_diag`` 里** —— 后者由
        ``on_audio`` 调用，收不到音频时它自己就不会跑，这个告警永远不会触发
        （正是它要报的那个场景）。踩过。

        首块音频是整条链路的**起点**：它没来，服务端一切正常、日志干净，
        而页面上既没有 ASR、也没有任何报错。「web 端没有 ASR 结果」绝大多数
        就是这一种 —— 采集没起来 / AudioContext 停在 suspended / worklet
        没启动。这条日志把「没收到音频」与「收到了但没识别」一刀切开。
        """
        if self.stats.get("audio_chunks_in", 0) > 0:
            return
        waited = time.monotonic() - self._t_audio_wait_start
        if waited < 10.0:
            return
        now = time.monotonic()
        if now - getattr(self, "_last_audio_warn_at", 0.0) < 10.0:
            return
        self._last_audio_warn_at = now
        logger.warning(
            "[%s] 已过 %.0fs 仍未收到**任何音频块** —— 浏览器没在发音频。"
            "查页面「诊断」面板的 AudioContext 状态（suspended 则点一下页面）"
            "与「音频块」计数；Python 客户端正常而只有 web 端如此，问题在浏览器侧。",
            self.session_id, waited)

    # ------------------------------------------------------------------ #
    #  生命周期
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        if self.downstream is not None:
            from .downstream.interface import SessionContext
            await self.downstream.on_session_start(
                SessionContext(session_id=self.session_id, sample_rate=SR,
                               config=self.config)
            )
        if self.face_worker is not None:
            self.face_worker.start()
        # state head 的节拍**不等 GREET**：会话一起来就按帧跑（描述链路
        # 关掉时 `_arm_desc_loop` 不点火，但 Jev 仍要出状态）。
        self._ensure_state_loop()

    async def drain(self, reason: str = "client_stop",
                    asr_timeout: float = 15.0,
                    omni_turn_timeout: float = 15.0,
                    tts_idle_timeout: float = 30.0) -> None:
        """优雅收尾：把残余数据推完、等最终结果。

        与 ``close()`` 分离的原因：收尾**可以慢**（等 ASR 跑完最终识别、
        等 OmniLLM 吐完残余），但 ``close()`` **必须快** —— 它会阻塞
        WS 处理协程的清理，被 cancel 会丢数据。
        """
        if self.closed:
            return
        logger.info("会话 %s 开始收尾（%s）", self.session_id, reason)
        # 顺序有讲究：
        #   AEC（推完尾部窗口，让 ASR 有完整输入）
        #   → OmniLLM（说完整当前这轮，触发的 Speak 才有机会合成）
        #   → ASR（吃下尾部后才会吐最终结果）
        if self.aec is not None:
            try:
                await self.aec.drain(timeout=8.0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AEC drain 异常: %s", exc)

        # ⚠️ 等 OmniLLM 把**当前这一轮**说完。
        # 不等的话，close() 会抢先关掉 omni，response.done 永远到不了 ——
        # 于是 downstream 收不到 OmniResponseDone、不会触发 Speak，
        # 表现为"偶发地一句 TTS 都没有"。
        if self.omni is not None:
            try:
                await self.omni.flush_audio()
            except Exception as exc:  # noqa: BLE001
                logger.debug("omni.flush_audio 异常: %s", exc)
            await self._wait_omni_turn(timeout=omni_turn_timeout)

        # 等 ASR 最终结果
        if self.asr is not None:
            # 判定窗口里压住的音频还没发：收尾时直接补发（不再切分）。
            if self._lip_gate is not None:
                try:
                    for c in self._lip_gate.flush_pending():
                        await self.asr.push(c)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("判定窗口尾音补发异常: %s", exc)
            try:
                await self._flush_asr_lookahead()
            except Exception as exc:  # noqa: BLE001
                logger.warning("ASR 前瞻缓冲 flush 异常: %s", exc)
            try:
                await self.asr.drain(timeout=asr_timeout)
            except Exception as exc:  # noqa: BLE001
                logger.warning("ASR drain 异常: %s", exc)

        # ⚠️ 必须**最后**等执行器：ASR 的最终结果也会触发 Speak
        # （downstream_mode=asr 时），而 TTS 合成+分帧发送需要时间。
        # 不等的话 close() 会抢先把会话关掉 —— 音频合成出来了但没送到
        # 浏览器，测试端表现为 tts_end=0。
        # 注意这一步**不能**包在 omni 分支里（ASR 模式同样需要）。
        await self._wait_executor_idle(timeout=tts_idle_timeout)

    async def _wait_omni_turn(self, timeout: float = 15.0) -> bool:
        """等 OmniLLM 当前这一轮说完整（收到 response.done）。

        ⚠️ **不能**去窥探 ``_down_q`` —— ``run_downstream`` 是同一个队列的
        消费者，两个消费者会互抢事件。这里改用计数器（由 OmniClient 的
        事件回调递增），只观察不消费。
        """
        baseline = self.stats.get("omni_done", 0)
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self.stats.get("omni_done", 0) > baseline:
                logger.info("收尾：OmniLLM 本轮已结束（%.1fs）",
                            time.monotonic() - t0)
                return True
            if self.closed:
                return False
            await asyncio.sleep(0.05)
        logger.info("收尾：等待 OmniLLM 本轮结束超时（%.1fs）", timeout)
        return False

    async def _wait_executor_idle(self, timeout: float = 20.0) -> bool:
        """等执行器把在飞的 TTS 合成跑完。"""
        if self.executor is None:
            return True
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if getattr(self.executor, "_speak_inflight", 0) == 0:
                return True
            await asyncio.sleep(0.1)
        logger.info("收尾：等待 TTS 合成完成超时（%.1fs）", timeout)
        return False

    async def close(self, reason: str = "client_stop") -> None:
        if self.closed:
            return
        self.closed = True
        logger.info("会话 %s 关闭（%s）", self.session_id, reason)
        # 停滚动描述：否则循环会继续每 interval 向 OmniLLM 要一次描述，
        # 而 omni 连接马上就要关掉 —— 白烧 GPU，还会在日志里刷一堆
        # 「描述触发未能送出」。`closed` 已置位，这里只是**立刻**停，
        # 不等下一个轮询周期。
        self._stop_desc_loop()
        # 音视频转储落盘（默认关闭，无副作用）
        #
        # ⚠️ **顺序有讲究**：`flush_audio_dump()` 必须在 `_finish_raw_record()`
        #    之前 —— 后者要把 `-mic.wav` 和 `-raw.mjpeg` 合成一个文件，
        #    音频还没落盘就合成会拿不到音轨。
        try:
            self.flush_audio_dump()
        except Exception as exc:  # noqa: BLE001
            logger.warning("音频转储写入失败: %s", exc)
        try:
            self.flush_video_dump()
        except Exception as exc:  # noqa: BLE001
            logger.warning("视频转储写入失败: %s", exc)
        # 8 声道原始输入：关文件 → 后台转 FLAC（与 mux 相互独立）
        try:
            self._finish_pcm8_dump()
        except Exception as exc:  # noqa: BLE001
            logger.warning("8 声道转储收尾失败: %s", exc)
        try:
            self._finish_raw_record()
        except Exception as exc:  # noqa: BLE001
            logger.warning("原始视频收尾失败: %s", exc)
        # 事件门控：暂挂的 final 在收尾时按失败开放直接放行 ——
        # 不能把用户最后一句丢在门里。
        if self._asr_pending_final is not None:
            try:
                self._emit_held_final("会话收尾")
            except Exception as exc:  # noqa: BLE001
                logger.warning("收尾放行暂挂 final 失败: %s", exc)
        if self.downstream is not None:
            try:
                await self.downstream.on_session_end(reason)
            except Exception as exc:  # noqa: BLE001
                logger.warning("downstream.on_session_end 异常: %s", exc)
        # 暂停封存的那一轮要先丢掉 —— 它的消费任务卡在暂停闸门后面，
        # 不主动唤醒就永远不退（任务泄漏，`_speak_inflight` 也降不到零）。
        if self.executor is not None:
            try:
                await asyncio.wait_for(
                    self.executor.drop_parked(self, reason=reason), timeout=8.0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("丢弃暂停中的播报失败: %s", exc)
        # 每个组件的关闭都加超时，避免一个卡住拖死整个会话清理
        for comp, name in ((self.aec, "aec"), (self.asr, "asr"),
                           (self.omni, "omni"), (self.tts, "tts")):
            if comp is not None:
                try:
                    await asyncio.wait_for(comp.close(), timeout=8.0)
                except asyncio.TimeoutError:
                    logger.warning("%s 关闭超时（8s）", name)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("%s 关闭异常: %s", name, exc)
        if self.face_worker is not None:
            try:
                self.face_worker.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("face_worker 关闭异常: %s", exc)
        if self.speaker is not None:
            try:
                self.speaker.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("speaker 关闭异常: %s", exc)
        if self._voice_cut is not None:
            try:
                self._voice_cut.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("声纹切分关闭异常: %s", exc)

    def summary(self) -> str:
        wall = time.monotonic() - self._t_wall0
        lines = [
            f"会话 {self.session_id}: 墙钟 {wall:.1f}s，"
            f"时钟 {self.clock.seconds():.1f}s，"
            f"漂移 {self.clock.drift_samples()} 采样"
        ]
        # 关键指标一行摘要
        try:
            lines.append(f"  指标: {self.metrics.summary_line()}")
        except Exception:  # noqa: BLE001
            pass
        # IC 的 tick 诊断 —— 「ASR 正常但没回复」时这是**第一个该看的数**：
        #   tick_calls 在涨而 IC → X 一条没有 ⇒ IC 一直返回 HOLD/LISTEN/WAIT
        #   bad_ticks 在涨                  ⇒ 根本没调到 IC（未连接/未就绪）
        #   suspended_ticks 在涨           ⇒ 被别的会话接管了（本该让位）
        # 三者指向完全不同的故障，缺了这行就只能靠推（实测卡过很久）。
        ic = getattr(getattr(self, "interaction", None), "ic", None)
        if ic is not None:
            lines.append(
                f"  IC: tick调用={ic.tick_calls} 未调={ic.bad_ticks} "
                f"被接管丢弃tick={ic.suspended_ticks} "
                f"被接管丢弃写={ic.suspended_writes} "
                f"最近决策={ic.last_action or '-'}")
        for k, v in self.stats.items():
            lines.append(f"  {k}: {v}")
        if self.aec is not None:
            r = self.aec.sample_ratio()
            if r is not None:
                lines.append(f"  aec 样本比: {r:.4f}")
            lat = self.aec.first_result_latency_ms()
            if lat is not None:
                lines.append(f"  aec 首窗延迟: {lat:.0f}ms")
        if self.ref_track is not None:
            lo, hi = self.ref_track.buf.written_span()
            t = self.clock.now()
            probe = (self.ref_track.read(max(0, t - 1600), 1600)
                     if t > 1600 else self.ref_track.read(0, 1600))
            peak = float(np.abs(probe).max())
            lines.append(
                f"  参考轨: 写入区间=[{lo},{hi}] now={t} "
                f"D={self.ref_track.delay_samples}采样"
                f"({self.ref_track.delay_samples / SR * 1000:.0f}ms)"
                f" 近期峰值={peak:.4f}"
            )
            if peak < 1e-6 and lo is not None and t > lo:
                lines.append("    ⚠️ 参考轨近期为静音 —— AEC 的 farend 是零，"
                             "回声不会被消除")
        if self._lip_gate is not None:
            lines.append(f"  {self._lip_gate.summary()}")
        if self._voice_cut is not None:
            lines.append(f"  {self._voice_cut.summary()}")
        if self._lip_confirm is not None:
            lines.append(f"  {self._lip_confirm.summary()}")
        return "\n".join(lines)
