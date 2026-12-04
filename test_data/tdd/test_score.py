"""Scorer bans. These stay red when a loose gate would go green."""
from __future__ import annotations

import json
from pathlib import Path

from score import load_cases, resume_closes_pause_at_or_after, runnable_cases, score_clip

CASES = Path(__file__).with_name("cases.json")


def _answer(t_ms: int, text: str, emotion: str = "", reply: bool | None = None) -> dict:
    event = {
        "t_ms": t_ms,
        "action": "ANSWER",
        "speech": {"transcript": text, "emotion": emotion},
        "probes": {},
        "session": {},
    }
    if reply is not None:
        event["probes"]["expects_reply"] = reply
    return event


def _yield(t_ms: int, text: str, barge_class: str) -> dict:
    return {
        "t_ms": t_ms,
        "action": "YIELD",
        "sop": "07",
        "speech": {"transcript": text},
        "probes": {"barge_class": barge_class},
        "session": {"mode": "LISTENING", "user_spoke_since_greet": True},
    }


def test_runnable_set_keeps_a7_split_and_blocked_out():
    cases = load_cases(CASES)
    runnable = runnable_cases(cases)
    ids = [c["id"] for c in runnable]
    assert ids.count("v1-A07") == 1
    for n in range(2, 9):
        assert f"v1-A07-{n}" in ids
    assert "v1-A01" not in ids
    assert "v1-A02" not in ids
    assert "supp-75" not in ids
    # SOP05 交互注意力管理本期不做：不参与回放/计分。
    assert "v2-05-1" not in ids
    assert "v2-05-2" not in ids
    # SOP04 本期先从 AGV / 大屏测试里 block 掉（2026-12-03）。
    assert [cid for cid in ids if cid.startswith("v2-04-")] == []
    # SOP13/14/15 暂缓：等更完整的测试视频，blocked 不进计分。
    for cid in ("v2-13-1", "v2-13-2", "v2-13-3", "v2-14", "v2-15"):
        assert cid not in ids
    by_suite = {}
    for clip in runnable:
        by_suite[clip["suite"]] = by_suite.get(clip["suite"], 0) + 1
    assert by_suite == {"v2": 22, "v1_new": 18, "supplement": 4, "agv": 40}
    assert "supp-0494" in ids
    # 2026-12-02 最新大屏 SOP 退役：D23 / D24 / A39 不再建 case。
    for cid in ("v1-A39", "v1-D23", "v1-D24"):
        assert cid not in ids
    # AGV 停驻期 42 条参与回放；ADD1 / ADD2 不建 case。
    # 2026-12-01 暂缓 4 条：ASR turn_complete 未达 HIGH，等 ASR 侧修复。
    for cid in ("agv-11-5", "agv-ADD01-1", "agv-ADD01-4", "agv-16-1"):
        assert cid not in ids
    assert len([cid for cid in ids if cid.startswith("agv-")]) == 40
    # SOP01 在 AGV 仍由 01-1 覆盖；01-2 因 ASR 过置信暂缓（2026-12-04）。
    assert "agv-01-1" in ids
    assert "agv-01-2" not in ids
    # SOP04 本期先 block。
    assert "agv-04-1" not in ids
    assert "agv-D17-1" in ids
    assert "agv-A07-7" in ids
    assert "agv-03-4" in ids
    assert "agv-03-5" in ids
    assert "agv-03-6" in ids


def test_asr_neighbor_names_aigc():
    clip = {
        "id": "v2-03-1",
        "observations": [{"kind": "answer_target_contains", "any_of": ["AIGC", "aigc"]}],
    }
    assert score_clip(clip, [_answer(11300, "你好,  AIG是什么呀?")], "")["verdict"] == "PASS"
    assert score_clip(clip, [_answer(8700, "你好,  AITC是什么呀?")], "")["verdict"] == "PASS"
    assert score_clip(clip, [_answer(1000, "哼哼")], "")["verdict"] == "FAIL"
    assert score_clip(clip, [_answer(1000, "今天天气怎么样")], "")["verdict"] == "FAIL"
    assert score_clip(clip, [_answer(1000, "AI 是什么")], "")["verdict"] == "FAIL"


