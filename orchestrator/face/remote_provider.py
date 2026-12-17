"""远端人脸 provider —— 走 105 上已部署的 G1 人脸服务（HTTP），不加载 `.so`。

对应服务：``board-face-and-cloud-infer/G1/face_service_server.py``
（105 部署在 ``http://192.168.89.105:8767``，见该仓库的 ``服务使用与更新.md``）。

## 为什么要能远端跑

本地 CDLL 那条路（``g1face_provider.py``）要求 ``libsdk_stream.so`` 与调用方的
OpenCV / libstdc++ / libffi 三者版本匹配，**二进制不通用** —— 换机器就得在目标机
重编。实测为让 105 跑起来花了数小时处理这三类环境问题。服务化之后调用方只需一个
URL。

## 两种模式并存（不是替换）

设备端 / 机器人上**本地直调延迟更低**（省一次网络往返 + JPEG 编解码），仍然走
``G1FaceProvider``。只有云端 / 测试环境走这里。分支在 ``main.build_face()``。

## 与 ``G1FaceProvider`` 的接口完全一致

``FaceWorker`` 一行都不用改（它只认鸭子类型）：

    process(jpeg, t) -> FaceObservation | None
    poll_identity(t) -> IdentityEvent | None
    close() / _frame_size / available / wake_dwell_ms

## ⚠️ 两个时钟不是一回事

``process`` 的入参 ``t`` 是**会话的音频采样轴**（16kHz 采样序号，
``session.on_video_face`` 传的是 ``clock.now()``），而 HTTP 请求要的是**单调微秒
时间戳**。两者必须分开，理由见 ``_next_timestamp_us``。
"""
from __future__ import annotations

import base64
import collections
import http.client
import io
import json
import logging
import select
import socket
import threading
import time
import wave
from typing import Any, Deque, Optional, Tuple
from urllib.parse import urlsplit

import numpy as np

from .signals import FaceObservation, IdentityEvent

logger = logging.getLogger(__name__)

#: 服务端默认上限（``G1_FACE_MAX_JPEG_BYTES``）。超了在本地就丢掉，
#: 别浪费上行 —— 服务端也会以 413 拒掉。
_DEFAULT_MAX_JPEG_BYTES = 8 * 1024 * 1024

#: 与本地 provider 一致：``recognized`` 命中已有条目，``enrolled`` 是在线注册。
_IN_GALLERY = ("recognized", "enrolled")

#: 初始的「无身份」键 —— 避免第一帧就发一条空身份事件（照抄本地实现）。
_NO_IDENT = (None, "NONE", None, None)

#: 待发 8PCM 的块数上限（100ms/块 ⇒ 300 块 = 30s）。正常只有 1~2 块。
_PCM8_MAX_PENDING = 300

#: 客户端一块 mic 音频的字节数：1600 采样 × 8 声道 × int16。
_MIC_BLOCK_BYTES = 1600 * 8 * 2

#: **每次 detect 携带的 PCM 切片**（采样）。16k 下 40ms —— 与 25fps 的
#: 帧间隔完全相同。这条就是「视频节拍 = 人脸节拍」的保证：
#: 8768 要求每次 detect 都带 PCM 且相邻请求首尾相接，于是只有两种合法节奏
#:   · 每来一块音频（100ms）才发一帧 ⇒ 人脸 10Hz（旧实现，见下）；
#:   · 每帧切 40ms 音频发一次  ⇒ 25Hz，音频依然连续（现在）。
#: 供给与需求在 16k 下精确相等：16000 采样/s ÷ 25fps = 640 采样/帧。
#: 反例（s-56886bcbcf10）：视频 1191 帧 / 55s，真正进 8768 的只有 513 帧
#: （≈9.3Hz）—— 没有新音频块的视频帧全被跳过，BlazeFace/Landmark/LipFsm
#: 拿不到设计节拍。
_PCM8_SLICE_SAMPLES = 640
_PCM8_SLICE_BYTES = _PCM8_SLICE_SAMPLES * 8 * 2

#: 积压到 **6 片**（240ms）才启动「一次多取」，排到只剩 1 片余量。
#: 阈值不能太小：音频 100ms 一块、视频 40ms 一帧，块边界处缓冲本来就会
#: 到 3 片（1920 采样），过早排水会让下一帧没音频可发 —— 实测 25fps 被
#: 压到 20Hz。6 片只在视频真的慢于音频（实测 20fps 那档触发）时才排水。
_PCM8_BACKLOG_SLICES = 6

#: 服务端单请求 PCM8 上限 —— **实测 1 秒音频**（16k×1s×8ch×2B = 256000B）。
#: 1000ms → 200，1008ms → `413 PCM8 exceeds service limit`。超过的部分
#: 留在队里下一次发（切在整帧边界，所以仍是连续的）。
_PCM8_MAX_SAMPLES = 16000
_PCM8_MAX_BYTES = _PCM8_MAX_SAMPLES * 8 * 2

#: WAV 模式（8773 CAST-ASD）：每帧携带「**从游标到本帧时刻为止**」的音频，
#: 而不是固定一片 40ms。固定切片等价于假定「视频严格 25fps ⇒ 每帧消耗
#: 一片，供给(=1x 实时音频)与需求相等」—— AGV 实测不成立：8773 单次
#: ``/face/detect`` ≈80ms，人脸线程只有 12~17Hz，固定切片会让缓冲每秒
#: 涨 ~0.5s，约 10s 顶到上限后声画错位数秒，CAST-ASD 一直判 SILENT，
#: 过去 IC 的嘴动主体闸门（``speech_is_subject``，现已删除）会把整轮话静默 HOLD
#: （2026-12-01 8103「不回复」的根因）。按帧时刻取音频后，消耗恒等于
#: 1x 音频产出（25fps 时仍恰好 640 采样/帧，与旧行为逐字节相同），
#: 低帧率时每帧自动多带一些；契约允许单块 1~16000 采样
#: （见 docs/CLIENT_INTEGRATION_CASTASD.md §3）。
_WAV_MAX_CHUNK_SAMPLES = 16000

#: AEC 断流时补的静音长度（40ms 一片）—— 只用于喂门控，不决定「带多少」。
_WAV_SLICE_SAMPLES = 640
_WAV_SLICE_BYTES = _WAV_SLICE_SAMPLES * 2

#: WAV 缓冲积压上限（秒）。上面的「一次带走」让正常情况根本积压不起来；
#: 只有人脸线程被拖住（8773 卡顿/超时）才会到上限。到时不再静默丢最旧音频
#: （那会让声画错位却仍发连续时间戳），而是标记重同步：下一帧先
#: ``/face/close`` 重建会话、游标归零。
_WAV_MAX_PENDING_S = 5.0

#: 待发帧队列上限（128 帧 ≈ 5.1s @25fps）。**正常路径绝不丢帧**：
#: 队列只是在服务端短暂变慢时吸收突发（AEC 比视频晚 ~250ms，正常就有
#: ~6 帧在等音频），服务端恢复后按 25fps 排空。
#:
#: ⚠️ 曾经这里是 16 帧、超了丢**最旧**帧 —— 那会把队首推到音频游标
#:    前面，下一帧被迫带上「被丢掉那段音频」，请求体从 40ms 涨到最长 1s；
#:    8773 单帧处理时间随音频长度从 ~10ms 涨到 ~45ms（2026-12-05 实测），
#:    于是更跟不上、丢得更多，稳定在 ~14fps（丢 440/1266）。丢帧必须
#:    **从队尾**丢，且上限要放到「只会被 5s 音频兜底触发」的量级。
#:    超过上限仍从队尾丢：队首（最老、和游标挨着）保留，声画配对不破。
_WAV_MAX_FRAMES = 128

