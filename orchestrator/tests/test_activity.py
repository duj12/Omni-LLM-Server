"""外部声明导航活动：编排闸 + 转给 IC。"""

from orchestrator.interaction.inprocess import (
    InProcessICClient,
    activity_supported,
)


class FakeEngine:
    def __init__(self, value: str = "navigating") -> None:
        self.value = value
        self.calls: list[tuple] = []

    def apply_activity(self, activity, *, ttl_ms=None):
        self.calls.append((activity, ttl_ms))
        return self.value


def _client(engine, terminal: str = "agv") -> InProcessICClient:
    client = InProcessICClient(
        "s1", terminal_kind=terminal, perception_mode="face_voice")
    client.available = True
    client._engine = engine
    return client


def test_only_agv_supports_navigation_activity():
    assert activity_supported("agv") is True
    assert activity_supported("large_screen") is False
    assert activity_supported("desktop_screen") is False


def test_client_forwards_activity_to_ic():
    engine = FakeEngine()

    value = _client(engine).apply_activity("navigating", ttl_ms=5000)

    assert value == "navigating"
    assert engine.calls == [("navigating", 5000)]


def test_unavailable_or_old_ic_is_not_accepted():
    assert _client(None).apply_activity("navigating") is None
    assert _client(object()).apply_activity("navigating") is None
