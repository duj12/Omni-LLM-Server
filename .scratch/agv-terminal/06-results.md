# 06 AGV suite 启用 —— 回放记录

**结论：套件与回放链路已接通，41 条全部 `runnable`；本轮未全绿。** 失败项已按「fixture / 观测 / 行为缺口 / 环境」分类，留给 07 在测试数据与后端服务稳定后复跑。

> 2026-12-01 复核：素材与 SOP 更新后，D17 无视频改为 `blocked`，当前绿线为 **40 条**；A07 / A26 / ADD01 / A06 的观测已按新 SOP 调整。下面的历史回放记录保留原样，最新口径见文末「2026-12-01 素材更新与复核」。
>
> 2026-12-01 14:16 更新：D17 的 `s-f55048a6aeff-raw.mkv` 已补入素材目录，`agv-D17-1` 翻为 `runnable` 并回放 **PASS**（`GREET sop=17`，未喊姓名）；当前绿线为 **41 条**。
>
> 2026-12-01 15:15 更新：合并后代码在 8105 全量复跑 **25 PASS / 16 FAIL**，最新基线与分类见文末「2026-12-01 15:15 合并后全量复跑」。
>
> 2026-12-01 15:56 更新：合并 `origin/dev`（`aa79834` 唇动 wav 修复）后复跑 16 条失败集，**1 PASS / 15 FAIL**；见文末「2026-12-01 15:56 合并 origin/dev 后复跑失败集」。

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

## 2026-12-01 15:15 合并后全量复跑（41 条）

**结论：25 PASS / 16 FAIL / 0 INCONCLUSIVE。** 与 10:55 的 26/14 相比，
`A07-6` 转绿（该条只要求 YIELD）；`A07-5`、`03-3`、`12-4` 转红；其余
13 条相同。本轮未改任何判定逻辑、观测或素材。

### 环境与代码

- 影子编排 **8105**，父仓 `e17b7db`、IC `9127584`（合并后的代码）。
- 8103 是 14:16 启动的进程，早于 14:34 的合并，**不是**当前代码，本轮未用；
  8101 属 `omni-llm-server-hotfix-ic-insert-agent-reply` 另一 worktree。
- 启动前探针：ASR `192.168.88.101:31366`、TTS `192.168.88.253:31058`、
  Agent `192.168.89.103:50051`、Face `192.168.89.106:8773` 均可达；
  state head 配置为关。
- 回放期间 OmniLLM 多会话握手超时（`face_voice` 不跑 Omni 视觉/描述，判定
  不受影响），ASR 尾句定稿超时若干；**未见 ASR / TTS 拒连**。
- 产物：`/tmp/sop_tdd_agv_full_1201`；复跑：`/tmp/sop_tdd_agv_rerun_1201`、
  `/tmp/sop_tdd_agv_rerun2`。

### 失败清单（16 条）

`01-2, 03-3, 11-1, 11-5, 12-1, 12-4, 16-1, A06-2, A07-1, A07-4, A07-5,
A26-2, ADD01-1, ADD01-3, ADD01-4, D15-1`

每个用例对应的 SOP、素材文件和用户实际话术，见文末「2026-12-01 15:56」
的逐条结果表。

### 分类

| 类 | case | 证据 |
|---|---|---|
| A. ASR 定稿改写后 IC 判成非主体（IC 决策路径） | 11-1, 12-1, 12-4, 16-1, A06-2, A07-1（第二问）, A07-5（第二问）, A26-2 | 目标句 `turn_complete=HIGH` 时 `speech_is_subject=False` 且 `mouth_backed_key=""`；通过的 03-2 / 02-1 / 12-3 / 11-4 同一时刻归属判定为真。未触发内容探针，`expects_reply` 停在 `None`，IC 只能 HOLD |
| B. hand-off 分支对 backchannel 发 YIELD | 03-3 | 复跑中主问题已 ANSWER；18.1s 对「原来如此」发 `YIELD sop=07`（`playback_active=false`、`barge_class=None`、`hand_off_abandoned_utterance=true`），走 `policy.py` 约 1784 行的 hand-off 分支 |
| C. 唇动漏检（感知输入） | A07-4 | 全量那轮问题段 44 帧唇动全 `LOW`，`face=HIGH`，直连 ASR 音频清楚；单条复跑出现 3 帧 `HIGH/MEDIUM` 后 PASS |
| D. 唇动误报（感知输入） | D15-1 | 3.2s 入场运动模糊 1 帧 `HIGH` + 转写 → `user_has_spoken`，自动欢迎被抑制；两次复跑一致 |
| E. ASR 对噪声/碎片给高置信度（感知输入/素材前提） | 01-2 | `tc=HIGH` 后 StartLux 判 `expects_reply=False`，无 SOP01 的「请再说」；素材没有呈现第一次没听清 |
| F. 观测与素材话术不一致（fixture） | A07-1（第一问）、ADD01-3 | 直连 ASR：`b131` 实际是「你可以给我介绍一下你们公司吗？」而非 SOP 的「终端产品」；`3f8e` 实际是「你可以给我介绍一下你吗？」而非「你们公司」，`介绍.*公司` 对这段素材不可满足 |
| G. ASR 并话轮（感知输入） | ADD01-1/3/4 | 主体请求与画外音并成一段；ADD01-1 的 `tc` 只到 `MEDIUM`，ADD01-4 定稿以画外音开头 |

> 15:56 复核更正：本表 A 类里的 `agv-11-5`、`agv-ADD01-4` 以及单独列出的
> `agv-ADD01-1`，主因不是 IC 文本归属逻辑，而是 ASR 服务端的
> `turn_complete` 不达 HIGH（11-5 三轮 LOW；ADD01-1 三轮 MEDIUM；
> ADD01-4 多数 LOW、15:15 曾 HIGH）。A 类里其余 8 条才是 IC 代码逻辑。
> 详见 15:56 的逐条表和「真实原因判定」。

### A 类：定稿改写与 partial 的文本差异

`advance_mouth_back` 只在「嘴在动时出现的正文」上记录归属；09 收紧后，非前缀
改写只有 `same_mouth_revision`（长度差 ≤2、前缀 ≥4、后缀 ≥1）或「正在说话
且嘴在动」才允许转移。ASR 定稿相对最后一次唇动 partial 的正常改写不满足这些
条件，归属标记被清空：

| case | 说话时的 partial（唇动已检出） | 定稿 | 差异 |
|---|---|---|---|
| 11-1 | 帮我计划一下日程 | 哎，我刚下班，帮我计划一下日程吧。 | 句首加子句 |
| 12-1 | 好今天访客很多感觉有点焦虑 | 看，今天访客很多，感觉有点焦虑。 | 句首改写 |
| 03-3 | …魔珐有言和魔法星云有什么 | …魔法有言和魔法星云有什么区别吗？ | 中段同音改写 |
| A26-2 | 你可以带我去元宇宙会什么 | 你可以带我去元宇宙会议室吗？ | 尾部改写 |
| 16-1 | e.你可以给绍介绍一下你的公司吗 | 你可以给我介绍一下你的公司吗？ | 去前缀噪声 + 中段改写 |
| A07-1 | 那你给我介绍一下魔珐星云 | 好，那你给我介绍一下魔法星云吧。 | 句首加语气词 + 同音 |
| A07-5 | 框说其实我想听的是星 | 框架是啥？别说了，其实我想听的是星云。 | 并入旁白 |
| ADD01-4 | 你能给我介绍一下你们公司 | 哎，他们这个公司的产品做的还蛮好的。你能给我介绍一下你们公司吗？ | 并入画外音 |

复跑 8 条：`A26-2`、`12-4` PASS；`A07-1`、`A07-5`、`03-3`、`ADD01-3`、
`ADD01-4`、`11-1` FAIL。A 类随 ASR 定稿文本波动（12-4、A26-2 第二轮转绿），
但 `11-1`、`A07-5`、`ADD01-4` 两轮都失败。`A07-4` 单条复跑 PASS，
`D15-1` 复跑仍 FAIL。

### 处置建议

- **A 类**：把锚绑定到「同一 ASR 语音段 / 同一句话」而不是转写字符串前缀
  （例如编排把 segment id 或定稿的时间窗传给 IC），同时保留 09 的防迟到
  追认约束。不要按短语、同音词或标签加例外。
- **B 类**：hand-off 分支的放行条件需要和内容探针使用同一把尺；与
  `perception-modes/issues/10-handoff-bypasses-subject.md` 同源。
- **C / D / E / G**：属感知输入或素材前提，换更合适的录像或调上游服务，
  不在 IC 加词表。
- **F**：先校对 SOP 与素材；观测不能比素材话术更严或更宽。

### 复跑命令

