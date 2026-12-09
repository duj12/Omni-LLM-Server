"""Voice-identity side channel for the orchestrator.

This is deliberately **host-side only**: it produces ``AsrSpeakerUpdate`` events
and log/UI fields, but does not call InteractionCore.  The audio tap is the
post-AEC mono stream that ASR already consumes, so ``AsrFinal.t0/t1`` slice the
same sample axis.

Enable with ``ORCH_SPEAKER_VERIFY=1`` and install ``xmov-spkv`` in the
orchestrator environment.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Deque, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

SR = 16000


@dataclass(frozen=True)
class SpeakerResult:
    session_id: str
    asr_index: int
    speaker_id: Optional[str]
    score: float
    is_new: bool
    provisional: bool
    duration_s: float
    rms_dbfs: float
    original_rms_dbfs: Optional[float]
    gain_db: float
    reason: str


class RingBuffer:
    """Sample-indexed mono audio ring, matching the ASR stream timebase."""

    def __init__(self, max_seconds: float) -> None:
        self.max_samples = max(1, int(max_seconds * SR))
        self._blocks: Deque[Tuple[int, np.ndarray]] = deque()
        self._end = 0
        self._lock = threading.Lock()

    @property
    def end(self) -> int:
        return self._end

    def push(self, x: np.ndarray) -> None:
        a = np.asarray(x, dtype=np.float32).reshape(-1)
        if a.size == 0:
            return
        with self._lock:
            self._blocks.append((self._end, a))
            self._end += int(a.size)
            self._trim_locked()

    def slice(self, t0: int, t1: int) -> Optional[np.ndarray]:
        t0, t1 = int(t0), int(t1)
        with self._lock:
            t1 = min(t1, self._end)
            if t1 <= t0:
                return None
            if t0 < self._end - self.max_samples:
                return None
            chunks = []
            for start, block in self._blocks:
                end = start + block.size
                if end <= t0 or start >= t1:
                    continue
                lo = max(t0, start) - start
                hi = min(t1, end) - start
                if hi > lo:
                    chunks.append(block[lo:hi])
            if not chunks:
                return None
            out = np.concatenate(chunks)
            if out.size < (t1 - t0) * 0.9:
                return None
            return out

    def clear(self) -> None:
        with self._lock:
            self._blocks.clear()
            self._end = 0

    def _trim_locked(self) -> None:
        cutoff = self._end - self.max_samples
        while self._blocks:
            start, block = self._blocks[0]
            if start + block.size < cutoff:
                self._blocks.popleft()
            else:
                break


class _Service:
    """Process-wide ONNX extractor and a single embedding worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._extractors: dict = {}
        self._executor: Optional[ThreadPoolExecutor] = None

    def extractor(self, model_path: Optional[str], threads: int):
        from spkv import EmbeddingExtractor

        key = (model_path or "", int(threads))
        with self._lock:
            ext = self._extractors.get(key)
            if ext is None:
                ext = EmbeddingExtractor(model_path or None, threads=int(threads))
                self._extractors[key] = ext
            return ext

    def submit(self, fn) -> Future:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="orch-spk"
                )
            return self._executor.submit(fn)


_SERVICE = _Service()


class SpeakerTracker:
    def __init__(
        self,
        cfg,
        *,
        session_id: str,
        on_result: Callable[[SpeakerResult], None],
    ) -> None:
        from spkv import PersistentRegistry, SessionRegistry

        self.session_id = session_id
        self.cfg = cfg
        self.on_result = on_result
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closed = False
        self._lock = threading.Lock()
        self.ring = RingBuffer(float(cfg.speaker_ring_s))
        self.ext = _SERVICE.extractor(cfg.speaker_model, cfg.speaker_threads)

        base = None
        if cfg.speaker_registry:
            try:
                base = PersistentRegistry(cfg.speaker_registry)
                if len(base) == 0:
                    logger.warning("[%s] 声纹持久库为空: %s",
                                   session_id, cfg.speaker_registry)
            except Exception as exc:  # noqa: BLE001
                logger.error("[%s] 声纹持久库加载失败（%s）：%s",
                             session_id, cfg.speaker_registry, exc)
        self.registry = SessionRegistry(
            self.ext,
            base=base,
            threshold=float(cfg.speaker_threshold),
            provisional_threshold=float(cfg.speaker_provisional),
            margin=float(cfg.speaker_margin),
            min_speech_s=float(cfg.speaker_min_speech_s),
            enroll_min_speech_s=float(cfg.speaker_enroll_min_s),
            max_speakers=int(cfg.speaker_max_speakers),
            id_prefix=f"spk_{session_id[:8]}",
        )
        logger.info(
            "[%s] 声纹已启用：threshold=%.2f provisional=%.2f enroll_min=%.1fs "
            "registry=%s",
            session_id, cfg.speaker_threshold, cfg.speaker_provisional,
            cfg.speaker_enroll_min_s, cfg.speaker_registry or "(session-only)",
        )

    def push_audio(self, seg: np.ndarray) -> None:
        if not self._closed:
            self.ring.push(seg)

    def submit(
        self,
        t0: int,
        t1: int,
        asr_index: int,
        overlap_prob: float = 0.0,
    ) -> None:
        if self._closed:
            return
        min_samples = int(float(self.cfg.speaker_min_speech_s) * SR)
        if int(t1) - int(t0) < min_samples:
            return
        audio = self.ring.slice(int(t0), int(t1))
        if audio is None or audio.size < min_samples:
            logger.debug(
                "[%s] 声纹跳过 asr_index=%s：音频切片不足（t0=%s t1=%s）",
                self.session_id, asr_index, t0, t1,
            )
            return
        try:
            self._loop = self._loop or asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        loop = self._loop
        _SERVICE.submit(
            lambda: self._run(audio, int(asr_index), float(overlap_prob), loop)
        )

    def _run(
        self,
        audio: np.ndarray,
        asr_index: int,
        overlap_prob: float,
        loop: Optional[asyncio.AbstractEventLoop],
    ) -> None:
        if self._closed:
            return
        try:
            with self._lock:
                m = self.registry.identify_or_enroll(
                    audio, sample_rate=SR, overlap_prob=overlap_prob
                )
            q = m.quality
            res = SpeakerResult(
                session_id=self.session_id,
                asr_index=asr_index,
                speaker_id=m.speaker_id,
                score=float(m.score),
                is_new=bool(m.is_new),
                provisional=bool(m.provisional),
                duration_s=float(q.duration_s) if q else audio.size / SR,
                rms_dbfs=float(q.rms_dbfs) if q else -240.0,
                original_rms_dbfs=q.original_rms_dbfs if q else None,
                gain_db=float(q.gain_db) if q else 0.0,
                reason=m.reason,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 声纹推理失败 asr_index=%s: %s",
                           self.session_id, asr_index, exc)
            return
        if self._closed:
            return
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self.on_result, res)
        except RuntimeError:
            pass

    def reset(self) -> None:
        with self._lock:
            self.registry.reset()
        self.ring.clear()

    def close(self) -> None:
        self._closed = True
        self.reset()