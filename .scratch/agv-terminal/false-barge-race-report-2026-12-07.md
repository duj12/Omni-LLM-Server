# 附和误打断排查报告：IC「先交接」分支与 StartLux 投票的 ~100ms 竞态

- 日期：2026-12-07
- 实例：106:8105（AGV，Lip-Gate）
- 涉及 case：`s-7a4b26803798`（「原来如此」）、`s-f6798c6bd825`（「嗯嗯 好」）
- 证据来源：`orch106-agv-8105.log`、8773 录制 `recordings/20261207T0205*/`、
  编排转储 `orchdump/agv/s-{7a4b26803798,f6798c6bd825}-{raw8.flac,aec.wav}`、
  StartLux `192.168.89.101:8094` 实测

## 结论摘要

**不是 StartLux 服务的问题。** StartLux 对这两句话的判定快而准（backchannel，
置信 0.7~0.8，延迟 ~75ms）。误打断的真实原因是 **IC（vendor
interactioncore）的「先交接」分支存在一个 ~100ms 的竞态**：

1. `barge_class` 探针最早只能在「转写变成有内容的那个 tick」提交；
2. IC 每拍的顺序是 `drain → maybe_schedule → decide`，同拍提交的探针
   结果最早下一拍才到手；
3. `decide()` 的交接分支不等票，当场 `YIELD`；
4. 探针往返 ~75-105ms ≈ 2 个 tick，**票永远慢一步**——
   `YIELD` 之后 99~105ms 才到，而那张票本来足以抑制误打断。

replay 能过是时序相位的偶然：重跑 ASR 后转写落点相对 tick 边界不同，
票恰好在 `decide` 之前被 drain 到。这是竞态，不是线上特例。

## 一、StartLux 本身正常（实测）

从 106 直接调 `POST http://192.168.89.101:8094/v1/systemone`，用
`decision_client.BARGE_CLASS_QUESTION` 原样提问：

| 转写 | playback_active | StartLux 判定 | 置信 | 延迟 |
|---|---|---|---|---|
| 原来如此 | true | backchannel | 0.80 | 80ms |
| 原来如此 | false | backchannel | 0.72 | 81ms |
| 嗯嗯好 | true | backchannel | 0.83 | 72ms |
| 嗯嗯好 | false | backchannel | 0.71 | 72ms |
| 原来是这样的啊 | true | backchannel | 0.79 | 70ms |
| 原来是这样的啊 | false | backchannel | 0.72 | 73ms |
| 举个例子吧（对照） | true | true_interrupt | 0.56 | 73ms |

会话日志里最终回来的票也全是对的：

```
10:05:55.170 StartLux barge_class=backchannel conf=0.74   # 7a4b 原来如此
10:09:09.598 StartLux barge_class=backchannel conf=0.61   # f679 嗯嗯好
10:04:27.968 StartLux barge_class=backchannel conf=0.73   # 5609 原来如此
```

## 二、YIELD 总比正确的票早 ~100ms（关键证据）

按时间把 8105 当天日志里 `IC → YIELD` 与 `StartLux barge_class` 对齐：

```
10:04:26.943 YIELD（5609，原来如此）
10:04:27.046 StartLux barge_class=false_barge conf=0.26   (+103ms)

10:05:53.392 YIELD（7a4b，原来如此）
10:05:53.497 StartLux barge_class=false_barge conf=0.21   (+105ms)

10:09:09.499 YIELD（f679，嗯嗯好）
10:09:09.598 StartLux barge_class=backchannel conf=0.61   (+99ms)
```

对照：投票**来得及**的场次，IC 都能正确利用（没有误伤）：

```
09:59:27.532 YIELD  ← 09:59:27.531 barge_class=true_interrupt 0.65（-1ms）
10:01:34.998 YIELD  ← 10:01:34.997 barge_class=true_interrupt 0.56（-1ms）
10:00:47.640 YIELD  ← 10:00:47.638 barge_class=true_interrupt 0.21（-2ms）
```

