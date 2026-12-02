"""编排侧的外部请求欢迎：模式闸 + 转给 IC 的请求。"""

# 先导入本包：``orchestrator.interaction.__init__`` 会把 vendor 源码目录
# 放进 sys.path，之后的 ``interaction.*`` 才能解析（单跑本文件也成立）。
from orchestrator.interaction.inprocess import (
    InProcessICClient,
    greet_supported,
)


class FakeEngine:
    def __init__(self, status: str = "accepted") -> None:
        self.status = status
        self.calls: list[dict] = []

    def request_greet(self, *, display_name=None, identity_id=None, reason=None):
        self.calls.append({"display_name": display_name,
                           "identity_id": identity_id,
                           "reason": reason})
        return self.status


class FakeEngineWithText(FakeEngine):
    def request_greet(self, *, display_name=None, identity_id=None, reason=None,
                      greet_text=None):
        self.calls.append({"display_name": display_name,
                           "identity_id": identity_id,
                           "reason": reason,
                           "greet_text": greet_text})
        return self.status


def _client(mode: str, engine=None) -> InProcessICClient:
    client = InProcessICClient("s1", perception_mode=mode)
    client.available = True
    client._engine = engine
    return client


def test_only_voice_only_supports_external_greet():
    assert greet_supported("voice_only") is True
    assert greet_supported("full") is False
    assert greet_supported("face_voice") is False


def test_other_modes_are_rejected_before_reaching_ic():
    engine = FakeEngine()
    assert _client("full", engine).request_greet(display_name="小王") == "ignored"
    assert _client("face_voice", engine).request_greet() == "ignored"
    assert engine.calls == []


def test_voice_only_forwards_the_request():
    engine = FakeEngine("deferred")
    client = _client("voice_only", engine)

    status = client.request_greet(display_name="小王", identity_id="u1",
                                  reason="visitor")

    assert status == "deferred"
    assert engine.calls == [{"display_name": "小王", "identity_id": "u1",
                             "reason": "visitor"}]


def test_voice_only_forwards_greet_text_when_supported():
    engine = FakeEngineWithText()
    client = _client("voice_only", engine)

    status = client.request_greet(display_name="小王", greet_text="小王，欢迎光临。")

    assert status == "accepted"
    assert engine.calls[-1]["greet_text"] == "小王，欢迎光临。"


def test_old_ic_without_greet_text_still_accepts_the_greet():
    engine = FakeEngine()
    client = _client("voice_only", engine)

    assert client.request_greet(display_name="小王", greet_text="小王，欢迎光临。") == "accepted"
    assert "greet_text" not in engine.calls[-1]


def test_unavailable_or_old_ic_is_not_accepted():
    assert _client("voice_only", None).request_greet() == "ignored"
    assert _client("voice_only", object()).request_greet() == "ignored"
