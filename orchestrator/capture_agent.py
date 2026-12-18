"""设备本机 8 通道采集代理。

只做两件事：直连本机 AlsaServer 把 8ch/16k/s16le 交错字节原样写盘，录音结束后
转成 FLAC 并上传服务器。不接入编排会话、ASR、TTS 或 Agent。

本机浏览器上的 ``static/audio-capture.html`` 通过 WebSocket（默认 8112 端口）
控制它：开始/停止/查询状态/重试上传。
"""
from __future__ import annotations

import asyncio
import array
import json
import logging
import math
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

import websockets
from websockets.exceptions import ConnectionClosed
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
import uvicorn

logger = logging.getLogger("capture_agent")

ALSA_HEADER = 24
CHANNELS = 8
SAMPLE_RATE = 16000
BYTES_PER_FRAME = CHANNELS * 2
FRAMES_PER_SEC = SAMPLE_RATE
MAX_WAIT_FIRST_FRAME_S = 10.0
MAX_SILENCE_S = 5.0


class CaptureError(RuntimeError):
    pass


def parse_alsa_frame(buf: bytes) -> Optional[dict]:
    """24 字节小端帧头 -> {channels, sampleRate, seq, payload}。"""
    if not buf or len(buf) < ALSA_HEADER:
        return None
    if buf[0] != 0x41 or buf[1] != 0x53:
        return None
    header_len = buf[3]
    if header_len < ALSA_HEADER or header_len > len(buf):
        return None
    channels = struct.unpack_from("<H", buf, 4)[0]
    sample_rate = struct.unpack_from("<I", buf, 8)[0]
    seq = struct.unpack_from("<I", buf, 12)[0]
    return {
        "channels": channels,
        "sampleRate": sample_rate,
        "seq": seq,
        "payload": buf[header_len:],
    }


class SeqTracker:
    """检查 AlsaServer 帧序号连续性。缺口不修补，只记录并标记无效。"""

    def __init__(self) -> None:
        self.last = None
        self.gaps = 0
        self.discontinuities = 0
        self.first_gap_sample = None

    def observe(self, seq: int, sample_pos: int) -> None:
        seq = seq & 0xFFFFFFFF
        if self.last is None:
            self.last = seq
            return
        diff = (seq - self.last) & 0xFFFFFFFF
        if diff == 1:
            self.last = seq
            return
        if self.first_gap_sample is None:
            self.first_gap_sample = sample_pos
        self.discontinuities += 1
        if 1 < diff < 0x80000000:
            self.gaps += diff - 1
        self.last = seq


def sanitize_label(label: str) -> str:
    raw = str(label or "").replace("\\", "/")
    base = raw.rsplit("/", 1)[-1]
    stem = os.path.splitext(base)[0]
    stem = re.sub(r"[^\w.\-]+", "_", stem, flags=re.UNICODE).strip("._-")
    return (stem[:80] or "recording")


def measure_levels(payload: bytes) -> tuple:
    """返回 mic(ch2-5) 与回采(ch6-7) 的 dBFS。"""
    if not payload:
        return -120.0, -120.0
    vals = array.array("h")
    vals.frombytes(payload)
    if sys.byteorder != "little":
        vals.byteswap()
    n = len(vals) // CHANNELS
    if n <= 0:
        return -120.0, -120.0
    mic_sq = 0
    ref_sq = 0
    # 每 8 个 int16 是一个采样时刻的 8 声道
    for i in range(0, n * CHANNELS, CHANNELS):
        mic_sq += (vals[i + 2] * vals[i + 2] + vals[i + 3] * vals[i + 3]
                   + vals[i + 4] * vals[i + 4] + vals[i + 5] * vals[i + 5])
        ref_sq += vals[i + 6] * vals[i + 6] + vals[i + 7] * vals[i + 7]

    def to_db(sum_sq: int, count: int) -> float:
        if count <= 0:
            return -120.0
        rms = math.sqrt(sum_sq / float(count))
        if rms <= 0:
            return -120.0
        return max(-120.0, min(0.0, 20.0 * math.log10(rms / 32768.0)))

    return to_db(mic_sq, n * 4), to_db(ref_sq, n * 2)