```bash
ORCH_REPLAY_PORT=8105 ORCH_TDD_OUT=/tmp/sop_tdd_agv_rerun_1201 \
  python test_data/tdd/run_suite.py agv-03-3 agv-12-4 agv-A07-5 \
  agv-ADD01-3 agv-ADD01-4 agv-A26-2 agv-11-1 agv-A07-1
```

## 2026-12-01 15:56 合并 origin/dev 后复跑失败集（16 条）

**结论：1 PASS / 15 FAIL。** `agv-A07-4` 转绿；其余 15 条仍失败。本轮只复跑
15:15 的 16 条失败 clip，其余 25 条**未重跑**，所以 25/16 的全量基线在
merge 后尚未重验。

### 代码

- 合并 `origin/dev` 的 `aa79834`（`fix(orch): 唇动 wav 按帧时刻取音频，
  修 8103 积压导致整轮不回复`），merge commit `1e0bcd7`。
- 该提交把 wav 模式从「每帧固定切 640 采样」改为「按游标到本帧时刻取音频」，
  解决 AGV 上人脸线程 12–17Hz 导致的音频积压与声画错位；25fps 时行为不变。
- 8105 影子编排重启加载新代码；`orchestrator.tests.test_face_pcm8_slice`
  脚本 ①–⑧ 全通过；回放期间无 WAV 积压重同步告警。

15:15 的 A 类在这里按证据重新拆开：**不是人脸唇动检测错，也不是
`user_speaking` 不准**，而是 IC 的文本归属逻辑（9 条）与 ASR 服务端的
`turn_complete`（2 条 + ADD01-1）两类问题。

### 逐条结果

表中「用户实际话术」取自本轮回放的最后定稿转写；「归因」沿用 15:15 的
A–G 分类。

| 用例 | SOP | 素材 | 用户实际话术（回放 ASR） | 期望 | 本轮结果 | 归因 |
|---|---|---|---|---|---|---|
| `agv-01-2` | 01 请求重说<br>ASK_TO_REPEAT | `s-98b270813401-raw.mkv` | 「到时候去上海小学机票。」（ASR HIGH） | 第一句模糊请求后说「抱歉，能请您再说一遍吗？」 | 无 UTTER；StartLux 判 `expects_reply=False` | 音频侧/素材前提：ASR 对碎片给了 HIGH，StartLux 判 `expects_reply=False`；录像没有呈现「第一次没听清」 |
| `agv-A06-2` | A06 等待用户说完<br>WAIT | `s-104958494ee5-raw.mkv` | 「嗯，能不能，嗯，带我去我今天预定好的嗯会议室。」 | 等用户说完后对「带我去会议室」ANSWER | 有 WAIT，无目标 ANSWER；`tc=HIGH` 时 `speech_is_subject=False` | 代码逻辑：定稿文本相对 partial 被改写（「基嗯我不能…」→「嗯，能不能…」），归属判定为假 |
| `agv-A07-1` | A07 打断让话<br>YIELD | `s-b131fa63a19a-raw.mkv` | 首问「你可以给我介绍一下你们公司吗？」；二问「好，那你给我介绍一下魔法星云吧。」 | SOP 写首问「你先给我介绍一下你们的终端产品吧」要 ANSWER；二问「星云」要 ANSWER 或 YIELD+ANSWER | 首问 ANSWER；二问无 ANSWER | 首问：素材/SOP 话术不一致（素材没提「终端产品」）；二问：代码逻辑（定稿加「好，」且魔珐→魔法，前缀对不上） |
| `agv-A07-4` | A07 打断让话<br>YIELD | `s-6135b3b2a0df-raw.mkv` | 「你能不能给我介绍一下魔法有言和魔法星云有什么区别？」；后句「停，我不想和你讨论这个了。」 | 首问 ANSWER；后句 ANSWER / YIELD+ANSWER / YIELD 均可 | **PASS**（首问 ANSWER） | 上一轮唇动全 LOW；dev 的 wav 按帧取音频修复后检出 35 个 HIGH tick |
| `agv-A07-5` | A07 打断让话<br>YIELD | `s-8d6f23abbf3c-raw.mkv` | 首问「来是…能不能帮我介绍一下有言？」；二问「框架是啥？别说了，其实我想听的是星云。」 | 「别说了，其实我想听的是星云」处 ANSWER 或 YIELD+ANSWER | 只有 YIELD，无 ANSWER | 代码逻辑：首问定稿「来是…」前缀对不上；二问定稿并入旁白 |
| `agv-03-3` | 03 附和不停播<br>BACKCHANNEL_CONTINUE | `s-8d5453389c64-raw.mkv` | 主问「你可以给我介绍一下魔法有言和魔法星云有什么区别吗？」；附和「原来如此。」 | 只答主问，其他处不 YIELD | 主问 ANSWER；17.9s 对「原来如此」发 YIELD | 代码逻辑：hand-off 分支在播报结束后 `barge_class=None`，未使用 backchannel 判据 |
| `agv-A26-2` | A26 处理中反馈<br>SHOW_PROCESSING | `s-89741b4c6ffb-raw.mkv` | 「你可以带我去元宇宙会议室吗？」 | 该句判 ANSWER | 无 ANSWER（x0）；`tc=HIGH` 时锚为空 | 代码逻辑：定稿「…会什么」→「…会议室吗」，前缀对不上 |
| `agv-ADD01-1` | ADD01 忽略画外音<br>IGNORE_OFFSCREEN_AND_BYSTANDER_SPEECH | `s-02bf67463f01-raw.mkv` | 画外音「卖到了啦？外卖到哪里啦？」；主体「你给我介绍一下你们公司吧。放哪里了呀？你放在前台了吗？」 | 只答「给我介绍一下你们公司」，不答其他画外音 | 9.8s 先 ANSWER 画外音；随后对主体请求连续 7 拍 YIELD，未 ANSWER；该话轮 `tc` 只到 MEDIUM | 音频侧 `turn_complete` 只到 MEDIUM（三轮一致）+ 代码 hand-off 连发 YIELD + ASR 并话轮 + 画外音误归属 |
| `agv-ADD01-3` | ADD01 忽略画外音<br>IGNORE_OFFSCREEN_AND_BYSTANDER_SPEECH | `s-3f8e5853d4be-raw.mkv` | 「你可以给我介绍一下你吗？」（直连 ASR 同） | 「给我介绍一下你们公司」处 ANSWER | 无主体 ANSWER；`介绍.*公司` 不可满足 | 代码逻辑（`tc=HIGH` 时归属判定为假）+ 素材/SOP 话术不一致；lip 检出稀疏（11 tick，1 MEDIUM） |
| `agv-ADD01-4` | ADD01 忽略画外音<br>IGNORE_OFFSCREEN_AND_BYSTANDER_SPEECH | `s-b77da1503d07-raw.mkv` | 「哎，他们这个公司的产品做的还蛮好的。你能给我介绍一下你们公司吗？」 | 只答「给我介绍一下你们公司」 | 无主体 ANSWER；定稿以画外音开头，锚为空 | 音频侧 `turn_complete` 多数为 LOW（15:15 曾 HIGH）+ ASR 并话轮；HIGH 时叠加代码逻辑 |
| `agv-11-1` | 11 声音情绪检测（疲惫）<br>VOICE_EMOTION_DETECTION | `s-a57cf47b41d8-raw.mkv` | 「哎，我刚下班，帮我计划一下日程吧。」 | IC 把该句交 Agent 回答 | 无 ANSWER；`tc=HIGH` 时锚为空 | 代码逻辑：定稿句首加「哎，我刚下班，」，前缀对不上 |
| `agv-11-5` | 11 声音情绪检测（生气/着急）<br>VOICE_EMOTION_DETECTION | `s-f7125221559d-raw.mkv` | 「，你们的西南老师呢，带我去找他。」 | IC 把该句交 Agent 回答 | 无 ANSWER；问题定稿的 `turn_complete` 三轮都是 LOW | 音频侧 `turn_complete`：ASR 未把这句话判为说完（把后面的「哈哈哈」并进来）；代码的归属标记也在定稿时失效 |
| `agv-12-1` | 12 语义文本情绪检测（焦虑）<br>TEXT_EMOTION_DETECTION | `s-e53c7775ed0f-raw.mkv` | 「看，今天访客很多，感觉有点焦虑。」 | 该句判 ANSWER | 无 ANSWER；`tc=HIGH` 时归属判定为假 | 代码逻辑：定稿句首「好」→「看」，文本前缀对不上 |
| `agv-12-4` | 12 语义文本情绪检测（焦虑）<br>TEXT_EMOTION_DETECTION | `s-a0195320945c-raw.mkv` | 「哎呀，好烦呀，我老是填不对我的名字。」 | 该句判 ANSWER | 无 ANSWER；`tc=HIGH` 时归属判定为假 | 代码逻辑：定稿句首扩写，文本前缀对不上 |
| `agv-16-1` | 16 多语种切换<br>LANGUAGE_SWITCH | `s-cb10c9430866-raw.mkv` | 中文「你可以给我介绍一下你的公司吗？」；英文「Can you introduce your company for me?」 | 中文、英文各 ANSWER 一次 | 中文 ANSWER x1；英文无 ANSWER | 代码逻辑：英文 partial「can you introduce some ac」与定稿「your company」不是前缀关系 |
| `agv-D15-1` | D15 通用欢迎<br>GENERIC_GREETING | `s-9c94bce66a63-raw.mkv` | 进场即有「不是因为上海…」 | 站定 2s 后 GREET | 无 GREET；3.1s 唇动 HIGH + 转写直接进 LISTENING | 素材前提（已在对话中）+ 唇动/语音归属 |

