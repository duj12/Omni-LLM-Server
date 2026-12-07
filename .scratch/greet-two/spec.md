# 外部结束后的 10 秒内不重复迎同一位

**Labels**: ready-for-agent

## Problem Statement

外部服务调用 `POST /v1/ic/end` 请求结束会话时，IC 会先说 SOP39 结束语，播完后发 `END` 并全量 reset（`greeted_keys`、主体、人脸状态一起清）。但编排侧收到 IC 的 `END` 时**不关闭会话**，人脸继续上报、IC 继续 tick。于是 reset 后同一个人只要还在/重新出现在画面里并停稳 ≥2 秒，就会被**再迎一次**——刚说完「再见」马上又说「欢迎光临」。

当前 `greeted_keys` 是会话级的、不带时间：正常会话内同一人只迎一次；一旦外部 END 清空它，就没有任何东西记住「这个人刚刚被迎过」。

## Solution

在 IC 内增加一条**跨外部 END 的短期已迎记忆**：

- **记忆形状**：只保存「reset 前最后被迎的那一位」的 `id` / `track`，加一个过期时间；不保存更早被迎的人，不做滚动追加。
- **过期时间**：告别播完、执行 `END/reset` 的那一刻起 10 秒（不是收到结束请求的时刻，也不是 GREET 时刻）。
- **判断**：`greet_settled_action()` 在原有 `greeted_keys` 检查之前，判断当前人是否命中未过期记忆；命中则不迎。
- **匹配**：当前人身份 HIGH 且记忆里有 `id:` 时只比 id；记忆里没有 id 时退回 `track` / `name`；当前人没有 HIGH 身份时直接用 `track` / `name`。
- **未识别的人**按新人处理（可以迎）；10 秒过期后恢复正常的自动迎宾。
- **只在「告别 → END」这条路径武装**；宿主 `reset_session()`（新会话）和 `end_session()`（关会话）不保留记忆。
- **只影响大屏**（`large_screen`）的自动迎宾；AGV、纯语音、外部请求欢迎（`request_greet`）不受影响。

## User Stories

1. As a 访客 A，我触发结束并离开后 10 秒内又出现在画面前，希望系统不要马上再迎我一遍，so that 刚告别的会话不会立刻重开。
2. As a 访客 B，我在 A 结束后进入画面并停稳，希望系统照常迎我，so that 下一位访客不被 A 的记忆挡住。
3. As a 访客 A（陌生人、未被识别），我短期回来时如果轨迹还能对上，也不希望被重复迎；轨迹对不上时按新人处理即可。
4. As a 产品/测试同学，我希望「为什么没迎」能在 IC 快照里看到，so that 回放排查不用只看事件流。
5. As an IC 维护者，我希望这条记忆只在外部 END 路径生效，so that 宿主新建/关闭会话的 reset 语义不被改变。
6. As an AGV 使用者，我希望这条规则不影响 AGV，so that 小车迎宾保持原样。

## Implementation Decisions

1. `Thresholds` 新增 `recent_greet_hold_ms: int = 10_000`。宿主当前不注入阈值（`inprocess` 传 `None`），默认 10 秒；需要时可经 `thresholds` 注入。
2. `InteractionState` 新增 `last_greet_keys: set[str]`：`apply_action(GREET)` 时覆盖为当次 `person_greet_keys(state)`。
3. `InteractionState` 新增 `recent_greet_keys: set[str]`；`Session` 新增 `recent_greet_until_ms: int = 0`（0 = 无记忆）。`Session` 字段自动进入快照。
4. `clear_session_on_end()`：先取 `last_greet_keys` 快照 → `reset_all_state()` → 若快照非空且规则键启用，恢复 `recent_greet_keys` 并置 `recent_greet_until_ms = now_ms() + recent_greet_hold_ms`。`reset_session()` / `end_session()` 不走这里，记忆自然清空。
5. `greet_settled_action()`：在 `keys & greeted_keys` 之前调用新的匹配函数：
   - 无记忆、已过期 → 不拦；
   - 当前身份 HIGH 且记忆含 `id:` → 只看 `id:<uid>`；
   - 否则 → `person_greet_keys(state) & recent_greet_keys` 非空即拦。
6. 规则装配：新增规则键（如 `RECENT_GREET = "recent_greet"`），默认表 `_FACE_VOICE`；AGV 继承同表（full / face_voice 启用），判断走 `rule_enabled()`，不在策略里按 `terminal_kind` 硬编码。
7. 不做滚动追加：reset 后迎的人由 `greeted_keys` 在会话内永久挡住；下一次 END 只快照当时的最后一位。追加 10 秒记录不改变任何判决。
8. 快照只读暴露 `session.recent_greet_until_ms`，不新增事件。
9. 不改编排服务的人脸/身份上报；所有判定在 IC 内（`AGENTS.md` 的 IC 归属约束）。

## Testing Decisions

- 主 seam：`Engine` 的公开写入与单拍 `tick()`，与现有 `test_greet_when_settled.py` 一致。
- 新增 IC 单测（建议 `test_greet_after_end.py`）覆盖：
  1. 外部 END + reset 后，同身份（id HIGH）10 秒内不 GREET；
  2. 同身份但新 track、无 id 时，若记忆含 track 则压住，否则按新人迎；
  3. 不同身份（id HIGH）在窗口内照常 GREET；
  4. 快照只有 track（当年陌生人）时，同一 track 仍压住；
  5. 10 秒过期后，同一人下一拍正常 GREET，不要求重新停稳；
  6. 宿主 `reset_session()` / `end_session()` 不保留记忆；
  7. AGV 不启用该规则；
  8. 会话里没人被迎过时 END → 记忆为空，行为不变；
  9. `recent_greet_until_ms` 在快照中可见。
- 不新增回放 clip：现有 `run_suite.py` 不支持注入 `/v1/ic/end`，也没有对应素材；若产品提供视频，另开票加 harness 注入。
- 快速验证：`cd vendor/interactioncore && python -m pytest -q`。

## Out of Scope

- 多人同时作为交互对象、多张脸跟踪。
- 区分「用户主动结束」与其他外部 END（当前 `/v1/ic/end` 不带 reason，任何外部 END 都会武装记忆）。
- 跨宿主进程重启、跨 WebSocket 会话保留记忆。
- 回放 harness 的 END 注入与新增视频素材。
- AGV 的迎宾/结束语义。

## Further Notes

- 文档更新：`vendor/interactioncore/docs/p05_spec.md`「迎宾与迎下一位」补一句「外部 END/reset 后 10 秒内不再迎刚被迎过的人」；`GLOSSARY.md` 的「迎下一位」与「外部结束」补充这条短期记忆。
- ADR 0005 的「完成后再次请求视为新一段接待」需要加一句例外：10 秒内最后被迎的人不重复迎。
- 外部 END 请求不带身份/原因，IC 无法知道触发者是谁；因此记忆按「最后被迎的人」而不是「触发者」。