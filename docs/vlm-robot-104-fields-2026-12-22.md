# 机器人 104 部署：VLM 输出字段说明（依据 `orchestrator/run_orch_robot_104.sh`）

> 2026-12-22 更新（原 2026-12-17 整理）。本文介绍这套部署里 **VLM 实际输出的字段**（STATE 结构化链 +
> OMNI 自由文本链 + 合并结果），自包含可独立阅读；
> 编码体系（E0/E1/E2）背景见 `docs/vlm-state-vs-omni-fields-2026-12-17.md`。

## 1. 总览：两条链各自输出什么

| 链 | 输出形态 | 节奏 | 职责 |
|---|---|---|---|
| STATE（state head，E2） | 逐槽英文枚举 + 置信度 JSON | 1s 一拍，全量 13 题 | 所有可判定枚举槽位 |
| OMNI（describe 文本） | 2 行中文关键词 | 起点 1 次 + 每轮 | 人物外观 + 画面物品 |

分工互斥且完备：**STATE 答全部枚举槽位，OMNI 只答自由文本**。
下游最终拿到的是两者合并后的三段式文本（见 §4）。

## 2. STATE 输出字段（13 题）

### 2.0 门控：`person_visible`（第 0 问，决定整套空值语义）

**画面里能否看到一个清晰的人物主体**（可部分遮挡，主体可见）：

| person_visible | 枚举槽位 | ACTION | 语义 |
|---|---|---|---|
| 是 | 正常输出（判不了才 `unknown`） | `[]` | 人在场，只是没动作/没观察到 |
| 否 | `ATTENTION`/`BEHAVIOR`/`POSITION` 强制 `null（人物不在画面）` | `null` | 人不在画面 |

> 「没人」≠「没动作」：两者对交互策略完全相反，只有这个门控能区分。

### 2.1 ATTENTION 组

**`attn.orientation`** —— 身体朝向（身体+头部合并整体朝向）：

| 值 | 含义 |
|---|---|
| `facing_camera` | 面向镜头（正对） |
| `angled` | 斜对镜头 |
| `sideways` | 侧身 |
| `back_to_camera` | 背对镜头 |
| `unknown` | 无法判断 |

**`attn.gaze`** —— 视线落点（**3 选 1**，2026-12-22 收敛；优先按眼睛朝向判断，其次结合头部朝向）：

| 值 | 含义 |
|---|---|
| `at_camera` | 看向摄像头（正对镜头或与镜头对视） |
| `at_others` | 看向镜头以外的其他方向（原 `at_screen`/`at_person`/`at_object`/`wandering` 合并） |
| `unknown` | 无法判断（如眼部被遮挡） |

### 2.2 ACTION 组

**`act.type`** —— 短时动作（10 选 1，观测窗口**最近 1s**；已结束但落在窗口内也算）：

| 值 | 含义 |
|---|---|
| `nod` / `shake_head` / `wave` / `point` / `thumbs_up` / `raise_hand` / `clap` / `hand_over_object` | 点头 / 摇头 / 挥手 / 指向（用手或手指指向物体、人物或方向）/ 竖大拇指 / 举手 / 鼓掌 / 递交物品 |
| `other` | 有其他明显动作（具体是什么看 OMNI 文本） |
| `none` | 窗口内没有明显动作（⇒ `events=[]`） |

### 2.3 EMOTION 组

**`emo.visual`** —— 视觉情绪（**只看表情**，不参考说话内容/语气）：

| 值 | 含义 |
|---|---|
| `happy` | 高兴（明显微笑、外放愉快） |
| `satisfied` | 满意（放松 + 认可，脸颊放松、嘴角轻扬） |
| `neutral` | 平静（中性表情） |
| `confused` | 困惑（眉间收紧、眉头内侧上挑） |
| `dissatisfied` | 不满（轻中度负面，无明显攻击性） |
| `impatient` | 不耐烦（明显烦躁、紧锁眉头、目光锐利） |
| `angry` | 愤怒（强烈愤怒线索、嘴角下压） |
| `sad` | 悲伤（嘴角下垂、眉部呈悲伤特征） |
| `surprised` | 惊讶（睁大眼、张嘴） |
| `other` | 有其他明显情绪 |
| `unknown` | 证据不足，或人脸不可见（脸清晰可见时不选） |