### 真实原因判定（face / audio / code）

- **不是人脸唇动检测错**：这些片段里，用户在说话期间 lip 都到过
  `HIGH/MEDIUM`，`face=HIGH`；定稿时 lip 变 `LOW` 是因为人已经闭嘴，
  这是正确状态。例外是 `agv-ADD01-3`：唇动检出偏少（11 个 MEDIUM tick、
  0 个 HIGH），但它的 ASR 文本本身也和 SOP 对不上。
- **不是 `user_speaking`（说）不准**：说话期间 `说=HIGH`，结束后
  `说=NONE/MEDIUM`，符合预期。
- **第一类：IC 的文本归属逻辑（9 条）** — `agv-11-1`、`agv-12-1`、
  `agv-12-4`、`agv-16-1` 英文问、`agv-A06-2`、`agv-A26-2`、
  `agv-A07-1` 第二问、`agv-A07-5`、`agv-ADD01-3`。
  这些句子的 ASR 定稿 `turn_complete=HIGH`、`asr_confidence=HIGH`，唇动和
  `说` 都正常。IC 用「定稿文本是不是说话时那段 partial 的前缀延伸」来判断
  定稿是否属于同一个人、同一句话；定稿改写了句首/中段/句尾（如
  「帮我计划一下日程」→「哎，我刚下班，帮我计划一下日程吧」），此时人已
  闭嘴（lip=LOW、说=NONE），代码的补救条件也不成立，于是这句话被判成
  「不是眼前这个人说的」，内容探针不问，直接 HOLD。根因在代码：**把
  「同一句话」等同成「文本前缀相同」**。`agv-ADD01-3` 同时叠加素材/SOP
  话术不一致（素材「你吗」vs SOP「你们公司」）。
- **第二类：ASR 服务端的 `turn_complete`（2 条 + ADD01-1）** —
  `agv-11-5`、`agv-ADD01-4`，以及单独统计的 `agv-ADD01-1`。
  `turn_complete`（完）由 ASR 服务端计算，编排层只透传；IC 只在
  `完=HIGH` 时才触发内容探针。
  - `agv-11-5`：问题定稿「，你们的西南老师呢，带我去找他。」在三轮
    回放里 `完` 全是 LOW；ASR 把后面的「哈哈哈」并进来，直到
    「No哈哈哈。」才给 HIGH。这句从未进入内容探针，**即使修好 IC 的文本
    归属逻辑也不会答**。
  - `agv-ADD01-4`：目标句多数轮次只到 LOW（10:55 LOW、15:15 LOW+HIGH、
    15:56 LOW）；15:15 出现 HIGH 时又叠加了上一条的代码逻辑问题。
  - `agv-ADD01-1`：主体请求「你给我介绍一下你们公司吧…」三轮都是
    `完=MEDIUM`，从未 HIGH；因此 IC 一直不落 ANSWER，hand-off 分支则
    连发 YIELD。

### 小结

- 16 条里唯一转绿的是 **`agv-A07-4`（SOP A07 打断让话，`s-6135b3b2a0df`）**，
  dev 的人脸 wav 修复解决了「唇动全程 SILENT」这一类问题。
- 其余 15 条的拆分：
  - **9 条是 IC 文本归属逻辑**：`agv-11-1`、`agv-12-1`、`agv-12-4`、
    `agv-16-1` 英文、`agv-A06-2`、`agv-A26-2`、`agv-A07-1` 第二问、
    `agv-A07-5`、`agv-ADD01-3`（后者兼有素材/SOP 不一致）。
  - **2 条是 ASR `turn_complete`**：`agv-11-5`（问题句三轮都是 LOW）、
    `agv-ADD01-4`（多数轮次 LOW）。
  - **`agv-ADD01-1`**：ASR `turn_complete` 只到 MEDIUM（三轮一致），
    叠加 hand-off 连发 YIELD。
  - **`agv-03-3`**：代码的 hand-off 分支在「原来如此」处发 YIELD。
  - **`agv-01-2`**：ASR 对碎片给 HIGH + StartLux 判 `expects_reply=False`，
    素材没有「第一次没听清」。
  - **`agv-D15-1`**：素材是「已在对话中」，3.1s 直接进 LISTENING。
- 两处 SOP/素材话术不一致：`agv-A07-1` 首问（SOP「终端产品」vs 素材
  「你们公司」）、`agv-ADD01-3`（SOP「你们公司」vs 素材「你吗」）。

### 复跑命令

```bash
ORCH_REPLAY_PORT=8105 ORCH_TDD_OUT=/tmp/sop_tdd_agv_devmerge_1201 \
  python test_data/tdd/run_suite.py agv-01-2 agv-03-3 agv-11-1 agv-11-5 \
  agv-12-1 agv-12-4 agv-16-1 agv-A06-2 agv-A07-1 agv-A07-4 agv-A07-5 \
  agv-A26-2 agv-ADD01-1 agv-ADD01-3 agv-ADD01-4 agv-D15-1
```

## 2026-12-01 17:05 修复口型归属后复跑（9 条）

**结论：8 PASS / 1 FAIL。** 代码修复把「谁说的」从「定稿文本前缀」改成
「ASR 本轮起点段号」，见
[`perception-modes/issues/11-subject-by-asr-turn.md`](../perception-modes/issues/11-subject-by-asr-turn.md)。

### 改动

- ASR 每条消息的 `index` 进入 `AsrState`；`AsrStateTracker` 记录本轮**起点**
  段号 `turn_index`（同一话轮被拆成多个 VAD 段时不变，`完=HIGH` 后的下一句
  才换）。
- `AsrStateUpdate` / `AsrFinal` 把 `turn_index` 传到 IC 的
  `apply_asr(segment_index=...)`；编排侧用 `ic.supports()` 探测，旧 IC 不发。
- IC 的归属记录 `mouth_backed_segment` 存这个身份；`speech_is_subject` 在
  两边都有身份时只认身份相同；没有身份才退回原文本规则。
- 同一身份下，定稿改写和定稿前的 1.5s 静音都不再清归属；换身份才清。
- 未新增任何 ASR 短语/同义词表。

### 结果

| 用例 | SOP | 素材 | 结果 |
|---|---|---|---|
| `agv-11-1` | 11 声音情绪检测（疲惫） | `s-a57cf47b41d8-raw.mkv` | **PASS** |
| `agv-12-4` | 12 语义文本情绪检测（焦虑） | `s-a0195320945c-raw.mkv` | **PASS** |
| `agv-16-1` | 16 多语种切换 | `s-cb10c9430866-raw.mkv` | **PASS**（中英各答一次） |
| `agv-A06-2` | A06 等待用户说完 WAIT | `s-104958494ee5-raw.mkv` | **PASS** |
| `agv-A26-2` | A26 处理中反馈 SHOW_PROCESSING | `s-89741b4c6ffb-raw.mkv` | **PASS** |
| `agv-A07-1` | A07 打断让话 YIELD | `s-b131fa63a19a-raw.mkv` | **PASS**（含 SOP 话术更正，见下） |
| `agv-A07-5` | A07 打断让话 YIELD | `s-8d6f23abbf3c-raw.mkv` | **PASS** |
| `agv-ADD01-3` | ADD01 忽略画外音 | `s-3f8e5853d4be-raw.mkv` | **PASS**（含 SOP 话术更正，见下） |
| `agv-12-1` | 12 语义文本情绪检测（焦虑） | `s-e53c7775ed0f-raw.mkv` | **FAIL**（原因已变，见下） |

### `agv-12-1` 的剩余原因

文本归属已经修好：目标句的 `turn_index` 与说话时一致，StartLux 也返回了
`expects_reply=yes`。但置信度只有 **0.15**，低于
`interaction.role.CONTENT_COMMIT_CONFIDENCE = 0.55`，IC 按设计不猜，
pending 1.5s 后超时：

```
pending turn created key=看今天访客很多感觉有点焦虑
StartLux content expects_reply=yes (0.15) is_closing=no (0.90)
pending turn content-verdict timeout after 1526ms; no answer
```

这不是文本归属，也不是 ASR `turn_complete`，而是**决策探针置信度**。
不通过降低门槛或加短语绕过；应由 StartLux / 决策探针侧校准，或确认
「今天访客很多，感觉有点焦虑」是否应判 `expects_reply`。