注意：交接分支判定 backchannel 的抑制阈值是 **0.0**
（[`policy.py:1519`](../../vendor/interactioncore/interaction/policy.py#L1519)
的 `stamped_backchannel(state, new_key, 0.0)`），
所以即便是上面那张低置信的 `false_barge 0.26 / 0.21`，
**只要早到 100ms 就足以阻止 YIELD**。差别纯粹是时间。

## 三、当时喇叭确实在播（排除「其实播完了」）

用 raw8 的麦克风通道（ch2-5，含喇叭回声）对比 AEC 输出（回声被消掉），
以 100ms 粒度找「mic 有能量、aec 近零」的段：

**s-7a4b26803798**（会话起始 10:05:31.35）

| 会话内时刻 | mic | aec | 判读 |
|---|---|---|---|
| 17.7s | 0.0402 | 0.0000 | 喇叭回声 |
| 19.5s | 0.0247 | 0.0000 | 喇叭回声 |
| 20.4-20.7s | 0.02+ | 0.04/0.017 | **用户「原来如此」** |
| 20.1s | 0.0539 | 0.0001 | 喇叭回声 |
| 21.9s | 0.0617 | 0.0001 | 喇叭回声（YIELD 前 140ms） |

**s-f6798c6bd825**（会话起始 10:08:48.44）

| 会话内时刻 | mic | aec | 判读 |
|---|---|---|---|
| 17.0s | 0.0213 | 0.0000 | 喇叭回声 |
| 18.5s | 0.0215 | 0.0123 | **用户「嗯嗯好」** |
| 19.5s | 0.0491 | 0.0008 | 喇叭回声 |
| 20.0s | 0.0285 | 0.0001 | 喇叭回声 |

两场都是「用户说附和时答案仍在播」，符合 SOP03「附和不停播」的判定前提。

## 四、机制：为什么票必然慢一拍

### 4.1 IC 每拍顺序

`vendor/interactioncore/interaction/runtime.py:330-393`：

```python
probe.drain(self.state.apply_probe)      # ① 只取**已经完成**的探针结果
probe.maybe_schedule(self.state)         # ② 提交新探针（同拍不可能完成）
...                                      #    advance_* 状态推进
action, self._consumed_turn = self.decide_action()   # ③ 决策
```

`DecisionProbe._submit` 用线程池异步请求 StartLux
（[`decision_probe.py:150-184`](../../vendor/interactioncore/interaction/decision_probe.py#L150-L184)），
所以 ② 提交的票最早在下一拍的 ① 才被应用。IC tick 实测 ~50ms，
StartLux 往返 ~75-105ms ⇒ **2 个 tick**。

### 4.2 这两句话的探针只能在最后一刻提交

`maybe_schedule`（[`decision_probe.py:295-308`](../../vendor/interactioncore/interaction/decision_probe.py#L295-L308)）
在 `playback_active` 为 false 时，只有两条触发路径：
`barge_stamp_stale` 或 `handoff_window`。而
`handoff_window`（[`policy.py:803-814`](../../vendor/interactioncore/interaction/policy.py#L803-L814)）
要求 `transcript_content_key` 非空——也就是**转写里出现内容的那一拍**才提交。
答案播完/播报标志掉落后，转写才到 HIGH，探针与 YIELD 决策落在同一拍。

### 4.3 交接分支不等票

`decide()` 的交接分支（[`policy.py:1507-1525`](../../vendor/interactioncore/interaction/policy.py#L1507-L1525)）：

```python
if (
    not is_playing(state)
    and session.answered_since_greet
    and new_key
    and new_key != state.answered_content_key
    ...
    and not stamped_backchannel(state, new_key, 0.0)   # 票**已到**才抑制
    and speech.turn_complete_confidence != Confidence.HIGH
):
    ...
    return Action(ActionType.YIELD, sop="07"), next_consumed   # 立刻交接
```

`handoff_window` 的注释写的是「让探针也在这个窗口问 StartLux：等票回来，
附和就不会触发 YIELD」，但代码里**没有等**——票没到就直接 YIELD，
下一拍票到了也只能落在一个已经 YIELD 过的 turn 上。

### 4.4 首张票常是部分转写的噪声票

失败 case 里第一张票是 `false_barge 0.21~0.34`（部分转写时 StartLux
判成"填充词/噪声"），第二张（全文 final）才是 `backchannel 0.7+`，
间隔 0.9~1.7s。虽然第一张按 0.0 阈值也够用来抑制，但它自己也慢了一拍。

## 五、为什么 replay 能过

replay（`orchestrator_replay.py`）驱动的是**同一条 IC 代码、同一个
StartLux**。差别只在时序：

- replay 重跑 ASR/TTS，转写与 tick 边界的相对相位和线上不同；
- 票恰好能在 `decide` 之前被 `drain` 到，交接分支看到
  `stamped_backchannel` 就 HOLD；
- 这个分支是「差 100ms」的竞态，replay 一次通过不能证明线上安全。

今天 8105 的日志也印证了这一点：同一套逻辑，票早到 1ms 的场次全部
正确，晚到 ~100ms 的场次 3 次里 2 次误打断。

## 六、修复建议（均在 IC vendor 侧，不在 StartLux）

1. **交接分支容忍一拍（推荐）**
   - 在 `decide()` 的 1507-1525 分支里，若当前 `turn_id` + 当前内容 key
     有 in-flight 的 `barge_class` 探针（`DecisionProbe` 暴露
     `has_inflight("barge_class", turn_id, key)`），本拍返回 `HOLD`，
     下一拍再判；
   - 加 2-3 拍（~150ms）的总等待上限兜底，超时照旧 YIELD；
   - 100ms 的交接延迟对 UX 无感，但能把这类误打断压到零。
2. 等价写法：`handoff_window` 里提交探针的那一拍，`decide` 不判 YIELD。
3. 可选优化：`barge_class` 只对完整的 HIGH final 提交，减少
   `false_barge 0.21` 这类部分转写噪声票；配合第 1 条可进一步降低延迟
   敏感性。

## 七、复现与验证方法

- 线上日志对齐（106 上执行）：

  ```bash
  grep -aE "IC → YIELD|StartLux barge_class|pending turn created key=" \
      orch106-agv-8105.log | tail -n 100
  ```

- 喇叭是否在播（返回里 `mic` 有能量、`aec` 近零 = 回声）：

  ```python
  # raw8 ch2-5 下混 vs -aec.wav，按 100ms RMS 对比
  ```

- 修复后验收：同一录制 replay 之外，**必须线上实测**这两句；
  判据是 `YIELD` 与 `barge_class=backchannel` 的相对顺序反转
  （票先到、无 YIELD），或完全没有 YIELD。

## 附：SOP03 判定链路（参考）

- SOP03「附和不停播」：`Session.playback_active=true` 期间，短话轮 +
  `Speech.barge_class=backchannel` ⇒ HOLD，不 YIELD。
- 现行实现把 `barge_class` 交给 StartLux；IC 侧负责「何时问、等多久」。
  本次故障完全发生在「何时问、等多久」这一层。

## 相关代码位置

| 位置 | 作用 |
|---|---|
| [`runtime.py:330-382`](../../vendor/interactioncore/interaction/runtime.py#L330) | IC 每拍 drain → schedule → decide |
| [`decision_probe.py:110-127`](../../vendor/interactioncore/interaction/decision_probe.py#L110) | `barge_class` 探针提交与去重 |
| [`decision_probe.py:283-308`](../../vendor/interactioncore/interaction/decision_probe.py#L283) | 探针触发条件（playback_active / handoff_window） |
| [`policy.py:803-814`](../../vendor/interactioncore/interaction/policy.py#L803) | `handoff_window`（注释声称等票，实际未等） |
| [`policy.py:1507-1525`](../../vendor/interactioncore/interaction/policy.py#L1507) | 「先交接」YIELD 分支 |
| [`playback_barge.py:62-93`](../../vendor/interactioncore/interaction/playback_barge.py#L62) | 播报中按 barge_class 决定是否放弃 |