class AgentConfig:
    def __init__(self, host: str, port: int, alsa_url: str, server_url: str,
                 work_dir: Path) -> None:
        self.host = host
        self.port = port
        self.alsa_url = alsa_url
        self.server_url = server_url.rstrip("/")
        self.work_dir = work_dir

    @classmethod
    def from_env(cls) -> "AgentConfig":
        return cls(
            host=os.environ.get("CAPTURE_AGENT_HOST", "127.0.0.1"),
            port=int(os.environ.get("CAPTURE_AGENT_PORT", "8112")),
            alsa_url=os.environ.get("CAPTURE_ALSA_URL",
                                    "ws://127.0.0.1:38888"),
            server_url=os.environ.get("CAPTURE_SERVER_URL", ""),
            work_dir=Path(os.environ.get(
                "CAPTURE_AGENT_WORK_DIR",
                str(Path.home() / ".orch_capture_agent"))).expanduser(),
        )


class CaptureSession:
    def __init__(self, sid: str, label: str, pcm_path: Path) -> None:
        self.sid = sid
        self.label = label
        self.stem = sanitize_label(label)
        self.started_at = time.time()
        self.pcm_path = pcm_path
        self.stop_event = asyncio.Event()
        self.stop_requested = False
        self.samples = 0
        self.started_writing = False
        self.seq = SeqTracker()
        self.mic_db = -120.0
        self.ref_db = -120.0
        self.invalid_reasons = []