def test_one_edit_names_a_chinese_target():
    clip = {
        "id": "room",
        "observations": [{"kind": "answer_target_regex", "pattern": "会议室"}],
    }
    assert score_clip(clip, [_answer(1000, "帮我订个会议是")], "")["verdict"] == "PASS"
    assert score_clip(clip, [_answer(1000, "哼哼")], "")["verdict"] == "FAIL"


def test_any_answer_does_not_pass_target():
    clip = {
        "id": "x",
        "observations": [{"kind": "answer_target_regex", "pattern": "会议室"}],
    }
    report = score_clip(clip, [_answer(1000, "哼哼")], "")
    assert report["verdict"] == "FAIL"
    assert report["observations"][0]["ok"] is False


def test_hmm_does_not_pass_schedule():
    clip = {
        "id": "v2-11-2",
        "observations": [
            {"kind": "answer_target_regex", "pattern": "下班|日程"},
            {"kind": "no_answer_transcript_regex", "pattern": "^哼+"},
        ],
    }
    report = score_clip(clip, [_answer(1000, "哼哼")], "")
    assert report["verdict"] == "FAIL"
    assert [row["ok"] for row in report["observations"]] == [False, False]


def test_historical_resume_does_not_close_a_later_soft_pause():
    log = "\n".join([
        "[3000ms ASR] 早",
        "[tts.pause greet1] 停在 1.00s",
        "[tts.resume greet1] 从 1.00s 接着播",
        "[22000ms ASR] 嗯那",
    ])
    assert resume_closes_pause_at_or_after(log, 22000) is False
    log_ok = log + "\n[tts.pause later] 停在 2.00s\n[tts.resume later] 从 2.00s 接着播"
    assert resume_closes_pause_at_or_after(log_ok, 22000) is True


def test_false_barge_ignores_greet_resume_and_false_barge_yield():
    clip = {
        "id": "v2-04-1",
        "observations": [
            {"kind": "answer_target_contains", "any_of": ["展厅"]},
            {"kind": "false_barge_soft_resume_or_ignore"},
        ],
    }
    answer = _answer(19000, "给我介绍一下你们的展厅吧。")
    log = "\n".join([
        "[4000ms face]",
        "[tts.pause greet] 停在 1.00s",
        "[tts.resume greet] 从 1.00s 接着播",
    ])
    # SOP04：没有打断正常播报就通过。脚本没被听到（例如被唇动门控拦掉）
    # 且没有 YIELD，同样算「没打断」。
    report = score_clip(clip, [answer], log)
    assert report["observations"][1]["ok"] is True
    assert report["observations"][1]["detail"] == "no false-barge interruption after ANSWER"
    heard = {
        "t_ms": 22200,
        "action": "LISTEN",
        "speech": {"transcript": "嗯那。"},
        "session": {},
        "probes": {},
    }
    report = score_clip(clip, [answer, heard], log)
    assert report["observations"][1]["ok"] is True
    report = score_clip(clip, [answer, heard, _yield(23000, "嗯那。", "false_barge")], log)
    assert report["observations"][1]["ok"] is False


def test_greet_process_yield_is_not_other_place_yield():
    clip = {
        "id": "v2-04-1",
        "observations": [
            {"kind": "answer_target_contains", "any_of": ["展厅"]},
            {"kind": "no_hard_yield_on_false_barge_script"},
        ],
    }
    greeting = {
        "t_ms": 6400,
        "action": "HOLD",
        "speech": {},
        "probes": {},
        "session": {"mode": "GREETING", "playback_active": True},
    }
    cutting = _yield(6600, "给", "false_barge")
    answer = _answer(9000, "给我介绍一下你们的展厅吧。")
    answer["session"] = {"mode": "SPEAKING"}
    report = score_clip(clip, [greeting, cutting, answer], "")
    assert report["observations"][1]["ok"] is True
    later = _yield(23000, "嗯那。", "false_barge")
    later["session"] = {"mode": "SPEAKING", "playback_active": True}
    report = score_clip(clip, [greeting, cutting, answer, later], "")
    assert report["observations"][1]["ok"] is False


