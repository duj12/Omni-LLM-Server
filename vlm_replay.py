#!/usr/bin/env python3
"""VLM 调试回放客户端（基于 `orchestrator_replay.py`）。

在实时回放的基础上请求服务端下发 `vlm_debug` 消息（仅当客户端在
`session.start` 带 `vlm_debug=true` 时服务端才发）：

  · `vlm.state` —— state head 生效后的 E2（八键快照）
  · `vlm.desc`  —— 被接受的 Omni 描述原文
  · `vlm.frame` —— 实际送 VLM 的帧副本（画框后、resize 前）

画面下方扩展一条黑色信息栏：**左下**显示 vlm-jev 字段（多行），**右下**
显示 Omni 描述（右对齐、限宽折行）。两种播放模式：

  1. `--mode face`：按人脸服务 fps 播放原视频，复用
     `orchestrator_replay.py` 同款人脸框叠加与 `latest_face` hold；
  2. `--mode vlm`（缺省）：会话期间只采集 `vlm.frame/state/desc`（帧载荷
     落临时目录），会话结束后按服务端 `frame_id` / `source_frame_ids` /
     `source_frame_id` 配对、hold-forward 叠加，离线渲染对齐 mp4
     （描述/状态绝不早于其源帧出现；见 `vlm_aligned.py`）。

两种模式下，窗口显示与 `--save-video` 保存的 mp4 都包含底部信息栏；
人脸框仍画在视频区域内。上行发送节奏与 `orchestrator_replay.py` 一致
（仍需音频/视频输入驱动服务端产出结果）。

    python vlm_replay.py --video xx.mkv --save-video out.mp4 --mode face
    python vlm_replay.py --video xx.mkv --save-video out.mp4 --mode vlm \
        --vlm-frame-kind state
    python vlm_replay.py videos_dir/ --save-video out_dir/ --no-show --mute
        # 位置参数给目录 = 批量：回放目录下全部视频（仅顶层），逐个存成
        # out_dir/<同名>.mp4；不传 --save-video 则默认存 vlm_out/ 目录。
        # 什么都不传 = 默认批量回放 test_data/video/ 下全部视频
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Dict, Optional, Tuple

import numpy as np

import orchestrator_replay as rep

from vlm_aligned import AlignedVlmRenderer, build_ffmpeg_cmd

#: 默认编排服务地址（与 `orchestrator_replay.py` 保持一致，即内部测试服务）。
DEFAULT_HOST = rep.DEFAULT_HOST
#: 没给任何输入时的默认批量回放目录（仓库相对路径，`resolve_asset` 兜底
#: 解析；即 `rep.DEFAULT_VIDEO` 所在目录，目录下全部视频逐个回放）。
DEFAULT_VIDEO_DIR = "test_data/video/robot-M11.mp4"
#: `--save-video` 的缺省输出（固定文件名，跑一次覆盖一次；要留哪一次的
#: 结果就显式给路径）。传空串（``--save-video ""``）关闭录像。
DEFAULT_SAVE_VIDEO = "vlm_out.mp4"
#: 位置参数分流与目录批量扫描共用的视频扩展名。
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".ts")
#: 目录批量模式没显式传 `--save-video` 时的缺省输出目录
#: （由 `DEFAULT_SAVE_VIDEO` 去后缀导出，即 `vlm_out/`）。
BATCH_SAVE_DIR = os.path.splitext(DEFAULT_SAVE_VIDEO)[0]
#: 缺省播放模式：face = 按人脸服务 fps 播放原视频并叠框
DEFAULT_MODE = "vlm"  # "face" or "vlm"
#: `--mode vlm` 的播放/录像帧率（jev fps = 2）
VLM_FPS = 2.0
#: 超过这么久还没收到 `vlm.frame` 就明确告警（不静默）
VLM_FRAME_WARN_S = 2.0


# ====================================================================== #
#  客户端：拦截 vlm.state / vlm.desc / vlm.frame
# ====================================================================== #

class VlmReplayClient(rep.OrchestratorReplayClient):
    """在 replay 客户端上强制 `vlm_debug=True` 并保留最新 VLM 调试值。"""

    def __init__(self, url: str, clock: rep.VirtualClock, **kwargs) -> None:
        kwargs["vlm_debug"] = True
        super().__init__(url, clock, **kwargs)
        self.vlm_state: Optional[dict] = None
        self.vlm_state_at = 0.0
        self.vlm_desc: Optional[dict] = None
        self.vlm_desc_at = 0.0
        self.vlm_frames: Dict[str, bytes] = {}
        self.vlm_frame_meta: Dict[str, Tuple[int, int]] = {}
        self.vlm_frame_seq = 0
        self.vlm_frame_count = 0
        self.vlm_frame_at: Optional[float] = None
        #: 对齐回放全量记录（帧载荷落临时目录，内存只留索引）
        self.frame_log: list = []   # (frame_id, t_ms, kind, path)
        self.state_log: list = []
        self.desc_log: list = []
        self._frame_dir: Optional[str] = None
        self._frame_file_seq = 0

    def _store_frame_file(self, jpeg: bytes) -> Optional[str]:
        if self._frame_dir is None:
            self._frame_dir = tempfile.mkdtemp(prefix="vlm_replay_frames_")
        self._frame_file_seq += 1
        path = os.path.join(self._frame_dir,
                            f"f{self._frame_file_seq:06d}.jpg")
        try:
            with open(path, "wb") as fh:
                fh.write(jpeg)
        except OSError:
            return None
        return path

    def cleanup_frames(self) -> None:
        d, self._frame_dir = self._frame_dir, None
        if d:
            shutil.rmtree(d, ignore_errors=True)

    async def _handle(self, m: dict) -> None:
        t = m.get("type")
        if t == "vlm.state":
            self.vlm_state = m
            self.vlm_state_at = time.monotonic()
            self.state_log.append(m)
            return
        if t == "vlm.desc":
            self.vlm_desc = m
            self.vlm_desc_at = time.monotonic()
            self.desc_log.append(m)
            return
        if t == "vlm.frame":
            kind = str(m.get("kind") or "state")
            b64 = m.get("jpeg_base64") or ""
            try:
                jpeg = base64.b64decode(b64) if b64 else b""
            except Exception:  # noqa: BLE001
                return
            if not jpeg:
                return
            fid = None
            raw_fid = m.get("frame_id")
            if raw_fid is not None:
                try:
                    fid = int(raw_fid)
                except (TypeError, ValueError):
                    fid = None
            t_ms = int(m.get("t_ms") or 0)
            path = self._store_frame_file(jpeg)
            if path is not None:
                self.frame_log.append((fid, t_ms, kind, path))
            self.vlm_frame_seq += 1
            self.vlm_frame_count += 1
            self.vlm_frame_at = time.monotonic()
            self.vlm_frames[kind] = jpeg
            self.vlm_frame_meta[kind] = (self.vlm_frame_seq, t_ms)
            return
        await super()._handle(m)

    def latest_vlm_frame(self, kind: str = "state"
                         ) -> Optional[Tuple[int, int, bytes]]:
        """返回 `(seq, t_ms, jpeg)`；没有该 kind 的帧返回 None。"""
        jpeg = self.vlm_frames.get(kind)
        if jpeg is None:
            return None
        seq, t_ms = self.vlm_frame_meta.get(kind, (0, 0))
        return seq, t_ms, jpeg


# ====================================================================== #
#  底部信息栏
# ====================================================================== #

#: compose 未显式传消息时的哨兵：回退读 client 最新值（face 模式 / 实时路径）
_FROM_CLIENT = object()


class VlmInfoBar:
    """把 vlm-jev 字段（左下）与 Omni 描述（右下）画到扩展出的黑色底栏。"""

    key_order = ("ATTENTION", "ACTION", "EMOTION", "FEATURE",
                 "BEHAVIOR", "RELATION", "ENV", "POSITION")

    def __init__(self, overlay: "rep.FaceOverlay", client_getter, scale: float = 1.0,
                 state_overlay: Optional["rep.FaceOverlay"] = None):
        self.overlay = overlay
        #: 左下 JEV state 用小号字体（缺省复用 overlay 同款字号）
        self.state_overlay = state_overlay or overlay
        self.client_getter = client_getter
        self.scale = scale
        px = max(10, int(round(16 * scale)))
        self.lh = max(14, int(round(px * 1.35)))
        self.pad = max(6, int(round(8 * scale)))
        self.max_lines = 12
        self.bar_h = int(self.lh * self.max_lines + self.pad * 2)

    def bar_height(self) -> int:
        return self.bar_h

    def _client(self):
        c = self.client_getter
        return c() if callable(c) else c

    def _line_w(self, s: str) -> int:
        ovl = self.overlay
        if not ovl.ascii_only and ovl.font is not None:
            try:
                return ovl._font_w(s)
            except Exception:  # noqa: BLE001
                pass
        return int(len(s) * max(8, ovl.px * 0.6))

    def _char_w(self, ch: str) -> float:
        ovl = self.overlay
        return ovl.px * (1.05 if ord(ch) > 0x2E80 else 0.58)

    def _wrap(self, text: str, max_w: int) -> list:
        lines = []
        for para in str(text).splitlines() or [""]:
            cur, cur_w = "", 0.0
            for ch in para:
                w = self._char_w(ch)
                if cur and cur_w + w > max_w:
                    lines.append(cur)
                    cur, cur_w = ch, w
                else:
                    cur += ch
                    cur_w += w
            lines.append(cur)
        return lines

    def _safe(self, s: str) -> str:
        if self.overlay.ascii_only:
            return s.encode("ascii", "replace").decode("ascii")
        return s

    @staticmethod
    def _jev_lines(msg: Optional[dict],
                   empty: str = "JEV: (等待 vlm.state)") -> list:
        if not msg:
            return [empty]
        state = msg.get("state")
        strings: Dict[str, str] = {}
        if isinstance(state, dict) and state:
            try:
                from orchestrator.omni.state_schema import to_vision_strings
                strings = to_vision_strings(state, with_conf=True)
            except Exception:  # noqa: BLE001
                strings = {}
            if not strings:
                try:
                    strings = {
                        k: json.dumps(v, ensure_ascii=False) for k, v in state.items()
                    }
                except Exception:  # noqa: BLE001
                    strings = {}
        if not strings:
            return ["JEV: (无内容)"]
        ordered = [k for k in VlmInfoBar.key_order if k in strings]
        ordered += [k for k in strings if k not in VlmInfoBar.key_order]
        return [f"{k}: {strings[k]}" for k in ordered]

    @staticmethod
    def _desc_lines(msg: Optional[dict],
                    empty: str = "DESC: (等待 vlm.desc)") -> list:
        if not msg:
            return [empty]
        text = str(msg.get("text") or "").strip()
        if not text:
            return ["DESC: (无内容)"]
        return text.splitlines()

    def compose(self, frame: np.ndarray,
                state_msg=_FROM_CLIENT, desc_msg=_FROM_CLIENT,
                jev_empty: str = "JEV: (等待 vlm.state)",
                desc_empty: str = "DESC: (等待 vlm.desc)",
                fps_label: str = "", kind_label: str = "") -> np.ndarray:
        thr, w = frame.shape[:2]
        bar_h = self.bar_h
        out = np.zeros((thr + bar_h, w, 3), dtype=np.uint8)
        out[:thr] = frame
        cv2 = rep.cv2
        if cv2 is None or not self.overlay.ok:
            return out
        pad, lh = self.pad, self.lh
        # 左（JEV state）加宽到 64%，右（Omni 描述）相应缩到 32%，
        # 避免 ATTENTION/BEHAVIOR 这种长字段被折成半截。
        left_w = max(40, int(w * 0.64) - pad)
        right_w = max(40, int(w * 0.32) - pad)
        if state_msg is _FROM_CLIENT or desc_msg is _FROM_CLIENT:
            client = self._client()
            if state_msg is _FROM_CLIENT:
                state_msg = (getattr(client, "vlm_state", None)
                             if client is not None else None)
            if desc_msg is _FROM_CLIENT:
                desc_msg = (getattr(client, "vlm_desc", None)
                            if client is not None else None)

        lines = []
        for raw in self._jev_lines(state_msg, jev_empty):
            lines.extend(self._wrap(raw, left_w))
        for i, line in enumerate(lines[:self.max_lines]):
            y = thr + pad + (i + 1) * lh - int(lh * 0.2)
            self.state_overlay._text(out, self._safe(line), (pad, y),
                                     rep.FaceOverlay._BGR_TXT_IDLE)

        dlines = []
        for raw in self._desc_lines(desc_msg, desc_empty):
            dlines.extend(self._wrap(raw, right_w))
        dlines = dlines[:self.max_lines]
        for i, line in enumerate(dlines):
            safe = self._safe(line)
            x = max(pad, w - pad - self._line_w(safe))
            y = thr + pad + (i + 1) * lh - int(lh * 0.2)
            self.overlay._text(out, safe, (x, y),
                               rep.FaceOverlay._BGR_TXT_WAKE)
        # 右上角两行角标：第一行渲染 fps，第二行帧归属（state/omni/shared）
        for k, label in enumerate((fps_label, kind_label)):
            if not label:
                continue
            safe = self._safe(label)
            x = max(pad, w - pad - self._line_w(safe))
            self.overlay._text(out, safe, (x, pad + (k + 1) * lh),
                               rep.FaceOverlay._BGR_TXT_WAKE)
        return out


# ====================================================================== #
#  mode=face：原视频按 face fps 播放 + 服务端/本地画框（同 replay）
# ====================================================================== #

class VlmFaceWindow(rep.FaceWindow):
    """`FaceWindow` + 底部信息栏（画布高度向下扩展，写 mp4/窗口一致）。"""

    def __init__(self, *args, info_bar: Optional[VlmInfoBar] = None,
                 **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.info_bar = info_bar
        self.bar_h = info_bar.bar_height() if info_bar is not None else 0

    def _open_reader(self):
        r = super()._open_reader()
        if self.bar_h:
            # reader 仍按原视频尺寸读帧；编码器/显示尺寸向下扩展信息栏
            self.size = (r["w"], r["h"] + self.bar_h)
        return r

    def _decorate_frame(self, frame):
        if self.info_bar is None:
            return frame
        return self.info_bar.compose(frame)


# ====================================================================== #
#  mode=vlm：按 VLM fps 播放服务端回传的 vlm.frame（画框后、resize 前）
# ====================================================================== #

class VlmFrameWindow:
    """服务端 `vlm.frame` 实时最新帧窗口（收到新帧才出帧/写文件）。"""

    def __init__(self, client: VlmReplayClient, out_path: str, *,
                 kind: str = "state", fps: float = VLM_FPS,
                 show: bool = True, info_bar: Optional[VlmInfoBar] = None,
                 crf: int = 20, preset: str = "veryfast",
                 mux_audio: bool = True, video_path: str = "",
                 play_speed: float = 1.0, disp_scale: float = 0.0,
                 speaker: Optional["rep.Speaker"] = None) -> None:
        self.client = client
        self.out_path = out_path
        self.kind = kind
        self.fps = max(1.0, float(fps))
        self.show = bool(show)
        self.info_bar = info_bar
        self.crf = crf
        self.preset = preset
        self.mux_audio = bool(mux_audio)
        self.video_path = video_path or ""
        self.play_speed = play_speed
        self.disp_scale = disp_scale
        self._speaker = speaker
        self.status = None
        self.src_paused = False
        self.ok = False
        self.err = ""
        self.frames = 0
        self.dropped = 0
        self.size = (0, 0)
        self._scale = 1.0
        self._latest = None
        self._proc = None
        self._stop = False
        self._started_at = 0.0
        self.no_frame_warned = False
        self._last_seq = 0
        self._win = "vlm-replay"

    def start(self) -> None:
        if rep.cv2 is None:
            self.err = "缺 opencv-python（pip install opencv-python）"
            return
        if self.show:
            try:
                rep.cv2.namedWindow(self._win, rep.cv2.WINDOW_NORMAL)
            except Exception as exc:  # noqa: BLE001 —— 无显示器
                print(f"  ⚠️ 开窗失败（{type(exc).__name__}: {exc}）—— 继续但无窗口")
                self.show = False
        self.ok = True
        self._started_at = time.monotonic()

    def _display_scale(self, w: int, h: int) -> float:
        if self.disp_scale > 0:
            return self.disp_scale
        scr = rep.screen_size()
        if not scr or not w or not h:
            return 1.0
        avail_h = scr[1] - 120
        avail_w = scr[0] - 80
        return max(0.2, min(1.0, avail_h / h, avail_w / w))

    def _ensure_writer(self, w: int, h: int) -> None:
        if not self.out_path or self._proc is not None:
            return
        cmd = build_ffmpeg_cmd(
            self.out_path, w, h, self.fps, crf=self.crf, preset=self.preset,
            mux_video_path=self.video_path,
            with_audio=bool(self.mux_audio and self.video_path
                            and abs(self.play_speed - 1.0) < 1e-6))
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)

    def _decode_jpeg(self, jpeg: bytes):
        cv2 = rep.cv2
        if cv2 is None or not jpeg:
            return None
        try:
            arr = np.frombuffer(jpeg, dtype=np.uint8)
            return cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception:  # noqa: BLE001
            return None

    def maybe_warn_no_frame(self) -> None:
        if self.no_frame_warned or self.frames:
            return
        if self._started_at and (time.monotonic() - self._started_at) > VLM_FRAME_WARN_S:
            self.no_frame_warned = True
            print("  ⚠️ 2s 内未收到 vlm.frame —— 服务端可能未开启 vlm_debug "
                  "（或未开 state head / Omni 视觉）；画面停在最后一帧")

    def push(self, msg=None, src_wh=None) -> None:
        """主循环按帧率调用；只有收到新的匹配 kind 帧才合成/出帧。"""
        if not self.ok:
            return
        self.maybe_warn_no_frame()
        info = self.client.latest_vlm_frame(self.kind)
        if info is None:
            return
        seq, _t_ms, jpeg = info
        if seq <= self._last_seq:
            return
        self._last_seq = seq
        img = self._decode_jpeg(jpeg)
        if img is None:
            return
        if self.info_bar is not None:
            img = self.info_bar.compose(img)
        h, w = img.shape[:2]
        self.size = (w, h)
        self._ensure_writer(w, h)
        if self._proc is not None:
            try:
                self._proc.stdin.write(np.ascontiguousarray(img).tobytes())
            except Exception:  # noqa: BLE001 —— 编码器挂了就别再写
                self._proc = None
        if self.show:
            if self.disp_scale > 0 or self._scale <= 0:
                self._scale = self._display_scale(w, h)
            show_img = img
            if self._scale < 0.999:
                show_img = rep.cv2.resize(
                    img, None, fx=self._scale, fy=self._scale,
                    interpolation=rep.cv2.INTER_AREA)
            self._latest = show_img
        self.frames += 1

    def render(self, timeout_ms: int = 1) -> bool:
        self.maybe_warn_no_frame()
        if not self.show or self._latest is None:
            return True
        try:
            rep.cv2.imshow(self._win, self._latest)
            k = rep.cv2.waitKey(timeout_ms) & 0xFF
        except Exception:  # noqa: BLE001 —— 无显示器
            self.show = False
            return True
        if k == 27:
            self.show = False
            return False
        if k in (ord("f"), ord("F")):
            if self.size[0] and self.size[1]:
                self._scale = 1.0 if self._scale < 0.999 else \
                    self._display_scale(self.size[0], self.size[1])
                try:
                    rep.cv2.resizeWindow(
                        self._win, int(self.size[0] * self._scale),
                        int(self.size[1] * self._scale))
                except Exception:  # noqa: BLE001
                    pass
        return True

    def close(self) -> None:
        if not self.ok:
            return
        self._stop = True
        if self._proc is not None:
            try:
                self._proc.stdin.close()
                self._proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                pass
            self._proc = None
        if self.show:
            try:
                rep.cv2.destroyAllWindows()
            except Exception:  # noqa: BLE001
                pass


# ====================================================================== #
#  CLI / 主流程
# ====================================================================== #

def build_parser() -> argparse.ArgumentParser:
    p = rep.build_parser()
    p.description = "VLM 调试回放客户端（底部信息栏显示 vlm-jev 与 Omni 描述）"
    p.set_defaults(host=DEFAULT_HOST, save_video=DEFAULT_SAVE_VIDEO)
    p.add_argument("--mode", choices=["face", "vlm"], default=DEFAULT_MODE,
                   help="vlm（默认）= 只采集调试消息，会话结束后按源帧对齐"
                        "离线渲染；face = 按人脸服务 fps 播放原视频并叠框")
    p.add_argument("--vlm-frame-kind", choices=["state", "omni"],
                   default="state",
                   help="--mode vlm 时播放哪种 VLM 帧（默认 state，"
                        "即送 state head 的画框后、resize 前帧）")
    return p


def _render_aligned(args, client: "VlmReplayClient",
                    info_bar: Optional["VlmInfoBar"], want_show: bool,
                    audio_duration_s: float) -> None:
    """会话结束后按 vlm.frame 时间轴对齐渲染（--mode vlm）。"""
    if not args.video or info_bar is None:
        if client.frame_log or client.state_log or client.desc_log:
            print("  ⚠️ 缺 --video 或信息栏不可用 —— 跳过对齐渲染")
        return
    if not client.frame_log:
        print("  ⚠️ 全程未收到 vlm.frame（服务端未开 vlm_debug / state head / "
              "Omni 视觉？），未写出任何帧")
        return
    renderer = AlignedVlmRenderer(
        info_bar, fps=VLM_FPS, out_path=args.save_video,
        crf=args.video_crf, preset=args.video_preset,
        show=want_show, disp_scale=args.disp_scale,
        video_path=args.video, audio_duration_s=audio_duration_s)
    try:
        res = renderer.render(client.frame_log, client.state_log,
                              client.desc_log)
    except Exception as exc:  # noqa: BLE001
        msg = f"对齐渲染失败：{exc}"
        client.error = client.error or msg
        print(f"  ⚠️ {msg}")
        return
    dst = (f" → {res['out_path']}") if res.get("out_path") else \
        "（未落盘：--save-video 为空，只显示在窗口上）"
    extra = (f"；丢弃 {res['dropped']} 帧（解码失败）"
             if res.get("dropped") else "")
    print(f"  对齐渲染 {res['frames']} 帧（{res['duration_s']:.1f}s）" + dst
          + extra + ("；已 mux 原音频" if res.get("muxed") else ""))
    for key, name in (("kind_counts", "时间轴"), ("shown_counts", "画面  ")):
        counts = res.get(key)
        if counts:
            detail = "，".join(f"{k or '(unknown)'}={v}"
                              for k, v in sorted(counts.items()))
            print(f"  帧来源（{name}）：{detail}")


async def main_async(args) -> int:
    src = rep.resolve_asset(args.audio or args.video)
    if args.video:
        args.video = rep.resolve_asset(args.video)
    ra = rep.load_replay_audio(src, max_s=args.max_audio_s,
                               ref_ch=getattr(args, "ref_ch", ""),
                               mic_ch=getattr(args, "mic_ch", ""))
    audio = ra.mic
    if args.audio_seconds:
        _n = int(args.audio_seconds * rep.SR)
        audio = audio[:_n]
        if ra.ref is not None:
            ra.ref = ra.ref[:_n]
        if ra.pcm8 is not None:
            ra.pcm8 = ra.pcm8[:_n]
    print(f"  输入音频  ：{ra.desc}")
    if args.aec_mode == "auto":
        args.aec_mode = "service" if ra.ref is not None else "browser"
        print(f"  AEC 模式  ：auto → {args.aec_mode}")
    elif args.aec_mode == "off" and ra.ref is not None:
        print("  ⚠️ 输入带 farend 但 --aec-mode=off —— 服务端不会做回声消除")

    play_aec = bool(args.play_aec) and args.play_all
    if play_aec:
        if ra.ref is None:
            print("  ⚠️ --play-aec 需要 mic+回采（8ch 或 2ch）；回退到原片播放")
            play_aec = False
        elif args.aec_mode != "service":
            print(f"  ⚠️ --play-aec 需要 AEC 走服务端（当前 {args.aec_mode}）；"
                  "回退到原片播放")
            play_aec = False
        else:
            print("  播放音频  ：服务端 AEC 后（aec.monitor）")

    from orchestrator.perception import uses_face as _mode_uses_face
    from orchestrator.perception import uses_vision as _mode_uses_vision

    face_frames = []
    omni_frames = []
    want_face_frames = _mode_uses_face(args.perception_mode)
    want_omni_frames = _mode_uses_vision(args.perception_mode)
    if args.video and (want_face_frames or want_omni_frames):
        try:
            fw, fh = (int(x) for x in args.face_size.lower().split("x"))
        except Exception:  # noqa: BLE001
            raise SystemExit(f"--face-size 格式应为 WxH（如 640x480），"
                             f"得到 {args.face_size!r}")
        print(f"  抽帧中（ffmpeg，人脸 {fw}×{fh} q:v{rep.DEFAULT_JPEG_QV}）...",
              flush=True)
        if want_face_frames:
            face_frames = rep.extract_frames(
                args.video, args.face_fps, fw, fh, rep.DEFAULT_JPEG_QV)
        if want_omni_frames:
            omni_frames = rep.extract_frames(
                args.video, args.omni_fps, rep.OMNI_MAX_W, rep.OMNI_MAX_H,
                rep.DEFAULT_JPEG_QV)

    print(f"  播放模式  ：{args.mode}"
          + (f"（kind={args.vlm_frame_kind}，{VLM_FPS:g}fps）"
             if args.mode == "vlm" else "（face fps）"))
    scheme = "ws" if args.ws else "wss"
    url = f"{scheme}://{args.host}:{args.port}/v1/orchestrator"
    print(f"连接 {url}")
    clock = rep.VirtualClock()

    play_tts = args.play_all and args.play_tts
    play_src = args.play_all and args.play_audio
    want_show = args.show
    if want_show and not rep._has_display():
        print("  ⚠️ 没检测到显示器 —— 自动不开窗（继续跑，只是看不到画面）")
        want_show = False
    window_plays_src = bool(
        args.video and want_show and not args.no_source_audio and not play_aec
        and args.mode == "face")
    pure_src = bool(
        play_src and not play_aec
        and (not args.video or args.mode == "vlm"))

    speaker: Optional[rep.Speaker] = None
    if play_tts or window_plays_src or pure_src or play_aec:
        speaker = rep.Speaker(device=args.audio_device)
        if not speaker.ok:
            print(f"  ⚠️ 播放不可用：{speaker.err}")
            print("     装依赖：pip install sounddevice"
                  "（Linux 还需 libportaudio2）")
            speaker.close()
            speaker = None
    src_speaker = speaker if pure_src else None

    asr_params = {}
    for attr, field in (("asr_vad_tail_sil", "vad_tail_sil"),
                        ("asr_turnsense_wait", "turnsense_incomplete_wait_ms"),
                        ("asr_online_conf", "online_confidence_threshold"),
                        ("asr_offline_conf", "confidence_threshold")):
        val = getattr(args, attr)
        if val is not None:
            asr_params[field] = val

    client = VlmReplayClient(
        url, clock, aec_mode=args.aec_mode,
        save_tts_dir=args.save_tts, verbose=args.verbose,
        speaker=speaker if (play_tts or play_aec) else None,
        face_log_every=args.face_log_every,
        asr_params=asr_params, system_prompt=args.system_prompt,
        agent_grpc=args.agent_grpc,
        ic_enabled=(False if args.no_ic else None),
        perception_mode=args.perception_mode,
        terminal_kind=args.terminal_kind,
        record_raw=args.record_raw,
        play_aec=play_aec)
    if asr_params:
        print(f"  ASR 参数覆盖：{asr_params}")
    if args.system_prompt:
        print(f"  系统提示词覆盖（{len(args.system_prompt)} 字）")
    if args.agent_grpc and not args.no_ic:
        print(f"  Agent gRPC：{args.agent_grpc}"
              f"（回复由 IC+Agent 负责，服务端建连接）")
    elif args.no_ic:
        print("  InteractionCore：显式关闭（回复走 OmniLLM）")
    if args.ic_events_out:
        try:
            client._ic_fh = open(args.ic_events_out, "w", encoding="utf-8")
            print(f"  IC 事件 → {args.ic_events_out}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠️ 无法写 IC 事件文件（{exc}）")

    window = None
    info_bar = None
    if args.video and (want_show or args.save_video):
        ovl = rep.FaceOverlay(font_path=args.overlay_font,
                              scale=args.overlay_scale,
                              force_ascii=args.overlay_ascii)
        if not ovl.ascii_only:
            print("  信息栏字体：中文（Pillow + 中文字体）")
        else:
            print("  信息栏字体：ASCII 回退（缺 Pillow 或中文字体；"
                  "pip install pillow 可显示中文；"
                  "Linux 服务器可 sudo apt install fonts-noto-cjk 装中文字体）")
        ovl_state = rep.FaceOverlay(font_path=args.overlay_font,
                                    scale=args.overlay_scale * 0.8,
                                    force_ascii=args.overlay_ascii)
        info_bar = VlmInfoBar(ovl, lambda: client, scale=args.overlay_scale,
                              state_overlay=ovl_state)
        if args.mode == "face":
            window = VlmFaceWindow(
                args.video, args.save_video, args.face_fps,
                show=want_show, overlay=ovl, crf=args.video_crf,
                preset=args.video_preset,
                play_audio=not args.no_source_audio and not play_aec,
                mux_audio=not args.no_source_audio,
                play_speed=args.replay_speed, status=None,
                disp_scale=args.disp_scale, burn_status=False,
                speaker=speaker if window_plays_src else None,
                info_bar=info_bar)
            window.start()
            if not window.ok:
                print(f"  ⚠️ 回放窗口/录像不可用：{window.err}")
                window = None
            elif not window.out_path:
                print("  （只显示、不存文件；要存成 mp4 给 --save-video 一个路径）")
        else:
            print("  vlm 模式：会话期间只采集 vlm.frame/state/desc，"
                  "结束后按源帧时间轴对齐渲染"
                  + ("（--show 在渲染阶段出窗）" if want_show else ""))

    t0 = time.monotonic()
    try:
        await client.connect()
        send_pcm8 = (args.pcm8 == "on"
                     or (args.pcm8 == "auto" and client.want_pcm8))
        if send_pcm8 and ra.pcm8 is not None:
            print("  8ch PCM   ：发（服务端要 8 声道原始帧）")
        elif args.pcm8 == "on" and ra.pcm8 is None:
            print("  ⚠️ --pcm8=on 但输入不是 16k/8ch —— 发不了 pcm8")
        rep._print_effective_params(client, asr_params, args.system_prompt)
        await rep.run_replay(client, audio, face_frames, omni_frames, args,
                             window, src_speaker=src_speaker,
                             play_tts=play_tts, play_src=play_src,
                             send_pcm8=send_pcm8, ra=ra)
    except KeyboardInterrupt:
        print("\n  [中断]")
    except Exception as exc:  # noqa: BLE001
        print(f"\n  [失败] {type(exc).__name__}: {exc}")
        client.error = str(exc)
    finally:
        if window is not None:
            window.close()
            if window.frames:
                dst = (f" → {window.out_path}") if window.out_path else \
                    "（未落盘：--save-video 为空，只显示在窗口上）"
                print(f"  渲染 {window.frames} 帧" + dst)
        if speaker is not None:
            speaker.close()
        await client.close(save=True)
        if args.mode == "vlm":
            try:
                _render_aligned(args, client, info_bar, want_show,
                                len(audio) / float(rep.SR))
            finally:
                client.cleanup_frames()

    if args.mode == "vlm":
        print(f"  vlm.frame 收到：{client.vlm_frame_count} 帧"
              f"（kind={args.vlm_frame_kind}）")
    rep.print_summary(client, time.monotonic() - t0)
    return 1 if client.error else 0


def _collect_dir_videos(src_dir: str) -> list:
    """目录下全部视频文件（仅顶层、按文件名排序）。"""
    return sorted(
        os.path.join(src_dir, f) for f in os.listdir(src_dir)
        if os.path.splitext(f)[1].lower() in VIDEO_EXTS
        and os.path.isfile(os.path.join(src_dir, f)))


async def run_batch(args, videos: list, save_dir: str) -> int:
    """目录批量模式：逐个视频复用 `main_async` 回放，遇错即停。

    `main_async` 会原地改写 `args.video` / `args.aec_mode` 等字段，
    所以每个视频发一份浅拷贝，避免跨会话污染。
    """
    n = len(videos)
    print(f"[批量] {n} 个视频"
          + (f" → 存到 {save_dir}/" if save_dir else "（--save-video 为空，不录像）"))
    for i, v in enumerate(videos, 1):
        sub = copy.copy(args)
        sub.video = v
        sub.audio = ""
        if save_dir:
            stem = os.path.splitext(os.path.basename(v))[0]
            sub.save_video = os.path.join(save_dir, stem + ".mp4")
        print(f"  [{i}/{n}] {os.path.basename(v)}"
              f" → {sub.save_video or '（不录像）'}")
        rc = await main_async(sub)
        if rc:
            print(f"[批量] 在第 {i}/{n} 个中断：{os.path.basename(v)}")
            return rc
    return 0


def main() -> None:
    p = build_parser()
    args = p.parse_args()
    if not args.source and not args.audio and not args.video:
        args.source = DEFAULT_VIDEO_DIR
        print(f"[vlm_replay] 未指定输入，默认批量回放 {args.source}/ 下全部视频")
    if args.source:
        if args.audio or args.video:
            p.error("给了位置参数就不要再给 --audio/--video")
        args.source = rep.resolve_asset(args.source)
        if os.path.isdir(args.source):
            videos = _collect_dir_videos(args.source)
            if not videos:
                p.error(f"目录里没有视频文件：{args.source}"
                        f"（认的扩展名：{'/'.join(VIDEO_EXTS)}）")
            if args.save_video == DEFAULT_SAVE_VIDEO:   # 用户没显式传 → 缺省目录
                args.save_video = BATCH_SAVE_DIR
            if args.save_video:
                if os.path.isfile(args.save_video) or \
                        args.save_video.lower().endswith(".mp4"):
                    p.error("输入是目录时 --save-video 必须也是目录")
                os.makedirs(args.save_video, exist_ok=True)
            raise SystemExit(asyncio.run(run_batch(args, videos, args.save_video)))
        ext = os.path.splitext(args.source)[1].lower()
        if ext in VIDEO_EXTS:
            args.video = args.source
        else:
            args.audio = args.source
    if args.audio and args.video:
        p.error("--audio 与 --video 二选一（视频会自动抽音轨）")
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