语音侧情绪由编排侧晚融合：合并行的 `label`=综合结论、`visual`=本槽原值、
`conflict=true` 表示两侧打架。

### 2.4 BEHAVIOR 组

| 槽位 | 枚举 |
|---|---|
| `beh.posture`（姿态） | `standing` 站立 / `sitting` 坐 / `squatting` 蹲 / `bending` 弯腰俯身 / `lying` 躺 / `unknown` |
| `beh.motion`（运动，参考多帧判断位移） | `stationary` 静止 / `walking` 行走 / `approaching` 靠近 / `moving_away` 远离 / `turning` 转身 / `moving_sideways` 横向移动 / `unknown` |
| `beh.activity`（持续活动，短时手势不算） | `using_phone` 用手机 / `reading_or_viewing` 阅读观看 / `working` 工作 / `observing_object` 观察展品 / `other` / `unknown` |

### 2.5 RELATION 组

| 槽位 | 枚举 |
|---|---|
| `rel.person_count`（人数） | `0` / `1` / `2` / `3+`（`0`=确认没人；数不清是 `null`，不是 `0`） |
| `rel.interaction`（人物间互动） | `none` 无互动 / `conversation` 交谈 / `cooperating` 协作 / `interacting_with_device` 与镜头或设备交互（如共同注视摄像头、对镜头回应）/ `interacting_with_object` 与镜头或设备以外的物体交互 / `moving_together` 多人一起移动（同行、并排、列队）/ `other` / `unknown` |

> 2026-12-22：`rel.target`（交互对象）一问**下线**，交互对象语义并入
> `rel.interaction` 词表（`interacting_with_device` / `interacting_with_object`）。

### 2.6 ENV 组

| 槽位 | 枚举 |
|---|---|
| `env.scene`（场景类型） | `home` 家居 / `office` 办公室 / `meeting_room` 会议室 / `store` 商店 / `exhibition` 展厅 / `corridor` 走廊 / `street` 街道 / `public_space` 公共空间 / `nature` 自然户外 / `vehicle` 车内 / `other` / `unknown` |
| `env.lighting`（光照） | `bright` 明亮 / `normal` 正常 / `dim` 偏暗 / `backlit` 逆光 / `unknown` |

### 2.7 POSITION 组

**`pos.region`** —— 主体在 3×3 九宫格中的区域：
`top_left` / `top_center` / `top_right` / `middle_left` / `center` / `middle_right` /
`bottom_left` / `bottom_center` / `bottom_right` / `unknown`。

### 2.8 输出形态与更新语义

```json
{"schema_version": "2.1", "state": {"ATTENTION": {"orientation": {"label": "facing_camera", "confidence": 0.91}, ...}}}
```

- 槽位 id 即 JSON 路径（如 `attn.orientation`），枚举一律英文 token，confidence 0~1；
- 每 1s 一拍全量重答，无增量字段；
- `STATE_ACTION_P` 默认 `0.0`（2026-12-22 改）：动作不再按概率拦，选 `none` / `unknown` 才落 `[]` / `unknown`；
- **两拍滞回**：结论翻转需连续 2 拍一致，待确认拍不外发（下游看不到抖动值）；
- 画框开启：人物分析题问「被红色人脸框框住的人物」，多帧只取被框次数最多者；
  下游取值不变。

## 3. OMNI 输出字段（每轮固定 2 行）

```
FEATURE: 老年男性 黑色风衣        ← 性别、年龄段、穿着、配饰
ENV: 室外 红色汽车 树木           ← 只说画面物品；不写场景类型、不写光线
```

| 行 | 字段 | 语义 |
|---|---|---|
| 1 | `FEATURE` | 人物外观：性别、年龄段、穿着（上衣/下装颜色款式）、明显配饰 |
| 2 | `ENV` | 画面中的物品与环境要素清单（自由文本） |

- **不输出** ATTENTION / ACTION / EMOTION / BEHAVIOR / RELATION——枚举槽位
  全归 STATE，文本再写只会重复；
- `ENV` 行刻意**不含**场景类型与光线（那是 STATE 的 `env.scene`/`env.lighting`）；
- `POSITION` 文本行已砍（压延迟）——相对位置细节无文本来源，只有 STATE 的九宫格
  `region`；
