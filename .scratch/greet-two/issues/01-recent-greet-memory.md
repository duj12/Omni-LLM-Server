# 01 — 外部 END 后的 10s 短期已迎记忆

Type: task
Status: resolved
Blocked by: —

## Goal

外部 `/v1/ic/end` 走完告别、`END/reset` 后，编排会话不关、人脸继续上报。IC 需要保留一条短期记忆：reset 前**最后被迎的那一位**在 `reset + 10s` 内不再被自动迎宾；不同的人（身份不同）照常迎；10 秒后恢复。

实现细节与边界见 `.scratch/greet-two/spec.md`。

## Acceptance

- [ ] `Thresholds.recent_greet_hold_ms` 默认 `10_000`。
- [ ] `apply_action(GREET)` 更新 `last_greet_keys`（覆盖）。
- [ ] `clear_session_on_end()` 快照 `last_greet_keys`，`reset_all_state()` 后恢复 `recent_greet_keys` 并置 `session.recent_greet_until_ms = now_ms() + hold`。
- [ ] 宿主 `reset_session()` / `end_session()` 不保留记忆。
- [ ] `greet_settled_action()` 命中未过期记忆时不发 GREET；已过期时走原路径。
- [ ] 匹配顺序：身份 HIGH 且记忆含 `id:` → 只比 id；否则 `track` / `name` 交集。
- [ ] 身份不同（id HIGH）在窗口内照常 GREET。
- [ ] 记忆只有 track 时，同 track 仍压住。
- [ ] 窗口过期后同一人下一拍直接 GREET，不要求重新停稳。
- [ ] 新增规则键只在大屏启用；AGV 规则表覆盖为不启用。
- [ ] 会话里没人被迎过时 END：快照为空，行为与现在一致。
- [ ] 快照可读到 `session.recent_greet_until_ms`；不新增事件。
- [ ] IC 单测覆盖 spec 的 9 条场景；`python -m pytest -q` 全绿。
- [ ] `docs/p05_spec.md`、`GLOSSARY.md`、ADR 0005 补充这条短期记忆的例外说明。

## Notes

- 外部 END 不带身份/原因，IC 无法知道触发者；记忆只可能按「最后被迎的人」记录。
- 只做 reset 时的一条快照，不做滚动追加：reset 后迎的人由 `greeted_keys` 会话级挡住，追加 10 秒记录不改变判决。
- 不新增回放 clip / harness END 注入；本次以 IC 单测验收。
- IC 子模块改动先本地提交，**不推送**，等产品确认。

## Result

- IC `feat/greet-two` `612887f`：`recent_greet_hold_ms`、`last_greet_keys` / `recent_greet_keys` / `session.recent_greet_until_ms`、`RECENT_GREET` 规则、`recent_greet_blocks()`；`clear_session_on_end()` 快照，`apply_action(GREET)` 记录最后一位。
- `tests/test_greet_after_end.py` 11 条通过；IC 全量 `432 passed, 10 skipped`。
- SOP39 的两条旧期望改为新语义：同 track 在 END 后 10s 内回来不再迎。
- `docs/p05_spec.md`、`GLOSSARY.md`、ADR 0005 已补说明。
- IC 分支与提交都在本地，**尚未推送**，等产品决定。