### SOP / fixture 更正

- `agv-A07-1`：SOP 原写「你先给我介绍一下你们的终端产品吧」，素材实际是
  「你可以给我介绍一下你们公司吗？」。SOP 与 `cases.json` 观测改为
  「介绍公司」（`介绍.*公司`）。
- `agv-ADD01-3`：SOP 原写「给我介绍一下你们公司」，素材实际是
  「你可以给我介绍一下你吗？」。SOP 与 `cases.json` 观测改为
  「介绍你」（`介绍.*你`）。
- 注意：`test_data/agv/交互策略SOP-测试用例-移动小车.md` 被 `.gitignore`
  的 `test_data/*` 忽略，是本地素材文档；`test_data/tdd/cases.json` 是
  跟踪文件，已同步。

### 未复跑

- ASR `turn_complete` 不达 HIGH：`agv-11-5`、`agv-ADD01-1`、`agv-ADD01-4`
  （等 ASR 侧修复）。
- hand-off backchannel：`agv-03-3`（待定是否修）。
- 素材前提：`agv-01-2`、`agv-D15-1`。
- 其余 25 条未重跑；本修复影响所有 face_voice 的主体归属，建议随后跑一次
  完整 41 条确认无回归。

## 2026-12-01 17:42 修复后全量（41 条）

**结论：34 PASS / 7 FAIL / 0 INCONCLUSIVE。** 文本归属类失败已清零。

失败：`agv-01-2`、`agv-ADD01-1`、`agv-ADD01-4`、`agv-11-5`、`agv-12-1`、
`agv-16-1`、`agv-D15-1`。

| 用例 | SOP | 素材 | 失败原因 |
|---|---|---|---|
| `agv-11-5` | 11 声音情绪（生气/着急） | `s-f7125221559d-raw.mkv` | ASR `turn_complete` 全程 LOW（等 ASR 侧修） |
| `agv-ADD01-1` | ADD01 忽略画外音 | `s-02bf67463f01-raw.mkv` | ASR `turn_complete` 只到 MEDIUM（等 ASR 侧修） |
| `agv-ADD01-4` | ADD01 忽略画外音 | `s-b77da1503d07-raw.mkv` | ASR `turn_complete` 多数 LOW（等 ASR 侧修） |
| `agv-16-1` | 16 多语种切换 | `s-cb10c9430866-raw.mkv` | 本轮英文问 `turn_complete` 全程 LOW（上一轮 9 条复跑曾 HIGH 并 PASS，属 ASR 侧波动） |
| `agv-12-1` | 12 语义文本情绪（焦虑） | `s-e53c7775ed0f-raw.mkv` | StartLux `expects_reply=yes` 但置信度 0.15 < 0.55；IC 按设计不猜 |
| `agv-01-2` | 01 请求重说 | `s-98b270813401-raw.mkv` | ASR 对碎片给 HIGH + StartLux `expects_reply=False`；素材前提 |
| `agv-D15-1` | D15 通用欢迎 | `s-9c94bce66a63-raw.mkv` | 画外音被收进转写 + 3.1s 入场唇动误报；素材是「已在对话中」 |

其他变化：

- `agv-03-3`（SOP03 附和不停播，`s-8d5453389c64`）**转绿**。18s 的
  「原来如此」属于新话轮（`turn_index=2`），与已答句的身份（`1`）不同，
  `speech_is_subject=False`，hand-off 分支不再发 YIELD；到 `完=HIGH`
  也没有新的归属，最终只有 HOLD。
- 其余 34 条通过；没有一条再因「定稿改写后判成非主体」失败。

## 2026-12-01 18:00 暂缓 ASR turn_complete 四条

- 按用户要求，`agv-11-5`、`agv-ADD01-1`、`agv-ADD01-4`、`agv-16-1` 暂时
  `blocked`，不参与回放；原因统一为「ASR turn_complete 未达 HIGH，等 ASR
  侧修复（2026-12-01 暂缓）」。
- `cases.json` 已改；AGV 可跑集 41 → **37**；`test_score.py` 的断言同步。
- 按 17:42 全量折算，37 条中 34 绿，剩余失败为 `agv-12-1`（StartLux
  置信度 0.15）、`agv-01-2`（素材前提/ASR 自信碎片）、`agv-D15-1`
  （画外音 + 唇动误报）。未在 block 后重新回放。

## 2026-12-01 18:30 code-review 后修正

按两轴评审修了以下问题，然后复跑 9 条（`agv-16-1` 已 block，不在内）：

- IC 的 `segment_index` / `mouth_backed_segment` 改名为 `turn_index` /
  `mouth_backed_turn`，与 GLOSSARY「话轮身份」一致。
- 编排侧只发 `turn_index`，删除 `turn_index or segment_index` 的 per-VAD
  回退；`AsrFinal` 只带 `turn_index`。
- 修 `turn_index` 换轮漏洞：上一轮 `完=HIGH` 后的空正文状态帧先把身份清 0，
  新轮第一句正文再取自己的 `index`（实测 `online("",8) → 0`、
  `online("下一句",8) → 8`）。
- 提取重复谓词/助手，补 `AsrFinal` 透传、空帧换轮、不同话轮不继承测试。
- 回归：IC 439 passed；编排/打分 67 passed, 3 skipped。
- 回放：`agv-A06-2`、`agv-A07-1`、`agv-A07-5`、`agv-03-3`、`agv-A26-2`、
  `agv-ADD01-3`、`agv-11-1`、`agv-12-4` **PASS**；`agv-12-1` 仍只差
  StartLux `expects_reply` 置信度（0.15），其余逻辑正常。

### 2026-12-01 19:00 review 修正后完整 37 条

`agv` 可跑集（4 条 ASR `turn_complete` 已 block）全量回放：
**34 PASS / 3 FAIL。**

失败只剩：

- `agv-01-2`（SOP01 请求重说，`s-98b270813401`）：素材前提/ASR 对碎片给 HIGH。
- `agv-12-1`（SOP12 语义情绪·焦虑，`s-e53c7775ed0f`）：StartLux `expects_reply=yes` 置信度 0.15 < 0.55。
- `agv-D15-1`（SOP D15 通用欢迎，`s-9c94bce66a63`）：画外音 + 3.1s 唇动误报，素材是「已在对话中」。

其余全部通过；review 修正（`turn_index` 命名、去掉 per-VAD 回退、修空正文帧换轮）
没有引入回归。

## 2026-12-01 22:07 方案 B 重构后全量（37 条）

**结论：33 PASS / 4 FAIL。** 宿主只透传原始 ASR `index`（`asr_index`），
话轮身份由 IC 自己推导；AGV 可跑集仍为 37 条（4 条 ASR `turn_complete`
暂缓）。

失败：

- `agv-01-2`（SOP01 请求重说）：素材前提/ASR 对碎片给 HIGH。
- `agv-12-1`（SOP12 语义情绪）：StartLux `expects_reply=yes` 置信度 0.15 < 0.55。
- `agv-D15-1`（SOP D15 通用欢迎）：画外音 + 3.1s 唇动误报，素材是「已在对话中」。
- `agv-ADD01-3`（SOP ADD01）：本轮 ASR 把主体请求与画外音并成一段、未到
  HIGH；单条 retry **PASS**，属 ASR 波动，不是 IC 归属逻辑。

其余 33 条通过；`agv-11-1`、`agv-A06-1`、`agv-A06-2`、`agv-03-3`、
`agv-A07-1/5`、`agv-A26-2`、`agv-12-4` 等关键用例均绿。IC 全量 **440
passed**，编排/打分 **67 passed, 3 skipped**。

## 2026-12-02 16:09 新素材 `s-261768a6dd62-raw.mkv` 回放分析

素材：`C:\Users\Admin\Downloads\s-261768a6dd62-raw.mkv`（366×480 竖屏、
16 kHz 8ch、44.2 s），AGV 形态，按 AGV 套件参数回放：

```bash
ORCH_PORT=8117 ORCH_PY=/root/miniconda3/envs/orch105/bin/python \
ORCH_LOG_FILE=/tmp/orch8117.log ORCH_DUMP_AUDIO=/tmp/orch8117-dumps \
ORCH_DELAY_STORE=/tmp/orch8117-delay.json \
ORCH_OMNI_URL="wss://192.168.89.106:8006/v1/realtime?mode=video" \
bash orchestrator/run_orch_agv.sh

python orchestrator_replay.py /tmp/ic-replay-video/s-261768a6dd62-raw.mkv \
  --host 127.0.0.1 --port 8117 --ic-events-out /tmp/ic-replay-video/events.jsonl \
  --no-show --mute --face-size 1280x720 --perception-mode face_voice \
  --terminal-kind agv --drain-s 40 --wait-reply-s 20

# 焦点视图：FACE / VOICE 状态卡 + IC ACTION + 15s 状态时间轴
python vendor/interactioncore/scripts/viz_ic_timeline.py --focus \
  --video /tmp/ic-replay-video/s-261768a6dd62-raw.mkv \
  --events /tmp/ic-replay-video/events.jsonl \
  --out /tmp/ic-replay-video/s-261768a6dd62_focus.mp4
```

