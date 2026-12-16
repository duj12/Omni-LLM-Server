# JEV state head 变更（2026-12-15）

> 当天两批改动：
>
> **A. 题集下线**：`act.count` / `beh.duration` 两道 score 题不再由 OneJev
> 作答，题数 full 16→14 / turn 15→13；`ACTION.events[].count` 与
> `BEHAVIOR.duration_s` 键保留恒 `null`（见 §A）。
>
> **B. 画面提频**：state head 的画面从 1fps 双帧升到 **2fps 三帧**（500ms
> 间距），让 motion 类槽位的时间判断不再带 2 倍系统性偏差；Omni 主流
> （1s 节拍进 KV）**完全不动**（§1-§8）。
>
> **C. 追加（2026-12-16）**：代码缺省对齐脚本缺省（fps=2.0 / frames=3），
> 回滚改为显式 env（§10）；随后 frames 缺省改为**跟 fps 自动**
> （`int(fps)+1` 铺满 1s 时间轴，§10 末）。
>
> 前置分析见 `docs/jev-state-head-usage-2026-12-10.md`（消费链与字段落点，
> 其头部注记同步记录了这两批）与 `docs/vision-state-compare-2026-11-20.md`
> （可靠性实测）。

## A. 题集下线：`act.count` / `beh.duration`（16→14 问）

**决定**：两道 `score` 型题从题集删除；次数与时长的数值语义**留待
State Engine**（原折算逻辑的定位就是"引擎上线前的过渡期估计"）。为下游
schema 兼容，E2 落点键**保留但恒 `null`**：`ACTION.events[].count = null`、
`BEHAVIOR.duration_s = null` —— 下游解析不用改，也不会再拿到编出来的数。

| 文件 | 改什么 |
|---|---|
| `state_head/questions.py` | 删 `ACTION_COUNT_LEVELS` / `BEHAVIOR_DURATION_LEVELS` / `_score()`；`build_questions` 题数 16→14（full）/ 15→13（turn） |
| `state_head/assemble.py` | 删 `_score()` 与 `DURATION_SECONDS` 档位折算（`1 + round(expected)` / 查表）；`act.type` 事件的 `count` 恒 `null` |
| `orchestrator/omni/state_schema.py` | `KEY_SLOTS` / `_SLOT_PATHS` 删 `beh.duration`（BEHAVIOR 白名单槽位 4→3） |
| `orchestrator/omni/describe.py` | `_SLOT_OMIT` 删 `beh.duration` |
| `state_head/README.md` / `app.py` docstring | 题数、字段表同步（`count` 恒 null、`duration_s` 恒 null） |
| `orchestrator/tests/test_state_merge.py` | `t_state_head_contract` 锁 14/13 题 + `count` 恒 null |

对消费侧的影响（对照 usage 文档 §3.1/§5）：`BEHAVIOR` 渲染少了时长段，
Agent 的 STATE_JSON 里 `count`/`duration_s` 恒 null —— `ACTION.type` 带
置信度、`null` vs `[]` 门控等真正有信息量的部分不变。

## 1. 背景与目标

- 12-10 文档 §6：`beh.motion` 等槽位在 1fps 双帧下不稳。motion 判断靠
  对比两帧位移，1s 间距下小动作（抬手、点头）位移太小判不出。
- 方案：**帧距减半（1s→0.5s）+ 帧数 2→3**，窗口从 1s 变 1s（3 帧 × 0.5s），
  motion 证据密度翻倍，duration 窗口不变。
- 节拍保持 `ORCH_STATE_INTERVAL_S=1s`：state 请求频率不变，
  只改**每次请求里的帧内容**。

## 2. 设计（两处与立项稿的偏差，均已确认）

| # | 设计点 | 决定 | 为什么 |
|---|---|---|---|
| 1 | state 新帧判定时钟 | **新增 `omni.last_state_frame_at`**，`last_frame_at` 语义不动 | `last_frame_at` 的语义是"帧已**随音频进 Omni KV**"（`session._seconds_since_last_frame` 的注释专门解释了为什么不能用 offer 时刻）。若改成供帧时刻，描述链的帧新鲜度闸会"闸开了、帧还没进 KV"。state 循环的新帧判定换用新时钟，两条链各用各的 |
| 2 | 旁路供帧间隔 | **`int(1000 / ORCH_STATE_FPS)` 推导**，不写死 500ms | 写死 500ms + fps 可配 = 新造一个"fps 与实际帧距不匹配"的静默错误源。推导后：fps=1.0 → 1s 供帧（**与旧行为等价，向后兼容**）；fps=2.0 → 500ms。配置单点，错误类在结构上消灭 |

