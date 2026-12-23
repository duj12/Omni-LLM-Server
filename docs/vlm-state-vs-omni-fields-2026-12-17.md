# VLM 返回字段说明：STATE（结构化槽位） vs OMNI（自由文本描述）

> 2026-12-17 整理，面向下游消费方（IC / Agent / 决策服务）。
> 说明两条 VLM 链路各自返回什么、每个字段/槽位的语义与取值。
> 本文是**通用说明**；`run_orch_robot_104.sh` 部署实际生效的配置与输出见
> `docs/vlm-robot-104-fields-2026-12-22.md`。

## 0. 术语：E0 / E1 / E2 是什么

`Social_State_Schema_v2_1_Lite`（八字段社交状态协议）规定「**定义与编码分离**」：
同一套八字段语义（ATTENTION / ACTION / EMOTION / FEATURE / BEHAVIOR / RELATION /
ENV / POSITION）有三种载荷形态：

| 编码 | 形态 | 谁在用 |
|---|---|---|
| **E0** | 8 行自然语言文本（每行 `KEY: 中文描述`） | 纯文本链（未开 state head 的 OMNI 描述，即老全量行为） |
| **E1** | 扁平槽位文本（8 行，值用 `\|` 分隔承载槽位，枚举 token，无置信度） | 精简文本变体（schema 推荐的文本链形态） |
| **E2** | 结构化 JSON（`{label, confidence}` 逐槽） | **STATE 链（state head / Jev）** |

同一个状态的三种形态示例（EMOTION + ENV）：

```
E0: EMOTION: 不满        |  ENV: 办公室，光线明亮
E1: EMOTION: dissatisfied|visual=dissatisfied|conflict   |  ENV: office|normal|办公桌,显示器
E2: "EMOTION": {"label": {"label": "dissatisfied", "confidence": 0.7}, ...}
```

> 三者是**并列的三种编码，不是流水线**——不存在「E1 从 E0 拿结果」。
> 编码由部署配置决定，同一条链路只跑一种；语义（字段、枚举、空值）完全同一套。

**当前系统的实际使用状态**：文本链跑 E0，STATE 链跑 E2，**严格的 E1 格式没有任何链路产出**。
下游看到的「合并 8 键串」（中文半句 + 英文枚举 + 置信度）借鉴了 E1 的思路
（扁平槽位文本、两条出口零改动），但格式不等价于 schema §4.2 的 E1；
代码里仅评测工具注释把它称作「E1 字符串」，属叫法借用，非协议落地。

本文档里说的 **E2 = STATE 链输出的 JSON 编码形态**，字段、枚举、空值语义与
E0/E1 完全同一套——只是多了置信度、枚举用英文 token。三者可无损互转
（E2 补 `null` 置信度即降级为 E0/E1）。

## TL;DR

| | STATE（E2 结构化链） | OMNI（describe 自由文本链） |
|---|---|---|
| 输出形态 | 逐槽英文枚举 + 置信度的 JSON（E2） | 关键词短句（生产默认 2 行 `FEATURE`/`ENV`；按配置也有 4 行 / 8 行模式，见 §2.1） |
| 职责 | 可判定的状态项：人在不在、朝向注视、动作、情绪、姿态活动、人数关系、场景光照、画面位置 | 细节描述：外观特征、场景细节等 STATE 不覆盖的自由文本 |
| 独有价值 | `person_visible` 区分「人不在画面（null）」与「在场但无动作（空）」 | `FEATURE`（外观特征）等文本细节 |
| 更新节奏 | 每 1s 一拍，全量重答 | 会话起点一次详细版 + 每轮（断句/10s 心跳）短版 |

---

## 1. STATE：结构化槽位（即 E2 编码）

### 1.1 总体形态

- 每拍一次前向回答全部问题，输出 JSON：`{"schema_version":"2.1","state":{...}}`，
  每个槽位带值和 `confidence`（0~1）；
- 所有枚举值都是**英文 token**，中文释义只出现在本文档；
- `stage=full`（会话起点）14 题，`stage=turn`（每轮）13 题（少 `env.scene`）；
- 槽位 id 即 JSON 路径（如 `attn.orientation`）。

### 1.2 门控槽位：`person_visible`

第一顺位的 yes/no 判断：**画面里能否看到一个清晰的人物主体**（人可以被部分遮挡，但主体可见）。

它是空值语义的总闸，对下游策略完全相反的两态：

