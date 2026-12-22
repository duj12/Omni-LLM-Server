"""Keep llama's GPU allocation ahead of the optional state-head processes."""

import os
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
from xmlrpc.client import Fault, ProtocolError

from supervisor.childutils import getRPCInterface
from supervisor.states import ProcessStates, STOPPED_STATES


def backend_ready(opener, health_url):
    try:
        with opener.open(health_url, timeout=2) as response:
            return response.status == 200
    except (URLError, OSError):
        return False


def reconcile(supervisor, opener, health_url):
    processes = supervisor.getAllProcessInfo()
    llama = next(p for p in processes if p["group"] == "llama-server")
    state_head = [p for p in processes if p["group"] == "state-head"]

    if llama["state"] in STOPPED_STATES:
        active = [p for p in state_head if p["state"] not in STOPPED_STATES]
        for process in active:
            if process["state"] != ProcessStates.STOPPING:
                supervisor.stopProcess(f'state-head:{process["name"]}', False)
        # A stop request is asynchronous. Wait for Supervisor to reap the
        # Flide processes before llama can allocate its model and KV cache.
        if not active:
            supervisor.startProcess("llama-server", False)
        return

    pending = [p for p in state_head if p["state"] in STOPPED_STATES]
    if llama["state"] == ProcessStates.RUNNING and pending and backend_ready(opener, health_url):
        for process in pending:
            try:
                supervisor.startProcess(f'state-head:{process["name"]}', False)
            except Fault as exc:
                # A failed replica must not prevent the facade or others starting.
                print(f"[backend-supervisor] {exc}", file=sys.stderr, flush=True)


def main():
    supervisor = getRPCInterface(os.environ).supervisor
    opener = build_opener(ProxyHandler({}))
    while True:
        try:
            reconcile(supervisor, opener, sys.argv[1])
        except (Fault, ProtocolError, OSError) as exc:
            print(f"[backend-supervisor] {exc}", file=sys.stderr, flush=True)
        time.sleep(2)


if __name__ == "__main__":
    main()