- 起点 `full` 与每轮 `turn` 是同一套 2 行（desc-only 模式没有更长的起点版）；
- 本部署 `ORCH_TEXT_DESC_ONLY=1` 与 `ORCH_TEXT_SHORT=1` **同时为 1**：判定是
  优先级短路（DESC_ONLY 先判、命中即停），**DESC_ONLY 生效、TEXT_SHORT 被盖住
  不生效**——它的 4 行模式（`FEATURE/ENV/POSITION/DESCRIPTION`）只在
  `ORCH_TEXT_DESC_ONLY=0` 时出现。当前 2 行输出就是两者并存的结果；
- 空输出 /「无变化」不上发，下游收到的始终有内容。

## 4. 合并后的最终输出（下游真正收到的东西）

### 4.1 三段式文本

```
STATE_JSON: {"schema_version":"2.1","state":{14 题全量，逐槽含 confidence}}
ATTENTION: 面向屏幕，注视镜头；gaze=at_screen(0.82)
ACTION: nod(0.66)
EMOTION: label=satisfied(0.7); visual=neutral(0.6); conflict=true
BEHAVIOR: posture=sitting(0.9); motion=stationary; activity=using_phone(0.8)
RELATION: person_count=2; interaction=conversation(0.7)
ENV: scene=exhibition(0.9); lighting=normal(0.8)；桌上一个白色杯子   ← STATE 枚举 + OMNI 物品拼接
POSITION: region=center
FEATURE: 青年女性 灰色毛衣                                          ← OMNI 独占
<Omni 两行原文>
```

- 第 1 段 `STATE_JSON`：机器可读，Agent 想解析就解析，想读自然语言看后两段；
- 第 2 段八行：合并快照（人读）；
- 第 3 段：Omni 原文。

### 4.2 合并规则

| 键 | 规则 |
|---|---|
| `ENV`、`POSITION` | **两半拼接**：`文本；E2`，文本在前、STATE 在后（防物品清单被冲掉） |
| `ATTENTION`/`ACTION`/`EMOTION`/`BEHAVIOR`/`RELATION` | STATE 整键覆盖 |
| `FEATURE` | STATE 不产，**文本独占** |

- `EMOTION` 行是融合结果（见 §2.3）；
- 人不在画面：三组强制 `null（人物不在画面）` 串，`ACTION` 为空——
  下游靠这个区分「没人」与「没动作」。

## 5. 怎么发、什么时候发

**两个出口，每份生成完就立刻推，不等 ASR、不攒批：**

1. **IC 状态机**（进程内）：合并八行串写入 `state.vision`（IC 内 5s 新鲜度）；
   决策探针把 `attention/action/vision_emotion` 等键带给决策服务（StartLux）解读，
   并参与探针去重签名；
2. **Agent 视觉轮**（gRPC `Interact` 流）：`AgentAction(act=ANSWER, transcript="",
   vlm=<三段式>)`，只有视觉轮带 `vlm`；回合已 END 时来视觉更新会重开 epoch；
   单会话只走一路（本部署 IC 自己发，编排侧只在 IC 发不了时兜底）。

**触发时机：**

| 内容 | 时机 |
|---|---|
| STATE 一拍 | 每 1s（独立节拍，与对话无关） |
| OMNI 起点 full | 会话起点一次（IC 切入 GREET，或首个带文本 ASR 兜底） |
| OMNI 每轮 turn | VAD 断句点（主路径，立即触发、服务下一轮）+ 10s 静默心跳 |

- GREET 之前不发任何视觉内容；
- VLM 与 ASR 不同步：本句应答用 Agent 手上已有的快照，新描述服务下一轮；
- E2 超 2.5s 失效 ⇒ `STATE_JSON` 段消失，退回纯文本快照。

## 6. 降级时下游看到什么

| 场景 | 下游看到的输出变化 |
|---|---|
| state head 熔断 / 未部署 | 三段式退化为两段：无 `STATE_JSON`，八行快照全靠 Omni（全量 8 行口径）；情绪融合与空值语义消失 |
| 单拍 state 超时 / E2 超 2.5s | `STATE_JSON` 暂时消失，其余照发 |
| Omni 断流 | 八行快照只剩 STATE 枚举半份；`FEATURE` 与 ENV 物品半句消失 |
| IC 发不了视觉轮 | 编排侧兜底补发，内容相同 |