| person_visible | 枚举槽位 | ACTION |
|---|---|---|
| 是（人在画面） | 正常输出（判不了才 `unknown`） | `[]`（人在场，未观察到动作） |
| 否（人不在画面） | 强制 `null` | `null` |

> 「没人」≠「没动作」：只有这个槽位能区分这两件事。

### 1.3 ATTENTION 组

#### `attn.orientation` —— 身体朝向

主体**身体与头部的合并整体朝向**镜头的角度：

| 值 | 含义 |
|---|---|
| `facing_camera` | 面向镜头（正对） |
| `angled` | 斜对镜头 |
| `sideways` | 侧身 |
| `back_to_camera` | 背对镜头 |
| `unknown` | 无法判断 |

#### `attn.gaze` —— 视线落点

主体视线的方向。注意：**朝向正对镜头不代表在注视镜头**（身体对着、眼睛看别处是常见态）：

| 值 | 含义 |
|---|---|
| `at_camera` | 注视镜头 |
| `at_screen` | 注视屏幕 |
| `at_person` | 看着某人 |
| `at_object` | 看着某物 |
| `wandering` | 视线游移 |
| `unknown` | 无法判断 |

### 1.4 ACTION 组

#### `act.type` —— 短时动作（10 选 1）

观测窗口是**最近 1 到 2 秒**；动作在生成时已结束、但落在窗口内也算。只报最明显的一个：

| 值 | 含义 |
|---|---|
| `nod` | 点头 |
| `shake_head` | 摇头 |
| `wave` | 挥手 |
| `point` | 指向 |
| `thumbs_up` | 竖大拇指 |
| `raise_hand` | 举手 |
| `clap` | 鼓掌 |
| `hand_over_object` | 递交物品 |
| `other` | 有其他明显动作，但不属于上述类别（具体是什么看 OMNI 文本） |
| `none` | 窗口内没有明显动作 |

> `none` 不是 schema 枚举，是「观察到了、确实没有」的表达；`other` 是 schema 枚举，动作详情由 OMNI 描述补充。

### 1.5 EMOTION 组

#### `emo.visual` —— 视觉情绪（纯表情）

**只看面部表情与神态**（眉毛、嘴角、眼睛），不参考说话内容与语气。语音侧情绪由编排侧另行晚融合，两侧独立、可交叉校验（合并结果里 `conflict=true` 表示两者打架）：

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
| `other` | 有其他明显情绪，但不属于上述类别 |
| `unknown` | 证据不足，或人脸不可见 |

判据参考：皱眉/眉头紧锁/嘴角下压/目光锐利 ⇒ 不耐烦或愤怒；微笑、嘴角上扬 ⇒ 满意或高兴；脸颊放松、表情平和 ⇒ 平静。脸清晰可见时不输出 `unknown`。

### 1.6 BEHAVIOR 组

#### `beh.posture` —— 姿态

| 值 | 含义 |
|---|---|
| `standing` | 站立 |
| `sitting` | 坐 |
| `squatting` | 蹲 |
| `bending` | 弯腰/俯身 |
| `lying` | 躺 |
| `unknown` | 无法判断 |

#### `beh.motion` —— 运动状态

参考多帧判断位移方向：

| 值 | 含义 |
|---|---|
| `stationary` | 静止/保持不动 |
| `walking` | 行走 |
| `approaching` | 靠近（镜头方向） |
| `moving_away` | 远离 |
| `turning` | 转身 |
| `moving_sideways` | 横向移动 |
| `unknown` | 无法判断 |

#### `beh.activity` —— 持续活动

只在活动**明确且持续**时选择，短时手势不算（手势归 `act.type`）：

| 值 | 含义 |
|---|---|
| `using_phone` | 使用手机 |
| `reading_or_viewing` | 阅读/观看 |
| `working` | 工作 |
| `observing_object` | 观察展品或物体 |
| `other` | 其他持续活动 |
| `unknown` | 无法判断 |

### 1.7 RELATION 组

#### `rel.person_count` —— 画面人数

| 值 | 含义 |
|---|---|
| `0` | 画面里没有人物 |
| `1` | 画面里有 1 个人 |
| `2` | 画面里有 2 个人 |
| `3+` | 画面里有 3 个或更多人 |

#### `rel.interaction` —— 人物间互动

