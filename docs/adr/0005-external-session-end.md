# 会话结束只由外部发起，InteractionCore 不再自行 END

> 2026-12-02。部分取代 ADR 0004 中「外部结束仅 AGV、大屏自行结束」的结论。

固定大屏最新 SOP 已划掉 D23 软退出、D24 离场结束、A39 用户主动结束；AGV 从一开始就不自行结束。会话生命周期属于外部服务，IC 只负责在收到结束请求后说结束语、播完再通知 END。唯一保留的主动行为是 D25「迎下一位」：同一次会话里换接待对象，不结束会话。

## Decision

- 删除 `SOFT_EXIT`、`ABSENT_END`、`CLOSING_END` 三条规则及其阈值/状态字段；IC 不再主动 END。
- `EXTERNAL_END` 对所有终端、所有感知模式开放。外部请求到达后先说 sop39 结束语，播完再 END。
- 用户说「不用了／没事了」时，`is_closing` 只作为「不回答」的闸，不告别、不 END。
- 主体跟踪（`advance_subject`）与 END 解耦：人脸模式常驻，纯语音不跑；`absent_ms` 保留给主体/离场门控。
- D25 迎下一位不再要求 END：迎宾 A 后，A 未开口且离开、B 停稳时，直接把主体换成 B 并 GREET B；恰好两次 GREET，不重复 A。Agent 按 `identity_id` 关联上下文，切换时 IC 丢掉 A 的待播结果。
- `Agent.session_end_pending` 退休（proto 字段号 2 保留为 `reserved`）。

## Consequences

- 大屏的 D23/D24/A39 测试用例与单元测试删除；AGV 回放仍是主验收面。
- 迎宾播放状态不再用一组布尔表示：`greet_playback_seen` / `greet_finished` / `greet_play_started` / `greet_play_ms` / `greet_since_finish_ms` 删除，`_ready_to_greet_next` 直接用 `not playback_active` 作为不叠播的门。
- 外部结束不再按终端开关：host 的 `end_supported` 对所有终端返回真。
- 2026-12-03：外部 END 播完即**全量 reset** InteractionCore——状态所有字段、Engine 去重闩/待问/在途探针一起清；只保留部署注入的 `rules`/`templates` 与会话的 `perception`/`terminal_kind`。重复请求的幂等只覆盖告别播放期间；完成后再次请求视为新一段接待。
- 2026-12-05：全量 reset 的例外——reset 前**最后一位被迎的人**在 reset 后约 10 秒内不重复自动迎宾（按身份/轨迹识别）；不同的人照常迎。只由「告别 → END」武装，宿主 `reset_session` / `end_session` 不保留。见 `.scratch/greet-two/spec.md`。
- 不采用「D25 先 END 再开新会话」：那会丢掉会话连续性，也会让 Agent 无谓清上下文。

## Considered Options

- **保留大屏自结束（未选中）**：代码仍开着 D23/D24/A39，与最新 SOP 相反。
- **D25 走 END + 新会话（未选中）**：用户口径是「A 一次、B 一次，中间不需要 END」。
- **保留迎宾播放布尔以精确等「播完」（未选中）**：产品只要求「和 A 打过招呼」，不要求等真正播完；用 `not playback_active` 防叠播即可。
