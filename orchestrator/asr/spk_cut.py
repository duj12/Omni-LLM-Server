"""声纹切换切分：「同一段话里换人了」→ 让 ASR 段提前收尾。

没有人脸（voice_only、或人脸服务不可用）时，纯 VAD 会把前后两个人连着
说的话合成一段。这里用 CAM++ embedding 的**滑动窗**做在线换人检测：

  · 每 ``hop_ms`` 取最近 ``window_ms``（默认 0.8s）的 AEC 后单声道音频；
  · 用该 ASR 段开头**第一个有能量的窗**作为 ``ref``；
  · ``cos(window, ref)`` 低于 ``threshold`` 连续 ``confirm`` 个窗 →
    触发一次 ``is_speaking=false``，把当前段收尾；下一段重新建 ref。

实测（``24082-149b67e4d633497498976f817e9b4542.mp4``，0.8s 窗 / 0.25s hop）：
两个人各自的窗内相似度均值 **0.65 / 0.47**，跨人 **0.09~0.20**；
以第一句的参考窗比对，换人边界附近从 0.43 掉到 0.08，阈值 0.35 有余量（2-of-3 确认）。

⚠️ 只做**边界检测**，不产生说话人 ID —— 每段 final 的 ID 仍由
``SpeakerTracker`` 在 final 后回填。这样切分与识别互不依赖。

⚠️ 能量门控不可省：低电平窗（句尾/静音）的 embedding 会乱掉，本项目实测
出现过 within-speaker 相似度掉到 0.01 的静音窗；只用「有能量」的窗参与
比较，静音既不触发也不刷新计数。
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

import numpy as np

from ..speaker import RingBuffer

logger = logging.getLogger(__name__)

SR = 16000


class SpeakerChangeGate:
    """纯状态机（不碰音频/线程），便于单测。

    ``observe(t, sim, rms_dbfs)`` 返回 True = 现在该切。
    """

    def __init__(self, *, threshold: float = 0.30, confirm: int = 2,
                 warmup_ms: int = 1500, cooldown_ms: int = 1500,
                 min_rms_dbfs: float = -55.0, sr: int = SR) -> None:
        self.threshold = float(threshold)
        self.confirm = max(1, int(confirm))
        self._warmup = max(0, int(warmup_ms) * sr // 1000)
        self._cooldown = max(0, int(cooldown_ms) * sr // 1000)
        self.min_rms_dbfs = float(min_rms_dbfs)
        self.active = False
        self.pending = False
        self._start_t: Optional[int] = None
        self._last_fire: Optional[int] = None
        #: 最近 confirm+1 个**有能量**窗的「低相似」判定。2-of-3 而不是
        #: 严格连续：换人边界上有一个窗恰好卡在阈值上方很常见（实测
        #: 0.283 / 0.354 / 0.324），严格连续会晚 ~1s 才切。
        self._recent: list = []
        self._window_n = max(2, int(confirm) + 1)
        self.last_sim: Optional[float] = None

    # ------------------------------------------------------------------ #

    def segment_started(self, t_sample: Optional[int] = None) -> None:
        self.active = True
        self.pending = False
        self._recent = []
        self._start_t = None if t_sample is None else int(t_sample)

    def segment_closed(self) -> None:
        self.active = False
        self.pending = False
        self._recent = []
        self._start_t = None

    def observe(self, t_sample: int, sim: Optional[float],
                rms_dbfs: Optional[float]) -> bool:
        if not self.active or self.pending or sim is None:
            return False
        t = int(t_sample)
        if self._start_t is None:
            self._start_t = t
        # 首段没有「刚切过」的上下文，不需要预热；切过一次之后，新段
        # 至少要说够 min_seg 才允许再切（防止把尾音切成碎段）。
        if (self._last_fire is not None
                and t - self._start_t < self._warmup):
            return False
        if self._last_fire is not None and t - self._last_fire < self._cooldown:
            return False
        if rms_dbfs is None or rms_dbfs < self.min_rms_dbfs:
            # 静音/低电平：既不触发，也不打断「连续低相似」的计数。
            return False
        self.last_sim = float(sim)
        # 非常低（比阈值再低 0.05）＝强证据，不必等第二个窗：换人边界上
        # 多等一个 hop，新说话人的开头就会被算进上一段。
        if sim < self.threshold - 0.05:
            return True
        self._recent.append(sim < self.threshold)
        del self._recent[:-self._window_n]
        return sum(self._recent) >= self.confirm

    def fired(self, t_sample: Optional[int] = None) -> None:
        """已经切了（apply 或 shadow）：本段不再重复触发。"""
        self.pending = True
        self._recent = []
        if t_sample is not None:
            self._last_fire = int(t_sample)

    def resume(self) -> None:
        """切分被上层拒绝（不在段内/冷却中）→ 继续观察。"""
        self.pending = False
        self._recent = []

    def begin_decision(self) -> None:
        """进入换人判定窗口：清 pending/冷却，但**保留段内参考**。

        闭门期间旁听者可能已经触发过一次（被上层忽略）；开门后要能
        立刻重新开始判断，不能被 pending/冷却挡住。
        """
        self.pending = False
        self._recent = []
        self._last_fire = None


class VoiceChangeDetector:
    """滑动窗声纹换人检测（一个会话一个后台线程）。"""

    def __init__(
        self,
        cfg,
        *,
        extractor,
        on_change: Callable[[int], None],
        session_id: str = "",
    ) -> None:
        self.session_id = session_id
        self.ext = extractor
        self.on_change = on_change
        self.window_ms = int(cfg.speaker_cut_window_ms)
        self.hop_ms = int(cfg.speaker_cut_hop_ms)
        self._win = max(SR // 4, self.window_ms * SR // 1000)
        self._hop_s = max(0.1, self.hop_ms / 1000.0)
        self.gate = SpeakerChangeGate(
            threshold=float(cfg.speaker_cut_threshold),
            confirm=int(cfg.speaker_cut_confirm),
            warmup_ms=int(cfg.speaker_cut_min_seg_ms),
            cooldown_ms=int(cfg.speaker_cut_cooldown_ms),
            min_rms_dbfs=float(cfg.speaker_cut_min_rms_dbfs),
        )
        #: 参考 embedding：段开始后**第一个有能量的窗**。不能取段起点
        #: 之前的那段 —— 那里通常是静音/句首噪声，会把同人相似度压到
        #: 0.3~0.4，导致换人检测被拖慢（2026-12-14 实测）。
        self._ref: Optional[np.ndarray] = None
        self._ref_since: Optional[int] = None
        #: 只做判定窗口的投票（不直接切句）。此时触发后**保留参考**，
        #: 由上层决定切/不切。
        self.verdict_only = False
        self.ring = RingBuffer(max(3.0, self.window_ms / 1000.0 * 2))
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"orch-spkcut-{session_id[:8]}", daemon=True)
        self._thread.start()
        logger.info(
            "[%s] 声纹切分已启用：win=%dms hop=%dms thr=%.2f confirm=%d "
            "warmup=%dms",
            session_id, self.window_ms, self.hop_ms,
            self.gate.threshold, self.gate.confirm,
            int(cfg.speaker_cut_min_seg_ms))

    # ------------------------------------------------------------------ #

    def push_audio(self, x: np.ndarray) -> None:
        self.ring.push(x)

    def segment_started(self) -> None:
        self._ref = None
        self._ref_since = self.ring.end
        self.gate.segment_started(self.ring.end)
        logger.debug("[%s] 声纹切分：段开始 t=%.2fs",
                     self.session_id, self.ring.end / SR)

    def segment_closed(self) -> None:
        self.gate.segment_closed()

    def fired(self) -> None:
        self.gate.fired(self.ring.end)
        self._ref = None
        self._ref_since = None

    def resume(self) -> None:
        # 切分被上层拒绝：从当前时刻重新建参考，继续观察。
        self.gate.resume()
        self._ref = None
        self._ref_since = self.ring.end

    def begin_decision(self) -> None:
        """进入换人判定窗口：保留本段参考，只清 pending/冷却。"""
        self.gate.begin_decision()

    def clear_pending(self) -> None:
        """判定窗口外触发了一次（被上层忽略）：清 pending，保留参考。"""
        self.gate.resume()

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def summary(self) -> str:
        sim = ("n/a" if self.gate.last_sim is None
               else f"{self.gate.last_sim:.2f}")
        return (f"声纹切分 win={self.window_ms}ms hop={self.hop_ms}ms "
                f"thr={self.gate.threshold:.2f} sim={sim}")

    # ------------------------------------------------------------------ #

    def _run(self) -> None:
        while not self._stop.wait(self._hop_s):
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 声纹切分推理失败: %s",
                               self.session_id, exc)

    def _tick(self) -> None:
        if not self.gate.active or self.gate.pending:
            return
        end = self.ring.end
        # ---- 建立参考：段开始后的**第一个有能量的窗** ----
        if self._ref is None:
            since = self._ref_since
            if since is None or end - since < self._win:
                return
            seg = self.ring.slice(end - self._win, end)
            if seg is None or seg.size < self._win:
                return
            rms = 20.0 * np.log10(float(np.sqrt(np.mean(seg * seg))) + 1e-9)
            if rms < self.gate.min_rms_dbfs:
                # 还在静音/句首：等有能量的窗，别拿静音当参考。
                return
            self._ref = self._embed(seg)
            logger.debug("[%s] 声纹切分：参考窗 t=%.2fs rms=%.1f",
                         self.session_id, end / SR, rms)
            return
        if end < self._win:
            return
        seg = self.ring.slice(end - self._win, end)
        if seg is None or seg.size < self._win:
            return
        rms = 20.0 * np.log10(float(np.sqrt(np.mean(seg * seg))) + 1e-9)
        if rms < self.gate.min_rms_dbfs:
            return
        emb = self._embed(seg)
        sim = float(np.dot(self._ref, emb))
        logger.debug("[%s] 声纹切分 sim t=%.2fs rms=%.1f sim=%.3f",
                     self.session_id, end / SR, rms, sim)
        if self.gate.observe(end, sim, rms):
            if self.verdict_only:
                # 只投票：置 pending/冷却，但保留参考（上层可能判「同一
                # 人」后还要继续观察）。
                self.gate.fired(self.ring.end)
            else:
                self.fired()
            logger.info(
                "[%s] 声纹切分：t=%.2fs sim=%.3f（阈值 %.2f）",
                self.session_id, end / SR, sim, self.gate.threshold)
            try:
                self.on_change(end)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 声纹切分回调失败: %s",
                               self.session_id, exc)

    def _embed(self, seg: np.ndarray) -> np.ndarray:
        emb = np.asarray(
            self.ext.embed(seg, sample_rate=SR).vector, dtype=np.float32)
        return emb / (float(np.linalg.norm(emb)) + 1e-9)