| 值 | 含义 |
|---|---|
| `none` | 人物之间没有可观察的互动 |
| `talking` | 人物之间在交谈 |
| `facing_each_other` | 人物相互朝向（面对面），不一定是交谈 |
| `cooperating` | 人物在协作 |
| `other` | 有其他可观察互动 |
| `unknown` | 无法判断 |

#### `rel.target` —— 交互对象

主体当前在与什么交互：

| 值 | 含义 |
|---|---|
| `another_person` | 另一人 |
| `camera_or_device` | 镜头或设备 |
| `object` | 物体 |
| `none` | 没有交互对象 |
| `unknown` | 无法判断 |

### 1.8 ENV 组

#### `env.scene` —— 场景类型（静态，仅 `full` 阶段问）

| 值 | 含义 |
|---|---|
| `home` | 家居 |
| `office` | 办公室 |
| `meeting_room` | 会议室 |
| `store` | 商店/门店 |
| `exhibition` | 展厅 |
| `corridor` | 走廊 |
| `street` | 街道 |
| `public_space` | 公共空间/广场 |
| `nature` | 自然户外 |
| `vehicle` | 车内 |
| `other` | 其他场景 |
| `unknown` | 无法判断 |

#### `env.lighting` —— 光照

| 值 | 含义 |
|---|---|
| `bright` | 明亮 |
| `normal` | 正常 |
| `dim` | 偏暗 |
| `backlit` | 逆光 |
| `unknown` | 无法判断 |

### 1.9 POSITION 组

#### `pos.region` —— 主体在画面中的区域

画面按 3×3 九宫格划分：

| 值 | 含义 |
|---|---|
| `top_left` / `top_center` / `top_right` | 左上 / 上中 / 右上 |
| `middle_left` / `center` / `middle_right` | 左中 / 中央 / 右中 |
| `bottom_left` / `bottom_center` / `bottom_right` | 左下 / 下中 / 右下 |
| `unknown` | 无法判断 |

### 1.10 画框模式（红框变体）

编排侧开启画框后，人物分析题（`attn.*`、`act.*`、`emo.*`、`beh.*`、`rel.target`、`pos.region`）
的题面切换为**「被红色人脸框框住的人物」**；多帧中框可能切换到不同人物，
约定只分析被框次数最多的那个人。下游无需改动消费逻辑，取值不变。

### 1.11 更新语义（消费时需知）

- 每 1s 一拍，每拍全量重答，无增量字段；
- 结论翻转有**滞回**：需连续 2 拍一致才采纳新值，待确认拍的整份读数不外发；
- `person_visible` 判否时，`ATTENTION`/`BEHAVIOR`/`POSITION` 三组强制为
  `null（人物不在画面）`。

---

## 2. OMNI：自由文本描述

### 2.1 输出模式（按优先级排列，命中即停）

OMNI 输出几行**由部署配置决定**，按以下顺序判定：

#### ① state head 开启 + `ORCH_TEXT_DESC_ONLY=1`（**当前生产默认**）

只输出 **2 行**关键词描述，full / turn 同一套，上限 32 token（实测 ~37 字 / ~0.5s）：

```
FEATURE: 老年男性 黑色风衣        ← 性别、年龄段、穿着、配饰
ENV: 室外 红色汽车 树木           ← 只说画面物品；不写场景类型、不写光线（枚举归 STATE）
```

- 枚举槽位（ATTENTION/ACTION/EMOTION/BEHAVIOR/RELATION 及 scene/lighting）**全归 STATE**，文本不答、避免两份对不上的结论；
- `POSITION` 文本行已于 2026-11-20 为压延迟砍掉，相对位置细节不再有文本来源（STATE 只有九宫格 `region`）。

#### ② state head 开启 + `ORCH_TEXT_SHORT=1`（DESC_ONLY 关闭时）

输出 **4 行**自由文本槽位 + 一句话概括：

```
FEATURE: 性别、年龄段、穿着
ENV: 画面中的物品（不写场景类型、不写光线）
POSITION: 与主要物体的相对位置、被指向或拿起的物体
DESCRIPTION: 一句话概括正在发生什么（≤60 字）
```

明确不输出 ATTENTION / ACTION / EMOTION / BEHAVIOR / RELATION——「那几个字段由另一个模型判定」。
`DESCRIPTION` 不是八字段协议的键，解析时被丢弃，只活在原文里进 Agent 的 `content.VLM`。

#### ②' state head 开启 + 槽位白名单（`ORCH_STATE_SLOTS` 非空）