## 3. 帧的两条路（改动后）

```
前端 25fps face 流（真机）/ replay --omni-fps（回放）
  │
  ├─ 每 1s（OMNI_INTERVAL_MS=1000）→ omni.offer_frame()   → _pending_frame
  │                                                      → 下块音频 _send() 进 Omni KV
  │                                                        （主流 1fps，不动）
  │
  └─ 每 int(1000/fps)（fps=2 → 500ms）→ omni.offer_state_frame()
                                         → 直接进 _frame_history（**不进 Omni KV**）
                                         → last_state_frame_at = now
                                           （state 循环新帧判定 + recent_frames_b64 源）
```

- 帧历史的唯一写者是 `offer_state_frame`（单写者原则）；`_send` 不再入史。
- 历史容量 `[:-4]` → `[:-8]`（3 帧 + 启动期余量，8 帧 = 4s@2Hz）。
- **可比性不变量修订**（原 `session.py` `_run_state` docstring："拿到的是已进
  KV 的帧"）：state head 现在会看到 Omni 没见过的 500ms 中间帧。接受此差异
  （Omni 主流提 2fps 影响面大一个量级，不做），两条链结论的可比性以
  1s 档帧为交集。

## 4. 改动清单

| # | 文件 | 改什么 |
|---|---|---|
| 1 | `orchestrator/omni/client.py` | 新增 `offer_state_frame()`（入史 + `last_state_frame_at`）；`_send` 摘除入史；历史容量 `[:-8]` |
| 2 | `orchestrator/config.py` | 新增 `omni_state_fps`（`ORCH_STATE_FPS`，**缺省 1.0 向后兼容**） |
| 3 | `orchestrator/omni/state_client.py` | 构造函数加 `fps` 参数；请求 body **恒发** `"fps"` 键 |
| 4 | `orchestrator/session.py` | `_maybe_feed_omni` / `on_video_omni` 加 fps 推导间隔的旁路供帧（`_feed_state_frame`）；`_state_loop` 新帧判定换 `last_state_frame_at`；StateClient 构造传 `fps` |
| 5 | `orchestrator/run_orch_{104,agv,agv_gate,screen,robot}.sh`、`.env.example`、README | `ORCH_STATE_N_FRAMES` 缺省 2→3；新增 `ORCH_STATE_FPS=2.0` |
| 6 | `orchestrator/tests/test_state_merge.py` | 锁 body `fps` 断言（见 §5）；锁 `offer_state_frame` 入史行为 |
| 7 | `orchestrator/tools/bench_compare.py` | 喂帧改调 `offer_state_frame`（`_send` 不入史后必需）；body 带 `fps`；新增 `--n-frames` |
| 8 | `orchestrator/tools/vlm_jev_eval/{arms,run_eval}.py` | 同上：`_push` 改调 `offer_state_frame`；`Worker` 加 `state_fps`/`state_n_frames`；CLI 加 `--state-fps`/`--state-n-frames`（缺省 1.0/2 = 旧行为） |
| 9 | `state_head/bench_sop.py` | 参数化重跑开关：`--fps`（抽帧率 + body 的 fps）与 `--win-frames`（每窗口帧数），缺省 1.0/2 = 11-19 基线不变 |

**state_head 服务本体零改动**（`app.py` / `backends.py` / `questions.py` 等）：
`fps` 透传链路（`app.py:165` 的 `req.fps` → `backends.py:80` 的
`build_media(fps=...)`）早已存在，编排侧开始随请求发这个字段即生效。
§4 里唯一动的 state_head 文件是 #9 的 `bench_sop.py` —— 那是评测脚本，
不在服务请求链路上。

## 5. 验证：两道闸

### 第一道（单测，本次交付）：锁"发了且值正确"

风险点：`fps` 漏发/错值 = **静默错误**——请求照常成功，但 Flide 按 1s 打
时间戳，0.5s 间距被按 1s 解读，motion/时长系统性偏差 2 倍，不报任何错。

- `test_state_merge.py::t_state_client`：`_Cap` 捕获请求体，断言
  `body["fps"] == 2.0`（显式配置）与 `== 1.0`（缺省）；
- `offer_state_frame`：入史时序（旧在前）、容量 8 截断、`last_state_frame_at`
  更新、不影响 `_pending_frame`。

单测**证不了**"Flide 真按 fps 打了时间戳"——那是服务端行为，见第二道。

### 第二道（bench，上线前必须）：服务端行为 + 可靠性重测