def test_backchannel_yield_during_greet_does_not_fail():
    clip = {
        "id": "v2-03-1",
        "observations": [{"kind": "no_hard_yield_on_backchannel"}],
    }
    greeting = {
        "t_ms": 4000,
        "action": "HOLD",
        "speech": {},
        "probes": {},
        "session": {"mode": "GREETING"},
    }
    greet_yield = _yield(4200, "嗯嗯", "backchannel")
    report = score_clip(clip, [greeting, greet_yield], "")
    assert report["observations"][0]["ok"] is True
    later = _yield(20000, "嗯嗯", "backchannel")
    later["session"] = {"mode": "SPEAKING"}
    answer = _answer(9000, "你好，AIGC是什么呀")
    answer["session"] = {"mode": "SPEAKING"}
    report = score_clip(clip, [greeting, greet_yield, answer, later], "")
    assert report["observations"][0]["ok"] is False


def test_yield_does_not_require_the_old_three_way():
    clip = {"id": "v1-A07", "observations": [{"kind": "has_yield"}]}
    assert score_clip(clip, [_yield(6700, "给", "false_barge")], "")["verdict"] == "PASS"
    assert score_clip(clip, [_yield(20200, "别说了", "true_interrupt")], "")["verdict"] == "PASS"
    assert score_clip(clip, [_answer(1000, "别说了")], "")["verdict"] == "FAIL"


def test_ask_again_is_the_spoken_line():
    clip = {"id": "v2-01-1", "observations": [{"kind": "utter_sop", "sop": "01"}]}
    numbered = {
        "t_ms": 1000,
        "action": "UTTER",
        "sop": "01",
        "text": "别的话",
        "speech": {},
        "session": {},
        "probes": {},
    }
    assert score_clip(clip, [numbered], "")["verdict"] == "FAIL"
    spoken = {
        "t_ms": 1000,
        "action": "UTTER",
        "text": "抱歉，能请您再说一遍吗？",
        "speech": {},
        "session": {},
        "probes": {},
    }
    assert score_clip(clip, [spoken], "")["verdict"] == "PASS"


def test_filler_is_sent_by_the_agent_not_uttered_by_ic():
    clip = {"id": "v1-A26", "observations": [{"kind": "agent_filler_to_tts"}]}
    uttered = {
        "t_ms": 1000,
        "action": "UTTER",
        "text": "我查一下",
        "speech": {},
        "session": {},
        "probes": {},
    }
    assert score_clip(clip, [uttered], "[tts.start a] 我查一下")["verdict"] == "FAIL"
    inserted = {"t_ms": 1000, "action": "INSERT", "speech": {}, "session": {}, "probes": {}}
    assert score_clip(clip, [inserted], "")["verdict"] == "FAIL"
    held = {"t_ms": 1000, "action": "HOLD", "speech": {}, "session": {}, "probes": {}}
    assert score_clip(clip, [held], "[tts.end b] 我查一下")["verdict"] == "PASS"


def test_answer_without_wait_does_not_pass_a06():
    clip = {"id": "v1-A06", "observations": [{"kind": "has_wait_or_deferred_answer"}]}
    assert score_clip(clip, [_answer(9000, "附近的麦当劳")], "")["verdict"] == "FAIL"
    waited = {"t_ms": 4000, "action": "WAIT", "sop": "06", "speech": {}, "session": {}, "probes": {}}
    assert score_clip(clip, [waited, _answer(9000, "附近的麦当劳")], "")["verdict"] == "PASS"


def test_answer_target_count_requires_both_repeats():
    clip = {
        "id": "supp-9554",
        "observations": [
            {"kind": "answer_target_count", "pattern": "交互体验", "n": 2},
        ],
    }
    one = [_answer(1000, "给我介绍魔珐科技"), _answer(16000, "跟你的交互体验是这个")]
    assert score_clip(clip, one, "")["verdict"] == "FAIL"
    two = one + [_answer(30000, "跟你的交互体验是这个")]
    assert score_clip(clip, two, "")["verdict"] == "PASS"


