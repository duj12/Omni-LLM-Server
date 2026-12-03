"""点击提问：大屏和 AGV 都接受，编排把文本与请求标识转给 IC。"""

from orchestrator.interaction.inprocess import (
    InProcessICClient,
    ask_supported,
)


class FakeEngine:
    def __init__(self, status: str = "accepted") -> None:
        self.status = status
        self.calls: list[tuple] = []

    def apply_ask(self, text, request_id) -> str:
        self.calls.append((text, request_id))
        return self.status


def _client(engine) -> InProcessICClient:
    client = InProcessICClient(
        "s1", terminal_kind="agv", perception_mode="face_voice")
    client.available = True
    client._engine = engine
    return client


def test_large_screen_and_agv_support_touch_ask():
    assert ask_supported("agv") is True
    assert ask_supported("large_screen") is True
    assert ask_supported("desktop_screen") is False


def test_client_forwards_the_ask():
    engine = FakeEngine("ignored")

    status = _client(engine).apply_ask("带我去会议室", "q1")

    assert status == "ignored"
    assert engine.calls == [("带我去会议室", "q1")]


def test_unavailable_or_old_ic_is_not_accepted():
    assert _client(None).apply_ask("你好", "q1") == "ignored"
    assert _client(object()).apply_ask("你好", "q1") == "ignored"
