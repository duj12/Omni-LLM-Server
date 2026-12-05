# Interaction strategy (repair-list / IC)

Terms for judging repair-list demos and what InteractionCore treats as the speaking party.

## Language

**通过**:
A clip passes when replay against the live orchestrator shows the IC (and visible Agent) behavior required by that clip's SOP /「预期效果」/「预期结果」wording in `test_data/交互策略SOP视频测试用例.md` (v2, v1_new) or `test_data2/交互策略-算法修复清单.md`. Problem-description text is diagnosis context only.
_Avoid_: 听感过关, viz 主观过关, 根因已消除, 单测绿就算过

**行为契约**:
The shared pass checklist for clips that share the same「预期结果」wording (today: 75 and 09). Different problem descriptions do not create different pass rules.
_Avoid_: 按问题描述分套验收

**非主体语音**:
Speech that should not trigger ANSWER or a hard barge for the current interactive face. Covers off-screen voices, bystander talk, and other noise called out in demos. Only detectable where the mode has a face; 纯语音 cannot guarantee it.
_Avoid_: 画面外人声, 旁人打断, 杂音 (as separate policy kinds)

**主体语音**:
Speech attributed to the current interactive face. The evidence is open mouth now, or a mouth-backed **话轮身份** (a turn identity IC derives from the raw ASR index); transcript text-prefix matching is only the fallback when no turn identity is available. In 纯语音 there is no face, so speech counts as the subject by default and `expects_reply` decides whether to answer.
_Avoid_: 在场的人说的都算, 有 ASR 就有主体

**Clip**:
One SOP video entry in the TDD dataset: an id, suite, optional video path, expect wording, and observations.
_Avoid_: case, sample, demo row (when meaning the runnable unit)

**Suite**:
One of `v2`, `v1_new`, or `supplement` under `test_data/tdd/cases.json`.
_Avoid_: version, batch, SOP group (when meaning the TDD partition)

**感知模式**:
The deployment's declared perception configuration, fixed for the whole session. One of three: 完整版 (VLM + 人脸 + 语音), 人脸+语音, 纯语音. It decides which interaction strategies take part in a decision; it is not the interaction phase and not the TDD suite. 唇动属于人脸信息，不单独成档。
_Avoid_: 版本, 模式 (bare), v2 / v1_new (when meaning deployment), 降级模式

**Observation**:
A single machine-checkable pass condition for a Clip (events and/or pause/resume log evidence).
_Avoid_: check, assert, expect (when meaning the predicate itself)

**ANSWER 转写对齐**:
When IC emits ANSWER, the `speech.transcript` handed to Agent need only be **semantically / same-referent** with the clip's acceptance target (md / expect / observation needle). Exact wording match to the Demo script is not required.
_Avoid_: 要求转写与验收文字完全一致, ASR 原文必须等于 Demo 脚本

**TDD brief**:
The intent-and-ban document handed to an implementing agent (`test_data/tdd/BRIEF.md`), not the scorer or replay script.
_Avoid_: test plan dump, harness README

**话轮**:
ASR 判定的一句话单元。一个话轮的完成度只有 HIGH（大概率说完了）和 LOW（肯定没说完），没有 MEDIUM。
_Avoid_: 句子, 语音片段, utterance

**话轮身份**:
The turn identity (`Speech.turn_index`) that IC derives from the raw ASR per-VAD `index` (`asr_index`) and `turn_complete` transitions. It stays the same while one utterance is split into several VAD segments, and changes only when the next turn starts. IC uses it to decide whether an online partial and a later offline final are the same sentence. The raw `index` itself may advance mid-turn and must not be used as the identity, nor may the host derive turn-start on its own.
_Avoid_: 语音段号（会在一句话中间变）, 文本前缀, 宿主自己推导 turn-start

**原始 ASR index（asr_index）**:
The top-level `index` on each ASR message, identifying the current VAD segment. It may change mid-sentence and is not the turn identity; the host only forwards it to IC, which derives **话轮身份**.
_Avoid_: 话轮身份, turn_index

**待回答话轮**:
一个已经到达 HIGH 的话轮，只差 StartLux 的结束判断尚未返回；回答所需的证据在到达 HIGH 时被冻结保存。
_Avoid_: 待答句, 挂起的半句, 缓存的话轮

**交接标记**:
IC 为把一句被放弃的语音交给 Agent 而停掉播报后欠下的一次交接；这句话处理完时应当清掉，不能留到下一句。
_Avoid_: 播报中断标记, YIELD 标记, handoff 标记

**终端形态**:
部署的设备类型（大屏 / AGV 小车 / 桌面小屏），声明设备具备的感知能力并提供默认感知模式。
_Avoid_: 版本, 端, 屏幕类型

**活动**:
终端当前正在做的事（停驻 / 导航）。会话内可变，由外部显式声明。
_Avoid_: 场景, 模式, 状态机阶段

**停驻**:
AGV 未导航时的活动；迎宾、问答、送别都在停驻期发生。
_Avoid_: 待机, 空闲

**导航**:
AGV 带用户前往目的地的活动；导航期按纯语音交互，结束回到停驻。
_Avoid_: 导航模式, 移动中

**外部结束**:
由外部服务发起的结束请求，也是会话唯一的结束路径；IC 不自行结束，收到请求后先说结束语，播完做全量 reset（清已迎记录、原始感知、探针缓存）。告别播放期间的重复请求幂等；完成后再次请求视为新一段接待。reset 前**最后一位被迎的人**在 reset 后约 10 秒内不会被再次自动迎宾。
_Avoid_: 外部送别, 离场结束

**迎下一位**:
同一会话内，当前停稳且尚未被迎接过的人（第一位 A 或后续的 B）各迎一次；是否说过话不影响，不要求上一位离开，也不结束会话。外部 END 后的短期已迎记忆只压最后一位被迎的人约 10 秒，其他人照常迎。
_Avoid_: 二次欢迎, 换人重连, 重新开一场

**点击提问**:
用户点选屏幕问题后经外部通道送达的请求；大屏与 AGV 都支持，不依赖人脸或口型，必须回答，播报中强制打断。
_Avoid_: ask 信号, 屏幕问题

**话术模板**:
IC 初始化时由外部业务注入的欢迎语与结束语文本。只决定 GREET / 结束语说什么，不参与任何语义判断；未注入时用内置文案，会话重置后保留。
_Avoid_: 提示词, 话术库, 语音模板

**感知降级**:
会话内因外部声明的活动而临时停用一部分感知规则；不是感知模式改变，也不是从缺失数据推断。
_Avoid_: 降级模式, 运行期模式切换
