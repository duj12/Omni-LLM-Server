#!/usr/bin/env python3
"""VLM 送帧画人脸框（已在 multimodal-state-manager 子模块实现）离线验证。

覆盖：
  · 编排侧 on_video_face / on_video_omni → VlmRunner.offer_frame 路由；
  · 画框 / 九宫格模块（经兼容 shim 从子模块导出）；
  · state head 请求随 ORCH_VLM_BOX_DRAW 带 box_draw；
  · Omni 提示词随 ORCH_VLM_BOX_DRAW 切换。

    python -m orchestrator.tests.test_vlm_box_draw
"""
from __future__ import annotations

import asyncio
import sys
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


class FakeRunner:
    def __init__(self) -> None:
        self.frames: list = []

    def offer_frame(self, jpeg: bytes, t_sample: int = 0) -> None:
        self.frames.append((jpeg, int(t_sample)))


async def test_runner_frame_routing() -> None:
    print("\n[1] 原始帧直接交给 VlmRunner.offer_frame（25fps 输入）")
    from orchestrator.session import OrchestratorSession
    sess = OrchestratorSession("t-vlm-route", {"omni_vision": True})
    sess.vlm_runner = FakeRunner()
    sess._maybe_feed_omni(b"orig-frame", 1000)
    check(sess.vlm_runner.frames == [(b"orig-frame", 16000)],
          f"真机路径 t_sample=16000（实际 {sess.vlm_runner.frames}）")
    await sess.on_video_omni(b"omni-frame", 0)
    check(sess.vlm_runner.frames[-1] == (b"omni-frame", 0),
          f"replay 路径也走同一入口（实际 {sess.vlm_runner.frames[-1]}）")
    sess.vlm_runner = None
    sess._omni_vision = False
    sess.omni = FakeOmni()
    sess._maybe_feed_omni(b"ignored", 2000)
    check(sess.omni.frames == [], "omni_vision=False 不送帧")


def test_vlm_box_module() -> None:
    print("\n[12] vlm_box.draw_face_box：坐标映射 / 兜底")
    from orchestrator.vlm_box import draw_face_box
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
    px = out_img.getpixel((67, 50))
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
    await test_runner_frame_routing()
    await test_omni_prompts_follow_box_draw()


def main() -> int:
    asyncio.run(_amain())
    test_vlm_box_module()
    test_vlm_grid_module()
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