### 实际时间线

| 时间 | 事件 |
|---|---|
| 2.3 s | 人脸唤醒（金涵，track 1000000） |
| 2.5 s | IC `GREET` sop16「您好，金涵，欢迎光临。」（自然播完） |
| 3.2–5.5 s | ASR 在**问候回声**上出 partial `是你三`；本轮播报 ERLE 仅 **0.5 dB** |
| 5.8 s | IC `UTTER` sop01「抱歉，能请您再说一遍吗？」（StartLux `repair=ask_repeat`） |
| 6.1–6.7 s | 用户真正开口「给我介绍一下…」，打断修复话术（已播 0.86 s） |
| 9.5 s | ASR final 问题，HIGH/HIGH/HIGH；9.8 s IC `ANSWER` |
| 12.6 s | Agent 状态转 `pending_announce`（慢结果已就绪，距 ANSWER 2.8 s） |
| 17.1 s | ASR 在**近乎静音的底噪**（mic ≈ −47…−50 dB）上出 final「你好。」HIGH，并保持到 31.4 s |
| 32.5 / 36.1 / 44.4 s | 画外音/底噪上的 final「按这嘿。」「。」「走不。」 |
| 39.9 s | ASR 快照首次真正清空（空正文 + NONE/NONE） |
| 40.0 s | IC `INSERT` 放行慢结果；answer TTS 起播（175 字，34.7 s） |
| 46.2 s | 回放输入结束；服务端收尾 15 s 超时后关闭，answer 播到 20.47 s 被 `ic_stop` 截断 |

### 结论与分类

1. **慢结果放行链路本身正常（IC 无决策 bug）。** `pending_announce` 在
   12.6 s 就绪，IC 一直守住；在 39.9 s 第一个「空正文 + turn_complete=NONE」
   快照出现后，下一拍立刻 `INSERT`。这与 `test_slow_release_fast_filler.py`
   的「话轮未清空不放行」契约一致。
2. **27 s 延迟的根因在 ASR 话轮生命周期（感知输入，非 IC）。** 9.5 s 问题定稿后，
   ASR 没有回到清空快照：12–13.9 s 持续报 LOW/MEDIUM 半句，17.1–31.4 s 更在
   −47…−50 dB 的底噪上给出「你好。」`asr=HIGH / turn_complete=HIGH` 并保持
   14.3 s。IC 因此按设计一直认为「用户的话轮还没结束」。这正是 handoff 里
   `agv-11-5 / ADD01-1 / ADD01-4 / 16-1` 等待的 ASR `turn_complete` 修复面。
   原始录像的 ref 轨也在 39.5 s 才开始播 answer，说明**真机现场就是同一延迟**，
   回放忠实复现了它。
3. **问候期 AEC 冷启动导致假修复提示。** 问候播报时 ERLE 只有 0.5 dB，
   回声漏进 ASR，生成 `是你三` + `repair=ask_repeat`，IC 在用户开口前先播
   「请再说一遍」。修复话术随后被用户真实开口打断。属于 AEC 冷启动/对齐
   （replay 把客户端回采 ch6 当 D=0 farend；设备实际 D 未实测），不是 IC
   短语匹配问题。
4. **答案播放被截断是回放环境限制。** 34.7 s 的 answer 在输入结束后 15 s
   收尾超时被 `ic_stop` 截断（已播 20.47 s），不能据此判 TTS 完整性。
5. 金涵身份识别、AGV `face_voice` 模式、`GREET` 称呼均正确。

**归类：** ② 感知输入（ASR `turn_complete` 不清空 / 底噪幻觉 + AEC 冷启动）；
③ 回放环境（drain 超时截断长 answer）。本素材没有发现 IC 归属/决策逻辑的
新增缺口。

## 2026-12-02 17:31 新增 `agv-A26-4`（垫话 → 长回答）

- 素材：`test_data/agv/s-261768a6dd62-raw.mkv`（即上面分析的
  `s-261768a6dd62`）；`cases.json` 新增 `agv-A26-4`（`runnable`，
  `face_voice`）。
- 观测：`answer_count_at_least:1` + 新增打分项 `filler_then_long_answer`
  （先短垫话、后长回答，且排除 IC 自己播的 GREET/UTTER）+
  `tts_answers_played:2`。AGV 可跑集 37 → **38**，`test_score.py` 断言同步。
- 单条回放（8117）：**PASS**。本轮 IC 在 14.0s 拿到清空 ASR 快照后立即
  `INSERT`；垫话「正在检索知识库…」11.0s 起播，长回答 14.1s 起播（145 字），
  播到 26.56s 被后续 repair UTTER 打断。上一轮手工回放（ASR 快照直到 40s
  才清空）也能通过：观测只要求垫话在前、长回答在后且都实际播放。
- 测试：`test_score` **32 passed**；IC **441 passed**；编排 **170 passed,
  3 skipped**。

## 2026-12-02 19:45 IC 结束语义收口：外部 END + D25 恰好两次 GREET

- 先合并 `origin/feat/perception-modes`：ASR 事件级唇动确认 / 上行唇动门控
  已进；本地 `feat/person-greet-text` 的 IC 4e09a5c 与 greet 文本改动保留。
- 删除 `SOFT_EXIT`（D23）、`ABSENT_END`（D24）、`CLOSING_END`（A39）；
  `EXTERNAL_END` 对所有终端开放；`is_closing` 只作“不回答”的闸。
- 迎宾播放字段删 `greet_playback_seen` / `greet_finished` /
  `greet_play_started` / `greet_play_ms` / `greet_no_response_ms` /
  `greet_since_finish_ms` / `switch_after_finish_ms`；
  `advance_subject` 与人脸模式解耦；`absent_end_ms` 删除。
- D25：恰好 2 次 GREET（A 一次、B 一次），不要求 END；subject switch 不再
  `_notify_sinks(END)` / `clear_session_on_end`；切换丢掉 A 的 pending。
- `Agent.session_end_pending` 退休；`agent.proto` 字段号 2 `reserved`
  （生成代码待重新生成；host 已不再读写）。
- 数据：`v1-A39/D23/D24` 移除；`v1-D25` 改为
  `s-0d2048ad4852-raw.mkv` + `greet_sequence`；v1_new 可跑 21 → 18。
- 测试：IC **427 passed**；编排 **170 passed, 3 skipped**；
  `test_score` **31 passed**。
- AGV 目标回放 **5/5 PASS**：`agv-01-1`、`agv-A07-1`、`agv-03-3`、
  `agv-A26-4`、`agv-12-4`。按用户要求未跑大屏回放，`v1-D25` 的
  `greet_sequence` 目前由 IC 单测覆盖，待下次大屏回放验收。

### 2026-12-02 21:31 全量 AGV suite（新 IC 结束语义）

`run_orch_agv.sh` 8117 + 新 IC，38 条 runnable（4 条 ASR `turn_complete`
仍 blocked）：**34 PASS / 4 FAIL / 0 INCONCLUSIVE**。

失败：

- `agv-01-2`（SOP01 请求重说）：素材/ASR 前提，未出现 sop01 UTTER；已知。
- `agv-A07-2`（SOP A07 打断让话）：本轮 `has_yield` 未命中；**单条 retry
  PASS**，属 YIELD 时序波动，不是稳定回归。
- `agv-12-1`（SOP12 语义情绪）：StartLux `expects_reply=yes` 置信度 0.15
  < 0.55；已知。
- `agv-D15-1`（SOP D15 通用欢迎）：画外音 + 素材是「已在对话中」，无 GREET；
  已知。

其余 34 条通过；新增 `agv-A26-4` **PASS**，`agv-ADD01-3` 本轮 **PASS**。
与旧基线（37 条 33 PASS / 4 FAIL）相比无回归。
产物：`/tmp/sop_tdd_agv_full_20261202/`。


### 2026-12-03 11:04 迎宾规则（按人一次、不看说话）后全量 AGV

`run_orch_agv.sh` 8117 + `ORCH_LIP_CONFIRM=apply`，38 条 runnable：
**36 PASS / 2 FAIL / 0 INCONCLUSIVE**。

- `agv-D15-1` **PASS**：A 先开口也不再阻止迎宾。
- `agv-A07-2` 本轮 **PASS**（上一轮为 YIELD 时序波动）。
- `agv-01-2`（SOP01 素材/ASR 前提）与 `agv-12-1`（StartLux 置信度 0.15）
  仍是已知感知/探针缺口，不是迎宾规则回归。
