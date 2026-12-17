"""唇动门控：主说话人没在说时，把上行 ASR 音频换成静音。

**为什么在这一层做**：背景人声的问题不是「识别错了」，而是
「根本不该被识别」。ASR 服务的在线 VAD 现在是 FireRed，源码里明确
忽略 ``vad_energy`` / ``vad_snr``（``firered-vad.cpp`` SetConfig）；
段级能量门只抹文本、不动 ``user_speaking_confidence`` / ``speech_event``
—— 实测把 ``vad_energy`` 从 -100 一路调到 -30，背景段照样
``spk=HIGH ev=speech``。而 CAST-ASD 的 joint-v1 speaking 是
**主说话人**的音视频结论：背景里的人嘴在动，但主说话人没动 ⇒
speaking=False。于是把「没在说」的音频在送 ASR 之前换成零。

**三个硬约束**：

1. **零填充，不丢块、不重复**：送进 ASR 的采样块与输入块**一一对应、
   顺序不变**，任意时刻最多只有 ``preroll`` 那么多音频还压在缓冲里。
   否则 ``AsrClient.ms_to_sample`` / VAD 时间轴整体错位。
   （守恒式：已输出采样 + 缓冲内采样 == 已接收采样。）
2. **前导缓冲（pre-roll）**：唇动观测比声音晚（CAST-ASD 一帧
   ~125ms，还要等结论）。闭门期间不立刻把音频判死，而是保留最近
   ``preroll_ms`` 的真实音频；一旦开门先补发这段，再发实时块 ——
   否则句首必掉。
3. **失败开放（fail-open）**：从来没收到过**任何**人脸观测、或观测
   整个停摆超过 ``stale_ms``（人脸线程卡住/服务挂了）时直接放行。
   ⚠️ 注意区分两种「没人脸」：
     · 观测在流动但 ``valid=False``（正常工作，画面里确实没人）⇒
       **闭门** —— 这恰恰是背景人声的场景（2026-12-02 回放实测：
       背景说话时相机里一直没人脸，放开就全漏过去）；
     · 一条观测都收不到（链路坏了）⇒ 放行 —— 不能把用户语音一起堵死。

门状态：``speaking=True`` 观测会刷新开门时间；最后一次 ``True`` 之后
``hold_ms`` 内保持开门（跨词停顿不切碎）。闭门是纯时间驱动的，不需要
额外的「连续静音」计数。

⚠️ ``hold_ms=0`` 走另一条语义：**以最新一条观测的 ``speaking`` 为准**
（状态锁存，而不是零长度时间窗）。``now - last_speak <= 0`` 在墙钟上
几乎永不成立 —— 25Hz 观测与音频块之间总有几十毫秒间隔，用时间窗实现
「说完立刻闭门」会把门永久关死（2026-12-04 回放实测：开 0 次、99% 置零）。
"""
from __future__ import annotations

import logging
import time
from collections import deque
from typing import Callable, List

import numpy as np

logger = logging.getLogger(__name__)

SR = 16000


