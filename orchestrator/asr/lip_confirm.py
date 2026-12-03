"""ASR 事件级唇动确认：用主说话人唇动决定「这一段该不该发给 IC」。

与 ``lip_gate.py``（音频门控）的分工：

- ``lip_gate`` 在**音频层**动手 —— 主说话人没在说时把上行音频换成静音。
  背景进不了 ASR，但用户语音也要等唇动开门，前导 + 唇动时延叠加，短句
  容易被拖慢甚至吞掉。
- 本模块在**事件层**动手 —— 音频**始终真实、不缓冲、不置零**，ASR 自己
  的 VAD 划段（首条 ``2pass-online`` → ``2pass-offline``/``is_final``）；
  唇动只回答一个问题：**这一段是不是主说话人说的**。未确认段的
  partial / final / turnsense 不下发，tick 推给 IC 的状态换成静音快照。

时间轴铁律：媒体时间一律用**会话采样轴**（``FaceObservation.t`` /
``AsrClient.ms_to_sample()`` 同轴），``time.monotonic()`` 只用于
grace / stale / tail / 暂挂。两者绝不互比。

统一旁路（``off`` / ``voice_only`` / ``moving``）只有一条代码路径：
``policy_mask()`` 恒 False、``on_final()`` 恒 ``post``、不暂挂、不尾屏蔽。

短句兜底：CAST-ASD 的 speaking 结论有 1~2s 延迟，1~2 个字的短句可能整段
都不翻转。用**本会话已被唇动确认过的用户语音电平**（滚动中位数）做参照：
短句峰值落在 ``profile ± tol`` 且高于自适应噪底 ⇒ 判为主说话人，final
到达时立即放行（零额外延迟）；没有画像（会话第一句）时退回绝对门限。
只学**唇动确认**的段，避免「能量确认 → 污染画像 → 越放越多」的反馈。
"""
from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, Optional, Tuple

logger = logging.getLogger(__name__)

SR = 16000

#: ``observe()`` 的返回值 —— 段中/暂挂被唇动确认的两种「立刻可下发」信号
ACT_NONE = "none"
ACT_CONFIRMED_ACTIVE = "confirmed_active"
ACT_CONFIRMED_PENDING = "confirmed_pending"

#: ``poll()`` / ``on_segment_start()`` 的 pending 处置
ACT_RELEASE = "release"
ACT_DROP = "drop"


@dataclass
class FinalVerdict:
    """``on_final()`` 的判定结果，供 session 打日志 / 记录统计。"""

    action: str                 # post | hold | ignore
    reason: str                 # off/motion/fail_open/lip_start/lip_mid/
                                # lip_final/short_level/would_drop/held/
                                # duplicate
    segment_id: int
    t0: int
    t1: int
    dur_ms: int
    short: bool
    peak_db: Optional[float]
    floor_db: Optional[float]
    user_level_db: Optional[float]
    shadow_drop: bool = False


