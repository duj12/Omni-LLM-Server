"""唇动切分门控：「多模态判定主说话人已停下」→ 让 ASR 段提前收尾。

编排层每收到一帧人脸观测（25Hz，``FaceObservation``）就喂进来一次；返回
``True`` 表示「现在该给 ASR 发 ``is_speaking=false``，把当前 VAD 段收尾」。
之后音频继续送，服务端从下一段重新识别。

## 为什么需要它

纯 VAD 断句只听「能量停了多久」。两种现场情况它必然错：

  · 用户说完一句、背景里另一个人（送货员/同事）马上接话：
    能量不断，VAD 把两句话合成一段 → 转写串话、turn_complete 打在错的地方；
  · 用户说完后笑了/环境有持续噪声：VAD 迟迟不关，turn_complete 要等很久。

8773（CAST-ASD，``speaking_contract=joint-v1``）给的是**主说话人**的
音视频联合结论：背景人说话、播报回声都不会让它 ``speaking=true``。

## 三场录制复盘出来的规则（probe_tools/lip/*.log，2026-12-01）

  · **武装**：本 ASR 段内必须先看到主说话人持续说话 ``arm_ms`` 才允许切。
    没有这道闸，「只有背景人说话」「人脸丢了」的段一开就会被切。
  · **触发**：武装后，主说话人连续 ``silence_ms`` 没说话（且该帧
    ``valid``）→ 切。
  · **不能再叠长确认窗**：8773 的 postproc 已有 ``hold_frames=3``（≈120ms）
    平滑，停顿只有 0.4~0.5s 时再多等 100ms 就会切进下一句话（实测 f712：
    7.9s 切是干净的，8.0s 就切进笑声、多出一个垃圾段）。
  · **valid=False 不算沉默**：扭头/出画/逆光时 ``speaking`` 也是 false，
    那不是「说完了」的证据，不推进静音计数。
  · 切一次后冷却 ``cooldown_ms``，并重新武装。
  · 只在 **ASR 段活跃**（收到过 ``2pass-online``、尚未收到 ``2pass-offline``）
    时工作：段已经关了还发 false，会得到一个空文本 final，把刚推出去的
    高置信快照清掉。

⚠️ 时间用**会话采样轴**（``FaceObservation.t``）而不是帧数：视频实际
帧率会在 12~25Hz 之间浮动（8773 单帧 80ms 时限流），按帧数算时长会漂。

## ⚠️ 2026-12-01 回放实测：结论本身随喂帧率变化

上面的规则和切点是在**逐帧（25Hz，每帧 40ms 音频）**下标定的。但真实
管线里 8773 只看到 **~10Hz** 的帧（``FaceWorker`` 的 ``in=566/processed=227``
—— 每帧一次 HTTP detect 要 80~110ms，跟不上 20~25fps 的输入），且每帧
携带 100~300ms 的音频。同一段 ``s-02bf67463f01``（目标句真实在 11.12s
停嘴、背景人 11.3s 接话）用探针按不同 stride 重放，8773 的 ``speaking``
在这三种有效帧率下的结束时刻：

  · 25.0Hz（40ms/帧）：11.12s
  · 12.5Hz（80ms/帧）：11.76s
  ·  8.3Hz（120ms/帧）：12.60s

即 **有效帧率越低，``speaking=false`` 到得越晚**（8773 内部按块/帧做
平滑，我们这边无法补偿）。10Hz 下晚 ~1s，切点已经落进背景人的话里，
所以 ``run_orch_agv.sh`` 默认 ``shadow``：先观察日志里的 ``t=``，等
有效帧率或服务端时延解决后，再 ``ORCH_LIP_CUT=apply``。

## ⚠️ 2026-12-03：静音 40ms 太短，会把句尾残段切出来

回放 ``s-6135b3b2a0df`` 时，用户说完后的尾音（呼吸/回声，peak 比用户低
10~20dB）在 ``is_speaking=false`` 之后被单独识别成一段，离线模型在
这 0.3~0.6s 的低信噪段上幻觉出 ``Hello。`` / ``你。``，把回答的话轮
抢掉。40ms 的静音窗意味着「用户刚停 40ms」就切，正好把这段尾巴切出去。

改为：

  · **静音窗 300ms**（``run_orch_agv.sh`` 的 ``ORCH_LIP_CUT_SILENCE_MS``
    默认值；``Settings`` 缺省仍是 40ms）：短暂的尾 False 不再切，VAD 自己
    收句；背景人立即接话时唇动持续 False，300ms 仍能切（``s-02bf``：
    11.12 停、11.3 背景接话、11.44 切分，背景段被正确丢弃）。
  · **final 归属窗 800ms**（``ORCH_LIP_CUT_POST_FINAL_MS``）：刚出 final
    后的短暂 speaking=False 属于这句 final；``t1`` 之前的 speaking 也
    不会拿去武装新段（``final_seen``）。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

SR = 16000

logger = logging.getLogger(__name__)


class LipCutGate:
    """纯状态机（不碰网络、不碰日志），便于离线单测。"""

    def __init__(self, *, arm_ms: int = 240, silence_ms: int = 40,
                 cooldown_s: float = 0.8, post_final_ms: int = 800,
                 switch_ms: int = 200, sr: int = SR) -> None:
        self._arm_samples = max(0, int(arm_ms) * sr // 1000)
        self._silence_samples = max(0, int(silence_ms) * sr // 1000)
        self._switch_samples = max(0, int(switch_ms) * sr // 1000)
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._post_final_s = max(0.0, float(post_final_ms) / 1000.0)
        self._active = False
        self._armed = False
        self._speak_t0: Optional[int] = None
        self._silent_t0: Optional[int] = None
        self._last_fire = float("-inf")
        # ---- 主说话人切换（多脸）----
        # 同一段里 primary 从 A 换成 B 时，不用等 A 静音够长时间：
        # B 持续说话 ``switch_ms`` 就直接收尾上一段。key 用
        # ``primary_track_id``（8775 robot-multi-v2），退化用 track_id。
        self._cur_key: Optional[str] = None
        self._switch_t0: Optional[int] = None
        #: 最近一次返回 True 的原因："silence" / "switch"（日志用）
        self.last_reason = ""
        # ---- 「刚出一个 final」的归属窗口 ----
        # 用户说完后 CAST-ASD 的 speaking 还会再迟一小段 False；这段 False
        # 属于**刚刚的 final**，不是「下一段也结束了」的证据。
        self._post_final = False
        self._final_t1 = -1
        self._final_wall = float("-inf")

    # ------------------------------------------------------------------ #

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def active(self) -> bool:
        return self._active

    def segment_started(self) -> None:
        """ASR 段变为活跃（收到本段第一条 ``2pass-online``）。"""
        self._active = True
        self._armed = False
        self._speak_t0 = None
        self._silent_t0 = None
        self._cur_key = None
        self._switch_t0 = None

    def segment_closed(self) -> None:
        """ASR 段已收尾（``2pass-offline`` / ``is_final``）。"""
        self._active = False
        self._armed = False
        self._speak_t0 = None
        self._silent_t0 = None
        self._cur_key = None
        self._switch_t0 = None

    def final_seen(self, t1_sample: int, now: Optional[float] = None) -> None:
        """ASR 刚产出一个 final（音频结束于 ``t1_sample``）。

        之后很短的一段 ``speaking=False`` 是**这句 final 的尾巴**（唇动
        结论有滞后），不能拿来当「新段也说完」的切分依据；``t1`` 之前的
        speaking 也不能用来武装新段。只有**音频时间在 t1 之后**重新开口，
        或归属窗口（``post_final_ms``）过去，才恢复正常判定。
        """
        self._final_t1 = max(self._final_t1, int(t1_sample))
        self._final_wall = time.monotonic() if now is None else float(now)
        self._post_final = True
        self._armed = False
        self._speak_t0 = None
        self._silent_t0 = None
        self._switch_t0 = None

    def step(self, t: int, valid: bool, speaking: bool,
             speaker_key: Optional[str] = None,
             now: Optional[float] = None) -> bool:
        """喂一帧观测。返回 ``True`` = 现在该切。"""
        now = time.monotonic() if now is None else float(now)
        # ---- 刚出 final：紧随其后的 false / 之前的 speaking 都归它 ----
        if self._post_final:
            if now - self._final_wall > self._post_final_s:
                self._post_final = False
            elif speaking and int(t) > self._final_t1:
                self._post_final = False       # 真正的新开口
            else:
                return False                  # 这一帧沿用上一段 final 的归属
        if not self._active:
            return False
        if now - self._last_fire < self._cooldown_s:
            return False
        if not valid:
            # 看不到脸：不把 speaking=false 当结论，也不推进静音计时
            return False
        t = int(t)
        if speaking:
            self._silent_t0 = None
            # ---- 主说话人切换：新 key 持续说话 switch_ms → 直接切 ----
            key = str(speaker_key) if speaker_key not in (None, "") else None
            if key is not None:
                if self._cur_key is None:
                    self._cur_key = key
                    self._switch_t0 = None
                elif key != self._cur_key:
                    if self._switch_samples <= 0:
                        self._cur_key = key
                    elif self._switch_t0 is None:
                        self._switch_t0 = t
                    elif (self._armed
                          and t - self._switch_t0 >= self._switch_samples):
                        self.last_reason = "switch"
                        return True
                else:
                    self._switch_t0 = None
            if self._speak_t0 is None:
                self._speak_t0 = t
            if (not self._armed
                    and t - self._speak_t0 >= self._arm_samples):
                self._armed = True
            return False
        # valid 且不说话
        self._speak_t0 = None
        self._switch_t0 = None
        if not self._armed:
            return False
        if self._silent_t0 is None:
            self._silent_t0 = t
            if self._silence_samples <= 0:
                self.last_reason = "silence"
            return self._silence_samples <= 0
        if t - self._silent_t0 >= self._silence_samples:
            self.last_reason = "silence"
            return True
        return False

    def fired(self, now: Optional[float] = None) -> None:
        """已经切了（或 shadow 记了一笔）：进冷却、重新武装。"""
        self._last_fire = (time.monotonic() if now is None else float(now))
        self._armed = False
        self._speak_t0 = None
        self._silent_t0 = None
        self._cur_key = None
        self._switch_t0 = None


class SpeakingFaceTracker:
    """按**逐脸** ``speaking`` 判断「换人」，与静音时长无关。

    纯时间阈值分不开两种现场：

      · 同一个人说完一句停顿 0.5s 继续 —— 切了就是碎句；
      · A 说完、B 立刻接话，中间只有 0.3~0.5s —— 不切就是串话。

    两者时长同量级，所以改用身份：记住**上一张在说话的脸**，若它已经
    不说了、而现在说话的是另一张脸，就是换人。

    ``update(speaking_tracks, primary)`` 返回 ``None``（不切）或新的说话人
    track（换人，该切）。规则：

      · 本帧没有人在说（A 刚停/停顿中）→ ``None``，记住的仍是 A；
      · A 恢复说话（同一 track）→ ``None``（抖动/停顿不切）；
      · A 还在说、B 也开始说（交叠）→ ``None``；
      · A 不说了、B 在说 → 返回 B；
      · ``primary`` 可用时只认它；**primary 过期/缺失但只有一张脸在说**
        时也按这张脸切 —— 8775 的 ``primary_track_id`` 比 ``speaking``
        晚 0.2s 左右，等它会错过唇动门控的 preroll 窗口。
      · 多张脸同时在说且 primary 不可用 → 不猜（``None``）。

    ⚠️ 调用方只在**顶层 ``speaking=true``** 的帧喂 ``speaking_tracks``：
    旁听者说话时顶层是 false，否则会被当成换人。
    """

    def __init__(self) -> None:
        self.last: Optional[str] = None

    def update(self, speaking_tracks, primary=None) -> Optional[str]:
        tracks = [str(t) for t in speaking_tracks if t not in (None, "")]
        if not tracks:
            return None
        prim = None if primary in (None, "", -1) else str(primary)
        if prim is not None and prim in tracks:
            cand = prim
        elif len(tracks) == 1:
            cand = tracks[0]
        else:
            # 多张脸同时在说且 primary 不可用：无法判断谁是主说话人。
            return None
        prev = self.last
        if prev is not None and prev in tracks:
            # 交叠：两只脸都被标成在说（换人瞬间 8775 常见）。保持旧
            # 说话人，别让并发的另一张脸把基线改写掉。
            return None
        self.last = cand
        if prev is None or prev == cand:
            return None
        return cand

    def reset(self) -> None:
        self.last = None


@dataclass
class FaceArbiterResult:
    """``FaceSpeakerArbiter.update`` 的返回值。"""
    #: 确认换人时的新说话人 track（同一帧最多一次）；否则 None。
    switch: Optional[str] = None
    #: 本段内第一次确认多人重叠（同一段只报一次）。
    overlap_started: bool = False
    #: 本段内是否出现过确认重叠（段内粘滞：直到 ``reset()``）。
    overlap_seen: bool = False


class FaceSpeakerArbiter:
    """按**逐脸** speaking 判定换人 / 多人重叠（robot-multi-v2）。

    与旧的 ``SpeakingFaceTracker`` / ``FaceSwitchVerdict`` 的区别：

      · **不信 primary_track_id**：8775 在重叠时 primary 每 40~80ms 在
        两张脸之间跳；只认 ``faces[].speaking`` 的每张脸状态。
      · **换人必须是「A 闭嘴保持 → 另一张脸持续成为唯一说话者」**：
        A 不在 speaking 集合里至少 ``close_hold_ms``；另一张脸 T 持续
        单独说话 ``switch_confirm_ms`` 才报换人。同一个人停顿恢复、短于
        overlap_confirm 的双 speaking 抖动都不切；持续双 speaking 走
        overlap 分支。
      · **两人同时 speaking → overlap**：持续 ``overlap_confirm_ms`` 判
        多人重叠；一旦本段出现确认重叠，**本段不再给换人 verdict**
        （整段交给 ASR 自然断句，编排层用 host overlap 覆盖状态）。
      · ``valid=False``（画面里没人/结论无效）暂停推进，不当作闭嘴证据。

    调用方只在多脸协议（``FaceObservation.faces is not None``）下使用；
    8768/8773 单人脸旧协议仍走原逻辑。
    """

    def __init__(self, *, overlap_confirm_ms: int = 160,
                 close_hold_ms: int = 160,
                 switch_confirm_ms: int = 160,
                 sr: int = SR) -> None:
        self._overlap_confirm = max(0, int(overlap_confirm_ms)) * sr // 1000
        self._close_hold = max(0, int(close_hold_ms)) * sr // 1000
        self._switch_confirm = max(0, int(switch_confirm_ms)) * sr // 1000
        self.current: Optional[str] = None
        self.overlap_seen = False
        #: 最近一帧是否处于已确认的多人重叠（供段边界判断重叠是否跨段延续）。
        self.overlap_now = False
        self._overlap_since: Optional[int] = None
        #: current 最后一次出现在 speaking 集合之后的第一个「缺席」帧时刻。
        self._current_false_since: Optional[int] = None
        self._cand: Optional[str] = None
        self._cand_since: Optional[int] = None

    def reset(self) -> None:
        """新 ASR 段开始：清空说话人/重叠/时间计数（保留配置）。"""
        self.current = None
        self.overlap_seen = False
        self.overlap_now = False
        self._overlap_since = None
        self._current_false_since = None
        self._cand = None
        self._cand_since = None

    def update(self, t: int, valid: bool, speaking_tracks,
               primary=None) -> FaceArbiterResult:
        t = int(t)
        tracks = {str(x) for x in speaking_tracks if x not in (None, "")}
        if not valid:
            return FaceArbiterResult(overlap_seen=self.overlap_seen)

        # ---- 多人同时说话 → overlap（确认前当抖动忽略）----
        if len(tracks) >= 2:
            if self._overlap_since is None:
                self._overlap_since = t
            confirmed = (self._overlap_confirm <= 0
                         or t - self._overlap_since >= self._overlap_confirm)
            if confirmed:
                started = not self.overlap_seen
                self.overlap_seen = True
                self.overlap_now = True
                if started:
                    logger.info(
                        "人脸仲裁：多人重叠（tracks=%s）—— 本段不切分，"
                        "交给 ASR 自然断句", sorted(tracks))
                self._cand = None
                self._cand_since = None
                return FaceArbiterResult(
                    overlap_started=started, overlap_seen=True)
            # 未确认的短暂双 speaking：不推进换人状态（不重置闭嘴计时 /
            # 候选；下一帧单脸仍可继续累计）。
            self.overlap_now = False
            return FaceArbiterResult(overlap_seen=self.overlap_seen)
        self._overlap_since = None
        self.overlap_now = False

        # 本段已经确认过重叠 ⇒ 直到段结束都不再切。
        if self.overlap_seen:
            if len(tracks) == 1:
                self.current = next(iter(tracks))
            return FaceArbiterResult(overlap_seen=True)

        result = FaceArbiterResult(overlap_seen=False)
        if not tracks:
            if self.current is not None and self._current_false_since is None:
                self._current_false_since = t
            self._cand = None
            self._cand_since = None
            return result

        # ---- 单张脸在说 ----
        T = next(iter(tracks))
        if self.current is None:
            self.current = T
            self._current_false_since = None
            self._cand = None
            self._cand_since = None
        elif T == self.current:
            # 同一个人继续/停顿后恢复：不切
            self._current_false_since = None
            self._cand = None
            self._cand_since = None
        else:
            # current 不在这帧的 speaking 集合里：开始/继续闭嘴计时。
            if self._current_false_since is None:
                self._current_false_since = t
            closed_held = (
                self._close_hold <= 0
                or t - self._current_false_since >= self._close_hold
            )
            if self._cand != T:
                # 新的候选人（例如 8775 换人瞬间一帧双 speaking 后只剩
                # 新脸）：立刻开始计时，不能因为闭嘴保持窗未满就把这次
                # False→True 边沿吞掉。
                self._cand = T
                self._cand_since = t
            cand_held = (
                self._switch_confirm <= 0
                or t - self._cand_since >= self._switch_confirm
            )
            if closed_held and cand_held:
                result.switch = T
                self.current = T
                self._current_false_since = None
                self._cand = None
                self._cand_since = None
        return result


class FaceSwitchVerdict:
    """判定窗口内的人脸投票：候选脸持续 ``confirm_ms`` 才判「换人」。

    8775 在换人瞬间会把两只脸同时标成 speaking，``primary`` 也会每
    40~80ms 来回跳。所以不能一帧就信：候选必须**连续**是同一张新脸
    （且上一张说话的脸已经不在说话集合里）超过 ``confirm_ms``。
    """

    def __init__(self, confirm_ms: int = 160, sr: int = SR) -> None:
        self._confirm = max(0, int(confirm_ms)) * sr // 1000
        self._cand: Optional[str] = None
        self._t0: Optional[int] = None

    def reset(self) -> None:
        self._cand = None
        self._t0 = None

    def update(self, t: int, speaking_tracks, primary,
               prev_speaker: Optional[str]) -> Optional[str]:
        tracks = [str(x) for x in speaking_tracks if x not in (None, "")]
        if not tracks:
            self._cand = None
            self._t0 = None
            return None
        prim = None if primary in (None, "", -1) else str(primary)
        if prim is not None and prim in tracks:
            cand = prim
        elif len(tracks) == 1:
            cand = tracks[0]
        else:
            self._cand = None
            self._t0 = None
            return None
        if prev_speaker is None or cand == prev_speaker:
            self._cand = None
            self._t0 = None
            return None
        if cand != self._cand:
            self._cand = cand
            self._t0 = int(t)
            if self._confirm <= 0:
                return cand
            return None
        if self._t0 is not None and int(t) - self._t0 >= self._confirm:
            return cand
        return None
