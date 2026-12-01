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
