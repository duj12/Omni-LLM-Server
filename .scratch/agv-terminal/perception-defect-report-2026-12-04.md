# 感知侧问题反馈：人脸 speaking 漏判 & ASR 噪声句过置信

**日期**：2026-12-04
**来源**：AGV TDD 全量回放（8116，in-process IC，`ORCH_LIP_CONFIRM=apply`）
**性质**：两条失败均可复现，且都能追到**感知输入**（人脸 / 音频），
不是 InteractionCore（IC）的决策逻辑问题。IC 在现有输入下的行为符合
本期规则，因此不再改 IC；请感知侧定位。

- **A. 人脸感知（CAST-ASD，`192.168.89.106:8773`）**：
  `agv-A07-2` 的插话句在 9 次回放里 4 次整段没有 `speaking=True`，
  导致 ASR final 被宿主唇动门控丢弃，IC 收不到该句 → 不 YIELD。
  详见同目录 `a07-2-lip-flaky-report-2026-12-03.md`。
- **B. 音频 / ASR 感知**：`agv-01-2` 中噪声污染的转写仍给
  `asr_confidence=HIGH`、`turn_complete=HIGH`，IC 按规则直接作答，
  没有触发 SOP01「请再说」。AEC 检测到的突发噪声也没有随该句到达 IC。

---

## A. 人脸感知：`agv-A07-2` speaking 漏判

**素材**：`test_data/agv/s-2f33e8eba714-raw.mkv`（固定回放）

### 现象

同一素材连续 9 次回放：5 PASS / 4 FAIL。9 次的 ASR final 窗口
`t0` 全部是 **17.41s**，文本 `我不想听了。`、时长 1350ms 完全一致；
差别只在人脸服务有没有在这句期间报 `speaking=True`。

| 会话 | 门控结果 | 结果 |
|---|---|---|
| `4b41182442ec` | 宽限 0.6s 到期丢弃 | FAIL |
| `b09f13f2244a` | `lip_start [17.41,18.66]` | PASS |
| `df92e3a02c0e` | `lip_start [17.41,18.45]` | PASS |
| `34c2b4ba6dbe` | `lip_start [17.41,18.77]` | PASS |
| `7f8938503200` | `lip_start [17.41,18.75]` | PASS |
| `dc41e21af43d` | 宽限到期丢弃 | FAIL |
| `38df16ef8f2a` | 宽限到期丢弃 | FAIL |
| `ef66b49aa0f0` | `lip_start [17.41,18.77]` | PASS |
| `c062d66e4110` | 宽限到期丢弃 | FAIL |

- 失败轮次 16.0–27.9s 的人脸采样**全部 `唇动=SILENT`**；
  通过轮次在 18.2–18.8s 有 `唇动=说话中`。
- 同一场里前一句更响的问题（peak=-24.3dBFS）每次都能确认，
  只有这句较轻的插话会丢。
- 失败在 22:04–22:06 成簇（4 次里 3 次失败，中间一次通过），
  更像服务状态/负载相关，不是随机。

### 原始音频（排除 ASR 窗错位）

| 片段 | RMS | 峰值 |
|---|---|---|
| 前一句问题（8.94–11.14s） | -33.2 dBFS | -15.7 dBFS |
| 插话（17.6–18.35s） | **-40.1 dBFS** | **-28.3 dBFS** |
| 语音前背景（14.0–17.5s） | -49.8 dBFS | -34.1 dBFS |

插话比前一句低约 7dB（RMS）/ 12dB（峰值）；ASR 的 `[17.41,18.77]`
与真实发声吻合，宿主门控窗 `[16.6,20.3]` 完整覆盖，不存在时间窗错位。

### 请确认

1. 这段 1.35s、约 -40dBFS 的近端语音，`speaking` 为何偶发整段不翻转？
   能否给出该段的输入与 speaking 概率曲线？
2. `speaking_contract=joint-v1` 对低电平近端语音的门限是多少？
   是否依赖音频能量？
3. 8773 的结论对喂帧率敏感（历史记录：25Hz/12.5Hz/8.3Hz 下结论时间
   相差 ~1.5s），回放有效帧率约 10Hz，该段是否落在结论延迟边界？
4. `speaking` 的时间戳是否是「该帧对应音频的会话采样轴」，而不是
   「结论产生时刻」？宿主按采样轴与 ASR `t0/t1` 对齐。

> 完整日志、复现命令见 `a07-2-lip-flaky-report-2026-12-03.md`。

---

## B. 音频 / ASR 感知：`agv-01-2` 噪声句过置信

**素材**：`test_data/agv/s-98b270813401-raw.mkv`
**用例预期**：噪声盖住关键词时，IC 判「抱歉，能请您再说一遍吗？」
（SOP01），不猜测作答。

