#!/usr/bin/env python3
"""VLM 送帧画人脸框（A/B 对齐策略）离线验证。

覆盖：
  · draw=0 保持原有同步路径；
  · A：按 `obs.t == frame_t` 精确命中（含等待期间到达）；
  · A 命中 `valid=False` 不画、也不退回 B；
  · A 超时 → B：取最新观测（含等待期间到达的旧 `t'`），hold 过期/无效不画；
  · WAIT=0 全部直接走 B；
  · 同一帧同时命中 state+omni 双闸只等一次、只画一次、复用同一份字节；
  · face / raw 收到原始字节，`_dump_omni` 收到画框后的字节；
  · `vlm_box.draw_face_box` 坐标映射与失败兜底。

    python -m orchestrator.tests.test_vlm_box_draw
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_failures: list = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {msg}")
    if not cond:
        _failures.append(msg)


class FakeOmni:
    def __init__(self) -> None:
        self.frames: list = []
        self.state_frames: list = []
        self.replies: list = []

    def offer_frame(self, jpeg: bytes) -> None:
        self.frames.append(jpeg)

    def offer_state_frame(self, jpeg: bytes) -> None:
        self.state_frames.append(jpeg)

    async def trigger_reply(self, text: str, **kw) -> bool:
        self.replies.append((text, dict(kw)))
        return True


class FakeObs:
    def __init__(self, t, valid=True, box=(10, 20, 110, 120)):
        self.t = t
        self.valid = valid
        self.box = box


class FakeProvider:
    _frame_size = (1280, 720)


class FakeFaceWorker:
    def __init__(self) -> None:
        self.provider = FakeProvider()
        self.offers: list = []

    def offer(self, jpeg: bytes, t: int) -> None:
        self.offers.append((jpeg, t))


class FakeRawWriter:
    def __init__(self) -> None:
        self.frames: list = []

    def offer(self, t_ms: int, jpeg: bytes) -> None:
        self.frames.append((t_ms, jpeg))


def _mk(draw=True, wait=True, timeout_ms=50, rounds=5, hold_ms=400,
        vision=True):
    from orchestrator.session import OrchestratorSession
    sess = OrchestratorSession("t-vlm-box", {
        "omni_vision": vision,
        "omni_vlm_box_draw": draw,
        "omni_vlm_box_wait": wait,
        "omni_vlm_box_timeout_ms": timeout_ms,
        "omni_vlm_box_poll_rounds": rounds,
        "omni_vlm_box_hold_ms": hold_ms,
    })
    sess.omni = FakeOmni()
    sess.face_worker = FakeFaceWorker()
    sess._state_client = object()   # 只用来过闸，不调用方法
    sess._dump_on = True
    return sess


class _Draw:
    """替身：把 draw_face_box / draw_state_frame 换成可观测的标记，避免依赖 Pillow。"""

    def __init__(self) -> None:
        self.calls: list = []
        self.grid_calls: list = []
        self._orig = None
        self._orig_grid = None

    def __enter__(self):
        import orchestrator.vlm_box as vb
        self._orig = vb.draw_face_box
        self._orig_grid = vb.draw_state_frame
        orig_calls = self.calls
        orig_grid_calls = self.grid_calls

        def fake(jpeg, box, src_wh):
            orig_calls.append((jpeg, box, src_wh))
            return b"DRAWN:" + jpeg

        def fake_grid(jpeg, box, src_wh):
            orig_grid_calls.append((jpeg, box, src_wh))
            return b"GRID:" + jpeg

        vb.draw_face_box = fake
        vb.draw_state_frame = fake_grid
        return self

    def __exit__(self, *exc):
        import orchestrator.vlm_box as vb
        vb.draw_face_box = self._orig
        vb.draw_state_frame = self._orig_grid


async def _drain(sess) -> None:
    for _ in range(20):
        if not sess._vlm_box_tasks:
            break
        await asyncio.gather(*list(sess._vlm_box_tasks),
                             return_exceptions=True)
    await asyncio.sleep(0)


async def test_draw_off_keeps_sync_path() -> None:
    print("\n[1] draw=0 ⇒ omni 保持原有同步路径；state 后台画九宫格")
    sess = _mk(draw=False)
    with _Draw() as d:
        sess._maybe_feed_omni(b"jpeg-1", 1000)
        check(sess.omni.frames == [b"jpeg-1"], "omni 同步收到原始字节")
        await _drain(sess)
    check(d.grid_calls == [(b"jpeg-1", None, None)],
          "state 帧无框仍走九宫格绘制（不受 BOX_DRAW 门控）")
    check(sess.omni.state_frames == [b"GRID:jpeg-1"],
          "state 后台收到九宫格帧")
    check(not sess._dump_omni or sess._dump_omni[-1][1] == b"jpeg-1",
          "dump 是原始字节")


async def test_a_exact_hit_draws_once() -> None:
    print("\n[2] A 精确命中 ⇒ 同一帧双闸各自画一次（omni 只框 / state 网格+框）")
    sess = _mk()
    sess._note_face_box_obs(FakeObs(t=16000, box=(1, 2, 30, 40)), (1280, 720))
    with _Draw() as d:
        sess._maybe_feed_omni(b"orig", 1000)   # frame_t = 16000
        await _drain(sess)
    check(d.calls == [(b"orig", (1.0, 2.0, 30.0, 40.0), (1280, 720))],
          f"只画一次且参数正确（实际 {d.calls}）")
    check(sess.omni.frames == [b"DRAWN:orig"], "omni 收到画框副本")
    check(sess.omni.state_frames == [b"GRID:orig"], "state 收到网格+画框副本")
    check(d.grid_calls == [(b"orig", (1.0, 2.0, 30.0, 40.0), (1280, 720))],
          f"state 帧带同一框画网格（实际 {d.grid_calls}）")


async def test_a_hit_during_wait() -> None:
    print("\n[3] A 等待期间命中同一 t ⇒ 用 A 画框")
    sess = _mk(timeout_ms=80, rounds=8)
    with _Draw() as d:
        sess._maybe_feed_omni(b"orig", 1000)   # frame_t = 16000
        await asyncio.sleep(0.005)
        sess._note_face_box_obs(FakeObs(t=16000), (1280, 720))
        await _drain(sess)
    check(len(d.calls) == 1, f"画了一次（实际 {len(d.calls)}）")
    check(sess.omni.frames == [b"DRAWN:orig"], "omni 收到画框副本")


async def test_a_invalid_does_not_fall_back_to_b() -> None:
    print("\n[4] A 命中 valid=False ⇒ 不画，也不退回 B")
    sess = _mk()
    # 最新观测有个有效框（B 本会用），但同 t 的观测明确 valid=False
    sess._note_face_box_obs(FakeObs(t=15000, valid=True), (1280, 720))
    sess._note_face_box_obs(FakeObs(t=16000, valid=False, box=None),
                            (1280, 720))
    with _Draw() as d:
        sess._maybe_feed_omni(b"orig", 1000)
        await _drain(sess)
    check(d.calls == [], "没有画框")
    check(sess.omni.frames == [b"orig"], "omni 收到原始字节")
    check(sess.omni.state_frames == [b"GRID:orig"],
          "state 无框但九宫格仍画（不受 valid 门控）")


async def test_timeout_falls_back_to_latest() -> None:
    print("\n[5] A 超时 → B：用等待期间到达的旧 t' 最新观测")
    sess = _mk(timeout_ms=80, rounds=8)
    with _Draw() as d:
        sess._maybe_feed_omni(b"orig", 1000)   # frame_t=16000，缓存里没有
        await asyncio.sleep(0.005)
        sess._note_face_box_obs(FakeObs(t=15000, box=(5, 6, 50, 60)),
                               (1280, 720))
        await _drain(sess)
    check(d.calls == [(b"orig", (5.0, 6.0, 50.0, 60.0), (1280, 720))],
          f"B 用最新框画（实际 {d.calls}）")
    check(sess.omni.frames == [b"DRAWN:orig"], "omni 收到画框副本")


async def test_b_hold_expired_or_invalid() -> None:
    print("\n[6] B：hold 过期 / 最新无效 ⇒ 不画")
    sess = _mk(wait=False)
    sess._latest_box_obs = (time.monotonic() - 1.0, True, (1, 2, 3, 4),
                            1280, 720)
    obs = await sess._select_vlm_face_box(16000)
    check(obs is None, "hold 过期返回 None")
    sess._note_face_box_obs(FakeObs(t=15000, valid=False, box=None),
                            (1280, 720))
    obs = await sess._select_vlm_face_box(16000)
    check(obs is None, "最新观测 valid=False 返回 None")


async def test_wait_off_always_b() -> None:
    print("\n[7] WAIT=0 ⇒ 不等，全部直接走 B")
    sess = _mk(wait=False)
    sess._note_face_box_obs(FakeObs(t=15000, box=(7, 8, 70, 80)),
                            (1280, 720))
    with _Draw() as d:
        sess._maybe_feed_omni(b"orig", 1000)
        await _drain(sess)
    check(d.calls == [(b"orig", (7.0, 8.0, 70.0, 80.0), (1280, 720))],
          f"直接取最新框（实际 {d.calls}）")


async def test_different_frames_draw_separately() -> None:
    print("\n[8] 不同帧各自画一次；单闸帧只进对应路径")
    sess = _mk()
    for t in (16000, 24000, 32000):
        sess._note_face_box_obs(FakeObs(t=t), (1280, 720))
    with _Draw() as d:
        sess._maybe_feed_omni(b"f1000", 1000)   # 双闸
        await _drain(sess)
        sess._maybe_feed_omni(b"f1500", 1500)   # 只有 state 闸（+500ms）
        await _drain(sess)
        sess._maybe_feed_omni(b"f2000", 2000)   # 双闸
        await _drain(sess)
    check(len(d.calls) == 3, f"三帧各画一次（实际 {len(d.calls)}）")
    check(sess.omni.state_frames == [b"GRID:f1000", b"GRID:f1500",
                                     b"GRID:f2000"],
          f"state 收到三帧（实际 {sess.omni.state_frames}）")
    check(sess.omni.frames == [b"DRAWN:f1000", b"DRAWN:f2000"],
          f"omni 只收到 1s 档两帧（实际 {sess.omni.frames}）")


async def test_face_and_raw_keep_original_bytes() -> None:
    print("\n[9] on_video_face：face / raw 收到原始字节，VLM/dump 收到画框副本")
    sess = _mk()
    sess._raw_wanted = True
    sess._raw_writer = FakeRawWriter()
    sess._note_face_box_obs(FakeObs(t=0), (1280, 720))
    import orchestrator.session as sess_mod
    orig_keep = sess_mod._KEEP_FACE_MJPEG
    sess_mod._KEEP_FACE_MJPEG = True
    try:
        with _Draw() as d:
            await sess.on_video_face(b"orig-frame", 0, 0.0, 0)
            await _drain(sess)
    finally:
        sess_mod._KEEP_FACE_MJPEG = orig_keep
    check(sess.face_worker.offers
          and sess.face_worker.offers[0][0] == b"orig-frame",
          "face_worker 收到原始字节")
    check(sess._raw_writer.frames
          and sess._raw_writer.frames[0][1] == b"orig-frame",
          "raw dump 收到原始字节")
    check(sess.omni.frames == [b"DRAWN:orig-frame"],
          f"omni 收到画框副本（实际 {sess.omni.frames}）")
    check([f for _, f in sess._dump_omni] == [b"DRAWN:orig-frame"],
          f"_dump_omni 记录画框副本（实际 {sess._dump_omni}）")
    check(len(d.calls) == 1, "只画一次")


async def test_draw_failure_falls_back_to_original() -> None:
    print("\n[10] 画框抛异常 ⇒ 退回原始字节")
    sess = _mk()
    sess._note_face_box_obs(FakeObs(t=16000), (1280, 720))
    import orchestrator.vlm_box as vb
    orig = vb.draw_face_box
    orig_grid = vb.draw_state_frame

    def boom(jpeg, box, src_wh):
        raise RuntimeError("boom")

    vb.draw_face_box = boom
    vb.draw_state_frame = boom
    try:
        sess._maybe_feed_omni(b"orig", 1000)
        await _drain(sess)
    finally:
        vb.draw_face_box = orig
        vb.draw_state_frame = orig_grid
    check(sess.omni.frames == [b"orig"], "omni 收到原始字节")
    check(sess.omni.state_frames == [b"orig"], "state 收到原始字节")


async def test_replay_path_on_video_omni() -> None:
    print("\n[11] on_video_omni（replay 路径）也走同一套等待/画框")
    sess = _mk()
    sess._note_face_box_obs(FakeObs(t=0), (1280, 720))
    with _Draw() as d:
        await sess.on_video_omni(b"orig-omni", 0)
        await _drain(sess)
    check(d.calls == [(b"orig-omni", (10.0, 20.0, 110.0, 120.0),
                       (1280, 720))],
          f"画了一次（实际 {d.calls}）")
    check(sess.omni.frames == [b"DRAWN:orig-omni"], "omni 收到画框副本")
    check(sess.omni.state_frames == [b"GRID:orig-omni"],
          "state 收到网格+画框副本")


def test_vlm_box_module() -> None:
    print("\n[12] vlm_box.draw_face_box：坐标映射 / 兜底")
    from orchestrator.vlm_box import draw_face_box
    # 无框/坐标未知 ⇒ 原样返回
    check(draw_face_box(b"raw", None, (640, 480)) == b"raw", "无框原样返回")
    check(draw_face_box(b"raw", (1, 2, 3, 4), None) == b"raw",
          "无坐标系原样返回")
    check(draw_face_box(b"raw", (1, 2, 3, 4), (0, 480)) == b"raw",
          "坐标系非法原样返回")
    check(draw_face_box(b"raw", (1, 2, 3, 4), (640, 480)) == b"raw",
          "非 JPEG 解码失败退回原字节")
    try:
        from PIL import Image
        import io
    except ImportError:
        print("  [SKIP] 无 Pillow，跳过真实画框验证")
        return
    img = Image.new("RGB", (200, 100), (0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    jpeg = buf.getvalue()
    out = draw_face_box(jpeg, (10, 10, 50, 50), (200, 100))
    check(out != jpeg, "有框时返回重新编码的字节")
    out_img = Image.open(io.BytesIO(out)).convert("RGB")
    px = out_img.getpixel((10, 10))
    check(px[0] > 150 and px[1] < 80 and px[2] < 80,
          f"框位置画在 (10,10) 附近，颜色偏红（实际 {px}）")
    center = out_img.getpixel((100, 50))
    check(center[0] < 40, f"框内区域未被涂满（实际 {center}）")


def test_vlm_grid_module() -> None:
    print("\n[12b] vlm_box.draw_state_frame：九宫格先画、框叠其上")
    from orchestrator.vlm_box import draw_state_frame
    # 无框 ⇒ 也画九宫格
    check(draw_state_frame(b"raw", None, None) == b"raw",
          "非 JPEG 解码失败退回原字节")
    try:
        from PIL import Image
        import io
    except ImportError:
        print("  [SKIP] 无 Pillow，跳过真实九宫格验证")
        return
    img = Image.new("RGB", (200, 100), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    jpeg = buf.getvalue()
    out = draw_state_frame(jpeg, None, None)
    check(out != jpeg, "无框也返回重新编码的字节（九宫格必画）")
    out_img = Image.open(io.BytesIO(out)).convert("RGB")
    px = out_img.getpixel((67, 50))   # w/3 ≈ 67，竖线应在附近
    check(px[0] < 200 and max(px) - min(px) < 40,
          f"竖线在 w/3 处、半透明黑呈灰色（实际 {px}）")
    mid = out_img.getpixel((10, 90))
    check(mid[0] > 220, f"远离网格线的区域保持底色（实际 {mid}）")
    out2 = draw_state_frame(jpeg, (10, 10, 50, 50), (200, 100))
    out2_img = Image.open(io.BytesIO(out2)).convert("RGB")
    px2 = out2_img.getpixel((10, 10))
    check(px2[0] > 150 and px2[1] < 80 and px2[2] < 80,
          f"框画在网格之上、位置正确（实际 {px2}）")


def test_state_client_box_flag() -> None:
    print("\n[13] state head 请求随 ORCH_VLM_BOX_DRAW 带 box_draw")
    try:
        from orchestrator.session import OrchestratorSession
    except Exception as exc:  # noqa: BLE001
        print(f"  [SKIP] 本机 import 不到 session（{exc}）")
        return
    for draw in (True, False):
        try:
            sess = OrchestratorSession("t-box-flag", {
                "omni_state_head": True,
                "omni_vlm_box_draw": draw,
            })
        except Exception as exc:  # noqa: BLE001
            print(f"  [SKIP] 本机起不了 StateClient（{exc}）")
            return
        check(sess._state_client is not None
              and sess._state_client.box_draw is draw,
              f"ORCH_VLM_BOX_DRAW={int(draw)} ⇒ StateClient.box_draw={draw}")


async def test_omni_prompts_follow_box_draw() -> None:
    print("\n[14] Omni 提示词随 ORCH_VLM_BOX_DRAW 切换")
    import orchestrator.omni.describe as d

    pairs = [
        (d.STATE_SYSTEM_PROMPT, d.STATE_SYSTEM_PROMPT_BOX),
        (d.DESC_ONLY_SYSTEM_PROMPT, d.DESC_ONLY_SYSTEM_PROMPT_BOX),
        (d.DESC_ONLY_INSTRUCTION, d.DESC_ONLY_INSTRUCTION_BOX),
        (d.FULL_INSTRUCTION, d.FULL_INSTRUCTION_BOX),
        (d.TURN_INSTRUCTION, d.TURN_INSTRUCTION_BOX),
        (d.SHORT_FULL_INSTRUCTION, d.SHORT_FULL_INSTRUCTION_BOX),
        (d.SHORT_TURN_INSTRUCTION, d.SHORT_TURN_INSTRUCTION_BOX),
    ]
    for base, box in pairs:
        tag = base.splitlines()[0][:18]
        check("红色人脸框" not in base, f"原版不含画框提示（{tag}…）")
        check("红色人脸框" in box and "次数最多" in box,
              f"画框版说明红框人物与次数最多（{tag}…）")
        check(box != base, f"画框版与原版不同（{tag}…）")
    check(d.DESC_ONLY_DESCRIBE_SYSTEM_PROMPT_BOX is d.DESC_ONLY_SYSTEM_PROMPT_BOX,
          "desc-only 装配别名指向画框版")
    check(all(k in d.STATE_SYSTEM_PROMPT_BOX for k in d.STATE_KEYS),
          "STATE_SYSTEM_PROMPT_BOX 仍点名全部 8 键")
    check("红色人脸框" in d.partial_instruction("turn", ["attn.gaze"],
                                                box_draw=True)
          and "红色人脸框" not in d.partial_instruction("turn", ["attn.gaze"]),
          "partial_instruction 按 box_draw 切换底稿")

    from orchestrator.session import OrchestratorSession
    # desc-only（线上默认）：注入指令随开关切换
    for draw, want in ((True, d.DESC_ONLY_INSTRUCTION_BOX),
                       (False, d.DESC_ONLY_INSTRUCTION)):
        try:
            sess = OrchestratorSession("t-box-prompt-desc", {
                "omni_state_head": True,
                "omni_text_desc_only": True,
                "omni_vlm_box_draw": draw,
            })
        except Exception as exc:  # noqa: BLE001
            print(f"  [SKIP] 本机起不了 desc-only 会话（{exc}）")
            break
        omni = FakeOmni()
        sess.omni = omni
        await sess._do_describe("full")
        if sess._desc_task is not None:
            await asyncio.gather(sess._desc_task, return_exceptions=True)
        sess.closed = True
        check([t for t, _ in omni.replies] == [want],
              f"ORCH_VLM_BOX_DRAW={int(draw)} ⇒ desc-only 注入对应指令")
    # 8 键模式（关掉 state head）：起点/每轮指令同样切换
    for draw, want in ((True, d.FULL_INSTRUCTION_BOX),
                       (False, d.FULL_INSTRUCTION)):
        sess = OrchestratorSession("t-box-prompt-8k", {
            "omni_state_head": False,
            "omni_vlm_box_draw": draw,
        })
        omni = FakeOmni()
        sess.omni = omni
        await sess._do_describe("full")
        if sess._desc_task is not None:
            await asyncio.gather(sess._desc_task, return_exceptions=True)
        sess.closed = True
        check([t for t, _ in omni.replies] == [want],
              f"ORCH_VLM_BOX_DRAW={int(draw)} ⇒ 8 键起点注入对应指令")


async def _amain() -> None:
    await test_draw_off_keeps_sync_path()
    await test_a_exact_hit_draws_once()
    await test_a_hit_during_wait()
    await test_a_invalid_does_not_fall_back_to_b()
    await test_timeout_falls_back_to_latest()
    await test_b_hold_expired_or_invalid()
    await test_wait_off_always_b()
    await test_different_frames_draw_separately()
    await test_face_and_raw_keep_original_bytes()
    await test_draw_failure_falls_back_to_original()
    await test_replay_path_on_video_omni()
    await test_omni_prompts_follow_box_draw()


def main() -> int:
    asyncio.run(_amain())
    test_vlm_box_module()
    test_state_client_box_flag()
    print("=" * 68)
    if _failures:
        print(f"FAILED: {len(_failures)} 项")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print("通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
