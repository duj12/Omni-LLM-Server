"""Stable, low-volume diagnostic log records for browser sessions.

The fixed prefixes are part of the operator-facing debugging contract documented
in ``orchestrator/README.md``.  Keep INFO records limited to state transitions
and decisions; high-frequency receipts and ASR partials belong at DEBUG.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Mapping


TEXT_LIMIT = 200


def log_value(value: Any, *, limit: int = TEXT_LIMIT) -> str:
    """Render one single-line ``key=value`` value.

    Strings are truncated before JSON quoting, so line breaks and control
    characters are escaped instead of creating fake log records.
    """
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        if len(value) > limit:
            value = value[:max(0, limit - 1)] + "…"
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def log_playback_receipt(
    logger: logging.Logger,
    *,
    session_id: str,
    phase: str,
    response_id: str,
    ctx_time: float,
    seq: int,
    sample_offset: int,
    start_ctx: float,
    stop_ctx: float,
    epoch: int,
    remaining_s: float | None = None,
    paused: bool | None = None,
    audio_ctx_state: str | None = None,
    audio_ctx_time: float | None = None,
) -> None:
    """Record every browser playback receipt at DEBUG."""
    logger.debug(
        "[PLAYBACK_RECEIPT] session=%s phase=%s response_id=%s "
        "ctx_time=%s seq=%s sample_offset=%s start_ctx=%s stop_ctx=%s "
        "epoch=%s remaining_s=%s paused=%s audio_ctx_state=%s audio_ctx_time=%s",
        log_value(session_id),
        log_value(phase),
        log_value(response_id),
        log_value(ctx_time),
        log_value(seq),
        log_value(sample_offset),
        log_value(start_ctx),
        log_value(stop_ctx),
        log_value(epoch),
        log_value(remaining_s),
        log_value(paused),
        log_value(audio_ctx_state),
        log_value(audio_ctx_time),
    )


def log_playback_edge(
    logger: logging.Logger,
    *,
    session_id: str,
    active: bool,
    source: str,
    phase: str = "",
    response_id: str = "",
    remaining_s: float | None = None,
    paused: bool | None = None,
    audio_ctx_state: str | None = None,
    audio_ctx_time: float | None = None,
) -> None:
    """Record one actual ``playback_active`` transition at INFO."""
    logger.info(
        "[PLAYBACK_EDGE] session=%s active=%s source=%s phase=%s "
        "response_id=%s remaining_s=%s paused=%s audio_ctx_state=%s "
        "audio_ctx_time=%s",
        log_value(session_id),
        log_value(active),
        log_value(source),
        log_value(phase),
        log_value(response_id),
        log_value(remaining_s),
        log_value(paused),
        log_value(audio_ctx_state),
        log_value(audio_ctx_time),
    )


def log_tts_control(
    logger: logging.Logger,
    *,
    session_id: str,
    command: str,
    response_id: str,
    reason: str,
    fade_ms: float | None = None,
) -> None:
    """Record an outbound pause/resume/cancel command at INFO."""
    logger.info(
        "[TTS_CONTROL] session=%s command=%s response_id=%s reason=%s fade_ms=%s",
        log_value(session_id),
        log_value(command),
        log_value(response_id),
        log_value(reason),
        log_value(fade_ms),
    )


def log_asr_event(
    logger: logging.Logger,
    *,
    session_id: str,
    phase: str,
    t_ms: int,
    text: str,
    state: Mapping[str, Any] | None,
    asr_index: int | None = None,
    confidence: Any = None,
) -> None:
    """Record ASR finals at INFO and partials at DEBUG."""
    state = state or {}
    method = logger.info if phase == "final" else logger.debug
    prefix = "ASR_FINAL" if phase == "final" else "ASR_PARTIAL"
    method(
        "[%s] session=%s t_ms=%s asr_index=%s text=%s confidence=%s "
        "user_speaking=%s barge_in=%s asr_confidence=%s turn_complete=%s",
        prefix,
        log_value(session_id),
        log_value(t_ms),
        log_value(asr_index),
        log_value(text),
        log_value(confidence),
        log_value(state.get("user_speaking_confidence")),
        log_value(state.get("barge_in_confidence")),
        log_value(state.get("asr_confidence")),
        log_value(state.get("turn_complete_confidence")),
    )


def log_ic_decision(
    logger: logging.Logger,
    *,
    session_id: str,
    t_ms: int,
    action: str,
    sop: Any,
    blocks: Mapping[str, Any] | None,
) -> bool:
    """Record a YIELD/END incident capsule.

    Returns whether a record was emitted, which makes the no-noise contract
    straightforward to test.
    """
    if action not in ("YIELD", "END"):
        return False

    blocks = blocks or {}
    session = blocks.get("session") or {}
    speech = blocks.get("speech") or {}
    probes = blocks.get("probes") or {}
    turn = blocks.get("turn") or {}
    meta = blocks.get("meta") or {}
    logger.info(
        "[IC_DECISION] session=%s t_ms=%s action=%s sop=%s turn_id=%s "
        "transcript=%s playback_active=%s "
        "barge_class=%s barge_class_confidence=%s "
        "expects_reply=%s expects_reply_confidence=%s "
        "turn_disposition=%s turn_disposition_confidence=%s "
        "hand_off_abandoned_utterance=%s pending_content_key=%s "
        "yielded_content_key=%s",
        log_value(session_id),
        log_value(t_ms),
        log_value(action),
        log_value(sop),
        log_value(meta.get("turn_id")),
        log_value(speech.get("transcript")),
        log_value(session.get("playback_active")),
        log_value(probes.get("barge_class")),
        log_value(probes.get("barge_class_confidence")),
        log_value(probes.get("expects_reply")),
        log_value(probes.get("expects_reply_confidence")),
        log_value(probes.get("turn_disposition")),
        log_value(probes.get("turn_disposition_confidence")),
        log_value(turn.get("hand_off_abandoned_utterance")),
        log_value(turn.get("pending_content_key")),
        log_value(turn.get("yielded_content_key")),
    )
    return True