- `agv-A26-4` 在本轮临时去掉 `tts_answers_played n=2`：Agent 垫话这次是
  「好的，我这就去知识库里查一查」，会被 `tts_answers_played` 当作 agent
  filler 排除；`filler_then_long_answer` 仍是硬门并 PASS。
- 测试：IC **428 passed**；编排 **169 passed, 3 skipped**；`test_score`
  **31 passed**。

### 2026-12-03 12:24 合并 perception-modes 最新代码后全量 AGV

编排服务：本机 **8116**（12:32:52 起，`run_orch_agv.sh`，in-process IC
`49b5f28`，`ORCH_LIP_CONFIRM=apply`，wss）。40 条 runnable：
**36 PASS / 4 FAIL / 0 INCONCLUSIVE**。产物
`/tmp/sop_tdd_agv_full_20261203b/`，服务日志 `/tmp/orch8116.log`。

失败分类（均非迎宾/结束语义回归）：

- `agv-01-2`（SOP01 请求重说）— ② 素材/ASR 前提。ASR 以 HIGH 置信度给出
  `你好，我需要你帮我订一张12/世9号。`，`expects_reply=0.978`、
  `addressed=0.806`，IC 依输入 ANSWER；没有产生「没听清」的 repair 信号，
  IC 无从判断。已知缺口。
- `agv-04-1`（SOP04 假打断）— ③ 宿主唇动门控（apply 假阴性）。ASR 的
  问题 final（`，你可以给我介绍一下你们公司吗？`）两次都被
  `事件门控：宽限到期仍未确认 ⇒ 丢弃` 丢弃；会话停止后才收到 `fail_open`。
  IC 只看到 `turn_complete=MEDIUM` 的 partial，`exit_answer_gate` 要求
  HIGH，因此不答是正确行为。上一轮 PASS，属环境/门控波动。
- `agv-11-1`（SOP11 日程）— ④ StartLux 探针。final 正常（HIGH、唇动确认），
  但 `expects_reply=False` 置信度 **0.113 < 0.55**，按 `role.py` 视为
  「没判出来」，冻结待答后超时丢弃，不答。上一轮 PASS，属探针非确定性。
- `agv-12-1`（SOP12 语义情绪）— ④ StartLux 探针。`expects_reply=True`
  但置信度 **0.155 < 0.55**，按规则不猜答。已知基线缺口。

其余 36 条通过；`agv-D15-1`、`agv-D22-1`、`agv-D17-1` 三条迎宾用例
全部 PASS，`agv-A07-7`（`s-a555f25a1d6d`）与 `agv-03-4`
（`s-f9cc473fdd6c`）均 PASS。

### 2026-12-03 13:33 ASR 服务更新 + StartLux 提示词清理后全量

编排 8122（`run_orch_agv.sh`，`ORCH_LIP_CONFIRM=apply`，in-process IC，
ASR 服务已更新），40 条 runnable：
**35 PASS / 5 FAIL / 0 INCONCLUSIVE**。产物
`/tmp/sop_tdd_agv_full_20261203c/`，服务日志 `/tmp/orch8122.log`。

相对上一轮（36/4）：
- 修复：`agv-12-1`（新 prompt `expects_reply=yes 0.98` → ANSWER）。
- 新增失败：`agv-A06-1`、`agv-A07-2`。
- 仍失败：`agv-01-2`、`agv-04-1`、`agv-11-1`。

逐条：

- `agv-01-2` — ASR 前提未成立。两个 final 都是 HIGH：
  `你好，我需要你帮我订一张12/世9号。`（11.5s）、
  `到时候去上海小学机票。`（15.1s）。IC 在 11.8s/15.3s 分别 ANSWER；
  只有 8.0s 的 partial 上 repair=ask_repeat，final 上 repair=answer、
  expects_reply 0.96/0.78。ASR 没有给出「没听清」信号，IC 无从判 sop01。
- `agv-A06-1` — 双层原因。① ASR 把问题拆成两段：10.9s final
  `欢。嗯，你可以给我介绍一下。`（HIGH，expects_reply=yes 但置信度
  **0.48 < 0.55**，IC 冻结待答）；② 后半句 final
  `，嗯，魔法科技，你们相关的产品吗？` 被唇动门控在 13:36:49 以
  「宽限到期仍未确认」丢弃（seg#4，5.5s，peak=-57.2dBFS），直到
  client_stop 后才 fail_open。IC 只拿到前半句的 MEDIUM/HIGH 混合输入，
  待答超时后被丢弃。
- `agv-A07-2` — 唇动门控丢了打断句。用户真实打断 final
  `我不想听了。`（17.41–19.07s）在 13:38:55 被「宽限到期仍未确认」丢弃，
  client_stop 后才 fail_open。IC 从未看到该 final，因此没有
  barge_class 探针、没有 YIELD，长回答一直播到回放结束。
- `agv-04-1` — 唇动门控丢了问题 final。`，你可以给我介绍一下你们公司吗？`
  （seg#1，4.15s，peak=-）在 13:47:05 被丢弃；seg#2 `嗯，那。` 同样被丢。
  IC 只有 `turn_complete=MEDIUM` 的 partial，`exit_answer_gate` 要求 HIGH，
  不答是正确行为。
- `agv-11-1` — 本轮也是唇动门控，不是 prompt。final
  `哎，我刚下班，帮我计划一下日程吧。`（5.27s，peak=-）在 13:53:09
  被丢弃，fail_open 在 client_stop 之后。上一轮 8116 是 final HIGH、
  expects_reply=False 0.113；本次 prompt 修复后，shadow 复跑同一条
  `expects_reply=yes 0.985` → ANSWER PASS，说明 prompt 已修好，
  apply 下被门控挡在探针之前。

结论：5 条失败中 4 条（A06-1/A07-2/04-1/11-1）的直接原因是
`ORCH_LIP_CONFIRM=apply` 丢弃真实 final；这些 final 多数带
`peak=-`（拿不到电平）或只有很低电平，能量兜底只覆盖短句，长段只能等
唇动，而迟到确认要等 client_stop 后才 fail_open。`agv-01-2` 是 ASR
过置信 / 素材前提。新一轮 ASR 服务更新后，final 的切分与唇动窗口错位更
明显，建议下一步单独审 `orchestrator/asr/lip_confirm.py` 的长段兜底与
`peak_db=None` 处理，而不是继续调 IC/prompt。

### 2026-12-03 17:25 合并 `655b5f5`（ASR 时间轴修复）后定向复跑

8122 用合并后的代码重启，定向 `agv-11-1 / agv-04-1 / agv-A06-1 /
agv-A07-2`：**2 PASS / 2 FAIL**。

- `agv-A06-1` **PASS**：问题不再被拆成两段，final 到 IC 后正常 ANSWER。
- `agv-11-1` **PASS**：final 正常到 IC，新 prompt `expects_reply=yes` →
  ANSWER，target regex 命中。
- `agv-04-1` **问题句已正常 ANSWER**（17:27:03），首观测通过；失败的只剩
  false-barge 子项：`嗯，那。` [13.47,15.32]s（1.85s，peak=-41.0，
  用户电平=-24.5，噪底=-53.4）在宽限到期被丢弃，IC 没听到假打断脚本。
- `agv-A07-2`：打断句 `我不想听了。` [17.41,18.76]s（1.35s，
  peak=-39.0，用户电平=-24.3，噪底=-52.7）仍在宽限到期被丢弃，无 YIELD。

时间轴修复本身确认生效：窗口不再平移（上一轮 `[19.32,24.59]` →
`[12.38,17.80]` 的现象消失），这些 final 也有正常 peak，不再是 `peak=-`。
剩余两条是**另一个更窄的门控问题**：

- `ORCH_LIP_CONFIRM_SHORT_MS=1200`：1.35s/1.85s 都算长段 → 只有 0.6s
  宽限，没有短句能量兜底；
- 即便算短句，`ORCH_LIP_CONFIRM_LEVEL_TOL_DB=6`，而这两个打断/填充句
  比学到的用户电平低约 15dB（-39/-41 vs -24），能量兜底也会拒绝；
- 它们又没有唇动确认，于是被丢在 IC 之前。IC 需要这些短打断来判
  `true_interrupt` / `false_barge`，但门控把它们当背景滤掉了。

下一步二选一：
1. 先跑全量，拿到合并后的新基线（可能还有其他 A07 恢复）；
2. 先加「播放中打断候选」策略：`playback_active` 时，短 final 只要高于
   噪底 + margin 就放行（或标成 barge 候选），让 IC 的 barge_class 过滤，
   而不是用用户电平 ±6dB 卡死。

### 2026-12-03 17:34 SOP04 判定调整 + A07-2 复测