- 11-19 的"4 稳 6 不稳"结论是在 **1fps 双帧**输入分布下测的；0.5s 间距是
  不同分布，**不重跑 `bench_sop.py` 不上线**；
- 重跑命令（参数化开关见 §4 #9，与线上一致的 0.5s 间距 × 3 帧窗口）：
  `python -m state_head.bench_sop --clips ... --fps 2 --win-frames 3`；
- 回放验证：replay 必须配对 `--omni-fps 2`（与 orchestrator 侧
  `ORCH_STATE_FPS=2.0` 一致）——replay 按自身节奏发帧，orchestrator 的旁路
  闸只限流不增帧，发帧率低于 fps 配置时历史帧距会大于 1/fps，又是同类
  静默偏差。工具侧硬编码 2 帧 1fps 的评测脚本
  （`tools/bench_compare.py`、`vlm_jev_eval/arms.py`）同步改。

## 6. 闸门语义（不变，明确记录）

**节拍优先，帧数不足不拦截**（`_state_loop` + `_run_state`）：

```
时间到（距上一拍 ≥ interval）？
  ├─ 没到 → 跳过
  └─ 到了 → 有新帧吗（last_state_frame_at 变了）？
        ├─ 没变（上行断流/画面没更新）→ 跳过
        └─ 变了 → recent_frames_b64(n_frames)：
              3 帧 → 满窗 video（fps=2 → 0.5s 间距）
              2 帧 → video（fps 告诉服务端真实帧距）
              1 帧 → image 分支（无 motion 可言，预期降级）
              0 帧（历史空）→ return，不发   ← 唯一拦截点
```

2fps 供帧下"有新帧"几乎恒成立（每 500ms 进一帧，1s 节拍内必有新帧）。
启动期前 1~2 拍帧不足走降级（1 帧 image / 2 帧短窗），无害。

## 7. 延迟与资源预算

- 每请求帧数 2→3：token/带宽/推理 +50%，与 Qwen3-Omni 共卡时
  `ORCH_STATE_TIMEOUT_S=0.8s` 预算可能吃紧，熔断率可能上来——重跑 bench 时
  观察 `latency_ms` 分布；
- 编排侧缩图 `ORCH_STATE_MAX_PX=640` 不变，多一帧 ≈ 多一份 640px JPEG
  上行（数十 KB 量级）。

## 8. 回滚

`ORCH_STATE_FPS=1.0`（旁路退化为 1s 供帧，与旧行为等价；2026-12-16 起
帧数缺省跟 fps 自动，1.0 → 2 帧，**只设这一个就够**）。
显式 `ORCH_STATE_N_FRAMES=2` 效果相同——脚本 env 一改即回 11-19 基线，
无需回代码。

## 9. 改后两条链取值对照（本次 state head 差异点）

> 按 `orchestrator/run_orch_104.sh` 在 104 上启动的生效值。
> 每列括号里是**代码兜底**（env 未设时的默认；**2026-12-16 起兜底值提到
> 2.0/3，与脚本缺省一致** —— 回滚改为**显式**设
> `ORCH_STATE_FPS=1.0`（帧数自动跟成 2），见 §8）。
> 两条链数值刻意不一致：提频只动 state 旁路，Omni 主流完全不动。

| 字段 | state head 链（旧 → 本次） | Omni 链（未动） |
|---|---|---|
| interval（节拍） | 1s → **1s（不变）**（`ORCH_STATE_INTERVAL_S=1`，`run_orch_104.sh:102`；兜底 1.0s，`session.py:258`） | 描述定时 **10s 且仅静默时** + VAD 断句点 + 起点全量（`ORCH_STATE_HEAD=1` 使 `_DEF_DELTA_INTERVAL=10`/`_DEF_DELTA_ALWAYS=0`，`run_orch_104.sh:84-97`；state head 关时才是 1s/不看语音活动） |
| fps（供帧率） | 旧无此 env（等效 1.0）→ **2.0**（`run_orch_104.sh:111`；兜底 2.0，2026-12-16 起，`config.py:311`）→ 旁路每 `int(1000/fps)=500ms` 供帧 | **1fps 固定、无 env**：`OMNI_INTERVAL_MS=1000`（`session.py:1654`） |
| 每请求帧数 | 2 → **3**（`run_orch_104.sh:108`；兜底**跟 fps 自动** `int(fps)+1`，2026-12-16 起，`state_client.py`）＝ 3 帧 × 0.5s = 1s 窗口 | **1**：每 1s 音频块只挂 `_pending_frame` 的最新帧（`client.py:260-262`） |
| 帧的去向 | `offer_state_frame` → `_frame_history`，**不进 KV**（旧为随 `_send` 入 KV 时入史） | `offer_frame` → 随下块音频 `_send` **进 Omni KV** |

