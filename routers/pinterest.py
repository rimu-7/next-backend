from __future__ import annotations

import asyncio
import re
import subprocess
from typing import Any, Dict, List, Optional

import httpx
import yt_dlp
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

router = APIRouter()

# --- Configuration ---
YDL_OPTS: Dict[str, Any] = {
    "quiet": True,
    "no_warnings": True,
    "dump_single_json": True,
    "noplaylist": True,
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
}

HTTP_TIMEOUT = httpx.Timeout(connect=20.0, read=120.0, write=120.0, pool=20.0)
CHUNK_SIZE = 1024 * 256


# --- Helpers ---
def sanitize_filename(name: str) -> str:
    safe = re.sub(r"[^\w\-.]+", "_", name, flags=re.UNICODE).strip("_")
    safe = safe[:60] or "pinterest_video"
    return safe.strip("._")


def ffmpeg_installed() -> bool:
    try:
        subprocess.run(
            ["ffmpeg", "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return True
    except Exception:
        return False


def get_pin_metadata_sync(url: str) -> Dict[str, Any]:
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        return ydl.extract_info(url, download=False)


def clean_format(f: Dict[str, Any]) -> Dict[str, Any]:
    ext = (f.get("ext") or "").lower()
    vcodec = f.get("vcodec")
    acodec = f.get("acodec")

    # Determine explicit presence
    has_v = vcodec not in (None, "none")
    has_a = acodec not in (None, "none")

    # Fix: Pinterest specific weirdness where vcodec is 'none' but it is a video file
    if ext == "mp4" and not has_v:
        # If it's mp4 and NO audio, it's likely a video stream
        if not has_a:
            has_v = True
        # If it's mp4 and HAS audio, but no video codec listed, it's likely progressive video
        elif has_a:
            has_v = True

    # Check for M3U8 (HLS) protocols commonly used by Pinterest
    protocol = str(f.get("protocol") or "")
    is_m3u8 = "m3u8" in protocol

    height = f.get("height") or 0
    filesize = f.get("filesize") or f.get("filesize_approx") or 0

    if has_v and has_a:
        stream_type = "progressive"
    elif has_v and not has_a:
        stream_type = "video_only"
    elif (not has_v) and has_a:
        stream_type = "audio_only"
    else:
        stream_type = "unknown"

    return {
        "id": str(f.get("format_id")),
        "ext": "mp4",  # Force extension to MP4 for frontend consistency
        "quality": f"{height}p" if height else "auto",
        "height": height,
        "filesize": filesize,
        "hasVideo": has_v,
        "hasAudio": has_a,
        "streamType": stream_type,
        "protocol": protocol,
        "isM3U8": is_m3u8,  # Flag for the downloader to know it needs FFmpeg
        "url": f.get("url"),
        "abr": f.get("abr") or 0,
    }


def find_raw_format(raw_formats: List[Dict[str, Any]], fmt_id: str) -> Optional[Dict[str, Any]]:
    return next((f for f in raw_formats if str(f.get("format_id")) == str(fmt_id)), None)


async def proxy_stream(download_url: str, request: Request):
    headers: Dict[str, str] = {}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        async with client.stream("GET", download_url, headers=headers) as r:
            async for chunk in r.aiter_bytes(chunk_size=CHUNK_SIZE):
                yield chunk


async def ffmpeg_mux_to_mp4(video_url: str, audio_url: Optional[str] = None):
    inputs = ["-i", video_url]

    # Standard map: Map everything from the first input
    maps = ["-map", "0"]

    if audio_url:
        inputs.extend(["-i", audio_url])
        # If Audio provided: Map video from 0, Map audio from 1
        maps = ["-map", "0:v", "-map", "1:a"]

    cmd = [
        "ffmpeg",
        "-loglevel", "error",
        *inputs,
        *maps,
        "-c:v", "copy",
        "-c:a", "aac",  # Re-encode audio to AAC to ensure compatibility
        "-f", "mp4",
        "-movflags", "frag_keyframe+empty_moov+faststart",
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )

    if proc.stdout is None:
        raise RuntimeError("ffmpeg stdout missing")

    try:
        while True:
            chunk = await proc.stdout.read(CHUNK_SIZE)
            if not chunk: break
            yield chunk
    finally:
        if proc.returncode is None: proc.kill()
        if proc.stderr: await proc.stderr.read()


# --- Endpoints ---

@router.get("/analyze")
async def analyze(url: str = Query(...)):
    try:
        metadata = await run_in_threadpool(get_pin_metadata_sync, url)
        formats = metadata.get("formats", []) or []
        cleaned = [clean_format(f) for f in formats if f.get("url")]

        # Sort: Progressive/M3U8 first, then by height
        cleaned.sort(key=lambda x: (
            -(x["height"] or 0),
            0 if x["streamType"] == "progressive" else 1
        ))

        title = metadata.get("title") or metadata.get("description") or "pinterest_video"

        return {
            "title": title[:100],
            "thumbnail": metadata.get("thumbnail"),
            "duration": metadata.get("duration_string"),
            "uploader": metadata.get("uploader"),
            "formats": cleaned
        }
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": True, "message": str(e)})


@router.get("/download")
async def download(
        request: Request,
        url: str = Query(...),
        formatId: str = Query(...),
        title: str = Query("pinterest_video"),
        audioFormatId: Optional[str] = Query(None),
):
    try:
        metadata = await run_in_threadpool(get_pin_metadata_sync, url)
        formats = metadata.get("formats", []) or []
        target = find_raw_format(formats, formatId)

        if not target:
            raise HTTPException(404, "Format not found")

        clean_target = clean_format(target)
        filename = f"{sanitize_filename(title)}.mp4"

        has_v = clean_target["hasVideo"]
        has_a = clean_target["hasAudio"]

        # KEY CHANGE: Check for M3U8 protocol.
        # Browsers CANNOT download m3u8 directly, it must be converted via FFmpeg.
        is_m3u8 = "m3u8" in str(clean_target["protocol"])

        needs_audio_mux = (has_v and not has_a)

        # Triggers FFmpeg if: It's an M3U8 stream OR it needs audio merging
        if is_m3u8 or needs_audio_mux:
            if not ffmpeg_installed():
                raise HTTPException(500, "ffmpeg required for processing HLS/M3U8 streams")

            audio_url = None
            if needs_audio_mux:
                if audioFormatId:
                    af = find_raw_format(formats, audioFormatId)
                    if af: audio_url = af["url"]
                else:
                    # Auto find best audio if not provided
                    audios = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none"]
                    if audios:
                        best_audio = max(audios, key=lambda x: x.get("abr") or 0)
                        audio_url = best_audio["url"]

            return StreamingResponse(
                ffmpeg_mux_to_mp4(clean_target["url"], audio_url),
                media_type="video/mp4",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'}
            )

        # Simple progressive MP4 download
        return StreamingResponse(
            proxy_stream(clean_target["url"], request),
            media_type="video/mp4",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    except Exception as e:
        raise HTTPException(500, str(e))