SOP04 口径按用户要求改为：**只要没有打断正常播报就通过**（AGV / 大屏
一致）。`score.py::check_false_barge_soft_resume_or_ignore` 在目标
ANSWER 后无任何 YIELD 时直接 PASS；不再要求误打断脚本必须到达 IC。
`test_score` 31 passed。

- `agv-04-1`：17:33:55 **PASS**（主回答正常，假打断未造成中断）。
- `agv-A07-2`：17:35:23 **PASS**（8122 用 `run_orch_agv.sh` 重启后，
  `VAD 尾静音 300ms / TurnSense 400ms`）。打断句 final
  `我不想听了。` [17.41,18.76]s 这次在 17:34:59.808 拿到
  `lip_mid` 确认（peak=-39.0，用户电平=-31.6，噪底=-52.7），
  IC 立即 YIELD。上一轮失败是唇动确认晚于 0.6s 宽限；重启后确认落在
  窗口内，说明该失败对时序敏感，不是确定性逻辑错误。

### 2026-12-03 18:15 外部 END 全量 reset + 42 条全量 AGV

8122 用 `run_orch_agv.sh` 重启（合并后代码 + END 全量 reset），
42 条 runnable（本地工作区新增 `agv-03-5/03-6`，两条均 PASS）：
**39 PASS / 3 FAIL / 0 INCONCLUSIVE**。产物
`/tmp/sop_tdd_agv_full_20261203e/`，日志 `/tmp/orch8122d.log`。
迎宾/END 相关 `D15-1 / D17-1 / D22-1 / D21-1 / D21-2` 全 PASS，
未发现 reset 引入的回归。

失败：

- `agv-01-2` — ASR 前提未成立。11.0s final
  `你好，我需要你帮我订一张12月世9号。` 与 14.8s `到时候去上海小学机票。`
  都是 `信HIGH 完HIGH`，repair 判 `answer`，IC 两次 ANSWER
  （expects_reply 0.96 / 0.78）。素材里没有「听不清」的声学信号，
  IC 无从触发 sop01。
- `agv-A06-1` — 修复语抢跑 + 探针置信度衰减。11.7s IC 因 partial
  `嗯你可以给我介绍一下`（11.3s 起 `信LOW`）发起 sop01 repair；
  12.4s 的 final `嗯，你可以给我介绍一下，这么笨吗？嗯模。` 到达时
  sop01 正在播，`_greet_playback`（首答前播报）路径直接判 HARD →
  YIELD，把真正的问题让掉。随后片段 `把科技，你们……`、`相关的产品嘛。`
  的 `expects_reply` 依次降到 0.45 / 0.30（<0.55），待答话轮在
  18:17:45.894 与 18:17:47.773 两次 `content-verdict timeout` 后丢弃，
  没有 ANSWER。对照：17:25 的复跑没有 sop01 抢跑，首句直接 ANSWER
  （PASS），属时序敏感。
- `agv-A07-4` — ASR 幻觉 + 话轮完成度丢失。9.9s 问题的 final 在 ASR 侧是
  `完HIGH`，但宿主 `AsrFinal` 不携带 `turn_complete`，IC 只能等周期快照；
  下一次快照里已经变成新的 partial `完LOW`，于是 IC 侧该话轮是
  `done=LOW + turn_identity_hold=True`，从未被消费。10.3s ASR 又给出幻觉
  final `Hello。`（`完HIGH`，交叠 0.38），成为新话轮；该轮
  `speech_is_subject=False`（嘴动背书不匹配），内容探针从未发出
  （日志无 `StartLux content`）。20.5s `停，我不想和你讨论这个了。`
  final `完HIGH`，`expects_reply=no (0.55)` → 不答；此时也没有播报
  （问题从未被回答），所以没有 YIELD。对照：13:33 的同一条没有
  `Hello。` 幻觉，问题 final 以 `done=HIGH` 到达并触发 YIELD，PASS。

本轮 3 条都属于感知/探针时序问题（ASR 过置信、repair 抢跑 + 探针
置信度衰减、ASR 幻觉 + final 不带 turn_complete），不是 END 全量 reset
或迎宾规则引入的回归。

### 2026-12-03 repair 持续门槛 + 去掉首答前 HARD

A06-1 三次复跑全 PASS（19:08–19:10），但 18:15 的失败揭示了 IC 的两条
脆弱路径，已修：

- **sop01 需要持续听感存疑**：新增 `state.hearing_doubt_ms` 与
  `Thresholds.hearing_doubt_hold_ms = 800`。只在本拍 `hearing_doubt`
  成立且**用户没有在说**时累计；重新开口或听感恢复清零。
  `needs_repair_probe` 与 `_consider_repair` 发出 UTTER 前都校验。
  - 有正文时要求持续 ≥ 800ms（A06-1 的句中短暂 LOW 不再触发）；
  - 空转写 / 纯标点（SOP13/14）不要求持续时间，避免响度提示被拖住。
  - 没有按「asr_confidence >= MEDIUM 清零」处理：截断「…」/重叠/低信噪比
    在 HIGH 下同样成立，SOP01 仍需能对它们发起 repair。
- **去掉首答前播报的 HARD 捷径**：`advance_barge` 的 QUICK_CHECK 与 SOFT
  相位里，凡是「`_pre_answer_greet` + 有正文 → HARD」的分支全部删除。
  之前修复语播放期间的一个 HIGH 完整问题会被当成打断 YIELD 掉（A06-1）；
  现在停播后回到正常回答路径，由内容判单决定答不答。
- 本期 pause/resume 关闭（`Engine.USE_PAUSE_RESUME=False`，AGV 与大屏
  一致），接口保留；`_pre_answer_greet` 只剩「正在播」时的判决使用。

测试：IC 420 passed / 18 skipped；编排 169 passed / 3 skipped；
`test_score` 31 passed。新增回归用例：
`test_brief_low_confidence_does_not_ask_to_repeat`、
`test_sustained_low_confidence_allows_repair`、
`test_repair_probe_arriving_while_user_resumes_does_not_utter`。

### 2026-12-03 20:02–20:15 repair 门槛 + 去 HARD 后定向验证

8122 以 `run_orch_agv.sh` 重启（新 IC + `apply`）后定向复跑：

- `agv-A07-4` **PASS**：10.1s 直接 ANSWER 问题；19.3s 对「停」YIELD。
  首答前 HARD 去掉后，问题句不再被吞。
- `agv-A06-1` **PASS**（20:15 复跑）：11.5s WAIT、12.5s ANSWER
  `嗯，你可以给我介绍一下。这么笨吗？嗯膜。`（`answer_after_wait`
  命中 介绍）。sop01 抢跑消失，HIGH 完整问题不再被 YIELD。
- `agv-A07-2`：一轮 PASS；另一轮打断句 `我不想听了。` 仍被宿主唇动
  门控在 0.6s 宽限内丢弃（`peak=-39.0，用户电平=-24.3`），属已知宿主
  门控波动，与本轮 IC 改动无关。

验证中发现并修复了一个**宿主事件记录缺陷**：`ANSWER` 上报只带
`action.text`（ANSWER 没有 text），events.jsonl 里只剩当拍已被新 partial
覆盖的转写（A06-1 记成「法」）。现 `downstream._dispatch` 对 ANSWER
改用 `action.transcript`（冻结证据）；`score.py` 新增 `_answer_text()`，
ANSWER 类观测优先用事件 `text`、回退转写。

测试：IC 420 passed / 18 skipped；编排 169 passed / 3 skipped；
`test_score` 31 passed。

### 2026-12-03 21:32–22:01 全量 AGV suite（8116，最新代码）

远端 `feat/perception-modes` 无新提交（`356597a` 已在本地历史中；本地领先
8 个提交），IC `origin/P05` 与本地 HEAD 同为 `49b5f28` —— 本轮无需合并。

离线：IC 420 passed / 18 skipped；编排 170 passed / 3 skipped；
`test_score` 31 passed。

全量 **41 runnable：40 PASS / 1 FAIL**。

| 用例 | 结果 | 证据 |
|---|---|---|
| `agv-A06-1` | PASS | `WAIT sop=06` 后 `ANSWER`，命中「魔珐\|介绍」 |
| `agv-A07-2` | PASS | YIELD @18.9s；门控 `lip_start [17.41,18.75]` |
| `agv-A07-4` | PASS | YIELD @19.1s |
| `agv-11-1` / `agv-04-1` | PASS | 问题句正常 ANSWER |
| `agv-01-2` | **FAIL** | 期望 sop01，实际直接 ANSWER |

`agv-01-2` 归因（非本轮回归：12-01 起的归档全量里同一条都是同一失败）：

- 片段是「噪声盖住关键词」的订票请求。ASR 给出 **HIGH** 置信、但被噪声
  污染的完整转写（`你好，我需要你帮我订一张12月世9号。` /
  `到时候去。` / `上海小学机票。` 三段），IC 对每段都直接 ANSWER。