class Recorder:
    def __init__(self, cfg: AgentConfig) -> None:
        self.cfg = cfg
        self.cfg.work_dir.mkdir(parents=True, exist_ok=True)
        self.state = "idle"
        self.current: Optional[CaptureSession] = None
        self.last_result = None
        self.error = None
        self._task: Optional[asyncio.Task] = None
        self._retry_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    def _busy(self) -> bool:
        return bool((self._task and not self._task.done())
                    or (self._retry_task and not self._retry_task.done()))

    def status(self) -> dict:
        sess = self.current
        out = {
            "type": "status",
            "state": self.state,
            "session_id": sess.sid if sess else None,
            "label": sess.label if sess else None,
            "samples": sess.samples if sess else 0,
            "seconds": round(sess.samples / FRAMES_PER_SEC, 3) if sess else 0.0,
            "gaps": sess.seq.gaps if sess else 0,
            "discontinuities": sess.seq.discontinuities if sess else 0,
            "first_gap_sample": sess.seq.first_gap_sample if sess else None,
            "mic_db": round(sess.mic_db, 1) if sess else -120.0,
            "ref_db": round(sess.ref_db, 1) if sess else -120.0,
            "error": self.error,
            "result": self.last_result,
        }
        return out

    async def start(self, label: str):
        async with self._lock:
            if self._busy():
                return False, "已有一个录音任务在进行"
            sid = f"{int(time.time() * 1000)}-{secrets.token_hex(3)}"
            pcm_path = self.cfg.work_dir / f"{sid}.pcm"
            sess = CaptureSession(sid, str(label or ""), pcm_path)
            self.current = sess
            self.last_result = None
            self.error = None
            self.state = "connecting"
            self._task = asyncio.create_task(self._run(sess))
            logger.info("[%s] 开始采集，标签=%r", sid, sess.label)
            return True, sess

    async def stop(self):
        async with self._lock:
            sess = self.current
            if sess is None or not (self._task and not self._task.done()):
                return True, None
            if self.state in ("connecting", "recording"):
                sess.stop_requested = True
                sess.stop_event.set()
                self.state = "stopping"
                logger.info("[%s] 请求停止采集", sess.sid)
            return True, None

    async def retry_upload(self):
        async with self._lock:
            if self._busy():
                return False, "正在录音或上传中"
            res = self.last_result
            if not res or not res.get("local_path"):
                return False, "没有可重试上传的本地文件"
            path = Path(res["local_path"])
            if not path.is_file():
                return False, "本地文件不存在：%s" % path
            self._retry_task = asyncio.create_task(
                self._retry_task_impl(res, path))
            return True, None

    async def _retry_task_impl(self, res: dict, path: Path) -> None:
        self.state = "uploading"
        try:
            up = await self._upload(path, path.name)
            res["upload_ok"] = True
            res["upload_error"] = None
            res["server_path"] = up.get("path")
            res["name"] = up.get("name") or res.get("name") or path.name
            res["local_path"] = None
            try:
                path.unlink()
            except OSError:
                pass
            self.last_result = res
            self.state = "done"
            logger.info("[%s] 重试上传成功：%s", res.get("session_id"),
                        res.get("server_path"))
        except Exception as exc:  # noqa: BLE001
            res["upload_ok"] = False
            res["upload_error"] = str(exc)
            self.last_result = res
            self.state = "done"
            logger.warning("[%s] 重试上传失败：%s", res.get("session_id"), exc)

    async def _run(self, sess: CaptureSession) -> None:
        capture_error = None
        try:
            await self._capture(sess)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            capture_error = str(exc) or exc.__class__.__name__
            sess.invalid_reasons.append(capture_error)
            logger.warning("[%s] 采集失败/中断：%s", sess.sid, capture_error)

        if sess.samples <= 0:
            try:
                sess.pcm_path.unlink()
            except OSError:
                pass
            self.error = capture_error or "未收到任何音频帧"
            self.state = "error"
            self.last_result = {
                "session_id": sess.sid,
                "label": sess.label,
                "ok": False,
                "valid": False,
                "name": None,
                "server_path": None,
                "local_path": None,
                "upload_ok": False,
                "upload_error": None,
                "samples": 0,
                "seconds": 0.0,
                "gaps": sess.seq.gaps,
                "discontinuities": sess.seq.discontinuities,
                "first_gap_sample": sess.seq.first_gap_sample,
                "first_gap_seconds": None,
                "error": self.error,
            }
            return

        valid = (not sess.invalid_reasons
                 and sess.seq.gaps == 0
                 and sess.seq.discontinuities == 0)
        if sess.seq.gaps or sess.seq.discontinuities:
            sess.invalid_reasons.append(
                "seq 缺口 %d 帧，不连续 %d 次"
                % (sess.seq.gaps, sess.seq.discontinuities))

        self.state = "converting"
        loop = asyncio.get_event_loop()
        try:
            flac_path = await loop.run_in_executor(
                None, self._convert_and_name, sess, valid)
        except Exception as exc:  # noqa: BLE001
            self.error = "转 FLAC 失败：%s" % exc
            self.state = "error"
            self.last_result = {
                "session_id": sess.sid,
                "label": sess.label,
                "ok": False,
                "valid": False,
                "name": None,
                "server_path": None,
                "local_path": str(sess.pcm_path),
                "upload_ok": False,
                "upload_error": None,
                "samples": sess.samples,
                "seconds": round(sess.samples / FRAMES_PER_SEC, 3),
                "gaps": sess.seq.gaps,
                "discontinuities": sess.seq.discontinuities,
                "first_gap_sample": sess.seq.first_gap_sample,
                "first_gap_seconds": None,
                "error": self.error,
            }
            return

        try:
            sess.pcm_path.unlink()
        except OSError:
            pass

        self.state = "uploading"
        upload_ok = False
        upload_error = None
        server_path = None
        server_name = flac_path.name
        try:
            up = await self._upload(flac_path, flac_path.name)
            upload_ok = True
            server_path = up.get("path")
            server_name = up.get("name") or flac_path.name
            try:
                flac_path.unlink()
            except OSError:
                pass
            logger.info("[%s] 上传成功：%s", sess.sid, server_path)
        except Exception as exc:  # noqa: BLE001
            upload_error = str(exc)
            logger.warning("[%s] 上传失败（本地保留 %s）：%s",
                           sess.sid, flac_path, exc)

        result = {
            "session_id": sess.sid,
            "label": sess.label,
            "ok": True,
            "valid": valid,
            "name": server_name,
            "server_path": server_path,
            "local_path": None if upload_ok else str(flac_path),
            "upload_ok": upload_ok,
            "upload_error": upload_error,
            "samples": sess.samples,
            "seconds": round(sess.samples / FRAMES_PER_SEC, 3),
            "gaps": sess.seq.gaps,
            "discontinuities": sess.seq.discontinuities,
            "first_gap_sample": sess.seq.first_gap_sample,
            "first_gap_seconds": (round(sess.seq.first_gap_sample / FRAMES_PER_SEC, 3)
                                  if sess.seq.first_gap_sample is not None else None),
            "error": capture_error,
            "invalid_reasons": list(sess.invalid_reasons),
        }
        self.last_result = result
        self.error = None
        self.state = "done"
        logger.info("[%s] 完成：valid=%s samples=%d gaps=%d upload=%s",
                    sess.sid, valid, sess.samples, sess.seq.gaps, upload_ok)

    async def _capture(self, sess: CaptureSession) -> None:
        ws = None
        fh = None
        try:
            try:
                ws = await asyncio.wait_for(
                    websockets.connect(self.cfg.alsa_url, max_size=None),
                    timeout=5.0)
            except asyncio.TimeoutError:
                raise CaptureError("连接 AlsaServer 超时：%s" % self.cfg.alsa_url)
            except Exception as exc:  # noqa: BLE001
                raise CaptureError("连接 AlsaServer 失败：%s" % exc)

            if sess.stop_event.is_set():
                return
            await ws.send(json.dumps({
                "id": int(time.time() * 1000),
                "cmd": "start",
                "params": {
                    "channels": CHANNELS,
                    "sampleRate": SAMPLE_RATE,
                    "periodSize": 1024,
                    "periodCount": 8,
                    "format": 0,
                    "autoStopWhenAllClientsLeave": True,
                },
            }))
            fh = open(str(sess.pcm_path), "wb")
            loop = asyncio.get_event_loop()
            t0 = loop.time()
            last_frame = t0
            last_flush = t0
            while not sess.stop_event.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.2)
                except asyncio.TimeoutError:
                    now = loop.time()
                    if sess.samples <= 0 and now - t0 > MAX_WAIT_FIRST_FRAME_S:
                        raise CaptureError("等待 AlsaServer 音频帧超时")
                    if sess.samples > 0 and now - last_frame > MAX_SILENCE_S:
                        raise CaptureError("AlsaServer 超过 %.0f 秒无音频帧"
                                           % MAX_SILENCE_S)
                    continue
                except ConnectionClosed as exc:
                    raise CaptureError("AlsaServer 连接断开：%s" % exc)
                except Exception as exc:  # noqa: BLE001
                    raise CaptureError("读取 AlsaServer 失败：%s" % exc)

                if isinstance(raw, str):
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        if msg.get("type") == "error":
                            raise CaptureError("AlsaServer 错误：%s"
                                               % msg.get("message", msg))
                        if (msg.get("type") == "response"
                                and msg.get("cmd") == "start"):
                            code = msg.get("code")
                            if code not in (0, 1005, None):
                                raise CaptureError(
                                    "AlsaServer 拒绝启动：code=%s %s"
                                    % (code, msg.get("message", "")))
                    continue

                frame = parse_alsa_frame(raw)
                if frame is None:
                    raise CaptureError("AlsaServer 帧头解析失败")
                if frame["channels"] != CHANNELS or frame["sampleRate"] != SAMPLE_RATE:
                    raise CaptureError(
                        "AlsaServer 格式不符：%sch/%sHz，需要 8ch/16000Hz"
                        % (frame["channels"], frame["sampleRate"]))
                payload = frame["payload"]
                if not payload:
                    continue
                if len(payload) % BYTES_PER_FRAME:
                    raise CaptureError(
                        "AlsaServer 负载长度 %d 不是 16 字节整数倍"
                        % len(payload))

                sess.seq.observe(frame["seq"], sess.samples)
                try:
                    fh.write(payload)
                except OSError as exc:
                    raise CaptureError("写盘失败：%s" % exc)
                sess.samples += len(payload) // BYTES_PER_FRAME
                sess.mic_db, sess.ref_db = measure_levels(payload)
                now = loop.time()
                last_frame = now
                if now - last_flush > 1.0:
                    try:
                        fh.flush()
                    except OSError as exc:
                        raise CaptureError("写盘失败：%s" % exc)
                    last_flush = now
                if not sess.started_writing:
                    try:
                        fh.flush()
                    except OSError as exc:
                        raise CaptureError("写盘失败：%s" % exc)
                    sess.started_writing = True
                    self.state = "recording"
                    logger.info("[%s] 开始写入音频（首帧 %d 采样）",
                                sess.sid, sess.samples)
        finally:
            if fh is not None:
                try:
                    fh.flush()
                    fh.close()
                except OSError:
                    pass
            if ws is not None:
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001
                    pass

    def _convert_and_name(self, sess: CaptureSession, valid: bool) -> Path:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise CaptureError("未找到 ffmpeg")
        base = "%s_%s" % (
            time.strftime("%Y%m%d-%H%M%S", time.localtime(sess.started_at)),
            sess.stem)
        if not valid:
            base += ".INVALID"
        final = self.cfg.work_dir / (base + ".flac")
        n = 2
        while final.exists():
            final = self.cfg.work_dir / ("%s-%d.flac" % (base, n))
            n += 1
        tmp = self.cfg.work_dir / (sess.sid + ".tmp.flac")
        cmd = [ffmpeg, "-y", "-loglevel", "error",
               "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
               "-i", str(sess.pcm_path), "-c:a", "flac", str(tmp)]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=900)
        except Exception as exc:  # noqa: BLE001
            try:
                tmp.unlink()
            except OSError:
                pass
            raise CaptureError(str(exc))
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            try:
                tmp.unlink()
            except OSError:
                pass
            err = (proc.stderr or b"")[-400:].decode("utf-8", "replace")
            raise CaptureError("ffmpeg 退出码 %d：%s" % (proc.returncode, err))
        os.replace(str(tmp), str(final))
        logger.info("[%s] FLAC 已生成：%s（%d 采样）",
                    sess.sid, final, sess.samples)
        return final

    async def _upload(self, path: Path, name: str) -> dict:
        if not self.cfg.server_url:
            raise CaptureError("未配置服务器地址 CAPTURE_SERVER_URL")
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, _upload_sync, self.cfg.server_url, path, name)


