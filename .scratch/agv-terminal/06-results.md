# 06 AGV suite 启用 —— 回放记录

**结论：套件与回放链路已接通，41 条全部 `runnable`；本轮未全绿。** 失败项已按「fixture / 观测 / 行为缺口 / 环境」分类，留给 07 在测试数据与后端服务稳定后复跑。

> 2026-12-01 复核：素材与 SOP 更新后，D17 无视频改为 `blocked`，当前绿线为 **40 条**；A07 / A26 / ADD01 / A06 的观测已按新 SOP 调整。下面的历史回放记录保留原样，最新口径见文末「2026-12-01 素材更新与复核」。
>
> 2026-12-01 14:16 更新：D17 的 `s-f55048a6aeff-raw.mkv` 已补入素材目录，`agv-D17-1` 翻为 `runnable` 并回放 **PASS**（`GREET sop=17`，未喊姓名）；当前绿线为 **41 条**。

## 运行方式

```bash
# 影子编排（不要碰 8100）
ORCH_PORT=8101 \
ORCH_PY=/root/miniconda3/envs/orch105/bin/python \
ORCH_LOG_FILE=/tmp/orch8101.log \
ORCH_DUMP_AUDIO=/tmp/orch8101-dumps \
bash orchestrator/run_orch_agv.sh

# 单条 / 整个套件
ORCH_REPLAY_PORT=8101 \
ORCH_TDD_OUT=/tmp/sop_tdd_agv \
python test_data/tdd/run_suite.py agv-01-1 agv
```

回放日志会打印 `终端形态: agv（来源 caps）`，`session.ready` 的 caps 含
`terminal_kind:agv`；41 条都从 `test_data/agv` 取素材。

## 代码改动

- `orchestrator_replay.py`：`--terminal-kind`（默认 `large_screen`），写入
  `session.start` 的 caps。
- `test_data/tdd/run_suite.py`：suite 声明 `media_dir` 与 `terminal_kind`；
  每条 clip 按套件声明回放，素材按终端分目录解析。
- `test_data/tdd/cases.json`：`agv` suite 41 条 `blocked → runnable`，声明
  `terminal_kind: agv`、`media_dir: agv`。
- `orchestrator/tests/test_replay_modes.py`、`test_data/tdd/test_score.py`：
  覆盖终端声明、AGV 41 条可跑、13/14/15 仍 blocked。

## 结果

### 第一次全量（拉取远端更新前，旧代码）

`29 PASS / 12 FAIL / 0 INCONCLUSIVE`（TTS 在开头短暂拒连）。

失败：`01-1, 01-2, 03-2, 03-3, 04-1, 11-3, 11-4, 11-5, 12-3, 12-4, 16-3, D15-1`。

TTS 恢复后复跑 `03-2 / 03-3 / 04-1`：**3 条全 PASS**，确认第一次失败是
播报状态缺失（`playback_active` 恒 false，StartLux 的 `barge_class` 不判），
不是 IC 逻辑。

### 拉取远端更新后的代表性复跑（9 条）

`6 PASS / 3 FAIL`：`01-1, 04-1, 11-4, 12-3, 12-4, 16-3` PASS；
`03-2, 11-3, 11-5` FAIL。

### 拉取远端更新后的全量（新代码）

从第 26 条起 ASR `192.168.88.101:31366` 拒连，后半段 16 条无转写、结果无效。
**有效区间（第 1–25 条）：17 PASS / 8 FAIL**。

有效区间失败：`01-2, A07-1, A07-3, A07-5, A07-6, 03-1, 04-1, A26-3`。
第 26–41 条（11 / 12 / 16 / D22 / D15 / D17）因 ASR 不可用，**不计入结论**。

## 失败分类

### 已修 fixture（按素材实际话术对齐）

AGV Demo2 的 11 / 12 行与 Demo1 不是同一句话，原观测沿用了大屏的
`下班|日程` / `上班|开心|焦虑|访客`，与素材内容不符。已按
`test_data/交互策略SOP-测试用例-移动小车.md` 的实际文案改成：

