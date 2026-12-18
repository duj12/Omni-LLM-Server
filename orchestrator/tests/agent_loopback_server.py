"""Optional real Agent server harness; never imports a production model/runtime."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys

source = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(source / "src"))
spec = importlib.util.spec_from_file_location("agent_test_fakes", source / "tests" / "voice_fakes.py")
fakes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fakes)
from api.grpc_service import make_server
from agent_platform.voice import bridge
bridge._SETTLE_MIN_SECONDS = 0


class Runtime(fakes.FakeRuntime):
    def __init__(self):
        super().__init__()
        self._seen: set[str] = set()
        runtimes.append(self)

    async def process_message_stream(self, user_message, **kwargs):
        self.calls.append(user_message)
        self.session_ids.append(kwargs.get("session_id"))
        self.mcp_servers_calls.append(kwargs.get("mcp_servers"))
        try:
            if user_message.startswith("error"):
                yield "text", "这个旧片段必须丢弃。"
                raise RuntimeError("controlled model failure")
            if user_message.startswith("pause-once") and user_message not in self._seen:
                # 第一次卡住（造暂停时生成在跑），RESUME 重跑的第二遍正常出正文。
                self._seen.add(user_message)
                yield "tool_ack", {"name": "query", "text": "正在处理。"}
                await asyncio.Event().wait()
            if user_message.startswith("slow"):
                yield "tool_ack", {"name": "query", "text": "正在查询。"}
                await asyncio.sleep(0.05)
            if user_message.startswith("blocked"):
                yield "tool_ack", {"name": "query", "text": "正在处理。"}
                await asyncio.Event().wait()
            yield "text", "正文:" + user_message + "。"
            yield "done", {"response": "正文:" + user_message + "。", "session_ended": False}
            self.finished += 1
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


#: 每个 RPC 一个 Runtime（make_server 的 runtime_factory 契约），stats 汇总所有实例。
runtimes: list[Runtime] = []


def merged_stats() -> dict:
    return {"calls": [c for run in runtimes for c in run.calls],
            "starts": [s for run in runtimes for s in run.start_calls],
            "deleted": [d for run in runtimes for d in run.sessions.deleted],
            "active": [a for run in runtimes for a in run.sessions.active],
            "cancelled": sum(run.cancelled for run in runtimes),
            "state_updates": [u for run in runtimes for u in run.state_updates]}


async def main():
    server, port = make_server(Runtime, port=0, fallback_delay=0, ms_per_char=0)
    await server.start()
    print(json.dumps({"port": port}), flush=True)
    try:
        while True:
            command = await asyncio.to_thread(sys.stdin.readline)
            if not command or command.strip() == "quit":
                break
            if command.strip() == "stats":
                print(json.dumps(merged_stats()), flush=True)
    finally:
        await server.stop(0)


asyncio.run(main())