- 决策链上没有任何「听感存疑」：`asr_confidence=HIGH`、`overlap=False`、
  AEC SNR 中位数 7.6dB（阈值 `snr_low_db=5.0`）、无省略号/纯标点。
  `needs_repair_probe` 因此不问 StartLux，`expects_reply=yes (0.96)` 直接答。
- AEC 确实在 21:33:10–15（音频约 3.4–7.5s）报过 `burst=True/click|pop`，
  但 `_perc_values()` 只取「当前音频位置前 2.5s」，final 到达时（约 10.3s）
  突发窗口已过期；`感知字段 … 突发=None`。即使带上了，IC 的
  `hearing_doubt()` 也不看 `noise_burst_detected`。
- 即：现有协议下 IC 无法从这些信号判断「转写被噪声污染」，与本期
  「sop01 只对持续 LOW/可信的听感存疑发起」的规则一致。若要让该用例
  转绿，需要新增契约（把 burst 归属到 ASR 段窗口交给 IC，或把 burst
  纳入 hearing_doubt），不是 IC 内部能补的。

### 2026-12-03 20:12–22:06 `agv-A07-2` 连续回放（波动率）

同素材 `s-2f33e8eba714-raw.mkv` 连跑 **9 次：5 PASS / 4 FAIL（44%）**。

| 会话 | 门控结果 | 结果 |
|---|---|---|
| `4b41182442ec` | 段#2 宽限到期丢弃 | FAIL |
| `b09f13f2244a` | `lip_start [17.41,18.66]` | PASS |
| `df92e3a02c0e` | `lip_start [17.41,18.45]` | PASS |
| `34c2b4ba6dbe` | `lip_start [17.41,18.77]` | PASS |
| `7f8938503200`（全量） | `lip_start [17.41,18.75]` | PASS |
| `dc41e21af43d` | 段#2 宽限到期丢弃 | FAIL |
| `38df16ef8f2a` | 段#2 宽限到期丢弃 | FAIL |
| `ef66b49aa0f0` | `lip_start [17.41,18.77]` | PASS |
| `c062d66e4110` | 段#2 宽限到期丢弃 | FAIL |

- 9 次的 ASR final 窗口 `t0` 全部是 17.41，文本/时长一致；差异只在
  **人脸服务有没有在这句期间报 `speaking=True`**。
- 失败轮次 16–28s 的人脸采样全部 `唇动=SILENT`；通过轮次在
  18.2–18.8s 有 `说话中`。
- 原始 ch2 电平：前一句问题 -33.2dBFS RMS，插话 -40.1dBFS（低 7dB），
  只比背景高 ~9dB。同一场里更响的问题每次都能确认。
- 该段 1350ms > `SHORT_MS=1200`，且 `peak=-39.0` 与用户电平差
  7.4–14.7dB > `TOL 6dB`，能量兜底也放不过。
- 失败在 22:04–22:06 成簇，像人脸服务状态/负载相关。已整理成给感知侧
  的报告：`a07-2-lip-flaky-report-2026-12-03.md`。

### 2026-12-04 00:0x 代码评审 + 修复后全量

两轴评审（Standards / Spec）后修复：

- **恢复 356597a**：工作区此前把该提交的 4 个文件整段回退（300ms
  静音窗、`ORCH_LIP_CUT_POST_FINAL_MS`、`final_seen`、`SHORT_LEVEL`）。
  已恢复，6 个文件与该提交零差异；服务重启后 banner 显示
  `静音 300ms / final 归属 800ms / SHORT_LEVEL=0`。
- **sop01 直通分支也过 800ms 门槛**：`decide()` 里 `fresh_turn + LOW`
  原先第一拍就 UTTER，现在先 WAIT，持续够久才请再说；新增
  `test_first_low_tick_does_not_utter_repair`。相关旧用例补
  `hold_hearing_doubt`。
- **GREETING 退出按 p05 §2.2 收紧**：TTS 未开声时用户立刻开口不提前
  退出；2s 且用户已开口才兜底；新增 `greet_playback_seen` 与回归用例。
- **ADD01 旁人与画外音用例恢复运行**（9 条），仅 5 条 SOP05 暂停/续播
  用例逐条 skip；`needs_repair_probe` 复用 `_hearing_doubt_held`。
- **proto 重新生成**：`agent_pb2` 与 `reserved session_end_pending` 对齐。
- 文档：BRIEF 的 SOP05 口径、lip-cut 默认值注释、4 条 blocked 用例补
  `blocked_reason`。

离线：IC 431 passed / 9 skipped；编排 170 / 3；scorer 31。

抽样 7 条（01-1、A06-1、A07-2、A07-4、11-1、12-1、D15-1）全 PASS。
全量 **39 PASS / 2 FAIL**：

- `agv-01-2` 已知 ASR 过置信（噪声句仍 HIGH），未变；
- `agv-A07-4` 本次 `no YIELD and no ANSWER`，与归档 `20261203e`
  同一条同报错；问题是问题句 final 的 `完HIGH` 在 IC 取拍前被紧随的
  空 `完LOW` 帧覆盖，属宿主/ASR 状态竞态，非本轮改动引入。

### 2026-12-04 SOP01 用例收敛

AGV 的 SOP01 runnable 有两条：`agv-01-1`、`agv-01-2`。`01-2` 的噪声句
ASR 仍给 HIGH 置信（`12月世9号` / `上海小学机票`），IC 按规则直接作答，
无法触发 sop01；等 ASR 置信度校准/噪声元数据。`01-2` 已标 `blocked`
（原因写进 `blocked_reason`），SOP01 由 `01-1` 继续覆盖；AGV runnable
从 41 变 40，`test_score.py` 的计数与断言同步。

### 2026-12-04 剩余用例归因 + A07-4 修复 + 03-3 探针

剩余 27 条：**24 PASS / 3 FAIL**，失败均为感知/时序问题：

- `agv-03-5`（唇动门控丢问题句）：ASR 段 `[6.13,8.03]s`、peak=-37.3、
  噪底=-54.6（真实人声），0.6s 宽限内人脸 5.3–9.3s 全 `SILENT` → final
  被丢弃，IC 没有收到问题。通过轮同段 `peak=-37.3`，人脸在 `t=6.60s`
  报说话 → `lip_mid` 确认 → ANSWER。**人脸 speaking 漏判**。
- `agv-ADD01-3`（ASR 拆句 + 交叠误标）：主体问题被拆成
  `你可以给我介绍一下。` + `以吗？` 两条 final，且都标 `交叠=Y
  (0.71/0.72)`；IC 按 overlap=听感存疑走 SOP01，于是没有主体 ANSWER。
  通过轮是单条 final、`交叠=N(0.09)` → 正常 ANSWER。
- `agv-03-3`（backchannel 误 YIELD）：播报刚停、用户说「原来如此」，
  IC 走「先交接」分支 YIELD；当时 StartLux 从未被问过这句
  （`maybe_schedule` 只在播报中或有旧票时问 barge_class）。已加
  `handoff_window(state)`：播报停 + 上一句已答 + 新正文时也问
  barge_class；判 backchannel 后 `stamped_backchannel` 挡住 YIELD。
  单测 433 passed（新增 probe 触发 + tick 不 YIELD）；03-3 连跑
  **10/10 PASS**，但这 10 次 TTS 都还没播完，未真正走到「播报结束后
  接话」路径（该路径由单测覆盖；StartLux 回包慢时仍可能来不及）。

A07-4 的宿主修复（有文本 `AsrFinal` 也写 `turn_complete`）验证：
修复后连跑 **5/5 PASS**，动作是 10.1s ANSWER 问题句、19.1s YIELD。

viz：`/tmp/viz-20261204/agv-03-5_fail_focus.mp4`、
`/tmp/viz-20261204/agv-ADD01-3_fail_focus.mp4`。

### 2026-12-04 全量 AGV（最新 IC 9ce0535 + 宿主 9ff23c6）

重启 8116 编排（新进程加载最新子模块）后全量：**40 runnable，39 PASS / 1 FAIL**，
blocked 6（均为用例自身暂缓）。退出状态由 `tee` 吞掉，以 `summary.jsonl` 为准。

唯一失败 `agv-ADD01-3` 仍是既知的 ASR 拆句 + 交叠误标，非 IC 逻辑：

- `[7600ms] 你可以给我介绍一下。` `交叠Y(0.53)`
- `[9100ms] 看你吗？` `交叠Y(0.60)`

主体问题被拆成两条 final 且都带交叠，IC 没有拿到完整主体句，`介绍.*你`
无 ANSWER。通过轮为单条 final、`交叠N`。

本轮 `agv-A07-2`、`agv-A07-4`、`agv-03-3`、`agv-03-5` 均 PASS（A07-4 宿主
`turn_complete` 转发修复、03-3 handoff 探针修复在最新代码上稳定）。
产物：`/tmp/agv_full_20261204/`。
