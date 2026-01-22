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

# --- CONFIG & HELPERS ---

YDL_OPTS: Dict[str, Any] = {
    "quiet": True,
    "no_warnings": True,
    "dump_single_json": True,
    "extract_flat": False,
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
}

HTTP_TIMEOUT = httpx.Timeout(connect=20.0, read=120.0, write=120.0, pool=20.0)
CHUNK_SIZE = 1024 * 256


def sanitize_filename(name: str) -> str:
    safe = re.sub(r"[^\w\-.]+", "_", name, flags=re.UNICODE).strip("_")
    safe = safe[:120] or "instagram_video"
    return safe.strip("._")


def get_insta_metadata_sync(url: str) -> Dict[str, Any]:
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        return ydl.extract_info(url, download=False)


def has_video(f: Dict[str, Any]) -> bool:
    return f.get("vcodec") not in (None, "none")


def has_audio(f: Dict[str, Any]) -> bool:
    return f.get("acodec") not in (None, "none")


def is_downloadable(f: Dict[str, Any]) -> bool:
    return bool(f.get("url")) and f.get("format_id") is not None


def clean_format(f: Dict[str, Any]) -> Dict[str, Any]:
    v = has_video(f)
    a = has_audio(f)
    height = f.get("height") or 0
    filesize = f.get("filesize") or f.get("filesize_approx") or 0

    if v:
        quality = f"{height}p" if height else "video"
    else:
        quality = "audio"

    if v and a:
        stream_type = "progressive"
        type_label = "video_audio"
    elif v and not a:
        stream_type = "video_only"  # <--- This is likely what you were getting (No Sound)
        type_label = "video_only"
    elif (not v) and a:
        stream_type = "audio_only"
        type_label = "audio_only"
    else:
        stream_type = "unknown"
        type_label = "unknown"

    return {
        "id": str(f.get("format_id")),
        "ext": (f.get("ext") or "mp4").lower(),
        "quality": quality,
        "filesize": filesize,
        "hasVideo": v,
        "hasAudio": a,
        "streamType": stream_type,
        "url": f.get("url")
    }


def ffmpeg_installed() -> bool:
    try:
        subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True
    except Exception:
        return False


# --- MERGING LOGIC (FIXES NO SOUND) ---

async def ffmpeg_mux_to_mp4(video_url: str, audio_url: str):
    """Combines video URL and audio URL into a single stream using FFmpeg."""
    cmd = [
        "ffmpeg",
        "-loglevel", "error",
        "-i", video_url,
        "-i", audio_url,
        "-c", "copy",
        "-f", "mp4",
        "-movflags", "frag_keyframe+empty_moov+faststart",
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        while True:
            chunk = await proc.stdout.read(CHUNK_SIZE)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.returncode is None:
            proc.kill()


async def proxy_stream(download_url: str, request: Request):
    headers = {}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        async with client.stream("GET", download_url, headers=headers) as r:
            async for chunk in r.aiter_bytes(chunk_size=CHUNK_SIZE):
                yield chunk


# --- ROUTES ---

@router.get("/analyze")
async def analyze_instagram(url: str = Query(...)):
    try:
        metadata = await run_in_threadpool(get_insta_metadata_sync, url)
        raw_formats = metadata.get("formats", []) or []

        cleaned = [clean_format(f) for f in raw_formats if is_downloadable(f)]

        # Filter to ensure we only show useful formats
        valid_formats = [f for f in cleaned if f['hasVideo'] or f['hasAudio']]

        # Sort by quality
        valid_formats.sort(key=lambda x: (-(x.get("filesize") or 0)))

        return {
            "title": metadata.get("title") or "Instagram Post",
            "thumbnail": metadata.get("thumbnail"),
            "duration": metadata.get("duration_string"),
            "uploader": metadata.get("uploader"),
            "formats": valid_formats,
        }
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": True, "message": str(e)})


@router.get("/download")
async def download_instagram(
        request: Request,
        url: str = Query(...),
        formatId: str = Query(...),
        title: str = Query("instagram_video"),
        audioFormatId: Optional[str] = Query(None),  # Optional audio ID from frontend
):
    try:
        metadata = await run_in_threadpool(get_insta_metadata_sync, url)
        raw_formats = metadata.get("formats", []) or []

        # 1. Find the selected video format
        target = next((f for f in raw_formats if str(f.get("format_id")) == str(formatId)), None)

        if not target:
            # Fallback for Instagram specifically (IDs can be unstable)
            target = raw_formats[-1]

        if not target or not target.get("url"):
            raise HTTPException(status_code=404, detail="Format not found")

        filename = f"{sanitize_filename(title)}.mp4"

        # CASE A: Format already has Video AND Audio (Progressive) -> Direct Stream
        if has_video(target) and has_audio(target):
            return StreamingResponse(
                proxy_stream(target["url"], request),
                media_type="video/mp4",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        # CASE B: Video Only -> WE MUST MERGE AUDIO
        if has_video(target) and not has_audio(target):
            if not ffmpeg_installed():
                raise HTTPException(status_code=500, detail="Server Error: ffmpeg not installed")

            # Try to find audio:
            # 1. Use audioFormatId if sent by frontend
            audio = next((f for f in raw_formats if str(f.get("format_id")) == str(audioFormatId)), None)

            # 2. If not sent, find the best m4a audio automatically
            if not audio:
                audio_formats = [f for f in raw_formats if has_audio(f) and not has_video(f)]
                if audio_formats:
                    # Sort by bitrate (abr) to get best audio
                    audio_formats.sort(key=lambda x: x.get('abr', 0), reverse=True)
                    audio = audio_formats[0]

            if not audio:
                raise HTTPException(status_code=422, detail="Video is silent (no audio track found)")

            # STREAM MERGED CONTENT
            return StreamingResponse(
                ffmpeg_mux_to_mp4(target["url"], audio["url"]),
                media_type="video/mp4",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        raise HTTPException(status_code=422, detail="Unsupported format")

    except Exception as e:
        print(f"Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))