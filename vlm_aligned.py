#!/usr/bin/env python3
"""vlm_replay 对齐回放：帧索引、hold-forward 叠加与离线渲染。

输入是 `VlmReplayClient` 在会话期间采集的三份日志：

  · `frame_log` —— `(frame_id, t_ms, kind, path)`，按收到顺序；
  · `state_log` / `desc_log` —— `vlm.state` / `vlm.desc` 原始消息 dict。

服务端仅在 `vlm_debug=true` 时下发配对字段：
  · `vlm.frame.frame_id`              帧身份（自增）；
  · `vlm.state.source_frame_ids`      n 帧输入里最新的一个作为源帧；
  · `vlm.desc.source_frame_id`        真正随音频进 KV 的那一帧。

对齐语义（hold-forward）：时间轴帧 F(t) 显示源帧时刻 ≤ t 的、最晚完成的
state/desc；结论绝不早于源帧出现，无新结论时沿用上一份。
"""
from __future__ import annotations

import subprocess
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

#: 时间轴与原片音频时长差在容差内才 mux 原音频
AUDIO_MUX_TOL_S = 2.0

FrameLogEntry = Tuple[Optional[int], int, str, Any]


def build_frame_index(frame_log: List[FrameLogEntry]
                      ) -> Tuple[Dict[int, dict], List[dict]]:
    """帧日志 →（frame_by_id，时间轴）。

    时间轴按 ``t_ms`` 排序去重；同 ``t_ms`` 优先 ``kind="state"`` 的画面，
    但 ``frame_by_id`` 保留全部 id 的映射（desc 源帧恰为 omni 时仍可解析）。
    """
    frame_by_id: Dict[int, dict] = {}
    best_at: Dict[int, Tuple[str, Any]] = {}
    kinds_at: Dict[int, set] = {}
    for fid, t_ms, kind, ref in frame_log:
        t = int(t_ms)
        if fid is not None:
            frame_by_id[int(fid)] = {"t_ms": t, "kind": kind, "ref": ref}
        kinds_at.setdefault(t, set()).add(kind)
        prev = best_at.get(t)
        if prev is None or (kind == "state" and prev[0] != "state"):
            best_at[t] = (kind, ref)
    timeline: List[dict] = []
    for t in sorted(best_at):
        kind, ref = best_at[t]
        timeline.append({"t_ms": t, "kind": kind, "ref": ref,
                         "kinds": sorted(kinds_at[t])})
    return frame_by_id, timeline


def _frame_t_ms(frame_by_id: Dict[int, dict],
                raw_fid: Any) -> Optional[int]:
    if raw_fid is None:
        return None
    try:
        fid = int(raw_fid)
    except (TypeError, ValueError):
        return None
    ent = frame_by_id.get(fid)
    return int(ent["t_ms"]) if ent is not None else None


def state_source_t_ms(msg: dict,
                      frame_by_id: Dict[int, dict]) -> Optional[int]:
    """state 的源帧时刻：``source_frame_ids[-1]``（n 帧输入里最新一帧）。"""
    ids = msg.get("source_frame_ids") or []
    if not ids:
        return None
    return _frame_t_ms(frame_by_id, ids[-1])


def desc_source_t_ms(msg: dict,
                     frame_by_id: Dict[int, dict]) -> Optional[int]:
    """desc 的源帧时刻：``source_frame_id``。"""
    return _frame_t_ms(frame_by_id, msg.get("source_frame_id"))


def has_pairing_tags(state_log: List[dict], desc_log: List[dict]) -> bool:
    """采集到的 state/desc 是否至少有一条带配对字段（旧服务端保护）。"""
    for m in state_log:
        if m.get("source_frame_ids"):
            return True
    for m in desc_log:
        if m.get("source_frame_id") is not None:
            return True
    return False


