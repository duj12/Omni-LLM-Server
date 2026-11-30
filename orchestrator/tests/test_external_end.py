"""外部结束：只有 AGV 开放，编排把请求转给 IC。"""

from orchestrator.interaction.inprocess import (
    InProcessICClient,
    end_supported,
)


class FakeEngine:
    def __init__(self, status: str = "accepted") -> None:
        self.status = status
        self.calls = 0

    def request_external_end(self) -> str:
        self.calls += 1
        return self.status


def _client(engine) -> InProcessICClient:
    client = InProcessICClient(
        "s1", terminal_kind="agv", perception_mode="face_voice")
    client.available = True
    client._engine = engine
    return client


def test_only_agv_supports_external_end():
    assert end_supported("agv") is True
    assert end_supported("large_screen") is False
    assert end_supported("desktop_screen") is False


def test_client_forwards_external_end():
    engine = FakeEngine("in_progress")

    assert _client(engine).request_external_end() == "in_progress"
    assert engine.calls == 1


def test_unavailable_or_old_ic_is_not_accepted():
    assert _client(None).request_external_end() == "ignored"
    assert _client(object()).request_external_end() == "ignored"