class LipConfirmGate:
    """按 ASR VAD 段做「主说话人」归属判定的纯状态机（无锁、无网络）。"""

    MODES = ("off", "shadow", "apply")

    def __init__(self, mode: str = "off", *,
                 hold_ms: int = 2500,
                 final_hold_ms: int = 800,
                 grace_ms: int = 600,
                 tail_ms: int = 1500,
                 stale_ms: int = 1500,
                 lip_tail_ms: int = 1000,
                 short_ms: int = 1200,
                 short_grace_ms: int = 2500,
                 short_level: bool = True,
                 level_tol_db: float = 6.0,
                 cold_dbfs: float = -45.0,
                 floor_margin_db: float = 10.0,
                 profile_n: int = 5,
                 hist_s: float = 15.0,
                 tag: str = "",
                 clock: Optional[Callable[[], float]] = None) -> None:
        mode = (mode or "off").strip().lower()
        if mode not in self.MODES:
            logger.warning("未知的事件唇动确认模式 %r，按 off 处理", mode)
            mode = "off"
        self.mode = mode
        #: ``disable()`` 之后的旁路标志（mode 同时置 off，这里保留原因）。
        self._disabled = False
        self._disabled_source = ""
        #: 运行期运动信号 —— 与 off 同义的旁路。
        self._motion = False
        self._clock = clock or time.monotonic
        self._tag = f"[{tag}] " if tag else ""

        def _s(ms) -> float:
            return max(0, int(ms)) / 1000.0

        self._hold_s = _s(hold_ms)
        self._final_hold_s = _s(final_hold_ms)
        self._grace_s = _s(grace_ms)
        self._tail_s = _s(tail_ms)
        self._stale_s = max(0.2, _s(stale_ms))
        self._lip_tail_s = _s(lip_tail_ms)
        self._short_s = _s(short_ms)
        self._short_grace_s = _s(short_grace_ms)
        #: 短句能量兜底开关。关掉之后短句与长段一样**只看唇动**：
        #: final 里没有唇动证据就暂挂等迟到唇动（不再按电平直接放行）。
        self._short_level = bool(short_level)
        # 会话采样轴上的窗口（与 FaceObservation.t / ASR ms_to_sample 同轴）
        self._hold_samples = int(self._hold_s * SR)
        self._final_hold_samples = int(self._final_hold_s * SR)
        self._lip_tail_samples = int(self._lip_tail_s * SR)
        self._short_samples = int(self._short_s * SR)
        self._hist_samples = int(max(1.0, float(hist_s)) * SR)

        self._tol_db = float(level_tol_db)
        self._cold_dbfs = float(cold_dbfs)
        self._floor_margin_db = float(floor_margin_db)
        self._profile_n = max(1, int(profile_n))
        self._user_levels: Deque[float] = deque(maxlen=self._profile_n)

        # ---- 人脸观测链路活性 ----
        self._seen_obs = False
        self._last_obs_wall: Optional[float] = None
        self._fail_open_flagged = False
        #: 是否**曾经**收到过人脸观测（链路响应过）。冷启动（从未收到）
        #: 不算链路故障，按「未确认」处理：挡住，等唇动；只有活过又停摆
        #: 才失败开放。``valid=False`` 的观测同样算响应（见 ``observe``）。
        self._ever_alive = False
        self._cold_logged = False
        #: 最近的 ``valid & speaking`` 观测（会话采样轴，严格递增）。
        self._speak_hist: Deque[int] = deque()
        self._last_speak_sample = -(1 << 60)

        # ---- 当前 ASR VAD 段 ----
        self._seg_id = 0
        self._active = False
        self._seg_start_sample = 0
        self._seg_confirmed = False
        self._seg_confirm_reason = ""
        self._motion_counted = False

        # ---- 暂挂的 final（apply 下等待迟到唇动）----
        self._pending: Optional[dict] = None
        self._tail_until = 0.0

        #: 最近一次 final 的 (t0, t1, wall, action)，用于识别重复 offline。
        self._last_final: Optional[Tuple[int, int, float, str]] = None

        self.stats = {
            "segments": 0,
            "confirmed_at_start": 0,
            "confirmed_mid": 0,
            "confirmed_final": 0,
            "confirmed_short_level": 0,
            "short_held": 0,
            "short_dropped": 0,
            "profile_updates": 0,
            "held_finals": 0,
            "released_in_grace": 0,
            "dropped_finals": 0,
            "would_drop_finals": 0,
            "would_drop_short": 0,
            "fail_open_episodes": 0,
            "motion_segments": 0,
        }

    # ------------------------------------------------------------------ #
    #  内部工具
    # ------------------------------------------------------------------ #

    def _wall(self, wall: Optional[float]) -> float:
        return self._clock() if wall is None else float(wall)

    def _link_alive(self, wall: float) -> bool:
        """人脸观测链路是否活着。

        区分三种「没人脸」：
          · 观测在流动但 ``valid=False``（画面里确实没人）⇒ 链路活，要求唇动；
          · 冷启动：**从未**收到有效观测 ⇒ 不算链路故障，按未确认处理（挡住）；
          · 曾经活过、之后停摆 ⇒ 失败开放，不能把用户语音堵死。
        """
        if not self._seen_obs or self._last_obs_wall is None:
            return False
        alive = wall - self._last_obs_wall <= self._stale_s
        if alive:
            self._ever_alive = True
        return alive

    def _note_link(self, alive: bool) -> None:
        """fail-open 只在**进入**该状态时记一次，tick 里反复查询不刷统计。

        冷启动（从未收到观测）不计 fail-open —— 那不是链路故障。
        """
        if alive:
            self._fail_open_flagged = False
        elif self._ever_alive and not self._fail_open_flagged:
            self._fail_open_flagged = True
            self.stats["fail_open_episodes"] += 1

    def _has_speak_in(self, lo: int, hi: int) -> bool:
        if hi < lo:
            return False
        return any(lo <= t <= hi for t in self._speak_hist)

    def _confirm_segment(self, reason: str) -> None:
        self._seg_confirmed = True
        self._seg_confirm_reason = reason
        # 段一旦确认，之前丢背景留下的尾屏蔽立刻作废
        self._tail_until = 0.0

    @property
    def user_level_db(self) -> Optional[float]:
        if not self._user_levels:
            return None
        vals = sorted(self._user_levels)
        n = len(vals)
        if n % 2:
            return vals[n // 2]
        return 0.5 * (vals[n // 2 - 1] + vals[n // 2])

    def _learn_peak(self, peak_db: Optional[float]) -> None:
        if peak_db is None:
            return
        self._user_levels.append(float(peak_db))
        self.stats["profile_updates"] += 1

    def _level_ok(self, peak_db: Optional[float],
                  floor_db: Optional[float]) -> bool:
        """短句能量兜底：跟**用户自己**比，而不是跟固定阈值比。"""
        if peak_db is None:
            return False
        if (floor_db is not None
                and peak_db < floor_db + self._floor_margin_db):
            return False
        ul = self.user_level_db
        if ul is not None:
            return abs(peak_db - ul) <= self._tol_db
        return peak_db >= self._cold_dbfs

    def _dup_action(self, t0: int, t1: int, wall: float) -> Optional[str]:
        """同一段可能补发多条 offline（``cut_segment`` 之后等）。

        0.5s 内且 t0/t1 相差 ≤200ms 视为重复。只回放**已经 post** 的判定；
        hold / drop 过的段重复到达时一律 ``ignore``，避免重置宽限或漏出背景。
        """
        lf = self._last_final
        if lf is None:
            return None
        lt0, lt1, lwall, laction = lf
        if (wall - lwall <= 0.5
                and abs(t0 - lt0) <= 3200
                and abs(t1 - lt1) <= 3200):
            return "post" if laction == "post" else "ignore"
        return None

    def _pending_action(self, wall: float) -> str:
        """段开始时顺带处置上一个暂挂 final。

        宽限内仍可能被迟到的唇动确认，所以只有「已确认 / 失败开放 / 运动」
        或「已到期」才动手；否则留给 tick。
        """
        p = self._pending
        if p is None:
            return ACT_NONE
        alive = self._link_alive(wall)
        if (p.get("confirmed_at") is not None or self._motion
                or (not alive and self._ever_alive)):
            self._pending = None
            self.stats["released_in_grace"] += 1
            if p.get("confirmed_at") is not None:
                self._learn_peak(p.get("peak_db"))
            self._tail_until = 0.0
            return ACT_RELEASE
        if wall >= p["deadline"]:
            self._pending = None
            # 当前若已有一个确认段，别拿旧背景的尾巴去压它。
            if not (self._active and self._seg_confirmed):
                self._tail_until = wall + self._tail_s
            self.stats["dropped_finals"] += 1
            if p.get("short"):
                self.stats["short_dropped"] += 1
            return ACT_DROP
        return ACT_NONE

    # ------------------------------------------------------------------ #
    #  人脸观测（run_face_signals）
    # ------------------------------------------------------------------ #

    def observe(self, t_sample: int, valid: bool, speaking: bool,
                wall: Optional[float] = None) -> str:
        """录一次人脸观测，返回是否需要立即补发/解除屏蔽。

        ``valid=False`` 也刷新链路活性；只有 ``valid & speaking`` 才是
        「主说话人在说」的证据。重复/乱序的帧（采样不前进）不重复计数。
        """
        if self.mode == "off":
            return ACT_NONE
        now = self._wall(wall)
        self._seen_obs = True
        self._last_obs_wall = now
        self._note_link(True)
        # 收到任何观测（含 valid=False）都算链路响应过：此后停摆才是故障。
        self._ever_alive = True
        if not (valid and speaking):
            return ACT_NONE

        t = int(t_sample)
        if t <= self._last_speak_sample:
            return ACT_NONE
        self._last_speak_sample = t
        self._speak_hist.append(t)
        cut = t - self._hist_samples
        while self._speak_hist and self._speak_hist[0] < cut:
            self._speak_hist.popleft()

        # 暂挂 final 的迟到确认：证据必须落在该 final 的唇动窗内，
        # 否则那是下一句的开头，不能拿来放行上一句背景。
        if self._pending is not None and self._pending.get("confirmed_at") is None:
            p = self._pending
            if (p["t0"] - self._final_hold_samples
                    <= t <= p["t1"] + self._lip_tail_samples):
                p["confirmed_at"] = t

        if self._active and not self._seg_confirmed and not self._motion:
            self._confirm_segment("lip_mid")
            self.stats["confirmed_mid"] += 1
            logger.info("%s事件门控：段#%d 段中唇动确认（t=%.2fs）",
                        self._tag, self._seg_id, t / SR)
            return ACT_CONFIRMED_ACTIVE

        if (self._pending is not None
                and self._pending.get("confirmed_at") is not None):
            return ACT_CONFIRMED_PENDING
        return ACT_NONE

    # ------------------------------------------------------------------ #
    #  段生命周期（on_message）
    # ------------------------------------------------------------------ #

    def on_segment_start(self, start_sample: int,
                         wall: Optional[float] = None) -> Tuple[int, str]:
        """首条 ``2pass-online``。返回 ``(seg_id, pending_action)``。"""
        self._seg_id += 1
        self._active = True
        self._seg_start_sample = int(start_sample)
        self._seg_confirmed = False
        self._seg_confirm_reason = ""
        self._motion_counted = False
        self.stats["segments"] += 1
        now = self._wall(wall)

        if self.mode == "off":
            self._seg_confirmed = True
            self._seg_confirm_reason = "off"
            return self._seg_id, self._pending_action(now)
        if self._motion:
            self._confirm_segment("motion")
            self.stats["motion_segments"] += 1
            self._motion_counted = True
            return self._seg_id, self._pending_action(now)
        if not self._link_alive(now):
            self._note_link(False)
            if self._ever_alive:
                self._seg_confirmed = True
                self._seg_confirm_reason = "fail_open"
            elif not self._cold_logged:
                self._cold_logged = True
                logger.info("%s事件门控：冷启动（尚未收到任何人脸观测）"
                            "⇒ 不放行，等唇动确认", self._tag)
            return self._seg_id, self._pending_action(now)

        lo = self._seg_start_sample - self._hold_samples
        if self._has_speak_in(lo, self._seg_start_sample):
            self._confirm_segment("lip_start")
            self.stats["confirmed_at_start"] += 1
            logger.info("%s事件门控：段#%d 起点前唇动确认（窗口 %.1fs）",
                        self._tag, self._seg_id, self._hold_s)
        return self._seg_id, self._pending_action(now)

    def on_final(self, t0_sample: int, t1_sample: int,
                 wall: Optional[float] = None, *,
                 level: Optional[dict] = None) -> FinalVerdict:
        """``2pass-offline`` / ``is_final`` 的归属判定。

        ``level`` = ``{"peak_db": float|None, "floor_db": float|None}``，
        来自原始 mic 的 100ms 块电平（短句能量画像）。
        """
        now = self._wall(wall)
        t0 = int(t0_sample)
        t1 = max(int(t1_sample), t0 + 1)
        short = (t1 - t0) <= self._short_samples
        peak_db: Optional[float] = None
        floor_db: Optional[float] = None
        if isinstance(level, dict):
            try:
                if level.get("peak_db") is not None:
                    peak_db = float(level["peak_db"])
            except (TypeError, ValueError):
                peak_db = None
            try:
                if level.get("floor_db") is not None:
                    floor_db = float(level["floor_db"])
            except (TypeError, ValueError):
                floor_db = None

        def verdict(action: str, reason: str, *,
                    shadow_drop: bool = False) -> FinalVerdict:
            return FinalVerdict(
                action=action, reason=reason, segment_id=self._seg_id,
                t0=t0, t1=t1, dur_ms=(t1 - t0) * 1000 // SR, short=short,
                peak_db=peak_db, floor_db=floor_db,
                user_level_db=self.user_level_db,
                shadow_drop=shadow_drop,
            )

        def finish(action: str, reason: str, *,
                   shadow_drop: bool = False) -> FinalVerdict:
            self._active = False
            self._seg_confirmed = False
            self._seg_confirm_reason = ""
            self._motion_counted = False
            self._last_final = (t0, t1, now, action)
            return verdict(action, reason, shadow_drop=shadow_drop)

        # ---- 旁路：与 off 完全同义（voice_only / disabled / moving）----
        if self.mode == "off" or self._disabled:
            return finish("post", "off")
        if self._motion:
            return finish("post", "motion")

        # ---- 重复 offline ----
        dup = self._dup_action(t0, t1, now)
        if dup is not None:
            return verdict(dup, "duplicate")

        # ---- 归属判定 ----
        confirmed = self._seg_confirmed
        reason = self._seg_confirm_reason
        if not confirmed and not self._link_alive(now):
            self._note_link(False)
            if self._ever_alive:
                confirmed = True
                reason = "fail_open"
            elif not self._cold_logged:
                self._cold_logged = True
                logger.info("%s事件门控：冷启动（尚未收到任何人脸观测）"
                            "⇒ 不放行，等唇动确认", self._tag)
        if not confirmed:
            lo = t0 - self._final_hold_samples
            hi = t1 + self._lip_tail_samples
            if self._has_speak_in(lo, hi):
                confirmed = True
                reason = "lip_final"
                self.stats["confirmed_final"] += 1

        if confirmed:
            if reason in ("lip_start", "lip_mid", "lip_final"):
                self._learn_peak(peak_db)
            logger.info(
                "%s事件门控：段#%d 确认（%s）[%.2f,%.2f]s dur=%dms "
                "peak=%s 用户电平=%s 噪底=%s",
                self._tag, self._seg_id, reason, t0 / SR, t1 / SR,
                (t1 - t0) * 1000 // SR, _fmt_db(peak_db),
                _fmt_db(self.user_level_db), _fmt_db(floor_db))
            return finish("post", reason)

        # ---- 短句能量兜底（与用户自己已经确认过的电平比）----
        if self._short_level and short and self._level_ok(peak_db, floor_db):
            self.stats["confirmed_short_level"] += 1
            logger.info(
                "%s事件门控：段#%d 短句能量确认 [%.2f,%.2f]s peak=%s "
                "用户电平=%s 噪底=%s",
                self._tag, self._seg_id, t0 / SR, t1 / SR,
                _fmt_db(peak_db), _fmt_db(self.user_level_db),
                _fmt_db(floor_db))
            return finish("post", "short_level")

        if self.mode == "shadow":
            self.stats["would_drop_finals"] += 1
            if short:
                self.stats["would_drop_short"] += 1
            logger.info(
                "%s事件门控(shadow)：段#%d 本应丢弃 [%.2f,%.2f]s "
                "dur=%dms peak=%s 用户电平=%s 噪底=%s",
                self._tag, self._seg_id, t0 / SR, t1 / SR,
                (t1 - t0) * 1000 // SR, _fmt_db(peak_db),
                _fmt_db(self.user_level_db), _fmt_db(floor_db))
            return finish("post", "would_drop", shadow_drop=True)

        # ---- apply：暂挂，等迟到唇动 ----
        deadline = now + (self._short_grace_s if short else self._grace_s)
        self.stats["held_finals"] += 1
        if short:
            self.stats["short_held"] += 1
        self._pending = {
            "t0": t0, "t1": t1, "held_at": now, "deadline": deadline,
            "short": short, "peak_db": peak_db, "confirmed_at": None,
            "seg_id": self._seg_id,
        }
        self._active = False
        self._seg_confirmed = False
        self._seg_confirm_reason = ""
        self._last_final = (t0, t1, now, "hold")
        logger.info(
            "%s事件门控：段#%d 暂挂 final（%s宽限 %.1fs）[%.2f,%.2f]s "
            "peak=%s 用户电平=%s 噪底=%s",
            self._tag, self._seg_id, "短句" if short else "",
            self._short_grace_s if short else self._grace_s,
            t0 / SR, t1 / SR, _fmt_db(peak_db),
            _fmt_db(self.user_level_db), _fmt_db(floor_db))
        return verdict("hold", "held")

    # ------------------------------------------------------------------ #
    #  宽限推进（tick）
    # ------------------------------------------------------------------ #

    def has_pending(self) -> bool:
        return self._pending is not None

    def release_pending(self) -> bool:
        """宽限内被唇动确认后放行。返回 True 表示 session 应下发暂挂 final。"""
        p = self._pending
        if p is None or p.get("confirmed_at") is None:
            return False
        self._pending = None
        self.stats["released_in_grace"] += 1
        self._learn_peak(p.get("peak_db"))
        self._tail_until = 0.0
        logger.info("%s事件门控：段#%d 宽限内迟到唇动 ⇒ 放行",
                    self._tag, p.get("seg_id"))
        return True

    def poll(self, wall: Optional[float] = None) -> str:
        """推进暂挂状态，返回 ``ACT_RELEASE`` / ``ACT_DROP`` / ``ACT_NONE``。"""
        p = self._pending
        if p is None:
            return ACT_NONE
        now = self._wall(wall)
        if p.get("confirmed_at") is not None:
            self._pending = None
            self.stats["released_in_grace"] += 1
            self._learn_peak(p.get("peak_db"))
            self._tail_until = 0.0
            logger.info("%s事件门控：段#%d 宽限内迟到唇动 ⇒ 放行",
                        self._tag, p.get("seg_id"))
            return ACT_RELEASE
        alive = self._link_alive(now)
        if self.mode != "off" and not alive and self._ever_alive:
            self._note_link(False)
            self._pending = None
            self.stats["released_in_grace"] += 1
            self._tail_until = 0.0
            logger.info("%s事件门控：段#%d 人脸链路停摆 ⇒ 失败开放放行",
                        self._tag, p.get("seg_id"))
            return ACT_RELEASE
        if now >= p["deadline"]:
            self._pending = None
            if not (self._active and self._seg_confirmed):
                self._tail_until = now + self._tail_s
            self.stats["dropped_finals"] += 1
            if p.get("short"):
                self.stats["short_dropped"] += 1
            logger.info("%s事件门控：段#%d 宽限到期仍未确认 ⇒ 丢弃，"
                        "尾屏蔽 %.1fs", self._tag, p.get("seg_id"),
                        self._tail_s)
            return ACT_DROP
        return ACT_NONE

    # ------------------------------------------------------------------ #
    #  查询
    # ------------------------------------------------------------------ #

    def policy_mask(self, wall: Optional[float] = None) -> bool:
        """策略上是否应屏蔽（shadow 统计用同一口径）。"""
        if self.mode == "off" or self._disabled or self._motion:
            return False
        now = self._wall(wall)
        alive = self._link_alive(now)
        self._note_link(alive)
        if not alive and self._ever_alive:
            # 曾活过、之后停摆 ⇒ 失败开放：不屏蔽（链路坏了不能把人话堵死）。
            return False
        # 冷启动（从未收到任何人脸观测）不算链路故障 —— 继续按
        # 「没有唇动证据」处理：屏蔽 partial、final 走暂挂。
        if self._active:
            # 已确认的当前段优先于上一段的暂挂/尾屏蔽：用户紧接着开口时
            # 不能因为上一句背景还在宽限期里就被压住。
            return not self._seg_confirmed
        if self._pending is not None:
            return True
        return now < self._tail_until

    def enforcing_mask(self, wall: Optional[float] = None) -> bool:
        """只有 apply 真正屏蔽；shadow 永远 False（行为不变）。"""
        return self.mode == "apply" and self.policy_mask(wall)

    # ------------------------------------------------------------------ #
    #  统一旁路 / 运动模式
    # ------------------------------------------------------------------ #

    def disable(self, source: str = "") -> None:
        """置 off 并清掉全部决策态 —— 与显式 ``off`` 逐项一致。"""
        if self.mode == "off" and not self._disabled:
            return
        self._disabled = True
        self._disabled_source = str(source or "")
        prev = self.mode
        self.mode = "off"
        self._pending = None
        self._active = False
        self._seg_confirmed = False
        self._seg_confirm_reason = ""
        self._tail_until = 0.0
        logger.info("%s事件门控：旁路（原模式 %s，原因 %s）—— "
                    "全部 ASR 结果直接下发", self._tag, prev,
                    self._disabled_source or "disable")

    def reset_profile(self) -> None:
        self._user_levels.clear()

    def set_motion(self, moving: bool,
                   wall: Optional[float] = None) -> str:
        """运动模式：与 ``off`` 同义的运行期旁路。

        ``moving=True`` —— 当前段置 confirmed、暂挂 final 立即放行、尾屏蔽
        清零；之后 ``policy_mask()`` 恒 False。
        ``moving=False`` —— 当前段保持已确认，**下一段**重新要求唇动；
        清空电平画像（位置/距离变了，从下一句重新学）。
        """
        moving = bool(moving)
        if moving == self._motion:
            return ACT_NONE
        self._motion = moving
        if moving:
            self._tail_until = 0.0
            if self._active and not self._seg_confirmed:
                self._confirm_segment("motion")
                if not self._motion_counted:
                    self.stats["motion_segments"] += 1
                    self._motion_counted = True
            if self._pending is not None:
                self._pending = None
                self.stats["released_in_grace"] += 1
                logger.info("%s事件门控：进入运动模式，放行暂挂 final",
                            self._tag)
                return ACT_RELEASE
            return ACT_NONE
        self.reset_profile()
        logger.info("%s事件门控：退出运动模式，下一段起重新要求唇动"
                    "（电平画像已清空）", self._tag)
        return ACT_NONE

    # ------------------------------------------------------------------ #

    def summary(self) -> str:
        s = self.stats
        flags = self.mode
        if self._disabled:
            flags += "·disabled"
        if self._motion:
            flags += "·moving"
        return (f"事件唇动确认[{flags}]: 段 {s['segments']}，"
                f"确认 起点 {s['confirmed_at_start']} / 段中 {s['confirmed_mid']}"
                f" / 段末 {s['confirmed_final']}"
                f" / 短句能量 {s['confirmed_short_level']}，"
                f"暂挂 {s['held_finals']}（放行 {s['released_in_grace']}"
                f" / 丢弃 {s['dropped_finals']}，其中短句 {s['short_dropped']}），"
                f"shadow 本应丢弃 {s['would_drop_finals']}"
                f"（短句 {s['would_drop_short']}），"
                f"失败开放 {s['fail_open_episodes']} 次，"
                f"运动段 {s['motion_segments']}，"
                f"用户电平 {_fmt_db(self.user_level_db)}")


def _fmt_db(v: Optional[float]) -> str:
    return "-" if v is None else f"{v:.1f}dBFS"
