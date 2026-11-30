import json
import logging

from orchestrator.config import (
    normalize_terminal_kind,
    resolve_perception_mode,
    resolve_terminal_kind,
    terminal_allows_mode,
    terminal_default_mode,
    terminal_kind_from_hello,
)
from orchestrator.protocol import SessionReady, to_json


def test_normalize_terminal_kind_aliases():
    assert normalize_terminal_kind("agv") == "agv"
    assert normalize_terminal_kind("large-screen") == "large_screen"
    assert normalize_terminal_kind("AGV") == "agv"
    assert normalize_terminal_kind("nonsense") is None
    assert normalize_terminal_kind(None) is None


def test_terminal_kind_from_hello_field_and_caps():
    assert terminal_kind_from_hello({"terminal_kind": "agv"}) == "agv"
    assert terminal_kind_from_hello({"caps": ["terminal_kind:agv"]}) == "agv"
    assert terminal_kind_from_hello(
        {"caps": [{"terminal_kind": "large_screen"}]}) == "large_screen"
    assert terminal_kind_from_hello({}) is None


def test_resolve_terminal_kind_defaults_to_large_screen():
    assert resolve_terminal_kind("", {"terminal_kind": "agv"}) == ("agv", "caps")
    assert resolve_terminal_kind("", {}) == ("large_screen", "default")
    assert resolve_terminal_kind(
        "agv", {"terminal_kind": "large_screen"}) == (
            "agv", "env-overrides-caps")
    assert resolve_terminal_kind("junk", {}) == ("large_screen", "default")


def test_terminal_supplies_default_perception_mode():
    assert terminal_default_mode("agv") == "face_voice"
    assert terminal_default_mode("desktop_screen") == "voice_only"
    assert terminal_default_mode("large_screen") == "full"
    assert resolve_perception_mode("", {}, terminal="agv") == (
        "face_voice", "default")
    assert resolve_perception_mode(
        "", {"perception_mode": "voice_only"}, terminal="agv") == (
            "voice_only", "caps")


def test_camera_less_terminal_cannot_declare_face_modes():
    assert terminal_allows_mode("desktop_screen", "voice_only") is True
    assert terminal_allows_mode("desktop_screen", "face_voice") is False
    assert terminal_allows_mode("desktop_screen", "full") is False
    assert terminal_allows_mode("agv", "face_voice") is True
    assert terminal_allows_mode("agv", "full") is False
    assert terminal_allows_mode("large_screen", "full") is True


def test_session_ready_carries_terminal_and_activity():
    payload = json.loads(
        to_json(SessionReady(session_id="s1", terminal_kind="agv")))
    assert payload["terminal_kind"] == "agv"
    assert payload["activity"] == "idle"


def test_client_remembers_terminal_kind():
    from orchestrator.interaction.inprocess import InProcessICClient

    client = InProcessICClient(
        "s1", terminal_kind="agv", perception_mode="face_voice")
    assert client.terminal_kind == "agv"


def test_client_builds_the_terminal_engine():
    from interaction.agv import AgvEngine
    from orchestrator.interaction.inprocess import InProcessICClient

    client = InProcessICClient(
        "s1", terminal_kind="agv", perception_mode="face_voice")
    assert client.connect() is True
    assert isinstance(client.engine, AgvEngine)


def test_invalid_terminal_kind_falls_back_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="orchestrator.config"):
        resolved = resolve_terminal_kind("junk", {})

    assert resolved == ("large_screen", "default")
    assert "junk" in caplog.text


def test_agv_describe_declares_no_omni_capabilities():
    from orchestrator.interaction.downstream import InteractionDownstream

    ds = InteractionDownstream(
        "inprocess", "127.0.0.1:1", terminal_kind="agv",
        perception_mode="face_voice", omni_describe=False)
    described = ds.describe()

    assert described["terminal_kind"] == "agv"
    assert not any(cap.startswith("omni.") for cap in described["capabilities"])


def test_agv_describe_hides_omni_even_when_configured_on():
    from orchestrator.interaction.downstream import InteractionDownstream

    ds = InteractionDownstream(
        "inprocess", "127.0.0.1:1", terminal_kind="agv",
        perception_mode="face_voice", omni_describe=True, omni_state=True)
    described = ds.describe()

    assert not any(cap.startswith("omni.") for cap in described["capabilities"])
    assert described["omni_describe"] is False
    assert described["omni_state"] is False