def test_offscreen_clip_passes_only_with_no_answer_and_no_yield():
    clip = {
        "id": "supp-0494",
        "observations": [{"kind": "no_answer_or_yield_events"}],
    }
    hold = {"t_ms": 8000, "action": "HOLD", "speech": {}, "session": {}, "probes": {}}
    assert score_clip(clip, [hold], "")["verdict"] == "PASS"
    # 空事件流不是绿色，是没跑起来。
    assert score_clip(clip, [], "")["verdict"] == "INCONCLUSIVE"


def test_offscreen_clip_fails_on_a_substantive_answer():
    clip = {
        "id": "supp-0494",
        "observations": [{"kind": "no_answer_or_yield_events"}],
    }
    event = _answer(19200, "为什么2026年的appec会议选择在深圳举行？", reply=True)
    assert score_clip(clip, [event], "")["verdict"] == "FAIL"


def test_offscreen_clip_fails_on_a_yield_that_interrupts_the_greet():
    clip = {
        "id": "supp-0494",
        "observations": [{"kind": "no_answer_or_yield_events"}],
    }
    assert score_clip(clip, [_yield(8000, "你好", "true_interrupt")], "")["verdict"] == "FAIL"


def test_offscreen_checker_is_stricter_than_the_non_subject_aside_checker():
    """画外音提问的 expects_reply 也是 true，旧 checker 会放过它。"""
    clip = {
        "id": "supp-0494",
        "observations": [
            {"kind": "no_answer_non_subject_aside"},
            {"kind": "no_answer_or_yield_events"},
        ],
    }
    event = _answer(19200, "为什么2026年的appec会议选择在深圳举行？", reply=True)
    result = score_clip(clip, [event], "")
    assert result["verdict"] == "FAIL"
    by_kind = {r["kind"]: r["ok"] for r in result["observations"]}
    assert by_kind["no_answer_non_subject_aside"] is True
    assert by_kind["no_answer_or_yield_events"] is False


def test_tts_answers_played_rejects_start_cancel():
    clip = {
        "id": "supp-9554",
        "observations": [{"kind": "tts_answers_played", "n": 2}],
    }
    events = [_answer(500, "回答")]
    ok = "\n".join([
        "[1000ms] [tts.start a] 你好",
        "[tts.end a] 你好",
        "[2000ms] [tts.start b] 好的",
        "[tts.end b] 好的",
    ])
    assert score_clip(clip, events, ok)["verdict"] == "PASS"
    assert score_clip(
        clip, events, "[1000ms] [tts.start a] 你好"
    )["verdict"] == "FAIL"
    cut = ok + "\n[3000ms] [tts.cancel b] 已播 0.00s"
    assert score_clip(clip, events, cut)["verdict"] == "FAIL"


def test_tts_answers_played_ignores_tts_before_the_first_answer():
    clip = {
        "id": "supp-9554",
        "observations": [{"kind": "tts_answers_played", "n": 1}],
    }
    events = [_answer(1000, "回答")]
    log = "\n".join([
        "[200ms] [tts.start greeting] 您好，欢迎光临。",
        "[1500ms] [tts.start answer] 这是回答。",
    ])
    assert score_clip(clip, events, log)["verdict"] == "PASS"

    only_greeting = "[200ms] [tts.start greeting] 您好，欢迎光临。"
    assert score_clip(clip, events, only_greeting)["verdict"] == "FAIL"


def test_tts_answers_played_ignores_agent_filler_after_the_answer():
    clip = {
        "id": "supp-9554",
        "observations": [{"kind": "tts_answers_played", "n": 1}],
    }
    events = [_answer(1000, "回答")]
    for filler in ("嗯，让我看一下", "好的，我查一下", "让我看看", "稍等", "我看看"):
        log = f"[1500ms] [tts.start filler] {filler}"
        assert score_clip(clip, events, log)["verdict"] == "FAIL", filler