保留 **8 行形状**，但把 E2 已答的项交代成「别写」（不能砍成 4 行——白名单外的枚举还得靠文本答）。

#### ③ state head 未开启（`ORCH_STATE_HEAD=0`）

输出**全量 8 行** `KEY: 中文自然语言`，无置信度：

```
ATTENTION / ACTION / EMOTION / FEATURE / BEHAVIOR / RELATION / ENV / POSITION
```

`full` 阶段带细节（当会话视觉背景），`turn` 阶段压到最短（实测压不动，~150 字/轮）。
此时文本链独挑大梁，8 个键没人补，砍不得。

> 判定顺序（`session._do_describe`）：desc_only → text_short（白名单/4 行）→ 全量 8 行。
> 当前生产脚本 `ORCH_STATE_HEAD=1` + `ORCH_TEXT_DESC_ONLY=1`，即实际运行的是 **2 行模式**。

### 2.2 触发时机

#### `full` 阶段 —— 会话起点，只发一次

| 触发点 | 条件 | 说明 |
|---|---|---|
| IC 判**切入 GREET** | `GREET` 且上一拍不是 `GREET` | GREET = IC 认定「新的人/换人了」，正是需要把画面重新讲一遍的时刻；同一段 GREET 连着多拍不重复触发（防抖） |
| 首个带文本的 ASR 结果（兜底） | IC 直判 ANSWER、跳过 GREET 时 | 人一开口就进画的话 GREET 拍不会出现，靠首个**部分** ASR 结果补发全量（挂部分结果而非最终结果：部分结果早十几秒到，来得及在应答前生成完） |

补充规则：

- **GREET 之前不启动任何描述轮**——画面里还没人，纯浪费算力；首次 full 同时启动后续的滚动描述循环；
- full 因「还没帧」被压住时，等第一份新鲜帧到达再补发（full 是一次性的，被吞就没了）。

#### `turn` 阶段 —— 每轮

| 触发点 | 条件 | 说明 |
|---|---|---|
| **VAD 断句点**（主路径） | 语音段关闭（2pass-offline 到达） | 立刻触发，**不等待**：decode 是秒级、必晚于本句应答，所以服务的是**下一轮**（本句用缓存里已有的描述） |
| **定时心跳**（辅路径） | 距上一轮完成 ≥ `ORCH_OMNI_DELTA_INTERVAL_S` | 静默期间补心跳，保证画面状态持续刷新 |

心跳间隔 `ORCH_OMNI_DELTA_INTERVAL_S`：开 state head 缺省 **10s**（文本只答「人/环境」两行，10s 足够），未开缺省 **1s**（文本自己答全量 8 键）。该值同时是**两次生成之间的最小间隔**——防止 decode 重叠、请求排队、延迟单调增长。

触发约定：

- 同一段语音关闭可能来多条收尾帧——按段 id 去重，只触发一次；
- 断句点撞上在途 decode 时**直接放弃、不排队不补发**（在途那轮抓的帧比断句还新，沿用即可）；
- 一次只允许一条 decode 在飞。

### 2.3 红框变体

画框开启时，上述各模式的描述提示词都切到「红框人物」变体——描述对象为红框标出的人物。

---

## 3. 合并后下游看到什么

两条链在编排侧合并，Agent 收到的三段式：

```
STATE_JSON: {"schema_version":"2.1","state":{E2 全量，逐槽含 confidence}}
ATTENTION: 面向屏幕，注视镜头；gaze=at_screen(0.82)
ACTION: nod(0.66)
EMOTION: label=satisfied(0.7); visual=neutral(0.6); conflict=true
BEHAVIOR: posture=sitting(0.9); motion=stationary; activity=using_phone(0.8)
RELATION: person_count=2; interaction=talking(0.7); target=another_person
ENV: scene=exhibition; lighting=normal
POSITION: region=center
<Omni 自由文本描述>（FEATURE 等细节）
```

合并规则：

- STATE 渲染成八键串（`ATTENTION/ACTION/EMOTION/BEHAVIOR/RELATION/ENV/POSITION/FEATURE`）；
- `ENV`/`POSITION` 与文本**拼接**（文本在前、STATE 在后），其余整键覆盖；
- `EMOTION` 行是融合结果：`label`=语音侧情绪、`visual`=本链视觉情绪、
  `conflict`=两者不一致；
- 合并串同时进入 IC 状态（5s 新鲜度）与决策探针 payload，其中
  `attention/action/vision_emotion` 还参与探针去重签名。
