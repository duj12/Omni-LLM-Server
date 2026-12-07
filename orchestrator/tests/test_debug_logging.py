"""Offline contract tests for browser-session diagnostic logs."""
from __future__ import annotations

import logging
import types

import pytest

from orchestrator.diagnostic_logging import (
    log_asr_event,
    log_ic_decision,
    log_tts_control,
    log_value,
)
from orchestrator.session import OrchestratorSession


LOGGER_NAME = "orchestrator.test.diagnostics"
logger = logging.getLogger(LOGGER_NAME)


def _blocks() -> dict:
    return {
        "session": {"playback_active": True},
        "speech": {"transcript": "原来如此"},
        "probes": {
            "barge_class": "backchannel",
            "barge_class_confidence": 0.91,
            "expects_reply": False,
            "expects_reply_confidence": 0.88,
            "turn_disposition": "no_reply",
            "turn_disposition_confidence": 0.82,
        },
        "turn": {
            "hand_off_abandoned_utterance": True,
            "pending_content_key": "原来如此",
            "yielded_content_key": "原来如此",
        },
        "meta": {"turn_id": 7},
    }


def test_ic_decision_incident_capsule_and_quiet_actions(caplog) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        assert log_ic_decision(
            logger,
            session_id="s-log",
            t_ms=1234,
            action="YIELD",
            sop="07",
            blocks=_blocks(),
        )
        for action in ("HOLD", "LISTEN", "WAIT"):
            assert not log_ic_decision(
                logger,
                session_id="s-log",
                t_ms=1235,
                action=action,
                sop=None,
                blocks=_blocks(),
            )

    lines = [r.getMessage() for r in caplog.records
             if "[IC_DECISION]" in r.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    for expected in (
        'session="s-log"',
        "t_ms=1234",
        'action="YIELD"',
        'sop="07"',
        'transcript="原来如此"',
        "playback_active=true",
        'barge_class="backchannel"',
        "barge_class_confidence=0.91",
        "expects_reply=false",
        'turn_disposition="no_reply"',
        "hand_off_abandoned_utterance=true",
        'pending_content_key="原来如此"',
        'yielded_content_key="原来如此"',
    ):
        assert expected in line


@pytest.mark.asyncio
async def test_playback_edge_contains_browser_metadata(caplog) -> None:
    sess = OrchestratorSession("s-edge", {})
    sess.ref_track = object()
    calls: list[tuple[str, dict]] = []
    sess.interaction = types.SimpleNamespace(
        ic=types.SimpleNamespace(
            apply=lambda method, **kwargs: calls.append((method, kwargs))
        )
    )

    with caplog.at_level(logging.INFO, logger="orchestrator.session"):
        await sess.on_playback_receipt(
            "r-1",
            "playing",
            12.5,
            client_remaining_s=3.25,
            client_paused=False,
            audio_ctx_state="running",
            audio_ctx_time=12.5,
        )
        # Same state is not another edge.
        await sess.on_playback_receipt(
            "r-1",
            "playing",
            12.6,
            client_remaining_s=3.15,
            client_paused=False,
            audio_ctx_state="running",
            audio_ctx_time=12.6,
        )

    lines = [r.getMessage() for r in caplog.records
             if "[PLAYBACK_EDGE]" in r.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    assert 'session="s-edge"' in line
    assert "active=true" in line
    assert 'source="client"' in line
    assert 'phase="playing"' in line
    assert 'response_id="r-1"' in line
    assert "remaining_s=3.25" in line
    assert "paused=false" in line
    assert 'audio_ctx_state="running"' in line
    assert calls[-1] == (
        "apply_playback_active", {"playback_active": True})


@pytest.mark.asyncio
async def test_playback_dispatch_forwards_browser_metadata() -> None:
    from orchestrator.main import dispatch

    class CaptureSession:
        def __init__(self) -> None:
            self.receipt: tuple = ()
            self.kwargs: dict = {}

        async def on_playback_receipt(self, *args, **kwargs) -> None:
            self.receipt = args
            self.kwargs = kwargs

    sess = CaptureSession()
    await dispatch(sess, {
        "type": "playback",
        "phase": "stopped",
        "response_id": "r-web",
        "remaining_s": 0.0,
        "paused": True,
        "audio_ctx_state": "running",
        "audio_ctx_time": 44.25,
    })

    assert sess.receipt[:2] == ("r-web", "stopped")
    assert sess.kwargs["client_remaining_s"] == 0.0
    assert sess.kwargs["client_paused"] is True
    assert sess.kwargs["audio_ctx_state"] == "running"
    assert sess.kwargs["audio_ctx_time"] == 44.25


@pytest.mark.asyncio
async def test_playback_receipt_is_debug_only(caplog) -> None:
    sess = OrchestratorSession("s-receipt", {})

    with caplog.at_level(logging.INFO, logger="orchestrator.session"):
        await sess.on_playback_receipt("r-2", "armed", 1.0)
    assert not any("[PLAYBACK_RECEIPT]" in r.getMessage()
                   for r in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="orchestrator.session"):
        await sess.on_playback_receipt(
            "r-2",
            "armed",
            1.0,
            start_ctx=1.2,
            audio_ctx_state="running",
        )
    line = next(r.getMessage() for r in caplog.records
                if "[PLAYBACK_RECEIPT]" in r.getMessage())
    assert 'phase="armed"' in line
    assert 'response_id="r-2"' in line
    assert "start_ctx=1.2" in line


def test_asr_levels_tts_control_and_text_safety(caplog) -> None:
    state = {
        "user_speaking_confidence": "HIGH",
        "barge_in_confidence": "LOW",
        "asr_confidence": "HIGH",
        "turn_complete_confidence": "HIGH",
    }
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        log_asr_event(
            logger,
            session_id="s-asr",
            phase="partial",
            t_ms=10,
            text="原来",
            state=state,
        )
        log_asr_event(
            logger,
            session_id="s-asr",
            phase="final",
            t_ms=20,
            text="原来如此",
            state=state,
            asr_index=3,
            confidence=0.95,
        )
        log_tts_control(
            logger,
            session_id="s-asr",
            command="cancel",
            response_id="r-3",
            reason="ic_stop",
        )

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "[ASR_PARTIAL]" not in text
    assert '[ASR_FINAL] session="s-asr" t_ms=20' in text
    assert 'text="原来如此"' in text
    assert '[TTS_CONTROL] session="s-asr" command="cancel"' in text

    rendered = log_value("a\nb" + "长" * 250)
    assert "\n" not in rendered
    assert "\\n" in rendered
    assert rendered.endswith('…"')
