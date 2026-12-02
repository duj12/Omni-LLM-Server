# Testing

## Fast loop vs full replay

Work in this order; do not start a full replay while code is still changing.

1. **Offline tests** — IC pytest, orchestrator offline pytest, `test_score`,
   the two script tests. Seconds to ~15s; no services needed.
2. **Targeted replay** — run only the failing clip ids, or one suite subset:
   `run_suite.py agv-03-3 agv-ADD01-3 ...`. This is the iteration loop.
3. **Full replay** — only when unit tests and the targeted clips are green
   **and no further code changes are pending**. A full AGV suite is 20–35
   minutes; a later code change invalidates the whole run.

`run_suite.py` prints `blocked` clips separately; only `runnable` clips are
scored. Do not change a case to `runnable` just to include it.

## Commands

```bash
# IC
cd vendor/interactioncore && python -m pytest -q

# Orchestrator offline suite
python -m pytest orchestrator/tests -q -o asyncio_mode=auto

# Scorer
python -m pytest test_data/tdd/test_score.py -q

# Script-style tests (pytest does not collect these)
python -m orchestrator.tests.test_asr_state
python -m orchestrator.tests.test_face_pcm8_slice

# Targeted replay (shadow orchestrator on a free port)
ORCH_REPLAY_PORT=8116 ORCH_TDD_OUT=/tmp/sop_tdd_agv_run \
  python test_data/tdd/run_suite.py agv-03-3 agv-ADD01-3

# Full AGV suite (only after the fast loop is green)
ORCH_REPLAY_PORT=8116 ORCH_TDD_OUT=/tmp/sop_tdd_agv_full \
  python test_data/tdd/run_suite.py agv
```

`-o asyncio_mode=auto` is required for the orchestrator async tests until the
repo gets its own pytest config. The IC submodule has its own pytest config.

## What needs services

- Offline tests: none.
- Replay: ASR, TTS, Face/CAST-ASD, Agent gRPC, and the local
  `test_data/<suite>/*.mkv` files. The videos are gitignored; keep replay
  local.

## When a clip fails

Classify first: fixture / perception input / behavior gap / environment.
Keep the classification in the feature's `06-results.md`; do not make a clip
pass by adding a transcript phrase, a synonym, or a VLM label (see `AGENTS.md`).