def _collect_events(log: List[dict], frame_by_id: Dict[int, dict],
                    source_fn, kind: str, unpaired: List[dict]
                    ) -> List[Tuple[int, int, int, dict]]:
    events: List[Tuple[int, int, int, dict]] = []
    for idx, msg in enumerate(log):
        src_t = source_fn(msg, frame_by_id)
        if src_t is None:
            unpaired.append({"kind": kind, "index": idx,
                             "t_ms": int(msg.get("t_ms") or 0)})
            continue
        completion = int(msg.get("t_ms") or 0)
        events.append((src_t, completion, idx, msg))
    return events


def _pick_event(events: List[Tuple[int, int, int, dict]], t: int
                ) -> Optional[dict]:
    best = None
    best_key = None
    for src_t, completion, idx, msg in events:
        if src_t > t:
            continue
        key = (completion, idx)
        if best_key is None or key >= best_key:
            best_key = key
            best = msg
    return best


def build_aligned_timeline(timeline: List[dict], state_log: List[dict],
                           desc_log: List[dict],
                           frame_by_id: Dict[int, dict]
                           ) -> Tuple[List[dict], List[dict]]:
    """按 hold-forward 给时间轴每帧选出生效的 state / desc。

    返回 ``(rows, unpaired)``：
      · ``rows`` 每项 ``{"t_ms", "kind", "ref", "state", "desc"}``；
      · ``unpaired`` 为缺 ``source_*`` 或源帧 id 不在 ``frame_by_id`` 的事件。
    同一源帧多份结论时后完成的覆盖；迟到完成的事件仍挂回其源帧时刻生效。
    """
    unpaired: List[dict] = []
    ev_state = _collect_events(state_log, frame_by_id, state_source_t_ms,
                               "state", unpaired)
    ev_desc = _collect_events(desc_log, frame_by_id, desc_source_t_ms,
                              "desc", unpaired)
    rows: List[dict] = []
    for fr in timeline:
        t = int(fr["t_ms"])
        rows.append({
            "t_ms": t,
            "kind": fr.get("kind"),
            "kinds": fr.get("kinds"),
            "ref": fr.get("ref"),
            "state": _pick_event(ev_state, t),
            "desc": _pick_event(ev_desc, t),
        })
    return rows, unpaired


def resample_to_grid(rows: List[dict], fps: float,
                     total_s: Optional[float] = None) -> List[dict]:
    """把按 ``t_ms`` 锚定的行铺到固定 fps 网格（t=0 起步，hold-forward）。

    ``total_s`` 给出时铺满 ``[0, total_s)``（对齐原片音频/会话时长），帧超出
    部分截断；缺省时以最后一帧后一拍收尾。首帧之前的网格点用首帧填充。
    """
    if not rows:
        return []
    fps = max(1.0, float(fps))
    step_ms = 1000.0 / fps
    first_t = int(rows[0]["t_ms"])
    if total_s is not None and total_s > 0:
        end_ms = float(total_s) * 1000.0
    else:
        end_ms = int(rows[-1]["t_ms"]) + step_ms
    n = max(1, int(np.ceil(end_ms / step_ms - 1e-9)))
    grid: List[dict] = []
    i = 0
    last = len(rows) - 1
    for k in range(n):
        gt = k * step_ms
        if gt + 1e-6 < first_t:
            grid.append(rows[0])
            continue
        while (i < last
               and float(rows[i + 1]["t_ms"]) <= gt + 1e-6):
            i += 1
        grid.append(rows[i])
    return grid


def should_mux_audio(timeline_duration_s: float,
                     audio_duration_s: Optional[float],
                     tol_s: float = AUDIO_MUX_TOL_S) -> bool:
    """时间轴与原片音频时长在容差内才 mux 原音频。"""
    if audio_duration_s is None or audio_duration_s <= 0:
        return False
    return abs(float(timeline_duration_s) - float(audio_duration_s)
               ) <= float(tol_s)


# ====================================================================== #
#  离线渲染
# ====================================================================== #

