#!/usr/bin/env python3
"""robot-multi-v2（8775）响应 → 规范 FaceObservation.state 的回归。

8775 不带旧协议 ``state`` 对象，只在 ``faces[]`` 里给在场/身份字段；
``_to_observation`` 必须按主脸合成同构 state，否则 IC 收到空 dict。

    python -m orchestrator.tests.test_face_v2_state
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.face.remote_provider import RemoteFaceProvider  # noqa: E402

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


def _v2_resp() -> dict:
    return {
        "protocol_version": "robot-multi-v2",
        "session_id": "probe",
        "timestamp_us": 2000000,
        "rc": 0,
        "slot": 0,
        "frame_index": 0,
        "state_seq": 2,
        "face_count": 1,
        "primary_track_id": "1000001",
        "faces": [{
            "track_id": "1000001", "is_primary": True, "valid": True,
            "box": [212.7, 158.6, 254.7, 200.6], "det_score": 0.8297,
            "present_conf": "HIGH", "bbox_area_ratio": 0.005757,
            "dwell_ms": 1200, "speaking": False, "score": 0.046,
            "lip_state": "SILENT", "lip_speaking_confidence": "LOW",
            "identity": None, "identity_id": None, "display_name": None,
            "identity_state": None, "identity_confidence": "NONE",
            "identity_similarity": None, "identity_external": False,
            "best_match_index": None,
        }],
        "valid": True,
        "box": [212.7, 158.6, 254.7, 200.6],
        "score": 0.046,
        "speaking": False,
        "lip_state": "SILENT",
        "dwell_ms": 1200,
        "identity": None,
        "best_match_index": None,
        "similarity": None,
        "confidence": "NONE",
        "state_fresh": True,
    }


def main() -> None:
    p = RemoteFaceProvider("http://127.0.0.1:8775", session_id="probe",
                           audio_mode="wav")

    print("① 无身份：合成 state 非空")
    obs = p._to_observation(_v2_resp(), 0)
    st = obs.state or {}
    check(st.get("face_present_confidence") == "HIGH", "face_present_confidence=HIGH")
    check(st.get("lip_speaking_confidence") == "LOW", "lip_speaking_confidence=LOW")
    check(st.get("track_id") == "1000001", "track_id 取主脸")
    check(st.get("dwell_ms") == 1200, "dwell_ms 透传")
    check(st.get("bbox_area_ratio") == 0.005757, "bbox_area_ratio 来自主脸")
    check(st.get("identity_id") is None and st.get("identity_confidence") == "NONE",
          "无身份时身份字段清空")
    check(obs.track_id == "1000001" and obs.primary_track_id == "1000001",
          "track_id / primary_track_id")
    check(p.poll_identity(0) is None, "无身份不发 IdentityEvent")

    print("② 有身份：身份进 state 并发 IdentityEvent")
    resp = _v2_resp()
    resp["faces"][0].update({
        "identity_id": "uid-1", "display_name": "张三",
        "identity_state": "recognized", "identity_confidence": "HIGH",
        "identity_similarity": 0.72, "best_match_index": 3,
    })
    obs = p._to_observation(resp, 1600)
    st = obs.state or {}
    check(st.get("identity_id") == "uid-1", "state.identity_id")
    check(st.get("display_name") == "张三", "state.display_name")
    check(st.get("identity_confidence") == "HIGH", "state.identity_confidence")
    check(st.get("identity_similarity") == 0.72, "state.identity_similarity")
    check(st.get("identity_state") == "recognized", "state.identity_state")
    check(obs.identity_state == "recognized", "FaceObservation.identity_state")
    ev = p.poll_identity(1600)
    check(ev is not None and ev.uid == "uid-1" and ev.name == "张三",
          "发 IdentityEvent(uid/name)")
    check(ev is not None and ev.is_enrolled, "recognized → is_enrolled")

    print("③ 无人脸：state 清成 NONE")
    resp = _v2_resp()
    resp.update({"faces": [], "valid": False, "primary_track_id": None,
                 "box": None, "dwell_ms": 0, "speaking": False,
                 "lip_state": "SILENT", "identity": None,
                 "confidence": "NONE"})
    obs = p._to_observation(resp, 3200)
    st = obs.state or {}
    check(st.get("face_present_confidence") == "NONE", "face_present=NONE")
    check(st.get("track_id") is None, "track_id=None")
    check(st.get("lip_speaking_confidence") == "NONE", "lip=NONE")

    print("④ 旧协议（带 state、无 faces）：行为不变")
    legacy = {
        "valid": True, "box": [1, 2, 3, 4], "score": 0.9,
        "speaking": True, "lip_state": "SPEAKING", "dwell_ms": 500,
        "state_fresh": True,
        "state": {
            "timestamp_us": 1, "frame_index": 2,
            "face_present_confidence": "HIGH",
            "lip_speaking_confidence": "HIGH", "track_id": "42",
            "dwell_ms": 500, "bbox_area_ratio": 0.1,
            "identity_id": "u9", "identity_confidence": "HIGH",
            "display_name": "李四", "identity_state": "recognized",
            "state_seq": 7,
        },
    }
    obs = p._to_observation(legacy, 4800)
    st = obs.state or {}
    check(st.get("track_id") == "42" and st.get("identity_id") == "u9",
          "legacy state 原样透传")
    check(obs.primary_track_id is None and obs.faces is None,
          "legacy 无 primary/faces 字段")

    print()
    if _failures:
        print(f"[FAIL] {len(_failures)} 项未通过")
        for f in _failures:
            print(f"  - {f}")
        sys.exit(1)
    print("[OK] 全部通过")


if __name__ == "__main__":
    main()