- 两套独立时钟保证互不干扰：state 新帧判定用 `last_state_frame_at`，
  KV 新鲜度闸用 `last_frame_at`（§2 #1）——state 提频不会加快或加深
  Omni 的进 KV 节奏。
- 回放配对约束：`orchestrator_replay.py --omni-fps 2` 必须与
  `ORCH_STATE_FPS=2.0` 一致（§5 第二道），否则历史帧距 > 1/fps，
  服务端按请求里的 `fps` 打时间戳会产生同类静默偏差。

## 10. 追加（2026-12-16）：代码缺省对齐脚本缺省（fps=2.0 / frames=3）

§1-§8 交付时代码兜底仍是 `fps=1.0 / n_frames=2`（"缺省=旧行为，回滚零操作"）；
2026-12-16 把**代码缺省提到 2.0/3**，与各 `run_orch_*.sh` 的 export 缺省一致，
消除"绕过脚本裸跑 `python -m orchestrator.main` 会静默退回 1fps×2 帧"的
不一致。

| 文件 | 改什么 |
|---|---|
| `orchestrator/config.py:304/:311` | `ORCH_STATE_N_FRAMES` 缺省 `"2"→"3"`、`ORCH_STATE_FPS` 缺省 `"1.0"→"2.0"`（注释标注回滚组合） |
| `orchestrator/session.py:273-274/:292` | config 兜底值同步 2.0 / 3（config dict 缺键时的兜底，生产路径读 config） |
| `orchestrator/omni/state_client.py:76-79/:87` | 构造签名 `n_frames=2→3`、`fps=1.0→2.0`（`or 1.0` 守卫同步 → `or 2.0`） |
| `orchestrator/tests/test_state_merge.py` | `t_state_client` 缺省用例断言 `({}, 2.0)`（原锁 1.0） |
| `orchestrator/README.md` env 表 | 两行缺省值同步（`3` / `2.0`） |
| `orchestrator/omni/client.py:286` | `recent_frames_b64(n=2)` 缺省同步为 `3`（调用方本来就显式传 n，清掉旧基线遗留） |
| `orchestrator/raw_dump.py:705` | 复现提示里硬编码的 `--omni-fps 1` 去掉（改走 replay 缺省 2.0；否则回放 1fps 供帧 + 声明 fps=2.0 = 静默 2× motion 偏差） |
| `orchestrator_replay.py:42/:128/:2420/:2543`、`orchestrator/README.md:574/:619` | 残留的 "Omni 1fps" 注释/说明同步为 2fps（`DEFAULT_OMNI_FPS=2.0`） |

不变的部分：`.env.example` 与五个 run 脚本本来就是 3/2.0；评测工具
（`bench_sop.py`、`vlm_jev_eval`、`bench_compare.py`）的 1.0/2 缺省**保持
不动**——它们是 11-19 基线的锚点，重测对比时用显式参数切换。

**回滚语义变化**：原来是"什么都不设即回滚"；现在回滚必须**显式**设
`ORCH_STATE_FPS=1.0`（§8 的命令不变，语义从"缺省即回滚"变为"显式 env 回滚"）。

## 11. 追加（2026-12-16 二次）：帧数缺省跟 fps 自动（铺满 1s 时间轴）

§10 把帧数锁成常量 3 后，单改 `ORCH_STATE_FPS` 会造成帧距与窗口不配
（fps=1 时 3 帧 = 2s 窗口）。改为：`ORCH_STATE_N_FRAMES` **未设/空 =
None（跟 fps 自动）**，`int(round(fps)) + 1` —— fps=1 → 2 帧、fps=2 →
3 帧，恒铺满 1s 时间轴；显式给值才锁死（显式 0 被钳成 1 帧）。

* 唯一推导点在 `StateClient.__init__`（`n_frames=None` 时按 `self.fps`
  算）；`config.py` 缺省解析为 `Optional[int]`，`session.py` 原样透传，
  五个 run 脚本与 `.env.example` 的缺省改为空。
* 回滚进一步简化：**只设 `ORCH_STATE_FPS=1.0`**，帧数自动跟成 2，正好
  旧基线（显式 `ORCH_STATE_N_FRAMES=2` 仍等效）。
* `t_state_client` 补断言：`fps=1.0→2`、缺省→3、显式 `None→2` /
  `n_frames=2` 锁死、显式 `0` 钳成 1。
