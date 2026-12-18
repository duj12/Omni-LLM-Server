"""8 通道采集工具的服务器端：采集页、待播音频库、录制文件接收与下载。

不接入编排会话、ASR、Agent。设备本机运行 ``capture_agent.py`` 直连 AlsaServer
录音，录完把 FLAC 上传到这里；用户把待播音频放到 ``capture/audio/``。
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
import uvicorn

logger = logging.getLogger("capture_web")

REPO_ROOT = Path(__file__).resolve().parents[1]
SHARED_ROOT = REPO_ROOT.parent
AUDIO_DIR = Path(os.environ.get(
    "CAPTURE_AUDIO_DIR", str(SHARED_ROOT / "capture" / "audio"))).expanduser()
OUT_DIR = Path(os.environ.get(
    "CAPTURE_OUT_DIR", str(SHARED_ROOT / "capture" / "recordings"))).expanduser()
PAGE_PATH = REPO_ROOT / "static" / "audio-capture.html"
AUDIO_EXTS = {".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus"}
MAX_NAME_LEN = 200

APP = FastAPI(title="Audio Capture Tool")
_UPLOAD_LOCK = asyncio.Lock()


def _ensure_dirs() -> None:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)


def _safe_basename(name: str) -> Optional[str]:
    if not name or name in (".", ".."):
        return None
    if "/" in name or "\\" in name or "\x00" in name:
        return None
    if name.startswith(".") or len(name) > MAX_NAME_LEN:
        return None
    if os.path.basename(name) != name:
        return None
    return name


def _resolve_in(base: Path, name: str) -> Optional[Path]:
    safe = _safe_basename(name)
    if not safe:
        return None
    base_r = base.resolve()
    try:
        target = (base_r / safe).resolve()
    except OSError:
        return None
    if target.parent != base_r or not target.is_file():
        return None
    return target


def _audio_files() -> List[dict]:
    _ensure_dirs()
    out = []
    try:
        entries = list(AUDIO_DIR.iterdir())
    except OSError:
        return out
    for p in entries:
        try:
            if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
                continue
            safe = _resolve_in(AUDIO_DIR, p.name)
            if safe is None:
                continue
            out.append({"name": p.name, "size": safe.stat().st_size})
        except OSError:
            continue
    out.sort(key=lambda x: x["name"].lower())
    return out


def _recording_files() -> List[dict]:
    _ensure_dirs()
    out = []
    try:
        entries = list(OUT_DIR.iterdir())
    except OSError:
        return out
    for p in entries:
        try:
            if not p.is_file() or p.name.startswith("."):
                continue
            safe = _resolve_in(OUT_DIR, p.name)
            if safe is None or safe.suffix.lower() != ".flac":
                continue
            st = safe.stat()
            out.append({
                "name": p.name,
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
        except OSError:
            continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _unique_dest(name: str) -> Path:
    _ensure_dirs()
    stem, ext = os.path.splitext(name)
    dest = OUT_DIR / name
    n = 2
    while dest.exists():
        dest = OUT_DIR / ("%s-%d%s" % (stem, n, ext))
        n += 1
    return dest


@APP.get("/")
async def index():
    return RedirectResponse(url="/capture")


@APP.get("/capture")
async def capture_page():
    if not PAGE_PATH.is_file():
        raise HTTPException(status_code=404, detail="采集页不存在")
    return FileResponse(
        str(PAGE_PATH),
        headers={"Cache-Control": "no-store, must-revalidate"})


@APP.get("/api/config")
async def api_config():
    _ensure_dirs()
    return {
        "audio_dir": str(AUDIO_DIR.resolve()),
        "out_dir": str(OUT_DIR.resolve()),
        "audio_exts": sorted(AUDIO_EXTS),
        "max_name_len": MAX_NAME_LEN,
    }


@APP.get("/api/audio")
async def api_audio_list():
    return {"files": _audio_files(),
            "audio_dir": str(AUDIO_DIR.resolve())}


@APP.get("/api/audio/{name:path}")
async def api_audio_get(name: str):
    path = _resolve_in(AUDIO_DIR, name)
    if path is None:
        raise HTTPException(status_code=404, detail="音频文件不存在")
    return FileResponse(str(path), headers={
        "Cache-Control": "no-store, must-revalidate"})


@APP.post("/api/recordings/upload")
async def api_recordings_upload(request: Request, name: str = Query(...)):
    fname = _safe_basename(name)
    if not fname or not fname.lower().endswith(".flac"):
        raise HTTPException(status_code=400, detail="非法文件名")
    _ensure_dirs()
    tmp = OUT_DIR / (".upload-" + uuid.uuid4().hex)
    size = 0
    try:
        with open(str(tmp), "wb") as fh:
            async for chunk in request.stream():
                if chunk:
                    fh.write(chunk)
                    size += len(chunk)
        if size <= 0:
            raise HTTPException(status_code=400, detail="空文件")
        async with _UPLOAD_LOCK:
            dest = _unique_dest(fname)
            os.replace(str(tmp), str(dest))
    except HTTPException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            tmp.unlink()
        except OSError:
            pass
        logger.exception("接收录制文件失败")
        raise HTTPException(status_code=500, detail="保存失败：%s" % exc)
    logger.info("收到录制文件：%s（%d 字节）", dest, size)
    return {"ok": True, "name": dest.name, "path": str(dest), "size": size}


@APP.get("/api/recordings")
async def api_recordings_list():
    return {"files": _recording_files(),
            "out_dir": str(OUT_DIR.resolve())}


@APP.get("/api/recordings/{name:path}")
async def api_recordings_get(name: str):
    path = _resolve_in(OUT_DIR, name)
    if path is None:
        raise HTTPException(status_code=404, detail="录制文件不存在")
    return FileResponse(str(path), filename=path.name)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    _ensure_dirs()
    host = os.environ.get("CAPTURE_HOST", "0.0.0.0")
    port = int(os.environ.get("CAPTURE_PORT", "8110"))
    logger.info("capture_web 启动：%s:%d", host, port)
    logger.info("待播音频目录：%s", AUDIO_DIR.resolve())
    logger.info("录制输出目录：%s", OUT_DIR.resolve())
    uvicorn.run(APP, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