def _upload_sync(server_url: str, path: Path, name: str) -> dict:
    url = "%s/api/recordings/upload?name=%s" % (server_url, quote(name))
    size = path.stat().st_size
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(size),
    }
    with open(str(path), "rb") as fh:
        req = Request(url, data=fh, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=120) as resp:
                body = resp.read().decode("utf-8", "replace")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise CaptureError("HTTP %s：%s" % (exc.code, detail))
        except URLError as exc:
            raise CaptureError("无法连接服务器：%s" % exc.reason)
    try:
        data = json.loads(body)
    except ValueError:
        raise CaptureError("服务器返回非 JSON：%s" % body[:200])
    if not data.get("ok"):
        raise CaptureError(data.get("error") or body[:200])
    return data


# ---------------------------------------------------------------------------
# 控制 WebSocket 服务（给设备本机页面用）
# ---------------------------------------------------------------------------

CFG = AgentConfig.from_env()
RECORDER = Recorder(CFG)
APP = FastAPI(title="Capture Agent")


@APP.get("/healthz")
async def healthz():
    return {"ok": True, "state": RECORDER.state,
            "alsa_url": CFG.alsa_url, "server_url": CFG.server_url}


@APP.websocket("/ws")
async def control_ws(ws: WebSocket):
    await ws.accept()
    out_q: asyncio.Queue = asyncio.Queue()

    async def sender():
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(out_q.get(), timeout=0.2)
                    await ws.send_json(msg)
                except asyncio.TimeoutError:
                    await ws.send_json(RECORDER.status())
        except (WebSocketDisconnect, asyncio.CancelledError):
            return
        except Exception:  # noqa: BLE001
            return

    async def receiver():
        try:
            while True:
                msg = await ws.receive_json()
                if not isinstance(msg, dict):
                    continue
                typ = msg.get("type")
                if typ == "start":
                    ok, payload = await RECORDER.start(msg.get("label") or "")
                    if ok:
                        await out_q.put({
                            "type": "accepted",
                            "session_id": payload.sid,
                            "label": payload.label,
                        })
                    else:
                        await out_q.put({"type": "error", "message": payload})
                elif typ == "stop":
                    ok, err = await RECORDER.stop()
                    if not ok:
                        await out_q.put({"type": "error", "message": err})
                elif typ == "status":
                    await out_q.put(RECORDER.status())
                elif typ == "retry_upload":
                    ok, err = await RECORDER.retry_upload()
                    if not ok:
                        await out_q.put({"type": "error", "message": err})
                else:
                    await out_q.put({"type": "error",
                                     "message": "未知命令：%r" % typ})
        except WebSocketDisconnect:
            return
        except Exception:  # noqa: BLE001
            return

    t1 = asyncio.create_task(sender())
    t2 = asyncio.create_task(receiver())
    done, pending = await asyncio.wait(
        {t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
    for t in done:
        try:
            t.result()
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger.info("capture_agent 启动：%s:%d  AlsaServer=%s  服务器=%s  工作目录=%s",
                CFG.host, CFG.port, CFG.alsa_url,
                CFG.server_url or "(未配置)", CFG.work_dir)
    uvicorn.run(APP, host=CFG.host, port=CFG.port, log_level="info")


if __name__ == "__main__":
    main()