### 实际发生（会话 `50b48aa8bae4`）

ASR 把这段请求切成 3 个 final，并对每个都给了 HIGH 置信：

| 段 | 时间窗 | 文本 | 置信 / 完成 | IC 动作 |
|---|---|---|---|---|
| #1 | [6.27,10.13] | `你好，我需要你帮我订一张12月世9号。` | 说HIGH 信HIGH 完HIGH | **ANSWER** |
| #2 | [10.54,12.04] | `到时候去。` | 说HIGH 信HIGH 完HIGH | YIELD / 丢弃待答 |
| #3 | [12.28,13.90] | `上海小学机票。` | 说HIGH 信HIGH 完HIGH | **ANSWER** |

- 决策链：`asr_confidence=HIGH`、`overlap=False`、AEC SNR 中位数 7.6dB
  （IC 阈值 `snr_low_db=5.0`）、无省略号/纯标点 → `hearing_doubt=False`
  → 不问 StartLux repair → `expects_reply=yes (0.96)` → 直接 ANSWER。
- 转写本身被噪声污染：`12月世9号`、`上海小学机票` 均非用户真实语义；
  一句话被拆成三段，IC 逐段作答（其中 `到时候去。` 还触发了一次 YIELD）。
- ASR final 自报 `SNR41.5`（基于降噪后音频），与宿主 AEC 的 7.6dB
  相差很大；宿主的 `noise.burst` 在 final 快照里是 `None`。

### 突发噪声证据

AEC 感知在 **21:33:10.9–21:33:15.1**（约音频 3.4–7.6s）连续报
`burst=True/click|pop`，与段#1（6.27–10.13s）的前 ~1.3s 重叠。
但宿主只聚合并下发「当前音频位置前 2.5s」的突发，final 到达时
（约 10.3s）窗口已过期：

```
21:33:14.814  AEC 感知: snr=9.7dB burst=True/click 窗口=7
21:33:17.849  段#1 确认（lip_mid）[6.27,10.13]s
21:33:17.864  感知字段: ... snr=7.6 overlap=False ... 突发=None
21:33:18.068  IC → ANSWER
```

即：噪声确实发生过，但没有作为「该句被噪声污染」的证据到达 IC。

### 请确认 / 建议

1. **置信度校准**：噪声掩蔽下产生 `12月世9号`、`上海小学机票` 这类
   文本时，`asr_confidence` / `turn_complete` 是否应降级？若这类 final
   能给 LOW（或带 `noise_masked` 标记），IC 在持续 800ms 的听感存疑后
   就会发起 SOP01。
2. **句内噪声元数据**：final 能否携带「该段是否被突发噪声覆盖」或
   「原始近端 SNR」（而不是降噪后的 41.5dB）？这是 IC 判定「噪声太大」
   的唯一可靠来源。
3. **分句稳定性**：同一句请求被切成 3 个 final（`…12月世9号。` /
   `到时候去。` / `上海小学机票。`），无话轮合并。请确认这是预期行为
   还是可配置；按语义它们应属于同一话轮。
4. 如能提供该会话对应段的 `2pass-offline` 原始 JSON（`t0/t1`、`text`、
   置信度、SNR/噪声字段），可直接对照定位。

### 对照

同批全量里，`agv-01-1`（`s-0f504c68e07f`）的噪声句在 ASR 给出
`信LOW` 的部分结果后，IC 正常 UTTER SOP01，用例 PASS。两个用例的
差别就在 ASR 置信度：**01-1 有 LOW，01-2 全程 HIGH**。

---

## 复现

```bash
ORCH_PORT=8116 ORCH_PY=/root/miniconda3/envs/orch105/bin/python \
  ORCH_LOG_FILE=/tmp/orch8116.log bash orchestrator/run_orch_agv.sh &

# A：同一素材连跑，观察失败率
for r in $(seq 1 8); do
  ORCH_REPLAY_PORT=8116 ORCH_TDD_OUT=/tmp/sop_tdd_agv_a072_r$r \
    /root/miniconda3/envs/orch105/bin/python test_data/tdd/run_suite.py agv-A07-2
done

# B：单条复跑
ORCH_REPLAY_PORT=8116 ORCH_TDD_OUT=/tmp/sop_tdd_agv_012 \
  /root/miniconda3/envs/orch105/bin/python test_data/tdd/run_suite.py agv-01-2
```

产物：`/tmp/sop_tdd_agv_a072_r*/`、`/tmp/sop_tdd_agv_012/`；
服务日志 `/tmp/orch8116.log`（关注 `orchestrator.asr.lip_confirm` 与
`感知字段` 行）。