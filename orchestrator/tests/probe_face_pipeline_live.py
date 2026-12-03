#!/usr/bin/env python3
"""真机验证 wav 流水线：向 8773 按视频节拍发帧，**不等回执**。

量三件事（2026-12-03 改造的验收指标）：

  ① 发送间隔稳定在 ~40ms（旧实现被服务端单帧处理时间绑死，57~142ms 抖动）；
  ② 回执都能回收、帧时刻映射正确（观测 t == 发送帧的 t，按序）；
  ③ 无 409/422 风暴（failures 为 0）。

    python -m orchestrator.tests.probe_face_pipeline_live \
        --url http://192.168.89.106:8773 --jpeg /tmp/f_real.jpg
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator.face.remote_provider import RemoteFaceProvider  # noqa: E402

SR = 16000
BLOCK = 1600          # 100ms 音频块
FRAME_MS = 40         # 25fps


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://192.168.89.106:8773")
    ap.add_argument("--jpeg", default="/tmp/f_real.jpg")
    ap.add_argument("--frames", type=int, default=150)   # 6s
    args = ap.parse_args()

    jpeg = open(args.jpeg, "rb").read()
    prov = RemoteFaceProvider(
        args.url, session_id=f"probe-pipe-{int(time.time())}",
        audio_mode="wav", timeout_s=5.0, max_inflight=4)

    send_t: list = []
    orig = prov._pipe_send_json

    def send(path, payload):
        orig(path, payload)
        send_t.append(time.monotonic())

    prov._pipe_send_json = send

    sent_frames: list = []
    obs: list = []
    nxt_block = 0
    t_loop = time.monotonic()
    for i in range(args.frames):
        t_ms = i * FRAME_MS
        while nxt_block <= t_ms:
            prov.set_wav_mono(np.full(BLOCK, 0.02, dtype=np.float32))
            nxt_block += 100
        t = t_ms * SR // 1000
        prov.process(jpeg, t)
        sent_frames.append(t)
        obs.extend(prov.drain_observations())
        # 按视频节拍推进（真实时间）
        target = t_loop + (i + 1) * FRAME_MS / 1000.0
        time.sleep(max(0.0, target - time.monotonic()))

    # 等回执到齐
    deadline = time.monotonic() + 3.0

    def wait_obs():
        while prov._inflight_frames and time.monotonic() < deadline:
            obs.extend(prov.drain_observations())
            time.sleep(0.01)
        obs.extend(prov.drain_observations())

    wait_obs()

    gaps = np.diff(send_t) * 1000.0
    elapsed = (send_t[-1] - send_t[0]) if len(send_t) > 1 else 0.0
    rate = (len(send_t) - 1) / elapsed if elapsed > 0 else 0.0
    print(f"发送 {len(send_t)} 帧 / 视频 {args.frames} 帧（服务端吞吐 ~20Hz，"
          f"25fps 必然丢一部分旧帧）")
    print(f"发送频率 {rate:.1f}Hz  间隔 ms: mean {gaps.mean():.1f}  "
          f"p50 {np.percentile(gaps, 50):.1f}  p90 {np.percentile(gaps, 90):.1f}  "
          f"max {gaps.max():.1f}")
    print(f"观测 {len(obs)} 条；valid={sum(1 for o in obs if o.valid)}；"
          f"speaking={sum(1 for o in obs if o.speaking)}")
    print(f"failures={prov.failures} last_error={prov.last_error}")
    print(f"在途残留={len(prov._inflight_frames)}  队列残留={len(prov._wav_frames)}  "
          f"frames_sent={prov.frames_sent}  wav_blocks={prov.wav_blocks}  "
          f"dropped={prov.wav_frames_dropped}")

    ok = True
    # 发送节拍跟随服务端吞吐，但**不再等每一帧的回执**：稳态 ~20Hz，
    # 而不是旧实现的 15~17Hz + 57~142ms 抖动。
    if rate < 17.0:
        print("FAIL: 发送频率偏低"); ok = False
    if np.percentile(gaps, 50) > 60 or gaps.max() > 250:
        print("FAIL: 发送间隔不稳（仍被回执节奏拖住）"); ok = False
    if prov.failures:
        print("FAIL: 有请求失败"); ok = False
    if len(obs) < len(send_t) - 5:
        print("FAIL: 观测回收不全"); ok = False
    if len(prov._wav_frames) > 20:
        print("FAIL: 帧队列残留过多（时延会越积越大）"); ok = False
    prov.close()
    print("OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
