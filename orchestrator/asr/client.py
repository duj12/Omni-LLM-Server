"""ASR 服务客户端（Fun-ASR 协议，WebSocket + subprotocol binary）。

**协议形态已实测确认**（见 `orchestrator/tests/README.md`）：

  - 首帧 text JSON 配置 → 之后流式发 **PCM int16 / 16kHz / 单声道**
  - 收 JSON text 帧：``2pass-online``（部分）/ ``2pass-offline``（最终）/
    ``turnsense``（条件触发）
  - 结束：发 text ``{"is_speaking": false}``

**实测字段契约**（真实中文语音 6.02s）：

  - ``timestamp``: ``[[519,692,"呃",0.847], ...]`` —— 字级**毫秒** + 每字置信度
  - ``vad_segments``: ``[[290, 5980]]`` —— 毫秒
  - ``confidence``: ``{"avg":0.95652,"token":{"chars":[...],"scores":[...]}}``
  - ``turnsense``: ``probabilities`` 是 **3 元素数组**（不是 dict），
    且**条件触发、不是每段都发**（真实语音可能 0 次）

**部分结果延迟实测 950–1450ms** —— 高于实时决策的理想值，因此 barge-in
不能依赖 ASR（走本地 VAD + 人脸唇动）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Callable, Optional

import numpy as np

logger = logging.getLogger(__name__)

SR = 16000
DEFAULT_CHUNK_MS = 100
WS_MAX_SIZE = 64 * 1024 * 1024


@dataclass
class AsrConfig:
    """ASR 会话配置（对应首帧 JSON）。默认值与 funasr_wss_client.py 对齐。"""

    mode: str = "2pass"                  # offline | online | 2pass
    chunk_size: str = "5,10,5"
    chunk_interval: int = 10
    wav_format: str = "pcm"
    itn: bool = True
    vad_tail_sil: int = 600              # ms
    vad_max_len: int = 20000             # ms
    vad_energy: int = -100
    svs_lang: str = "auto"
    spk_diar: bool = False
    enable_turnsense: bool = True
    turnsense_incomplete_wait_ms: int = 1000
    enable_timestamp: bool = True
    # ---- 置信度：**两套独立阈值**，别混用 ----
    # 过滤：只决定文本要不要清空（清空后消息照发，带 ``confidence_filtered``）。
    #   0.5 ⇒ 「0.5 以下不认字」，0.5~0.8 的文本会正常下发。
    confidence_threshold: float = 0.5
    online_confidence_threshold: float = 0.5
    # 分档：只决定服务端 ``state.asr_confidence`` 落 HIGH / MEDIUM / LOW，
    #   与上面的过滤线互不影响。0.5 ⇒ 0.5~0.8 判 MEDIUM（编排层照常作答），
    #   ≥0.8 判 HIGH；<0.5 判 LOW（编排层走 SOP 01/02 重问）。
    #   传 None 表示不下发，服务端退回用过滤阈值分档（老行为）。
    high_confidence_threshold: Optional[float] = 0.8
    medium_confidence_threshold: Optional[float] = 0.5

    # ---- 感知（SOP 03/12/13/14/15）：语种 / 情绪 / 音频事件 / SNR /
    #      突发噪声 / 交叠语音。字段并入服务端下发的 ``state``，本层只透传。
    #      打开后 ``state`` 从 5 个基础字段变成 14 个；关掉则字节级回到原样。
    #      代价在**服务端**：每段多一次 SenseVoice 标签 + 交叠 ONNX 推理
    #      （与识别并行、独立线程池，不拖慢 ASR）。默认开，可用环境变量
    #      ``ORCH_ASR_PERCEPTION=0`` 全局关掉（见 ``config.Settings``）。
    #      ⚠️ ``svs_lang`` 固定成 ``zh`` 时模型 lid 输入被钉死，语种恒为
    #      ``zh``、``language_switch`` 永远 false —— 要真语种检测必须保持 ``auto``。
    enable_perception: bool = True
    perception_language: bool = True
    perception_emotion: bool = True
    perception_event: bool = True
    perception_noise: bool = True
    perception_overlap: bool = True
    perception_snr: bool = True

    #: 允许客户端在 ``session.start`` 里覆盖的字段 → 类型转换。
    #:
    #: ⚠️ **白名单**，不是"客户端传什么就改什么" —— ASR 首帧里还有
    #: ``mode`` / ``chunk_size`` / ``wav_format`` 这类改了会直接让识别
    #: 跑不起来的字段，不该开放给前端随手改。
    #: 这里只放**调参性质**的：影响切句敏感度与过滤强度。
    CLIENT_OVERRIDABLE = {
        "vad_tail_sil": int,
        "turnsense_incomplete_wait_ms": int,
        # 过滤阈值（文本是否下发）
        "confidence_threshold": float,
        "online_confidence_threshold": float,
        # 分档阈值（state.asr_confidence 落在哪一档）
        "high_confidence_threshold": float,
        "medium_confidence_threshold": float,
    }

    def apply_overrides(self, overrides: Optional[dict]) -> list:
        """按白名单应用客户端覆盖，返回实际生效的 ``[(字段, 值)]``。

        值不合法（转不成目标类型 / 为 None）时**跳过该字段**并保留默认，
        绝不因为前端传了个垃圾就让整个会话起不来。
        """
        applied = []
        for key, cast in self.CLIENT_OVERRIDABLE.items():
            if not overrides or key not in overrides:
                continue
            raw = overrides[key]
            if raw is None or raw == "":
                continue
            try:
                val = cast(raw)
            except (TypeError, ValueError):
                logger.warning("ASR 参数 %s=%r 非法，用默认值 %r",
                               key, raw, getattr(self, key))
                continue
            setattr(self, key, val)
            applied.append((key, val))
        return applied

    def to_json(self, wav_name: str) -> str:
        return json.dumps({
            "mode": self.mode,
            "chunk_size": [int(x) for x in self.chunk_size.split(",")],
            "chunk_interval": self.chunk_interval,
            "audio_fs": SR,
            "wav_name": wav_name,
            "wav_format": self.wav_format,
            "is_speaking": True,
            "itn": self.itn,
            "vad_tail_sil": self.vad_tail_sil,
            "vad_max_len": self.vad_max_len,
            "vad_energy": self.vad_energy,
            "svs_lang": self.svs_lang,
            "spk_diar": self.spk_diar,
            "enable_turnsense": self.enable_turnsense,
            "turnsense_incomplete_wait_ms": self.turnsense_incomplete_wait_ms,
            "enable_timestamp": self.enable_timestamp,
            "confidence_threshold": self.confidence_threshold,
            "online_confidence_threshold": self.online_confidence_threshold,
            # 分档阈值与上面的过滤阈值是两套独立参数；None = 不下发，服务端
            # 退回用过滤阈值分档（老行为）。这里显式发，避免被误当成过滤线。
            "high_confidence_threshold": self.high_confidence_threshold,
            "medium_confidence_threshold": self.medium_confidence_threshold,
            "enable_perception": self.enable_perception,
            "perception_language": self.perception_language,
            "perception_emotion": self.perception_emotion,
            "perception_event": self.perception_event,
            "perception_noise": self.perception_noise,
            "perception_overlap": self.perception_overlap,
            "perception_snr": self.perception_snr,
        }, ensure_ascii=False)


class AsrClient:
    """一路 ASR 会话。**不是线程安全的**，请在单个 asyncio loop 里用。

    用法::

        asr = AsrClient(url)
        await asr.connect()
        async with asyncio.TaskGroup() as tg:
            tg.create_task(asr.recv_loop(on_message))
            ...   # asr.push(pcm_float32) / await asr.finish()
    """

    def __init__(self, url: str, config: Optional[AsrConfig] = None,
                 wav_name: str = "orchestrator") -> None:
        self.url = url
        self.config = config or AsrConfig()
        self.wav_name = wav_name

        self.ws = None
        self.closed = False
        self.error: Optional[str] = None

        # 服务端 state 的透传缓存（说/抢/信/完 + transcript）
        self._tracker = AsrStateTracker(self.config)

        # 统计
        self.chunks_sent = 0
        self.samples_sent = 0
        self.partials = 0
        self.finals = 0
        self.turnsense_count = 0
        self.cuts = 0
        # 时间戳换算：ASR 的毫秒时间戳是**相对流起点**的，
        # 这里记录流起点在会话采样轴上的位置。
        self.stream_t0: int = 0
        #: 强制切分（唇动）之后，服务端**把时间轴归零**（下一段的
        #: ``start_time`` 从 0 重新计）。这里记「最近一次切点在流内的毫秒」，
        #: 后续消息的毫秒值要先加回它才是流内绝对时刻。
        self._time_base_ms: int = 0
        #: ⚠️ **切分在途期间的例外**：服务端返回切分相关消息时用的还是
        #: **切分前**的时间轴，之后再归零。所以每条切分要记下切前的 base，
        #: 切分在途（deque 非空）期间的消息都按它换算（否则会把切点加两遍，
        #: 窗口整体后移一个切点长度 —— 唇动确认查错窗、电平取不到）。
        #:
        #: 切分在途的结束标志**不能只认文本 final**：实测切点落在 12.2s 时
        #: 文本 final 自带 ``is_final=true``；落在 12.4s 时文本 final 是
        #: ``is_final=false``，紧跟一条 ``mode=-``、空文本、``is_final=true``
        #: 的收尾帧。所以：在途期间一律用切前 base，收到任一带 ``is_final``
        #: 的帧（文本可空）即出队。
        self._cut_bases: deque = deque()
        #: 新语义（multi-modal-state-manager）：说话结束发 is_speaking=false
        #: 触发收尾，不再维护客户端切点轴；这里计数在途收尾帧，避免把中途
        #: 切分的 is_final 误当成流结束。
        self._pending_end_frames: int = 0
        #: 是否已经请求「流结束」（``finish()``）。中途切分也会产生
        #: ``is_final`` 消息，接收循环靠这个区分：只有流结束才退出。
        self._ending = False
        self._end_seen = False

    # ------------------------------------------------------------------ #

    @property
    def state(self) -> AsrState:
        """最近一条 ASR 消息带来的**服务端**状态快照。

        ``recv_loop`` 在每条消息上都会刷新它，所以 ``on_message`` 回调里读到的
        就是**与该消息同步**的状态（值完全来自服务端，客户端不做推导）。
        """
        return self._tracker.state

    def expire_if_idle(self) -> None:
        """把「一轮已结束」的清零推进一步（**需周期性调用**）。

        由 ``session.run_tick`` 每 50ms 调一次 —— 服务端在一句话说完之后
        不再发消息，不在 tick 里清，IC 会永远停在最后一条 HIGH 上。
        """
        self._tracker.expire_if_idle()

    def reset_turn_state(self) -> None:
        """话轮结束：清空快照。

        ⚠️ **生产不调用** —— 改用 ``expire_if_idle()``。
        保留给测试构造干净起点用。
        """
        self._tracker.reset_turn()

    # ------------------------------------------------------------------ #

    async def connect(self, timeout: float = 20.0) -> None:
        import websockets
        self.ws = await websockets.connect(
            self.url, subprotocols=["binary"], ping_interval=None,
            max_size=WS_MAX_SIZE,
        )
        await self.ws.send(self.config.to_json(self.wav_name))
        logger.info("ASR 已连接: %s（等待首个结果确认配置被接受）", self.url)

    async def push(self, audio: np.ndarray) -> None:
        """送一段音频。``audio`` 为 1-D float32 ∈ [-1,1]，16kHz。

        内部转 PCM int16（ASR 服务要求）。
        """
        if self.ws is None:
            raise RuntimeError("connect() 未调用")
        x = np.asarray(audio, dtype=np.float32).reshape(-1)
        pcm16 = np.clip(x * 32767.0, -32768, 32767).astype(np.int16)
        await self.ws.send(pcm16.tobytes())
        self.chunks_sent += 1
        self.samples_sent += pcm16.size

    async def finish(self) -> None:
        """通知服务端音频结束（触发最终结果与 is_final）。"""
        if self.ws is None:
            return
        self._ending = True
        await self.ws.send(json.dumps({"is_speaking": False}))

    async def send_end_utterance(self) -> bool:
        """Sentence boundary / speech end: send ``is_speaking=false``.

        The manager owns the session<->ASR timeline; this method only sends the
        wire frame and tracks in-flight end frames so a mid-stream ``is_final``
        does not terminate the receive loop.
        """
        if self.ws is None:
            return False
        self._pending_end_frames += 1
        await self.ws.send(json.dumps({"is_speaking": False}))
        self.cuts += 1
        logger.info("ASR 收句 is_speaking=false（第 %d 次）", self.cuts)
        return True

    async def cut_segment(self) -> bool:
        """让服务端在**当前 VAD 段**处收尾，后续音频继续识别。

        等价于发一次 ``is_speaking=false``（协议本身没有"分段"消息），
        区别只在客户端**不认为流结束**：返回的 ``is_final`` 由接收循环
        吞掉并继续收下一段。

        两个必须记下来的副作用：

        · 服务端处理完已收到的全部音频后做 2pass-offline，并**把自己的
          时间轴归零**（实测：切在 11.5s，下一段的 ``start_time`` 是
          30ms 而不是 11530ms）。所以把「已送采样数」记为新的时间基准，
          ``ms_to_sample`` 会把之后的消息加回这段偏移。
        · ``samples_sent`` 就是切点：WS 有序，服务端按序处理，切分消息
          到达时它手里的音频恰好是前 ``samples_sent`` 个采样。
        """
        if self.ws is None:
            return False
        # 切分前的时间轴 —— 服务端「本次切分触发的 final」仍用它上报。
        self._cut_bases.append(self._time_base_ms)
        self._time_base_ms = self.samples_sent * 1000 // SR
        await self.ws.send(json.dumps({"is_speaking": False}))
        self.cuts += 1
        logger.info("ASR 段强制收尾（唇动切分 #%d，切点 %.2fs）",
                    self.cuts, self._time_base_ms / 1000.0)
        return True

    # ------------------------------------------------------------------ #

    def ms_to_sample(self, ms: float) -> int:
        """ASR 的毫秒时间戳 → 会话采样轴索引。

        ⚠️ ASR 的时间戳原点是其**流起点**；但**每次强制切分后服务端会把
        时间轴归零**（见 ``cut_segment``），所以要加上最近一次切点的偏移。
        **例外**：切分在途期间（``_cut_bases`` 非空）的消息用的还是切分前
        的轴，不能再加新切点（否则窗口整体后移一个切点长度），此时用队首
        的切前 base；收到带 ``is_final`` 的收尾帧后 ``recv_loop`` 出队。
        调用方在会话开始时用 ``stream_t0`` 标注流起点在会话轴上的位置。
        """
        if self._cut_bases:
            base = self._cut_bases[0]
        else:
            base = self._time_base_ms
        return self.stream_t0 + int(round(
            (base + ms) * SR / 1000.0))

    async def recv_loop(self, on_message: Callable[[dict], None]) -> None:
        """接收循环。``on_message(parsed_dict)`` 对每条 JSON 消息回调。

        识别到 ``is_final`` 或连接关闭时返回。
        """
        import websockets
        if self.ws is None:
            raise RuntimeError("connect() 未调用")
        try:
            while not self.closed:
                raw = await self.ws.recv()
                if isinstance(raw, bytes):
                    logger.warning("ASR 收到未预期的 binary 帧（%d B），忽略", len(raw))
                    continue
                msg = json.loads(raw)
                mode = str(msg.get("mode") or "")

                # TurnSense 的真实到达形态有三种（见 `extract_turnsense`）：
                # 独立 mode=turnsense、嵌在 offline 里，以及**只有 turnsense
                # 字段、mode 为空、无文本**的判决帧（当前 C++ 服务端的形态）。
                # 统计按字段认，否则 `turnsense=0`、finals 也会少算。
                _ts = extract_turnsense(msg)
                if mode == "turnsense" or (
                        not mode and _ts is not None
                        and not str(msg.get("text") or "").strip()):
                    self.turnsense_count += 1
                elif mode == "2pass-online":
                    self.partials += 1
                elif mode.startswith("2pass-offline"):
                    self.finals += 1

                # ⚠️ ``is_final`` 有两种来源：流结束（``finish()``），
                #    以及**中途强制切分**（``cut_segment()``，唇动切分）。
                #    后者之后连接继续可用，接收循环**不能退出** —— 早先
                #    这里无条件 return，切一次就会把整个 ASR 接收循环停掉，
                #    现象是「第一句之后 ASR 状态永久冻结」，而且没有任何日志。
                #
                #    切分在途（``_cut_bases`` 非空）期间的所有消息都还是切前
                #    时间轴（``ms_to_sample`` 直接用队首 base）。收尾帧有两种
                #    形态：文本 final 自带 ``is_final``，或文本 final 之后单独
                #    一条 ``mode=-``、空文本、``is_final`` 的帧 —— 收到任一种
                #    即出队，之后的新段恢复用切点 base。
                cut_pending = bool(self._cut_bases)
                end_pending = self._pending_end_frames > 0
                cut_final = bool(msg.get("is_final")) and not self._ending

                # 先归纳状态再回调 —— 这样 on_message 里读 ``asr.state``
                # 拿到的必然是与本条消息同步的快照。
                try:
                    self._tracker.update(msg)
                    on_message(msg)
                finally:
                    if cut_final and self._cut_bases:
                        self._cut_bases.popleft()
                    if cut_final and end_pending:
                        self._pending_end_frames -= 1

                if msg.get("is_final"):
                    if cut_final and (cut_pending or end_pending):
                        logger.info(
                            "ASR 段收尾（中途切分 #%d）: text=%r（继续接收）",
                            self.cuts, (msg.get("text") or "")[:30])
                        continue
                    if cut_final and not self._ending:
                        # 兼容旧行为：没有在途切分却收到 is_final，按流结束处理
                        logger.info(
                            "ASR 流结束: partials=%d finals=%d turnsense=%d cuts=%d",
                            self.partials, self.finals, self.turnsense_count,
                            self.cuts,
                        )
                        self._end_seen = True
                        return
                    logger.info(
                        "ASR 流结束: partials=%d finals=%d turnsense=%d cuts=%d",
                        self.partials, self.finals, self.turnsense_count,
                        self.cuts,
                    )
                    self._end_seen = True
                    return
        except websockets.ConnectionClosed as exc:
            if not self.closed:
                self.error = f"连接关闭: {exc}"
                logger.warning("ASR %s", self.error)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            logger.error("ASR 接收异常: %s", self.error)

    # ------------------------------------------------------------------ #

    async def drain(self, timeout: float = 15.0) -> bool:
        """发结束信号并等最终结果回来。

        ⚠️ 发完 ``is_speaking: false`` 后**不能立刻 close** —— 服务端需要
        时间去跑完最终识别（2pass-offline）并把结果发回来。立刻关连接会
        丢掉最后一句，表现为「有部分结果但没有最终结果」。

        所以拆成两步：``drain()`` 在会话收尾时调用（可以慢慢等），
        ``close()`` 只负责断开（必须快，不能被 cancel 拖住）。

        返回是否收到 ``is_final``。
        """
        if self.ws is None:
            return False
        try:
            await asyncio.wait_for(self.finish(), timeout=5.0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ASR 发送 is_speaking=false 失败（忽略）: %s", exc)
            return False
        # 轮询等**流结束**的 is_final（中途切分的 final 不算，见 recv_loop）
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self._end_seen:
                logger.info("ASR 已收到最终结果（%.1fs）", time.monotonic() - t0)
                return True
            await asyncio.sleep(0.1)
        logger.warning("ASR 等待最终结果超时（%.1fs），可能有尾句丢失", timeout)
        return False

    async def close(self, send_end: bool = True) -> None:
        """关闭连接。**必须快** —— 不在这里等待/睡眠。

        收尾（发 is_speaking=false + 等最终结果）请先调 ``drain()``。
        """
        if self.ws is None:
            return
        self.closed = True
        try:
            await self.ws.close()
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            "ASR 已关闭: sent=%d(%.1fs) partials=%d finals=%d turnsense=%d",
            self.chunks_sent, self.samples_sent / SR,
            self.partials, self.finals, self.turnsense_count,
        )


# 状态快照与解析器统一实现在 vendor/multimodal-state-manager（避免双份实现）
from multimodal_state_manager.asr.state import (  # noqa: E402,F401
    HIGH, LOW, MEDIUM, NONE, AsrState, AsrStateTracker, extract_turnsense,
    is_turnsense_complete, parse_confidence, parse_final,
    parse_online_confidence, parse_turnsense,
)