#: 缓冲连续无新音频多久算「AEC 断了」（秒）—— 之后每帧补发静音 WAV，
#: 保持 25Hz 契约（``speaking=false``），避免整个 8773 会话因 422 失效。
_WAV_STARVE_S = 0.8

#: WAV 模式**流水线**的在途上限。
#:
#: 旧实现是「发一帧 → 等回执 → 再发下一帧」，发送频率被服务端单帧处理
#: 时间绑死（8773 实测 45~65ms ⇒ 只有 15~20Hz，且间隔随回执抖动
#: 57~142ms）。送进 CAST-ASD 的时间轴因此忽快忽慢。
#:
#: 现在（8773 契约「同一连接按到达顺序串行处理」，2026-12-03 实测 40 帧
#: 40ms 节拍连发、回执全部 200 且顺序一致）：帧按视频节奏写出，**不等回执**，
#: 回执由 ``drain_observations`` 异步回收。在途数只用来限制积压 ——
#: 服务端慢到在途打满时，新帧先排队（队列满则丢最旧），等服务端追上，
#: 而不是把关卡在「等这一帧的结果」上。
_WAV_MAX_INFLIGHT = 4


def _samples_to_us(n: int, sr: int = 16000) -> int:
    """采样数 → 微秒（**整数**运算，服务端要 int）。

    62.5µs/采样不能写成浮点：pydantic 的 int 字段拿到 ``100000.0``
    可能被拒或截断，而这两个时间戳一旦错位就是 422。
    """
    return (int(n) * 1_000_000) // int(sr)


class RemoteFaceError(RuntimeError):
    """服务端返回了非 2xx。``status`` 为 None 表示是连接层失败。"""

    def __init__(self, status: Optional[int], detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}" if status else detail)
        self.status = status
        self.detail = detail