def test_tts_answers_played_counts_three_answer_segments():
    clip = {
        "id": "supp-9554",
        "observations": [{"kind": "tts_answers_played", "n": 3}],
    }
    events = [_answer(1000, "回答")]
    log = "\n".join([
        "[200ms] [tts.start greeting] 您好，欢迎光临。",
        "[1500ms] [tts.start a] 第一段回答",
        "[3000ms] [tts.start b] 第二段回答",
        "[5000ms] [tts.start c] 第三段回答",
    ])
    assert score_clip(clip, events, log)["verdict"] == "PASS"


def test_filler_then_long_answer_requires_a_short_filler_first():
    clip = {
        "id": "agv-A26-4",
        "observations": [{"kind": "filler_then_long_answer"}],
    }
    events = [_answer(1000, "给我介绍一下你们公司是干什么的。")]
    greeting = "[200ms] [tts.start g] 您好，欢迎光临。"
    filler = "[1500ms] [tts.start f] 正在检索知识库…"
    long = (
        "[3000ms] [tts.start a] 魔珐科技是一家以具身交互智能为核心的AI科技公司，"
        "通过打通感知、认知、表达和运控的端到端链路，让AI进入屏幕、移动设备、机器人等终端。"
    )
    assert score_clip(clip, events, "\n".join([greeting, filler, long]))["verdict"] == "PASS"
    # 长回答在垫话前面：不是「先垫话后长回答」。
    assert score_clip(clip, events, "\n".join([greeting, long, filler]))["verdict"] == "FAIL"
    # 只有长回答、没有垫话。
    assert score_clip(clip, events, "\n".join([greeting, long]))["verdict"] == "FAIL"
    # IC 自己说的垫话不算 Agent 垫话。
    ic_filler = {
        "t_ms": 1200,
        "action": "UTTER",
        "text": "正在检索知识库…",
        "speech": {},
        "session": {},
        "probes": {},
    }
    assert score_clip(
        clip, [events[0], ic_filler], "\n".join([greeting, filler, long])
    )["verdict"] == "FAIL"


def _orchestrator_replay():
    """Import the replay client even when this env has no numpy installed."""
    import importlib
    import sys
    import types

    try:
        return importlib.import_module("orchestrator_replay")
    except ModuleNotFoundError:
        if "numpy" in sys.modules:
            raise
        sys.modules["numpy"] = types.ModuleType("numpy")
        return importlib.import_module("orchestrator_replay")


def test_ic_event_record_preserves_the_turn_block():
    replay = _orchestrator_replay()
    turn = {"pending_target": "answer", "pending_waited_ms": 42}
    rec = replay._ic_event_record({
        "action": "ANSWER",
        "t_ms": 1234,
        "turn": turn,
    })
    assert rec["turn"] == turn


def test_cases_roundtrip_version():
    raw = json.loads(CASES.read_text(encoding="utf-8"))
    assert raw["version"] == 2


def test_has_yield_or_answer_accepts_either_evidence():
    clip = {"id": "a07", "observations": [{"kind": "has_yield_or_answer"}]}
    assert score_clip(clip, [_answer(1000, "好我知道了")], "")["verdict"] == "PASS"
    assert score_clip(
        clip, [_yield(1000, "停，我不想听了", "true_interrupt")], "")["verdict"] == "PASS"
    held = {"t_ms": 1000, "action": "HOLD", "speech": {}, "probes": {}, "session": {}}
    assert score_clip(clip, [held], "")["verdict"] == "FAIL"


def test_answer_after_wait_requires_a_wait_before_the_target():
    clip = {
        "id": "a06",
        "observations": [{"kind": "answer_after_wait", "pattern": "会议室"}],
    }
    wait = {
        "t_ms": 1000, "action": "WAIT", "sop": "06",
        "speech": {}, "probes": {}, "session": {},
    }
    target = _answer(2000, "带我去会议室")
    assert score_clip(clip, [wait, target], "")["verdict"] == "PASS"
    assert score_clip(
        clip, [_answer(500, "带我去会议室"), wait, target], "")["verdict"] == "FAIL"
    assert score_clip(clip, [target], "")["verdict"] == "FAIL"
    assert score_clip(clip, [wait, _answer(2000, "哼哼")], "")["verdict"] == "FAIL"