class LipAsrGate:
    """按主说话人唇动状态给 ASR 上行音频做静音门控。

    线程模型：与 ``Session`` 同一个 asyncio loop，无锁。``observe()``
    在 ``run_face_signals`` 里调，``process()`` 在 ``run_fanout`` /
    ``_fanout_direct`` 里调。
    """

    MODES = ("off", "shadow", "apply")

    def __init__(self, mode: str = "apply", hold_ms: int = 1000,
                 preroll_ms: int = 600, stale_ms: int = 1500,
                 decide_ms: int = 0,
                 log_interval_s: float = 10.0,
                 clock: Callable[[], float] | None = None) -> None:
        mode = (mode or "off").strip().lower()
        if mode not in self.MODES:
            logger.warning("未知的唇动门控模式 %r，按 off 处理", mode)
            mode = "off"
        self.mode = mode
        #: 可注入时钟 —— 单元测试用假时间，生产用 monotonic。
        self._clock = clock or time.monotonic
        self._hold_s = max(0, int(hold_ms)) / 1000.0
        self._preroll_samples = max(0, int(preroll_ms)) * SR // 1000
        self._stale_s = max(0.2, int(stale_ms) / 1000.0)
        self._log_interval_s = max(1.0, float(log_interval_s))
        #: 换人判定窗口：门从闭到开时先压住 preroll，不立刻 flush；
        #: 上层在这段时间里用人脸/声纹判「换没换人」，再决定切不切。
        #: 0 = 保持老行为（开门立刻 flush）。
        self._decide_s = max(0, int(decide_ms)) / 1000.0
        self._decision_until: float | None = None

        # 人脸观测：``_last_obs_ts`` 记的是**任意**观测（含 valid=False），
        # 用来判断人脸链路是否还活着；``_last_speak_ts`` 只认 valid+speaking。
        self._seen_obs = False
        self._last_obs_ts: float | None = None
        self._last_speak_ts: float | None = None
        #: 最新一条观测的 `valid && speaking`。`hold_ms=0` 时门直接跟它走
        #: （说完立刻闭门），不用时间窗 —— 见模块 docstring。
        self._last_speaking = False

        # 待发缓冲：闭门时只把超过 preroll 的部分以静音发出去，
        # 剩下的真实音频留着等开门补发。
        self._pending: deque[np.ndarray] = deque()
        self._pending_n = 0
        self._was_open = True
        self._last_log_ts = 0.0

        #: 运行期「正在运动」旁路（AGV）：与 off 同义，全部音频放行。
        #: 由 ``Session.set_agv_motion`` 设置；默认关，其他部署无影响。
        self._motion = False
        #: 多人重叠期间强制开门：不让门控把连续音频置零/扣住（ASR 要
        #: 完整音频才能自然断句与做 overlap 检测）。
        self._force_open = False

        # 统计（每场累计；周期日志与收尾日志用）
        self.stats = {
            "in_samples": 0,
            "zero_samples": 0,     # 实际置零（apply）或本应置零（shadow）
            "real_samples": 0,
            "opens": 0,
            "closes": 0,
            "decisions": 0,
        }

    # ------------------------------------------------------------------ #

    @property
    def decision_active(self) -> bool:
        return self._decision_until is not None

    @property
    def decision_deadline(self) -> float:
        return self._decision_until or 0.0

    def observe(self, valid: bool, speaking: bool) -> None:
        """录一次人脸观测。

        ``valid=False``（画面里没人/结论无效）**也刷新观测时间** ——
        它证明人脸链路活着，只是没人在说话；门应该闭着。
        只有 ``valid & speaking`` 才刷新「在说」时间。
        """
        if self.mode == "off":
            return
        now = self._clock()
        self._seen_obs = True
        self._last_obs_ts = now
        self._last_speaking = bool(valid and speaking)
        if valid and speaking:
            self._last_speak_ts = now

    def set_motion(self, moving: bool) -> None:
        """AGV 运动时可能没有人脸：强制开门（与 off 同义的旁路）。

        只影响回滚用的音频门控；``process()`` 会在下一块音频时把缓冲里的
        真实音频补发出去，采样守恒不变。
        """
        self._motion = bool(moving)

    def set_force_open(self, active: bool) -> None:
        """多人重叠（本段已确认）期间强制开门，保证音频连续进 ASR。"""
        self._force_open = bool(active)

    def _is_open(self, now: float) -> bool:
        if self._motion or self._force_open:
            return True                       # 运动中/重叠段不依赖人脸
        if not self._seen_obs or self._last_obs_ts is None:
            return True                       # 一条观测都没有：放行
        if now - self._last_obs_ts > self._stale_s:
            return True                       # 观测停摆：放行
        if self._hold_s <= 0:
            # 不做尾部保留：最新一条观测说不在说 ⇒ 立即闭门。
            return self._last_speaking
        return (self._last_speak_ts is not None
                and now - self._last_speak_ts <= self._hold_s)

    # ------------------------------------------------------------------ #

    def process(self, seg: np.ndarray) -> List[np.ndarray]:
        """喂一段音频，返回**按顺序**要发给 ASR 的块列表。

        ``off``：原样返回一块。
        ``shadow``：原样返回，但按同样规则统计「本应置零」的时长。
        ``apply``：返回真实音频/静音块的混合；所有块长度之和恒等于
        ``seg`` 的长度，音频时间轴不漂移。
        """
        seg = np.asarray(seg).reshape(-1)
        if self.mode == "off" or seg.size == 0:
            return [seg]

        now = self._clock()
        is_open = self._is_open(now)
        self.stats["in_samples"] += seg.size

        if is_open != self._was_open:
            self._was_open = is_open
            if is_open:
                self.stats["opens"] += 1
                # 闭门期间压着真实音频、现在重新开口：先不 flush，进
                # 判定窗口。上层用人脸/声纹判「换没换人」，再决定
                # 先切后发（换人）还是直接发（同一人/超时）。
                # 重叠段强制开门时不要进窗口（整段不切分，音频直接放行）。
                if (self._decide_s > 0 and self._pending_n > 0
                        and not self._force_open):
                    self._decision_until = now + self._decide_s
                    self.stats["decisions"] += 1
                    logger.info(
                        "ASR 唇动门控：进入换人判定窗口 %dms"
                        "（压住 %.2fs 待定）", int(self._decide_s * 1000),
                        self._pending_n / SR)
            else:
                self.stats["closes"] += 1
            logger.info("ASR 唇动门控%s → %s（preroll=%dms hold=%dms）",
                        "（shadow）" if self.mode == "shadow" else "",
                        "开门" if is_open else "闭门",
                        self._preroll_samples * 1000 // SR,
                        int(self._hold_s * 1000))

        if self.mode == "shadow":
            if not is_open:
                self.stats["zero_samples"] += seg.size
            self.stats["real_samples"] += seg.size
            self._maybe_log(now, is_open)
            return [seg]

        # apply：延迟一个 preroll 再判。闭门时把超过 preroll 的头部
        # 以静音发出，真实音频留在缓冲里；开门时整段缓冲补发。
        self._pending.append(seg)
        self._pending_n += seg.size
        out: List[np.ndarray] = []
        # 判定窗口内：继续压住（包括窗口里又闭门的情况），等上层
        # 调用 ``flush_pending()`` 决定这些音频发到哪一段。
        if self._decision_until is not None:
            return out
        if is_open:
            out.extend(self._pending)
            self.stats["real_samples"] += self._pending_n
            self._pending.clear()
            self._pending_n = 0
        else:
            while self._pending_n > self._preroll_samples:
                head = self._pending.popleft()
                self._pending_n -= head.size
                out.append(np.zeros_like(head))
                self.stats["zero_samples"] += head.size
        self._maybe_log(now, is_open)
        return out

    def flush_pending(self) -> List[np.ndarray]:
        """结束判定窗口：按序返回压住的全部真实音频，由上层送 ASR。

        - 判「换人」：上层先发 ``is_speaking=false`` 再调用本方法，这些
          块就成为**下一段**的开头（它们此前从未发送，不重复、不改时间轴）；
        - 判「同一人」或窗口超时：上层不切分，直接把块接在当前段后面。

        同时清除判定状态；``samples_sent`` 只在真正 push 时增加，切点
        仍是门关时的位置。
        """
        out = list(self._pending)
        n = self._pending_n
        self._pending.clear()
        self._pending_n = 0
        self._decision_until = None
        if out:
            self.stats["real_samples"] += n
            self._was_open = True
        return out

    # ------------------------------------------------------------------ #

    def _maybe_log(self, now: float, is_open: bool) -> None:
        if now - self._last_log_ts < self._log_interval_s:
            return
        self._last_log_ts = now
        total = max(1, self.stats["in_samples"])
        if is_open and self.stats["closes"] == 0:
            return                        # 一直开着：不刷屏
        logger.info(
            "ASR 唇动门控%s：置零 %.1fs / 共 %.1fs（%.0f%%），开 %d 次 / 关 %d 次",
            "（shadow）" if self.mode == "shadow" else "",
            self.stats["zero_samples"] / SR, total / SR,
            100.0 * self.stats["zero_samples"] / total,
            self.stats["opens"], self.stats["closes"])

    def summary(self) -> str:
        total = max(1, self.stats["in_samples"])
        return (f"唇动门控{self.mode}: 置零 {self.stats['zero_samples'] / SR:.1f}s"
                f" / {total / SR:.1f}s"
                f"（{100.0 * self.stats['zero_samples'] / total:.0f}%），"
                f"开 {self.stats['opens']} 次 / 关 {self.stats['closes']} 次")