| case | 素材实际话术 | 新观测 |
|---|---|---|
| agv-11-3 | 我来找你们西南老师，帮我联系下吧 | `老师\|联系` |
| agv-11-4 | 我今天入职你们公司，帮我联系下吧 | `入职\|联系` |
| agv-11-5 | 你们的西南老师呢？带我去找他！ | `老师\|找他` |
| agv-12-3 | 我真的好生气啊，你到底要带我去哪儿？ | `生气\|哪儿` |
| agv-12-4 | 哎呀好烦呀，我老是填不对我的名字 | `烦\|名字` |
| agv-16-3 | Can you leave me to the meeting room?（单语轮） | `answer_count_at_least: 1` |

其中 11-4 / 12-3 / 12-4 / 16-3 复跑 PASS；11-3 / 11-5 仍失败，原因见下。

### 行为缺口（不在 06 改判定逻辑）

- **mouth-subject 锚点清空导致不答**：AGV `face_voice` 启用 `MOUTH_SUBJECT`。
  新 CAST-ASD 唇动下，ASR 在句首改写（例：`可以给我…` → `你可以给我…`）时
  `speech_is_subject` 变 false，请求被 `HOLD` 住不再 `ANSWER`。
  见到于 `03-1`、`04-1`、`11-3`。
- **true_interrupt 后 YIELD 连发不落答**：`04-1` 在硬打断后每拍继续
  `YIELD sop=07`，没有转入下一轮 `ANSWER`。
- **A07 部分 clip 没有 YIELD**：`A07-1/3/5/6`，同一套策略下 `A07-2/4` 通过，
  与打断时机 / `barge_class` 到达时序有关，需要稳定复现后再定位。
- **SOP01 噪声置信度**：`01-2` 的 ASR 对噪声段给出 HIGH + 完整话轮，直接
  ANSWER；SOP01 只在 `asr_confidence=LOW` 触发。属于感知输入缺口。
- **A26-3 filler 未到 TTS**：Agent 侧未发处理中话术，IC 侧无决策异常。

### 素材 / 录制缺口

- `01-2`：素材里用户先说了完整可识别的问题，IC 正常作答；录音没有呈现出
  “第一次未听清”的失败点，期望的 SOP01 无法由这段素材验证。
- `D15-1`：素材 0.6s 起就有持续人声，`user_has_spoken` 为真，自动欢迎被抑制。
  这段录像是“已经在对话中”，不是“陌生人停稳未开口”，不适合验证 D15。
  `D22-1` / `D17-1` 同机同版本可正常 GREET，欢迎链路本身没问题。

### 环境

- TTS `192.168.88.253:31058` 与 ASR `192.168.88.101:31366` 本轮都出现过
  拒连；失败会表现为 `playback_active=false`（不判 barge）或整场无转写。
  07 复跑前先探这两个端口。

## 给 07 的前置条件

1. ASR / TTS 稳定可达；先各跑一条 `D22-1`、`03-2` 确认。
2. 11 / 12 / 16 使用最新素材后复跑，确认 11-3 / 11-5 的话术。
3. 行为缺口先决定是否提新 ticket（mouth-subject 锚点、YIELD 连发），
   不要在 07 里用短语或标签补丁绕过。
4. 13 / 14 / 15 保持 blocked；ADD1 / ADD2 继续用注入验收。

## 验证边界补充（2026-11-30）

外部欢迎与导航活动都是真实 AGV 运行时事件，简易编排不模拟；本仓库只证明 IC
侧实现正确。真实端到端验收使用 **E2EMPServer + 真实 AGV 小车**。

## 活动 TTL 移除（2026-11-30）

导航的开始 / 结束由 E2EMPServer 维护，IC 不按时间回落。删除
`Thresholds.activity_ttl_ms`、`InteractionState.activity_ttl_ms`、
`advance_activity` 与 `apply_activity(..., ttl_ms=...)`；`/v1/ic/activity`
不再接受 `ttl_ms`。活动只由外部再次声明、会话结束或重置改变。

S1 测试相应改为「长时间 tick 仍保持导航，显式 `idle` 才恢复停驻」。这也消除了
「会话开始时把已过期的 `navigating` 重新写回」的隐患。

## 评审小项修复（2026-11-30）

- 快照顶层新增 `rules`：按生效模式列出规则名，导航降级后可直接验收。
- `InteractionState.rules` 改为声明的 dataclass 字段，`rule_enabled` 不再用
  `getattr` 读隐藏属性。