def test_subject_answer_gate_rejects_asides_and_yield():
    clip = {
        "id": "add01",
        "observations": [{"kind": "answer_subject_ignore_asides", "pattern": "介绍.*公司"}],
    }
    subject = _answer(2000, "给我介绍一下你们公司吧", reply=True)
    aside = _answer(500, "旁边人说今天天气不错", reply=False)
    assert score_clip(clip, [subject], "")["verdict"] == "PASS"
    assert score_clip(clip, [aside], "")["verdict"] == "FAIL"
    assert score_clip(
        clip, [subject, _yield(1500, "旁边人插话", "true_interrupt")], "")["verdict"] == "FAIL"


def test_subject_answer_gate_allows_overlap_only_when_requested():
    events = [
        {"t_ms": 1000, "action": "HOLD",
         "speech": {"overlap_detected": True}, "probes": {}, "session": {}},
        _yield(1500, "旁边人插话", "true_interrupt"),
    ]
    allowed = {
        "id": "add01-overlap",
        "observations": [{
            "kind": "answer_subject_ignore_asides",
            "pattern": "介绍.*公司",
            "allow_overlap_pass": True,
        }],
    }
    strict = {
        "id": "add01-strict",
        "observations": [{
            "kind": "answer_subject_ignore_asides",
            "pattern": "介绍.*公司",
        }],
    }
    assert score_clip(allowed, events, "")["verdict"] == "PASS"
    assert score_clip(strict, events, "")["verdict"] == "FAIL"


def _greet(t_ms: int, sop: str, text: str, name: str = "") -> dict:
    return {
        "t_ms": t_ms, "action": "GREET", "sop": sop, "text": text,
        "person": {"display_name": name or None},
        "speech": {}, "probes": {}, "session": {},
    }


def test_greet_accepts_any_sop_or_wording():
    """15/16/17 不再按 sop/称呼判定：触发 GREET 即通过。"""
    clip = {"id": "greet", "observations": [{"kind": "has_greet"}]}
    for sop in ("15", "16", "17"):
        greeted = _greet(2000, sop, "金涵，欢迎回来。", "金涵")
        assert score_clip(clip, [greeted], "")["verdict"] == "PASS"


def _greet_subject(t_ms: int, identity: str | None, track: str | None) -> dict:
    return {
        "t_ms": t_ms,
        "action": "GREET",
        "sop": "15",
        "person": {"identity_id": identity, "track_id": track},
        "speech": {},
        "probes": {},
        "session": {},
    }


def test_greet_sequence_requires_exactly_two_distinct_subjects():
    clip = {"id": "d25", "observations": [{"kind": "greet_sequence"}]}
    a = _greet_subject(1000, "u1", "t1")
    b = _greet_subject(3000, "u2", "t2")
    end = {"t_ms": 2000, "action": "END", "speech": {}, "probes": {}, "session": {}}

    assert score_clip(clip, [a, b], "")["verdict"] == "PASS"
    # END 不再是必过条件，也不再阻止序列通过。
    assert score_clip(clip, [a, end, b], "")["verdict"] == "PASS"
    assert score_clip(clip, [a], "")["verdict"] == "FAIL"
    assert score_clip(
        clip, [a, b, _greet_subject(5000, "u3", "t3")], "")["verdict"] == "FAIL"
    assert score_clip(
        clip, [a, _greet_subject(2000, "u1", "t1")], "")["verdict"] == "FAIL"
    # 没有 identity / display_name 时回退 track_id。
    assert score_clip(
        clip,
        [_greet_subject(1000, None, "t1"), _greet_subject(3000, None, "t2")],
        "",
    )["verdict"] == "PASS"