class RemoteFaceProvider:
    """105 人脸服务的适配层（HTTP ``POST /face/detect``）。

    **单线程使用** —— 由 ``FaceWorker`` 的专用线程保证（与服务端的
    「同一 session 的帧必须按序发送」要求一致）。
    """

    def __init__(self, base_url: str, *, session_id: str,
                 wake_dwell_ms: int = 2000,
                 timeout_s: float = 2.0,
                 max_jpeg_bytes: int = _DEFAULT_MAX_JPEG_BYTES,
                 close_timeout_s: float = 1.0,
                 pcm8: bool = False,
                 audio_mode: str = "",
                 wav_fallback: str = "silence",
                 max_inflight: int = _WAV_MAX_INFLIGHT) -> None:
        parts = urlsplit(base_url if "://" in base_url else f"http://{base_url}")
        if not parts.hostname:
            raise ValueError(f"远端人脸服务地址非法: {base_url!r}")
        self.base_url = base_url.rstrip("/")
        self._host = parts.hostname
        self._port = parts.port or (443 if parts.scheme == "https" else 80)
        #: URL 可能带路径前缀（反代），保留下来拼在端点前面
        self._prefix = parts.path.rstrip("/")
        self.session_id = session_id
        self.wake_dwell_ms = int(wake_dwell_ms)
        self._timeout_s = float(timeout_s)
        self._close_timeout_s = float(close_timeout_s)
        self._max_jpeg_bytes = int(max_jpeg_bytes)

        #: 音频门控模式：
        #:   ``none`` —— 纯视觉（8767）；
        #:   ``pcm8`` —— 8768/8769：每次 detect 带 8 声道裸 PCM；
        #:   ``wav``  —— 8773 CAST-ASD：每次 detect 带一片 40ms 单声道 WAV
        #:                （**应喂 AEC 之后的音频**，播报回声不会污染唇动）。
        #: 时间戳一律走**音频采样轴**而不是墙钟（见 ``_send_*``）。
        mode = str(audio_mode or "").strip().lower()
        if not mode:
            mode = "pcm8" if pcm8 else "none"   # 老参数兼容
        if mode not in ("none", "pcm8", "wav"):
            raise ValueError(f"未知 audio_mode: {audio_mode!r}")
        self.audio_mode = mode
        #: 8PCM 门控（8768）—— 保留旧属性名，测试/调用方在用。
        self.pcm8_enabled = mode == "pcm8"
        #: 待发的 8 声道交错 int16 **字节缓冲**（不解交错）。按「每帧切
        #: 40ms 一片」消费，见 ``_send_pcm8``；切成整采样（16 字节）边界。
        self._pcm8_buf = bytearray()
        #: 已交给服务端的 PCM 累计采样数 —— 下一块的起点就是它，
        #: 「块间连续」由这个游标保证（不能拿墙钟/帧率去凑）。
        self._pcm8_cursor = 0
        self._pcm8_warned_empty = False
        self.pcm8_blocks = 0

        # ---- WAV 模式（8773）------------------------------------------ #
        #: ``silence`` = AEC 断流时补静音保持 25Hz；``none`` = 停止发帧。
        self.wav_fallback = (wav_fallback or "silence").strip().lower()
        #: 待发的单声道 int16 字节（AEC 输出，事件循环写 / 人脸线程读）。
        self._wav_buf = bytearray()
        self._wav_lock = threading.Lock()
        #: 已交给服务端的采样数 = 音频轴游标（块间连续的唯一起点）。
        self._wav_cursor = 0
        #: 音频晚到：JPEG 先进这个队，等缓冲里有它那一片再成对发出。
        self._wav_frames: Deque[Tuple[bytes, int]] = collections.deque()
        #: 最近一次收到**真实**音频的时刻（判断 AEC 是否断流）。
        self._wav_last_feed = time.monotonic()
        self._wav_warned_empty = False
        self._wav_starved = False
        #: 积压顶到上限 ⇒ 音频内容已和游标脱节，必须重开会话（见常量注释）。
        self._wav_need_resync = False
        self.wav_blocks = 0
        self.wav_frames_dropped = 0
        #: 收尾时算「实际送出的 WAV 帧率」，用来核对 25Hz 是否达标。
        self._opened_at = time.monotonic()

        # ---- WAV 流水线（8773：发帧不等回执）--------------------------- #
        #: 在途请求上限（见 ``_WAV_MAX_INFLIGHT``）。
        self._max_inflight = max(1, int(max_inflight))
        #: 流水线连接（裸 socket + HTTP/1.1 keep-alive，**不**走
        #: ``http.client`` —— 它一次只允许一个未读响应）。
        self._pipe_sock: Optional[socket.socket] = None
        #: 已收到但还没凑成完整响应的字节。
        self._pipe_buf = bytearray()
        #: 已写出、回执未到的帧 ``(frame_t, 写出时刻)``（按发送顺序）——
        #: 服务端同连接串行处理，回执顺序 == 这个队列的顺序。
        self._inflight_frames: Deque[Tuple[int, float]] = collections.deque()
        #: 回执转成的观测，等 ``drain_observations`` 取走（人脸线程消费）。
        self._results: Deque[FaceObservation] = collections.deque()

        self._conn: Optional[http.client.HTTPConnection] = None
        self._frame_size: Optional[Tuple[int, int]] = None
        #: 单调微秒的上一帧值 —— 保证永不倒退（服务端 < 上一次会回 409）
        self._last_ts_us = 0
        self._pending_ident: Optional[IdentityEvent] = None
        self._last_ident_key = _NO_IDENT
        self._cur_t = 0
        self._last_state: Optional[dict] = None

        #: 诊断计数（``_healthy`` 只用于建会话日志与测试门槛，不进控制流）
        self._healthy = True
        self.frames_sent = 0
        self.frames_failed = 0
        self.failures = 0
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------ #
    #  只读属性（对齐 G1FaceProvider）
    # ------------------------------------------------------------------ #

    @property
    def available(self) -> bool:
        """服务是否还在正常应答。失败只影响日志，不影响控制流。"""
        return self._healthy

    # ------------------------------------------------------------------ #
    #  连接
    # ------------------------------------------------------------------ #

    def _ensure_conn(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection(
                self._host, self._port, timeout=self._timeout_s)
        return self._conn

    def _drop_conn(self) -> None:
        """丢掉连接。

        ⚠️ 出错后**必须**丢，不能复用：上一次响应可能只读了一半，
        残留字节会被当成下一次响应的状态行 —— 表现为「之后每一帧都失败」，
        而且看起来像服务端坏了。重连很便宜，别省。
        """
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _post(self, path: str, payload: dict[str, Any],
              timeout: Optional[float] = None) -> dict[str, Any]:
        """POST JSON，返回解析后的 dict。非 2xx 抛 ``RemoteFaceError``。

        ⚠️ **连接层失败会重连重试一次**（服务端已应答的错误**不**重试）。

        为什么必须有这个重试：连接是 keep-alive 复用的，服务端可能已经
        主动关掉了它（空闲超时 / 重启）。下次请求复用这条死连接就得到
        `Broken pipe` / `Connection reset` —— 而**请求根本没发出去**，
        所以重试是安全的。

        实测踩过：`close()` 打 `/face/close` 时正好复用了一条死连接，
        `Broken pipe` 被当成「释放失败」忽略掉 ⇒ **服务端会话没被释放**，
        一直挂到 300s TTL。105 上 `G1_FACE_MAX_SESSIONS=4`，泄漏 4 个之后
        第 5 个会话就吃 503、整场没有人脸（现象是「人脸突然坏了」）。
        """
        last_exc: Optional[BaseException] = None
        for attempt in (1, 2):
            body = json.dumps(payload).encode("utf-8")
            conn = self._ensure_conn()
            old_timeout = conn.timeout
            if timeout is not None:
                conn.timeout = timeout
            try:
                conn.request("POST", f"{self._prefix}{path}", body=body,
                             headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                raw = resp.read()      # ⚠️ 必须读完，否则连接无法复用
                status = resp.status
            except (OSError, http.client.HTTPException) as exc:
                # 连接层失败 —— 请求没落地，丢连接重试一次
                last_exc = exc
                self._drop_conn()
                if attempt == 2:
                    raise
                logger.debug("%s 连接层失败（%s），重连重试一次", path, exc)
                continue
            finally:
                conn.timeout = old_timeout

            if status // 100 != 2:
                # 服务端**应答了** —— 这是业务错误，重试没意义
                detail = ""
                try:
                    detail = str(
                        json.loads(raw.decode("utf-8")).get("detail", ""))
                except Exception:  # noqa: BLE001
                    detail = raw[:200].decode("utf-8", "replace")
                raise RemoteFaceError(status, detail)
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                raise RemoteFaceError(
                    status, f"响应不是合法 JSON: {exc}") from exc
        raise RemoteFaceError(None, f"请求 {path} 失败: {last_exc}")

    # ------------------------------------------------------------------ #
    #  流水线（WAV 模式：发帧不等回执）
    # ------------------------------------------------------------------ #

    def _pipe_ensure(self) -> socket.socket:
        """建/取流水线裸连接。"""
        if self._pipe_sock is not None:
            return self._pipe_sock
        sock = socket.create_connection((self._host, self._port),
                                        timeout=self._timeout_s)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self._pipe_sock = sock
        self._pipe_buf.clear()
        return sock

    def _pipe_reset(self) -> None:
        """丢连接、清回执缓冲与在途表（出错/重同步/收尾时调）。"""
        sock, self._pipe_sock = self._pipe_sock, None
        self._pipe_buf.clear()
        self._inflight_frames.clear()
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass

    def _pipe_send_json(self, path: str, payload: dict[str, Any]) -> None:
        """写一次 POST 进流水线，**不读回执**（测试可替换这一点）。

        HTTP/1.1 + 显式 ``Content-Length``：8773（uvicorn）同一连接上按
        到达顺序逐条处理，因此回执顺序 == 发送顺序（2026-12-03 实测
        40 帧 40ms 节拍连发全部 200 且顺序一致）。
        """
        sock = self._pipe_ensure()
        body = json.dumps(payload).encode("utf-8")
        head = (
            f"POST {self._prefix}{path} HTTP/1.1\r\n"
            f"Host: {self._host}:{self._port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: keep-alive\r\n"
            "\r\n"
        ).encode("latin-1")
        sock.sendall(head + body)

    def _pipe_parse_one(self) -> Optional[Tuple[int, bytes]]:
        """从 ``_pipe_buf`` 里解析一个完整响应；不完整返回 ``None``。"""
        end = self._pipe_buf.find(b"\r\n\r\n")
        if end < 0:
            return None
        head = bytes(self._pipe_buf[:end]).decode("latin-1", "replace")
        lines = head.split("\r\n")
        try:
            status = int(lines[0].split(" ")[1])
        except (IndexError, ValueError) as exc:
            raise RemoteFaceError(
                None, f"人脸服务响应状态行非法: {head[:80]!r}") from exc
        headers: dict[str, str] = {}
        for line in lines[1:]:
            k, sep, v = line.partition(":")
            if sep:
                headers[k.strip().lower()] = v.strip()
        body_start = end + 4

        if headers.get("transfer-encoding", "").lower() == "chunked":
            # 兜底：FastAPI 的 JSONResponse 带 Content-Length，正常走不到
            pos = body_start
            body = bytearray()
            while True:
                nl = self._pipe_buf.find(b"\r\n", pos)
                if nl < 0:
                    return None
                try:
                    n = int(bytes(self._pipe_buf[pos:nl]).split(b";")[0], 16)
                except ValueError as exc:
                    raise RemoteFaceError(None, "chunked 长度非法") from exc
                pos = nl + 2
                if n == 0:
                    pos += 2                      # 跳过结尾空行
                    break
                if len(self._pipe_buf) < pos + n + 2:
                    return None
                body += self._pipe_buf[pos:pos + n]
                pos += n + 2
            del self._pipe_buf[:pos]
            return status, bytes(body)

        try:
            clen = int(headers.get("content-length", "0") or 0)
        except ValueError as exc:
            raise RemoteFaceError(None, "Content-Length 非法") from exc
        if len(self._pipe_buf) < body_start + clen:
            return None
        body = bytes(self._pipe_buf[body_start:body_start + clen])
        del self._pipe_buf[:body_start + clen]
        return status, body

    def _pipe_pop_responses(self) -> list[dict[str, Any]]:
        """取走**已经到达**的全部回执（非阻塞，按发送顺序）。

        非 2xx 抛 ``RemoteFaceError``：调用方会重开流水线/重同步会话。
        """
        out: list[dict[str, Any]] = []
        if self._pipe_sock is None:
            return out
        while True:
            while True:
                parsed = self._pipe_parse_one()
                if parsed is None:
                    break
                status, body = parsed
                if status // 100 != 2:
                    detail = ""
                    try:
                        detail = str(
                            json.loads(body.decode("utf-8")).get("detail", ""))
                    except Exception:  # noqa: BLE001
                        detail = body[:200].decode("utf-8", "replace")
                    raise RemoteFaceError(status, detail)
                try:
                    out.append(json.loads(body.decode("utf-8")))
                except Exception as exc:  # noqa: BLE001
                    raise RemoteFaceError(
                        status, f"响应不是合法 JSON: {exc}") from exc
            try:
                ready, _, _ = select.select([self._pipe_sock], [], [], 0)
            except (OSError, ValueError) as exc:
                raise RemoteFaceError(None, "人脸流水线连接已失效") from exc
            if not ready:
                break
            try:
                chunk = self._pipe_sock.recv(65536)
            except socket.timeout:
                break
            except OSError as exc:
                raise RemoteFaceError(
                    None, f"读取人脸回执失败: {exc}") from exc
            if not chunk:
                raise RemoteFaceError(None, "人脸服务关闭了流水线连接")
            self._pipe_buf += chunk
        return out

    def _drain_wav_pipe(self) -> None:
        """回收已到达的回执 → ``_results``（人脸线程调，单线程使用）。"""
        if self.audio_mode != "wav":
            return
        try:
            resps = self._pipe_pop_responses()
        except (RemoteFaceError, socket.timeout, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            self._pipe_reset()
            self._on_frame_error(exc)
            return
        for resp in resps:
            if not self._inflight_frames:
                # 回执多于在途 ⇒ 状态已错位，宁可重建一次连接
                self._pipe_reset()
                logger.warning("人脸流水线回执多于在途请求 —— 已重建连接")
                return
            frame_t, _sent_at = self._inflight_frames.popleft()
            self.frames_sent += 1
            self._healthy = True
            self._results.append(self._to_observation(resp, frame_t))

        # 回执长期不到（服务端卡死 / 连接半开）：select 永远读不到东西，
        # 在途会在上限处把发送停住 —— 这里等价于旧实现的「单帧 2s 超时」。
        stale_s = max(2.0, 2.0 * self._timeout_s)
        if (self._inflight_frames
                and time.monotonic() - self._inflight_frames[0][1] > stale_s):
            self._pipe_reset()
            self._on_frame_error(RemoteFaceError(
                None, f"人脸回执 {stale_s:.1f}s 未到（流水线卡死）"))

    def drain_observations(self) -> list[FaceObservation]:
        """取走流水线里**已经到齐**的观测（wav 模式；其余模式恒空）。

        ``FaceWorker`` 每次 ``process`` 之后与空闲分支都会调，作为
        「发帧不等回执」的下半段（见 ``_WAV_MAX_INFLIGHT``）。
        """
        if self.audio_mode != "wav":
            return []
        self._drain_wav_pipe()
        out = list(self._results)
        self._results.clear()
        return out

    # ------------------------------------------------------------------ #
    #  每帧
    # ------------------------------------------------------------------ #

    def _next_timestamp_us(self) -> int:
        """取本帧的**单调微秒**时间戳（服务端要求严格递增）。

        ⚠️⚠️ **绝不能拿 ``process`` 的入参 ``t`` 当微秒用。**

        ``t`` 是会话的**音频采样轴**（16kHz 采样序号，``session.on_video_face``
        传的 ``clock.now()``），当微秒用会同时踩两个坑：

          (a) 刻度慢 62.5 倍 ⇒ C 侧按 ts 算出的 ``dwell_ms`` 永远到不了
              唤醒阈值 ⇒ **永不唤醒**。而 ``valid`` 一直是 True，看起来
              「检测正常」，只是死活不迎宾 —— 与「ASR 识别完美却零决策」
              是同一类隐蔽故障，且只在 IC 侧可见（``dwell_ms`` 恒 0
              ⇒ 永远判 passerby）。
          (b) 音频路径一停（用户不出声）``clock.now()`` 就不再推进，而视频
              仍在来 ⇒ 相邻帧 ts 相等；音频时钟换锚点/epoch 时还会**倒退**
              ⇒ 服务端回 409，之后**每一帧都 409**，人脸永久失效。

        所以这里用 ``time.monotonic()``，并额外做一次递增保护（同一微秒内
        到两帧、或系统时钟调整时兜底）。注意与 ``FaceObservation.t`` 无关 ——
        那个字段**必须**保持音频采样轴：唇动/ASR/IC 的时间戳对齐全靠它与
        ``AsrClient.ms_to_sample()`` 同轴，换成微秒会整体错位。
        """
        ts = int(time.monotonic() * 1e6)
        if ts <= self._last_ts_us:
            ts = self._last_ts_us + 1
        return ts

    def process(self, jpeg: bytes, t: int) -> Optional[FaceObservation]:
        """喂一帧 JPEG，返回观测；失败 / 坏帧返回 ``None``（**绝不抛**）。"""
        self._cur_t = t

        if not jpeg:
            return None
        if len(jpeg) > self._max_jpeg_bytes:
            # 本地就拦掉，省一次上行（服务端也会 413）
            self._warn_limited("帧过大(%d字节) 超过上限 %d，已跳过",
                               len(jpeg), self._max_jpeg_bytes)
            return None

        if self.pcm8_enabled:
            # 8768 门控：时间戳走音频采样轴，**每帧切一片 40ms** 音频发送
            # （不是「有新块才发」—— 那会把视频节拍压到 10Hz）
            return self._send_pcm8(jpeg, t)

        if self.audio_mode == "wav":
            # 8773：AEC 输出比视频晚 ~250ms ⇒ 帧先进队，等音频到齐再成对发
            return self._offer_wav(jpeg, t)

        ts_us = self._next_timestamp_us()
        payload = {
            "session_id": self.session_id,
            "timestamp_us": ts_us,
            "frame_jpeg_b64": base64.b64encode(jpeg).decode("ascii"),
        }
        try:
            resp = self._post("/face/detect", payload)
        except (RemoteFaceError, socket.timeout, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            self._on_frame_error(exc)
            return None

        # 成功 —— 只有这时才推进时间戳（失败的那帧没有占用服务端时间轴）
        self._last_ts_us = ts_us
        self.frames_sent += 1
        self._healthy = True

        self._probe_frame_size(jpeg)
        return self._to_observation(resp, t)

    # ------------------------------------------------------------------ #
    #  8PCM（8768 门控）
    # ------------------------------------------------------------------ #

    def set_pcm8(self, raw: bytes) -> None:
        """登记一块客户端送来的 8 声道交错 int16 PCM（**非阻塞、不拷贝**）。

        由 mic ingest 路径调用（``session.on_audio``），工作线程消费、
        拼进下一次 ``/face/detect``。块与块在**音频采样轴**上连续，
        时间戳一律由本类的游标推出，不看墙钟 —— 8768 要求
        ``pcm8_timestamp_us <= 每个采样时刻 < timestamp_us``，且相邻请求的
        PCM 必须首尾相接，游标是唯一能保证这件事的东西。
        """
        if not self.pcm8_enabled:
            return
        if not raw or len(raw) % 16:
            if not self._pcm8_warned_empty:
                self._pcm8_warned_empty = True
                logger.warning("8PCM 块非法（%d 字节，需 8 声道 int16 对齐）"
                               "—— 已丢弃，后续同类不再提示", len(raw))
            return
        self._pcm8_buf += raw
        # 兜底：视频停了但音频还在送（或人脸线程被拖住）时别无限攒。
        # 丢掉最旧的整块会破坏块间连续 —— 之后服务端会以 422 拒绝，
        # 由 ``_resync_pcm8`` 重建会话兜底。
        cap = _PCM8_MAX_PENDING * _MIC_BLOCK_BYTES
        if len(self._pcm8_buf) > cap:
            del self._pcm8_buf[:len(self._pcm8_buf) - cap]
            self._warn_limited("8PCM 积压超过 %d 块（%.0fs）—— 丢弃最旧块",
                               _PCM8_MAX_PENDING, _PCM8_MAX_PENDING * 0.1)

    def _send_pcm8(self, jpeg: bytes, t: int) -> Optional[FaceObservation]:
        """带 PCM 的 detect：**每帧切一片 40ms**（见 ``_PCM8_SLICE_BYTES``）。

        旧实现「没有新 PCM 就不发」把视频节拍绑死到了 100ms 音频块上
        （detect 只有 ~10Hz）。现在无论音频怎么成块到达，每帧都从缓冲里
        抽 640 采样发一次 —— 视频 25fps ⇒ 人脸 25Hz，音频仍然首尾相接。
        """
        avail = len(self._pcm8_buf)
        if avail < _PCM8_SLICE_BYTES:
            # 还不够一帧的音频：这帧跳过。8768 缺 PCM 会 422，
            # 也不能拿上一块充数（违反「块间连续、不得重复」）。
            return None
        # 正常**只取一片**（25fps 下供给与需求精确相等，多取反而会出现
        # 空帧、把请求数拉到 20Hz）。只有积压 ≥3 片才一次多取 —— 比如
        # 视频实际只跑到 21fps、或人脸线程被拖住，两条轴不能越拉越开。
        take = _PCM8_SLICE_BYTES
        if avail >= _PCM8_BACKLOG_SLICES * _PCM8_SLICE_BYTES:
            take = min(avail - _PCM8_SLICE_BYTES, _PCM8_MAX_BYTES)
        take = min(take, _PCM8_MAX_BYTES)        # 服务端单请求上限 1s
        take -= take % 16                        # 切在整采样边界
        buf = bytes(self._pcm8_buf[:take])
        del self._pcm8_buf[:take]
        n = take // 16                           # 每声道采样数
        start_us = _samples_to_us(self._pcm8_cursor)
        end_us = _samples_to_us(self._pcm8_cursor + n)
        payload = {
            "session_id": self.session_id,
            # 帧时间戳取 PCM 末端的音频时刻：窗口 [start, end) 恰好覆盖本块
            # 全部采样，且严格递增（游标只增），不会越界。
            "timestamp_us": end_us,
            "frame_jpeg_b64": base64.b64encode(jpeg).decode("ascii"),
            "pcm8_base64": base64.b64encode(buf).decode("ascii"),
            "pcm8_timestamp_us": start_us,
        }
        try:
            resp = self._post("/face/detect", payload)
        except (RemoteFaceError, socket.timeout, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            # 失败：把**这一段**放回缓冲头部（不是原始块列表 —— 可能已按
            # 上限切过），和后面的部分一起发，仍然是连续的。
            self._pcm8_buf[:0] = buf
            self._on_frame_error(exc)
            return None

        self._pcm8_cursor += n
        self._last_ts_us = end_us
        self.frames_sent += 1
        self.pcm8_blocks += 1
        self._healthy = True
        self._probe_frame_size(jpeg)
        return self._to_observation(resp, t)

    # ------------------------------------------------------------------ #
    #  WAV（8773 CAST-ASD）
    # ------------------------------------------------------------------ #

    def _wav_b64(self, pcm: bytes) -> str:
        """单声道 int16 → 标准 RIFF/WAVE Base64（16k/16bit，见接入文档 §3）。"""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def set_wav_mono(self, seg: np.ndarray) -> None:
        """登记一段 **AEC 之后的单声道**音频（float32，16k）。

        由 ``session.run_aec_recv`` 的 ``on_audio`` 在事件循环里调用；
        真正拼 WAV + HTTP 在人脸线程（``process``）里做。**非阻塞**：
        这里只做一次 int16 转换 + 追加，不碰网络。

        为什么要 AEC 之后：8773 用音频做 VAD/主说话人判定，喂 AEC 前
        的音频会把**播报回声**当成用户说话。AEC 输出与视频帧在会话采样轴
        上对齐（帧晚到 ~250ms 由帧队列吸收，见 ``_offer_wav``）。
        """
        if self.audio_mode != "wav":
            return
        a = np.asarray(seg, dtype=np.float32).reshape(-1)
        if a.size == 0:
            return
        pcm = np.clip(a * 32767.0, -32768, 32767).astype("<i2").tobytes()
        with self._wav_lock:
            self._wav_buf += pcm
            cap = int(_WAV_MAX_PENDING_S * 16000) * 2
            if len(self._wav_buf) > cap:
                # 丢弃会让缓冲里的音频与 ``_wav_cursor``（服务端时间轴）脱节，
                # 而时间戳仍按游标连续 —— 声画静默错位。标记重同步，由人脸
                # 线程在下一帧先 ``/face/close`` 重建会话。这里还额外截一下，
                # 免得重同步前缓冲无限长。
                del self._wav_buf[:len(self._wav_buf) - cap]
                self._wav_need_resync = True
                self._warn_limited("WAV 积压超过 %.0fs —— 将重建人脸会话",
                                   _WAV_MAX_PENDING_S)
        self._wav_last_feed = time.monotonic()
        self._wav_starved = False

    def _offer_wav(self, jpeg: bytes, t: int) -> Optional[FaceObservation]:
        """把帧放进待配对队列，再尽量把「帧 + 它时刻之前的音频」成对发出。

        每帧带的音频 = 画面上次发送到**本帧时刻**之间的那一段（≤1s）：
        消耗 = 音频 1x 产出，与视频帧率无关。固定 40ms/帧的旧做法在
        帧率 <25fps 时会让缓冲单调积压，最终声画错位
        （见 ``_WAV_MAX_CHUNK_SAMPLES`` 注释）。

        **不等回执**：帧按视频节奏写出，回执由 ``drain_observations``
        异步回收（见 ``_WAV_MAX_INFLIGHT``）。本方法恒返回 ``None``，
        观测一律从 ``drain_observations`` 取 —— 避免同一帧被两条路径
        处理两遍。
        """
        # 积压顶到上限：音频内容已和游标脱节，先重开会话（游标归零）再推。
        if self._wav_need_resync:
            self._wav_need_resync = False
            try:
                self._resync_pcm8()
            except Exception as exc:  # noqa: BLE001
                logger.warning("WAV 积压重同步失败（继续尝试）：%s", exc)
        # 单调保护：视频时间戳倒退/重复（换 epoch、前端补发）只会有害
        if self._wav_frames and t <= self._wav_frames[-1][1]:
            self.wav_frames_dropped += 1
            return None
        self._wav_frames.append((jpeg, int(t)))
        # 兜底上限：只有服务端持续慢到 5s 级积压才会触发（正常见
        # ``_WAV_MAX_FRAMES`` 注释）。丢**队尾**（最新）帧：队首最老、
        # 与音频游标挨着，下一帧只补它自己那 40ms 音频 —— 丢队首会让
        # 请求体膨胀并拖慢服务端，形成「越丢越慢」的级联。
        while len(self._wav_frames) > _WAV_MAX_FRAMES:
            self._wav_frames.pop()
            self.wav_frames_dropped += 1
            # 超上限属 5s 级故障（正常碰不到）；日志按次数节流即可
            if (self.wav_frames_dropped == 1
                    or self.wav_frames_dropped % 200 == 0):
                logger.warning("WAV 帧积压超过 %d —— 丢弃最新帧（第 %d 次）",
                               _WAV_MAX_FRAMES, self.wav_frames_dropped)

        # 先把已到的回执收掉：既给人脸线程供帧，也腾出在途名额
        self._drain_wav_pipe()

        # 发送预算 = 在途上限空闲数。音频按 ~100ms 块到达，所以一次到块
        # 会连续发出 2~3 帧（每帧各带 40ms 音频）—— **到达是突发，
        # 但时间戳/音频切片仍是连续的 40ms 步进**，8773 按 timestamp
        # 落槽即可。音频没追到 frame_t 时**保留帧**，等下一块再发。
        budget = max(0, self._max_inflight - len(self._inflight_frames))
        while budget > 0 and self._wav_frames:
            jpeg2, t2 = self._wav_frames[0]
            # 帧已经落在音频游标后面：它的音频已被前一帧带走，只能丢。
            # ⚠️ ``t2 == cursor``（会话首帧 t=0）是正常边界，静默跳过即可，
            #    不计入丢帧 —— 否则「音频晚到」会被误报成错配。
            if int(t2) <= self._wav_cursor:
                self._wav_frames.popleft()
                if int(t2) < self._wav_cursor:
                    self.wav_frames_dropped += 1
                    if (self.wav_frames_dropped == 1
                            or self.wav_frames_dropped % 200 == 0):
                        logger.warning("WAV 帧早于音频游标 —— 丢弃（第 %d 次）",
                                       self.wav_frames_dropped)
                continue
            with self._wav_lock:
                avail = len(self._wav_buf) // 2
            need = min(int(t2) - self._wav_cursor,
                       _WAV_MAX_CHUNK_SAMPLES)
            if avail < need:
                if self.wav_fallback == "silence" \
                        and time.monotonic() - self._wav_last_feed > _WAV_STARVE_S:
                    # AEC 断流：补一片静音保持 25Hz 契约（speaking 必然
                    # false）。⚠️ 恢复后音频轴上会留下这段静音的偏移，
                    # 但帧与音频始终成对发送，唇动不会错配。
                    with self._wav_lock:
                        self._wav_buf += b"\x00" * _WAV_SLICE_BYTES
                    if not self._wav_starved:
                        self._wav_starved = True
                        logger.warning("人脸 WAV：AEC 无音频超过 %.1fs —— "
                                       "补静音保持门控（speaking=false）",
                                       _WAV_STARVE_S)
                    continue          # 不消耗预算：下一轮就能发出
                # 音频还没追到这一帧 ⇒ 保留帧等下一块。不能发「新画面 +
                # 旧音频」，否则模型看到的声画是错位的，帧率也会被切碎。
                break
            if not self._send_wav(jpeg2, t2):
                break
            self._wav_frames.popleft()
            budget -= 1
        return None

    def _send_wav(self, jpeg: bytes, frame_t: int) -> bool:
        """把一帧 + 「游标到本帧时刻」之间的音频（≤1s）写进流水线。

        取多少 = ``frame_t - 游标``（两者同在会话采样轴，0 = 首块音频首采样）。
        **不凑够不发**：音频按 ~100ms 块到达，帧先留在队列里，块到了再按
        40ms 切片连续发出 —— 每帧的 ``timestamp_us`` 因此正好等于它自己的
        ``frame_t``，25fps 的 40ms 步进不会退化成音频块的碎步。
        服务端只要求「块间连续 + 因果（``wav_end_us <= timestamp_us``）」；
        帧率低于 25fps 时每帧自然多带一点，消耗仍恒等于 1x 音频产出。

        **只写不读**：返回是否成功进入流水线；回执由
        ``_drain_wav_pipe`` 回收。音频没追到 ``frame_t`` 时返回 False，
        调用方保留该帧等下一块。
        """
        need = int(frame_t) - self._wav_cursor
        if need < 1:
            # 本帧时刻之前没有未发送的音频（帧早于游标）：调用方已按
            # ``t2 <= cursor`` 丢弃，这里只做防御。
            return False
        need = min(need, _WAV_MAX_CHUNK_SAMPLES)
        with self._wav_lock:
            avail = len(self._wav_buf) // 2
            # ⚠️ **凑够这一帧的整段音频再发**。发局部会把 timestamp 标早，
            #    模型看到「新画面 + 旧音频」，下一帧的 need 也被压缩，
            #    帧间隔退化成音频块到达的碎步（2026-12-04 实测 16fps /
            #    1~21ms 步进）。调用方会保留帧，等下一块音频再试。
            if avail < need:
                return False
            n_samples = need
            n_bytes = n_samples * 2
            buf = bytes(self._wav_buf[:n_bytes])
            del self._wav_buf[:n_bytes]
        start_us = _samples_to_us(self._wav_cursor)
        end_us = _samples_to_us(self._wav_cursor + n_samples)
        payload = {
            "session_id": self.session_id,
            # 与 8PCM 同口径：帧时间戳 = 本帧时刻（凑满 need 后 end_us == frame_t）；
            # wav 恰好覆盖 [上一帧时刻, 本帧时刻]，因果且连续，
            # 不看墙钟、不看帧率。
            "timestamp_us": end_us,
            "frame_jpeg_b64": base64.b64encode(jpeg).decode("ascii"),
            "wav_base64": self._wav_b64(buf),
            "wav_timestamp_us": start_us,
        }
        try:
            self._pipe_send_json("/face/detect", payload)
        except (RemoteFaceError, socket.timeout, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            # 失败：这段音频放回缓冲头（保持连续），帧丢弃。
            # 已写出的在途请求随连接一起丢弃 —— 游标停在最后成功写出
            # 的那一块，恢复后仍然连续。
            with self._wav_lock:
                self._wav_buf[:0] = buf
            self._pipe_reset()
            self._on_frame_error(exc)
            return False

        self._wav_cursor += n_samples
        self._last_ts_us = end_us
        self.wav_blocks += 1
        self._inflight_frames.append((int(frame_t), time.monotonic()))
        self._probe_frame_size(jpeg)
        return True

    def _resync_pcm8(self) -> None:
        """音频轴被服务端拒了（422/409）——重开会话，从 0 重新计时。

        8768/8773 都是按 ``session_id`` 记账的，块一旦不连续（积压丢弃、
        客户端换块、音频断流后补静音）、或者采样与帧时间对不上，就会一直
        报错。``/face/close`` 让服务端回收该会话，下一次 detect 重新建一个，
        游标归零即可自愈。代价是 dwell 清零 —— 比「人脸永久失效」便宜得多。
        """
        # 流水线里的在途请求回执属于旧会话，一律作废（避免「重同步后
        # 还把旧 dwell 的观测交给人脸线程」）。
        self._pipe_reset()
        self._results.clear()
        self._pcm8_buf.clear()
        self._pcm8_cursor = 0
        with self._wav_lock:
            self._wav_buf.clear()
        self._wav_cursor = 0
        self._wav_need_resync = False
        self._wav_frames.clear()
        self._wav_last_feed = time.monotonic()
        self._last_ts_us = 0
        try:
            self._post("/face/close", {"session_id": self.session_id},
                       timeout=self._close_timeout_s)
        except Exception as exc:  # noqa: BLE001
            logger.info("音频重同步：会话释放失败（可忽略）：%s", exc)
        logger.warning("音频时间轴不连续（mode=%s）—— 已重建人脸会话"
                       "（dwell 清零）", self.audio_mode)

    def _probe_frame_size(self, jpeg: bytes) -> None:
        """首帧解析输入尺寸（UI 要把框坐标映射到显示区）。

        复用本地那份纯 Python SOF 解析，不引 cv2（OpenCV 在服务端）。
        """
        if self._frame_size is not None:
            return
        from .g1face_provider import jpeg_size
        sz = jpeg_size(jpeg)
        if sz is not None:
            self._frame_size = sz
            logger.info("远端人脸输入帧尺寸: %dx%d", sz[0], sz[1])

    # ------------------------------------------------------------------ #

    def _to_observation(self, resp: dict[str, Any], t: int) -> FaceObservation:
        """服务响应 → ``FaceObservation``。"""
        # 流水线模式下回执晚到：身份事件要用**这张回执对应帧**的时刻
        self._cur_t = t

        valid = bool(resp.get("valid"))
        dwell_ms = int(resp.get("dwell_ms") or 0)
        #: 唤醒判据与本地**同一条**：服务端明确不返回 ``interacting``
        #: （见 ``include/sdk_stream.h`` 与 ``服务使用与更新.md`` 第 2.1 节），
        #: 由调用方按 ``dwell_ms`` 自判。阈值 2000ms = C 侧 wake_ms_high
        #: = IC 的 passerby 阈值，三处必须同值。
        interacting = valid and dwell_ms >= self.wake_dwell_ms

        # ---- robot-multi-v2：primary_track_id + faces ------------------
        # 顶层 primary_track_id 是服务端**当前主说话人**的即时值，不依赖
        # 5Hz 的 state 缓存；切人检测要用它。faces 只在顶层没给时用来退化
        # 选主（优先正在说话的），并留作诊断。
        primary_tid = resp.get("primary_track_id")
        if primary_tid in (None, "", -1):
            primary_tid = None
        else:
            primary_tid = str(primary_tid)
        faces_out = None
        faces_raw = resp.get("faces")
        if isinstance(faces_raw, list):
            faces_out = tuple(
                {
                    "track_id": None if f.get("track_id") in (None, "", -1)
                    else str(f.get("track_id")),
                    "speaking": bool(f.get("speaking")),
                }
                for f in faces_raw if isinstance(f, dict)
            )
            if primary_tid is None:
                speaking_faces = [f for f in faces_out
                                  if f["speaking"] and f["track_id"]]
                pick = (speaking_faces or
                        [f for f in faces_out if f["track_id"]] or [None])[0]
                primary_tid = pick["track_id"] if pick else None
            _fsig = (primary_tid,
                     tuple((f["track_id"], f["speaking"]) for f in faces_out))
            if _fsig != getattr(self, "_last_faces_sig", None):
                self._last_faces_sig = _fsig
                logger.debug("人脸 v2 逐脸变化: t=%.2fs primary=%s faces=%s",
                             t / 16000, primary_tid, faces_out)

        # ---- legacy state（8768 / 8773 / 本地 .so）----------------------
        # robot-multi-v2（8775）没有旧版 ``state`` 对象，但同样带
        # ``state_fresh: true``；必须从顶层 + 主脸 ``faces[]`` 合成同构的
        # state，否则 IC 收到的是空 dict（脸/身份/轨全被清成 NONE）。
        legacy_state = resp.get("state")
        if isinstance(legacy_state, dict) and legacy_state:
            cached = legacy_state
            self._last_state = cached
            fresh = bool(resp.get("state_fresh"))
        elif isinstance(faces_raw, list):
            cached = self._state_from_v2(resp, primary_tid, faces_raw)
            self._last_state = cached
            fresh = bool(resp.get("state_fresh", True))
        else:
            # 服务端没有给本帧 state：沿用最近一次缓存快照
            cached = self._last_state or {}
            fresh = bool(resp.get("state_fresh"))

        tid = cached.get("track_id")
        if primary_tid is not None:
            tid = primary_tid
        # ⚠️ 旧协议 ``state`` 只在**刷新帧**透出（≈5Hz）。本地 provider 也是
        #    这样。每帧都给会让 ``session.run_face_signals`` 以 25Hz 向下游
        #    投 ``FaceState``（它按「有就给」去重），把下游与 IC 写队列淹掉。
        #    8775 每帧都是 ``state_fresh=true``，由下游的去重/IC 侧合并兜住。
        state = dict(cached) if fresh else None
        if state is not None:
            self._maybe_emit_identity(cached)

        box = resp.get("box")
        return FaceObservation(
            t=t,
            valid=valid,
            box=tuple(float(v) for v in box) if (valid and box) else None,
            score=float(resp.get("score") or 0.0),
            speaking=bool(resp.get("speaking")),
            lip_state=resp.get("lip_state") or "SILENT",
            interacting=interacting,
            # ⚠️ dwell_ms 来自**缓存 state**（服务端顶层只有 dwell_ms，没有
            #    dwell 以外的缓存字段），可能滞后一个 ≈208ms 的心跳。可接受
            #    —— 关键是 ``interacting`` 与这里的 ``dwell_ms`` 取自**同一个数**，
            #    自洽。否则唤醒时会出现「interacting=True 但 dwell_ms=0」，
            #    看起来像「没熬够就唤醒了」（本地实现踩过这个坑）。
            #    track_id 优先用 robot-multi-v2 的 primary_track_id（见上），
            #    没有时退回缓存 state 的 track_id。
            dwell_ms=dwell_ms,
            person_id=int(cached.get("person_id") or -1),
            track_id=str(tid) if tid not in (None, "", -1) else None,
            primary_track_id=primary_tid,
            faces=faces_out,
            identity_state=cached.get("identity_state"),
            state=state,
            state_seq=int(cached.get("state_seq") or -1),
        )

    # ------------------------------------------------------------------ #
    #  身份
    # ------------------------------------------------------------------ #

    def _state_from_v2(self, resp: dict[str, Any], primary_tid: Optional[str],
                       faces_raw: list) -> dict[str, Any]:
        """robot-multi-v2 响应 → 规范 ``state`` dict（与 G1 的字段同构）。

        8775 把逐脸信息放在 ``faces[]``（``track_id`` / ``present_conf`` /
        ``bbox_area_ratio`` / ``lip_speaking_confidence`` / ``identity_*``），
        顶层只有当前主脸的标量；没有旧协议的 ``state`` 对象。下游 IC 只认
        规范 state 的键，所以在这里按主脸合成一份。
        """
        cands = [f for f in faces_raw if isinstance(f, dict)]
        face: Optional[dict[str, Any]] = None
        if primary_tid is not None:
            for f in cands:
                if str(f.get("track_id")) == primary_tid:
                    face = f
                    break
        if face is None:
            speaking = [f for f in cands if f.get("speaking")]
            with_tid = [f for f in cands
                        if f.get("track_id") not in (None, "", -1)]
            face = (speaking or with_tid or [None])[0]
        if face is None:
            face = {}

        ident = face.get("identity") if isinstance(face.get("identity"), dict) else None
        top_ident = resp.get("identity") if isinstance(resp.get("identity"), dict) else None

        def pick(*cands):
            for c in cands:
                if c is not None:
                    return c
            return None

        uid = pick(
            face.get("identity_id"),
            ident.get("uid") if ident else None,
            ident.get("identity_id") if ident else None,
            top_ident.get("uid") if top_ident else None,
            top_ident.get("identity_id") if top_ident else None,
            resp.get("identity_id"),
        ) or None
        iconf = pick(
            face.get("identity_confidence"),
            ident.get("confidence") if ident else None,
            top_ident.get("confidence") if top_ident else None,
            resp.get("confidence"),
        )
        if iconf is None:
            iconf = "NONE"
        if uid is None:
            iconf = "NONE"
        name = pick(
            face.get("display_name"),
            ident.get("name") if ident else None,
            top_ident.get("name") if top_ident else None,
            resp.get("display_name"),
        )
        if uid is None:
            name = None
        istate = pick(
            face.get("identity_state"),
            ident.get("state") if ident else None,
            top_ident.get("state") if top_ident else None,
            resp.get("identity_state"),
        )
        sim = pick(
            face.get("identity_similarity"),
            ident.get("similarity") if ident else None,
            top_ident.get("similarity") if top_ident else None,
            resp.get("similarity"),
        )
        bmi = pick(
            face.get("best_match_index"),
            top_ident.get("best_match_index") if top_ident else None,
            resp.get("best_match_index"),
        )
        src_ts = pick(
            face.get("identity_source_timestamp_us"),
            ident.get("source_timestamp_us") if ident else None,
            top_ident.get("source_timestamp_us") if top_ident else None,
        )
        ext = bool(pick(
            face.get("identity_external"),
            top_ident.get("identity_external") if top_ident else None,
            resp.get("identity_external"),
            False,
        ))

        present = pick(face.get("present_conf"),
                       "HIGH" if (face and bool(resp.get("valid"))) else None)
        if present is None:
            present = "NONE"
        lip_conf = face.get("lip_speaking_confidence")
        if not lip_conf:
            if not face:
                lip_conf = "NONE"
            elif resp.get("speaking"):
                lip_conf = ("HIGH"
                            if (resp.get("lip_state")
                                or face.get("lip_state")) == "SPEAKING"
                            else "MEDIUM")
            else:
                lip_conf = "LOW"

        tid = primary_tid
        if tid is None:
            raw_tid = face.get("track_id")
            tid = None if raw_tid in (None, "", -1) else str(raw_tid)

        bar = face.get("bbox_area_ratio")
        if bar is None:
            box = resp.get("box") or face.get("box")
            fs = self._frame_size
            if box and fs and fs[0] and fs[1]:
                x0, y0, x1, y1 = (float(v) for v in box)
                bar = max(0.0, (x1 - x0) * (y1 - y0) / (fs[0] * fs[1]))
            else:
                bar = 0.0

        dwell = resp.get("dwell_ms")
        if dwell is None:
            dwell = face.get("dwell_ms") or 0
        return {
            "timestamp_us": resp.get("timestamp_us", 0),
            "frame_index": resp.get("frame_index"),
            "face_present_confidence": present,
            "lip_speaking_confidence": lip_conf,
            "track_id": tid,
            "dwell_ms": int(dwell or 0),
            "speaking_retract_dwell_ms": None,
            "bbox_area_ratio": float(bar or 0.0),
            "identity_id": uid,
            "identity_confidence": iconf,
            "display_name": name,
            "identity_source_timestamp_us": src_ts,
            "identity_external": ext,
            "identity_similarity": sim,
            "best_match_index": bmi,
            "identity_state": istate,
            "slot": resp.get("slot"),
            "state_seq": resp.get("state_seq"),
            "greet_text": pick(face.get("greet_text"), resp.get("greet_text")),
        }

    def _maybe_emit_identity(self, cached: dict[str, Any]) -> None:
        """身份变化 → 攒一条待取事件。

        ⚠️ **服务端每帧都返回 ``identity``**（不像本地 provider 只在有 state
        刷新时才有），所以这里**必须**比对身份键去重 —— 否则每帧都会向下游
        投一条 ``FaceIdentity``（25Hz）。本地实现同样靠比对键去重，语义保持一致。
        """
        key = (cached.get("identity_id"), cached.get("identity_confidence"),
               cached.get("display_name"), cached.get("identity_state"))
        if key == self._last_ident_key:
            return
        self._last_ident_key = key

        uid = cached.get("identity_id") or None
        if not uid:
            # 身份失败 —— 服务端已保证不留错误 display_name，这里不发事件，
            # 由 ``FaceWake(end)`` 那条路径负责清空 IC 侧身份。
            self._pending_ident = None
            return
        istate = cached.get("identity_state")
        logger.info("身份识别（远端）：%s (uid=%s state=%s)",
                    cached.get("display_name") or "-", uid, istate)
        self._pending_ident = IdentityEvent(
            t=self._cur_t,
            track_id=0,
            person_id=int(cached.get("person_id") or -1),
            uid=uid,
            name=cached.get("display_name") or None,
            # 服务端不返回相似度 —— 留 0，别假装有值
            similarity=0.0,
            is_enrolled=istate in _IN_GALLERY,
            identity_state=istate,
        )

    def poll_identity(self, t: int) -> Optional[IdentityEvent]:
        """取走待发身份事件（没有则 ``None``）。"""
        ev, self._pending_ident = self._pending_ident, None
        return ev

    # ------------------------------------------------------------------ #
    #  错误
    # ------------------------------------------------------------------ #

    def _on_frame_error(self, exc: BaseException) -> None:
        self._drop_conn()
        self.frames_failed += 1
        self.failures += 1
        self.last_error = f"{type(exc).__name__}: {exc}"
        status = getattr(exc, "status", None)

        if status in (409, 422) and self.audio_mode in ("pcm8", "wav"):
            # 音频门控下这两种都是**粘住**的（服务端记住期望值，之后每帧都拒）：
            #   422 = 缺音频 / 未对齐 / 不连续 / 含未来采样；
            #   409 = `WAV/PCM8 timestamp discontinuity: got X expected Y`
            #         —— 典型是「上一块服务端处理了但响应超时丢了」，重发同一块。
            # 唯一出路是 `/face/close` 重开会话（dwell 清零），否则人脸永久失效。
            self._resync_pcm8()
            return
        if status == 409:
            # 时间戳倒退 / 会话已被关闭。**不要**去调 /face/reset ——
            # 那会把 dwell 清零，代价比丢这一帧大得多。
            self._warn_limited("远端人脸返回 409（%s）—— 丢弃本帧", exc)
            return
        if status == 503:
            # ``G1_FACE_MAX_SESSIONS`` 打满（105 上是 4）。本会话降级为无人脸，
            # 但继续重试 —— 服务端会按 TTL 回收空闲会话腾出名额。
            self._healthy = False
            self._warn_limited("远端人脸服务会话已满（%s）—— "
                               "本会话降级为无人脸，将持续重试", exc)
            return
        if status is None:
            # 连接层失败（超时 / 连不上）—— 视为服务不可用
            self._healthy = False
        self._warn_limited("远端人脸请求失败（%s）—— 已丢弃本帧", exc)

    def _warn_limited(self, fmt: str, *args: Any) -> None:
        """首次 + 每 100 次 warning，其余 debug。

        沿用 ``interaction/client.py`` 的写法：**持续失败必须看得见，但不能刷屏**。
        早先这类失败被打成 debug，于是「参数/环境不对」导致的持续失败
        完全不可见，排查了很久。
        """
        n = self.failures
        if n <= 1 or n % 100 == 0:
            logger.warning(fmt + ("（第 %d 次）" % n if n > 1 else ""), *args)
        else:
            logger.debug(fmt, *args)

    # ------------------------------------------------------------------ #

    def close(self) -> None:
        """释放服务端会话（尽力而为），再丢掉连接。

        服务端还有 300s 空闲 TTL 兜底，所以这里失败**只记日志** ——
        会话收尾不该因为一个人脸服务调用而卡住或报错。
        """
        # 先丢流水线：在途请求不再等回执，连接也不会被复用
        self._pipe_reset()
        self._results.clear()
        try:
            self._post("/face/close", {"session_id": self.session_id},
                       timeout=self._close_timeout_s)
        except Exception as exc:  # noqa: BLE001
            logger.info("远端人脸会话释放失败（可忽略，服务端有 TTL 兜底）：%s", exc)
        self._drop_conn()
        if self.wav_blocks:
            dur = max(1e-6, time.monotonic() - self._opened_at)
            logger.info("远端人脸已关闭: 帧 sent=%d failed=%d（WAV %d 帧，"
                        "丢弃 %d 帧，实际 %.1f 帧/s）",
                        self.frames_sent, self.frames_failed,
                        self.wav_blocks, self.wav_frames_dropped,
                        self.wav_blocks / dur)
        else:
            logger.info("远端人脸已关闭: 帧 sent=%d failed=%d",
                        self.frames_sent, self.frames_failed)