- `AGV_RULE_MODES` 继承 `RULE_MODES` 后只覆盖差异，新增规则不会漏到 AGV。
- `describe()` 对 AGV 隐藏 `omni.*` 能力与生效标记，配置误开也不会对外声明。
- 非法 `terminal_kind` 回落时打 warning。
- 控制接口能力改为按终端声明的能力表，`end_supported` / `ask_supported`
  不再只是 `activity_supported` 的别名。
- `config.py` 的按需导入 IC 收敛成一个 helper。

未改：`Activity` 的 API 字面量与中文术语的张力、三个控制接口的重复分支、
多处以裸字符串传 `terminal_kind` / `activity`、活动状态三处并存、S2 路由级
覆盖。这些改动面更大，留待 07 之后按需处理。

## 2026-12-01 素材更新与复核

- `test_data/agv/` 更新后共 43 个 mkv；SOP 的 43 个引用全部命中，无缺失、
  无多余、无重复。3 个属于划掉的 D23 / A39 / D24，**可用 clip 为 40 条**。
  （14:16 补入 D17 后为 44 个 mkv / 41 条可用，见下。）
- D17 在新版 SOP 中改为引用 `s-f55048a6aeff-raw.mkv`；该文件当时不在
  `test_data/agv/`，`agv-D17-1` 先保持 `blocked`，14:16 补入后已翻
  `runnable`。此前指向的 `s-72712cedc5ec-raw.mkv` 已不存在。
- A07 按新 SOP 逐条改观测：
  - `b131`：要求「终端产品」和「星云」都被 ANSWER；
  - `8d6f` / `5dc6`：要求新问题被 ANSWER（允许先 YIELD）；
  - `6135`：ANSWER 或 YIELD 均可；
  - `dd9a` / `2f33`：保持必须 YIELD。
  之前 A07-1/3/5 的失败是观测过严，不再计作 IC 行为缺口。
- A26：Agent 垫话降为 `agent_gate` 软备注，IC 硬门改为正常 ANSWER 一次。
- ADD01：新增 `answer_subject_ignore_asides`，要求回答「介绍公司」且不因
  画外音 ANSWER/YIELD；`02bf` 保留 SOP 的例外，判 overlap 也算通过。
- A06：新增 `answer_after_wait`，要求先出现 `WAIT sop=06`，之后才对目标句
  ANSWER，且 WAIT 之前不得先答。
- `cases.json` 的 `source_md` 指向新路径；spec / ADR / ticket / scorer 的
  计数同步为 40 条、43 个 mkv（14:16 后为 41 / 44）。

### 2026-12-01 14:16 D17 素材到位

- `s-f55048a6aeff-raw.mkv` 已补入 `test_data/agv/`（9.64s）；SOP 44 个引用
  全部命中，44 个 mkv 中 3 个属于划掉的 SOP，**可用 case 为 41 条**。
- `agv-D17-1` 翻为 `runnable`，观测改为「GREET sop=17 且不喊姓名」；
  回放 **PASS**：`GREET sop=17 @ 4200`，`text=您好，欢迎光临，有什么可以帮您？`，
  identity=MEDIUM（金涵）但未把姓名带进话术。
- `test_score.py` 的可跑集断言改为 41，并新增 safe greet 的回归测试。

### 2026-12-01 13:04 SOP 修正

- SOP 给 D17 补了 `s-f55048a6aeff-raw.mkv`；当时该文件尚未放到
  `test_data/agv/`：SOP 44 个引用中 43 个命中，缺 1 个（14:16 已补入）。
- `agv-D17-1` 的 `video` 改为该文件名，`source` 改为
  `md#agv / D17 / s-f55048a6aeff-raw.mkv (12-01)`，状态先为 `blocked`，
  14:16 素材到位后翻为 `runnable`。
- 其余 SOP 行与 `cases.json` 的视频映射、观测口径一致，未改。
- D15 复核：用户进场时没有说话；3.0s 的 `lip=HIGH` 是入场运动模糊导致的
  唇动误报，配合画外音转写触发了 `user_has_spoken`，会话提前进入
  LISTENING，因而没有 GREET。归为感知输入（唇动误报），不是素材前提不符。