def build_ffmpeg_cmd(out_path: str, width: int, height: int, fps: float, *,
                     crf: int = 20, preset: str = "veryfast",
                     mux_video_path: str = "",
                     with_audio: bool = False) -> List[str]:
    """rawvideo(bgr24) 管道 → libx264 mp4；可选 mux 原片音频。"""
    cmd = ["ffmpeg", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0"]
    if with_audio and mux_video_path:
        cmd += ["-i", mux_video_path, "-map", "0:v", "-map", "1:a?",
                "-c:a", "aac", "-b:a", "128k", "-shortest"]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            # 2fps 下 B 帧带来 3×0.5s 的解码重排延迟，不支持 edit list 的
            # 播放器开头 ~1.5s 空白、声音先到 —— 禁掉（压缩收益可忽略）。
            "-bf", "0",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path]
    return cmd


def _load_ref(ref) -> bytes:
    if isinstance(ref, (bytes, bytearray)):
        return bytes(ref)
    if not ref:
        return b""
    try:
        with open(str(ref), "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def _decode_jpeg(jpeg: bytes):
    if not jpeg:
        return None
    try:
        import cv2
    except ImportError:
        return None
    try:
        arr = np.frombuffer(jpeg, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:  # noqa: BLE001
        return None


def frame_kind_label(row: dict) -> str:
    """画面右上角的来源角标：state / omni / 共用（同刻两路都有）。"""
    kinds = row.get("kinds")
    if not kinds:
        kind = row.get("kind")
        kinds = [kind] if kind else []
    if len(kinds) > 1:
        return "frame: shared (state+omni)"
    if kinds:
        return f"frame: {kinds[0]}"
    return ""


class AlignedVlmRenderer:
    """会话结束后的对齐渲染器：按 vlm.frame 时间轴逐帧合成并写 mp4/出窗。"""

    def __init__(self, info_bar, fps: float = 2.0, *,
                 out_path: str = "", crf: int = 20,
                 preset: str = "veryfast", show: bool = False,
                 disp_scale: float = 0.0, video_path: str = "",
                 audio_duration_s: Optional[float] = None,
                 tol_s: float = AUDIO_MUX_TOL_S) -> None:
        self.info_bar = info_bar
        self.fps = max(1.0, float(fps))
        self.out_path = out_path or ""
        self.crf = crf
        self.preset = preset
        self.show = bool(show)
        self.disp_scale = disp_scale
        self.video_path = video_path or ""
        self.audio_duration_s = audio_duration_s
        self.tol_s = tol_s

    def render(self, frame_log: List[FrameLogEntry], state_log: List[dict],
               desc_log: List[dict]) -> dict:
        if (state_log or desc_log) and not has_pairing_tags(state_log, desc_log):
            raise RuntimeError(
                "服务端未提供配对字段（frame_id / source_frame_ids / "
                "source_frame_id）—— 请升级服务端后再用对齐回放")
        frame_by_id, timeline = build_frame_index(frame_log)
        rows, unpaired = build_aligned_timeline(
            timeline, state_log, desc_log, frame_by_id)
        if unpaired:
            print(f"  ⚠️ {len(unpaired)} 条 state/desc 未配对（缺 source_* 或"
                  "源帧 id 不在 vlm.frame 中），不参与叠加")
        kind_counts: Dict[str, int] = {}
        for r in rows:
            lbl = frame_kind_label(r)
            kind_counts[lbl] = kind_counts.get(lbl, 0) + 1
        total_s = None
        if self.audio_duration_s and self.audio_duration_s > 0:
            total_s = float(self.audio_duration_s)
        rows = resample_to_grid(rows, self.fps, total_s)
        shown_counts: Dict[str, int] = {}
        for r in rows:
            lbl = frame_kind_label(r)
            shown_counts[lbl] = shown_counts.get(lbl, 0) + 1
        duration_s = len(rows) / self.fps
        mux = bool(self.out_path and self.video_path
                   and should_mux_audio(duration_s, self.audio_duration_s,
                                        self.tol_s))
        if self.out_path and self.video_path and not mux:
            if self.audio_duration_s is None or self.audio_duration_s <= 0:
                print("  ⚠️ 原片音频时长未知 —— 输出静音 mp4")
            else:
                print(f"  ⚠️ 对齐时间轴 {duration_s:.1f}s 与原音频 "
                      f"{self.audio_duration_s:.1f}s 相差超过 "
                      f"{self.tol_s:g}s —— 输出静音 mp4（不 mux 原音频）")
        written = 0
        dropped = 0
        proc = None
        win = "vlm-aligned-replay"
        cv2 = None
        #: 右上角实时帧率：按时间轴相邻帧的实际 t_ms 间隔换算（hold 同一帧
        #: 时保持上一帧的值），比写死配置 fps 更能暴露实际供帧节奏。
        prev_t: Optional[int] = None
        fps_label = f"fps: {self.fps:g}"
        try:
            if self.show:
                try:
                    import cv2 as _cv2
                    cv2 = _cv2
                    cv2.namedWindow(win, cv2.WINDOW_NORMAL)
                except Exception as exc:  # noqa: BLE001 —— 无显示器
                    print(f"  ⚠️ 开窗失败（{type(exc).__name__}: {exc}）"
                          " —— 继续但无窗口")
                    self.show = False
            for row in rows:
                t_ms = int(row.get("t_ms") or 0)
                if prev_t is not None and t_ms > prev_t:
                    fps_label = f"fps: {1000.0 / (t_ms - prev_t):.2f}"
                prev_t = t_ms
                img = _decode_jpeg(_load_ref(row.get("ref")))
                if img is None:
                    dropped += 1
                    continue
                if self.info_bar is not None:
                    img = self.info_bar.compose(
                        img, state_msg=row.get("state"),
                        desc_msg=row.get("desc"),
                        jev_empty="JEV: (尚无对应结果)",
                        desc_empty="DESC: (尚无对应结果)",
                        fps_label=fps_label,
                        kind_label=frame_kind_label(row))
                h, w = img.shape[:2]
                if self.out_path and proc is None:
                    cmd = build_ffmpeg_cmd(
                        self.out_path, w, h, self.fps, crf=self.crf,
                        preset=self.preset, mux_video_path=self.video_path,
                        with_audio=mux)
                    proc = subprocess.Popen(
                        cmd, stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
                if proc is not None:
                    try:
                        proc.stdin.write(np.ascontiguousarray(img).tobytes())
                    except Exception:  # noqa: BLE001 —— 编码器挂了就别再写
                        proc = None
                if self.show and cv2 is not None:
                    show_img = img
                    if self.disp_scale > 0:
                        if abs(self.disp_scale - 1.0) > 1e-3:
                            show_img = cv2.resize(
                                img, None, fx=self.disp_scale,
                                fy=self.disp_scale,
                                interpolation=cv2.INTER_AREA)
                    try:
                        cv2.imshow(win, show_img)
                        k = cv2.waitKey(int(1000.0 / self.fps)) & 0xFF
                    except Exception:  # noqa: BLE001
                        self.show = False
                        k = -1
                    if k == 27:
                        self.show = False
                written += 1
        finally:
            if proc is not None:
                try:
                    proc.stdin.close()
                    proc.wait(timeout=10)
                except Exception:  # noqa: BLE001
                    pass
            if cv2 is not None:
                try:
                    cv2.destroyAllWindows()
                except Exception:  # noqa: BLE001
                    pass
        return {
            "frames": written,
            "dropped": dropped,
            "duration_s": duration_s,
            "unpaired": len(unpaired),
            "muxed": bool(mux and written > 0),
            "out_path": self.out_path,
            "kind_counts": kind_counts,
            "shown_counts": shown_counts,
        }
