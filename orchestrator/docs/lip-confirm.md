# 事件级唇动确认（ASR VAD 段归属）

## 解决的问题

AGV 小车（106:8103）上，背景同事说话会被 ASR 识别，产生
`user_speaking_confidence=HIGH` / `speech_event=speech`，InteractionCore 据此
挡住 INSERT，用户的问题得不到回复。

音频门控（`ORCH_ASR_LIP_GATE=apply`，见 `orchestrator/asr/lip_gate.py`）能从
源头静音背景，但用户语音也要等唇动开门 —— 前导缓冲 + 唇动起说时延叠加，
短句容易被拖慢。

本模块把「是不是主说话人」的判断从**音频层**移到**事件层**：

```
音频  ── 始终真实、不缓冲、不置零 ──────────────► ASR（时间轴与无门控一致）
ASR   ── 自己的 VAD 划段：首条 2pass-online → offline/is_final
唇动  ── 只回答：这一段是不是主说话人说的？
转发  ── 已确认段：partial/final/turnsense/state 正常下发
          未确认段：全部压住，IC 只看到「静音快照」
```

实现见 `orchestrator/asr/lip_confirm.py`。

## 统一开关

全系统只有一个开关，三态：

| `ORCH_LIP_CONFIRM` | 语义 |
|---|---|
| `off` | 不看 lip_speaking，全部 ASR 结果原样下发 |
| `shadow` | 只看不拦，按同一规则统计「本应丢弃」 |
| `apply` | 停止状态且有人脸时，要求唇动确认后才下发 |

生效模式由三元组推导，**旁路只有一条代码路径**：

```
effective = "off" if (配置 off / 感知模式没有人脸 / moving)
            else 配置值
```

- **大屏 voice_only（8102）**：`perception_mode=voice_only` ⇒ 自动旁路，
  不需要新增任何配置；即使误配 `apply` 也不生效。
- **AGV 运动**：`moving=true` ⇒ 运行时旁路；停止后下一段重新要求唇动。

## 短句能量兜底

CAST-ASD 的 `speaking` 结论有 1~2s 延迟，1~2 个字的短句可能整段都不翻转。
以**本会话已被唇动确认过的用户语音电平**（最近 5 段的中位数）为参照：

- 短句（≤ `SHORT_MS`）峰值落在 `用户电平 ± LEVEL_TOL_DB` 且高于
  `自适应噪底 + FLOOR_MARGIN_DB` ⇒ 判为主说话人，final 到达时**立即放行**；
- 没有画像（会话第一句）时退回绝对门限 `COLD_DBFS`；
- 能量模糊的短句暂挂 `SHORT_GRACE_MS` 等迟到唇动，仍无证据则丢弃；
- 只学**唇动确认**的段，能量确认不污染画像；运动状态切换时清空重学。

局限：与用户音量相当的背景人说话无法区分（除非声纹）；用户距离变化过大时
画像会失准。协议/环境变量见下表。

## 环境变量（默认值即 AGV 脚本里的值）

| 变量 | 默认 | 含义 |
|---|---|---|
| `ORCH_LIP_CONFIRM` | `off`（AGV 脚本 `shadow`） | off / shadow / apply |
| `ORCH_LIP_CONFIRM_HOLD_MS` | 2500 | 首条 online 之前多久内的唇动算段证据 |
| `ORCH_LIP_CONFIRM_FINAL_HOLD_MS` | 800 | final 的 t0 之前多久的唇动算证据 |
| `ORCH_LIP_CONFIRM_LIP_TAIL_MS` | 1000 | final 的 t1 之后多久的唇动算证据 |
| `ORCH_LIP_CONFIRM_GRACE_MS` | 600 | 未确认长段 final 暂挂多久 |
| `ORCH_LIP_CONFIRM_TAIL_MS` | 1500 | 丢弃后继续屏蔽多久 |
| `ORCH_LIP_CONFIRM_STALE_MS` | 1500 | 人脸观测停摆多久 ⇒ 失败开放 |
| `ORCH_LIP_CONFIRM_SHORT_MS` | 1200 | 短句阈值 |
| `ORCH_LIP_CONFIRM_SHORT_GRACE_MS` | 2500 | 模糊短句暂挂多久 |
| `ORCH_LIP_CONFIRM_LEVEL_TOL_DB` | 6.0 | 与用户电平的允许偏差 |
| `ORCH_LIP_CONFIRM_COLD_DBFS` | -45.0 | 无画像时的绝对门限 |
| `ORCH_LIP_CONFIRM_FLOOR_MARGIN_DB` | 10.0 | 高于噪底多少才允许能量确认 |
| `ORCH_LIP_CONFIRM_PROFILE_N` | 5 | 电平画像滚动窗口 |
| `ORCH_AGV_MOTION` | 空 | 静态兜底：`1` = 会话初始即旁路 |

## 客户端协议：运动信号

```json
{"type": "set_motion", "moving": true}
```

- 连接后先发当前状态；运动/停止切换时各发一次。
- 每 5s 的 `client_stats` 可带 `"moving": <bool>`，服务端用它自愈
  （漏发 `set_motion` 时最多 5s 纠正）。
- 客户端协议是 JSON；服务端也容忍 `"true"/"false"/"1"/"0"` 字符串。

## 回滚

- 事件门控：`ORCH_LIP_CONFIRM=off`（或 `shadow` 观察）。
- 音频门控：`ORCH_ASR_LIP_GATE=apply`（代码与 env 全部保留）；运动时自动放行。

## 日志与收尾统计

每段一行 INFO：

```
[事件门控] 段#N 确认（lip_start/lip_mid/lip_final/short_level/motion/fail_open）
[事件门控] 段#N 暂挂 final（宽限 Xs）
[事件门控] 段#N 宽限到期仍未确认 ⇒ 丢弃，尾屏蔽 Ys
[事件门控(shadow)] 段#N 本应丢弃 ...
```

都带 `peak_db / 用户电平 / 噪底 / dur_ms / text`，用于校准阈值。

`summary()` 输出：段数、各确认路径计数、暂挂/放行/丢弃、shadow 本应丢弃、
失败开放次数、运动段数、当前用户电平。
