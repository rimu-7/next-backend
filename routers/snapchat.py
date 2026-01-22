from __future__ import annotations

import asyncio
import re
import shutil
from typing import Any, Dict, Optional

import yt_dlp
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

router = APIRouter()

# ---------------- CONFIG ----------------

# Locate yt-dlp binary
YT_DLP_BIN = shutil.which("yt-dlp") or "yt-dlp"

# Snapchat sometimes serves different streams to mobile user agents
IPHONE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/16.6 Mobile/15E148 Safari/604.1"
)


# ---------------- HELPERS ----------------

def sanitize_filename(title: str) -> str:
    if not title:
        return "snapchat_video"
    safe = re.sub(r"[^a-zA-Z0-9\-_]", "_", title)
    return safe[:80] or "snapchat_video"


def get_snapchat_metadata_sync(url: str) -> Dict[str, Any]:
    """
    Extracts metadata using yt-dlp and formats it to match our Universal Frontend.
    """
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "user_agent": IPHONE_USER_AGENT,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

            # Handle Playlists/Stories (take first entry)
            if "entries" in info:
                entries = list(info["entries"])
                if entries:
                    info = entries[0]

            # Parse Formats
            raw_formats = info.get("formats", [])
            parsed_formats = []

            for f in raw_formats:
                # Filter for usable video formats
                if f.get("vcodec") != "none":

                    # Determine Stream Type
                    has_video = True
                    has_audio = f.get("acodec") != "none"

                    if has_video and has_audio:
                        stream_type = "progressive"
                    elif has_video and not has_audio:
                        stream_type = "video_only"
                    else:
                        stream_type = "unknown"

                    parsed_formats.append({
                        "id": f.get("format_id"),
                        "quality": f"{f.get('height')}p" if f.get("height") else "Best Quality",
                        "ext": "mp4",  # Normalize to mp4
                        "filesize": f.get("filesize") or f.get("filesize_approx") or 0,
                        "hasVideo": has_video,
                        "hasAudio": has_audio,
                        "streamType": stream_type,
                        "url": f.get("url"),
                        # Helper for sorting
                        "height": f.get("height") or 0
                    })

            # Sort: Best Quality First
            parsed_formats.sort(key=lambda x: (-x["height"], -x["filesize"]))

            return {
                "title": info.get("title") or info.get("description") or "Snapchat Story",
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration_string"),
                "uploader": info.get("uploader") or "Snapchat User",
                "formats": parsed_formats
            }

    except Exception as e:
        print(f"Snapchat Analyze Error: {e}")
        raise ValueError("Failed to fetch Snapchat data. Content may be private or expired.")


async def stream_generator(url: str, format_id: str):
    """
    Streams the download via yt-dlp to handle HLS/m3u8 conversion automatically.
    """
    cmd = [
        YT_DLP_BIN,
        url,
        "--no-playlist",
        "--user-agent", IPHONE_USER_AGENT,
        "-o", "-",  # Output to stdout
        "--quiet",
        "--no-warnings",
        "--merge-output-format", "mp4"  # Ensure valid MP4 container
    ]

    # Handle format selection
    if format_id and format_id != "best":
        # Request specific format + best audio
        cmd.extend(["-f", f"{format_id}+bestaudio/best"])
    else:
        cmd.extend(["-f", "bestvideo+bestaudio/best"])

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        while True:
            chunk = await process.stdout.read(64 * 1024)  # 64KB chunks
            if not chunk:
                break
            yield chunk

        await process.wait()

        if process.returncode != 0:
            err = await process.stderr.read()
            print(f"Snapchat Stream Error: {err.decode()}")

    except asyncio.CancelledError:
        try:
            process.terminate()
        except:
            pass
        raise


# ---------------- ENDPOINTS ----------------

@router.get("/analyze")
async def analyze(url: str = Query(..., description="Snapchat URL")):
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    try:
        return await run_in_threadpool(get_snapchat_metadata_sync, url)
    except ValueError as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/download")
async def download(
        url: str = Query(...),
        formatId: Optional[str] = Query(None),
        title: str = Query("snapchat_video"),
        audioFormatId: Optional[str] = Query(None)  # Added for compatibility with frontend
):
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    safe_title = sanitize_filename(title)
    target_format = formatId or "best"

    headers = {
        "Content-Disposition": f'attachment; filename="{safe_title}.mp4"',
        "Content-Type": "video/mp4",
    }

    # Using yt-dlp piping is safer for Snapchat as it handles m3u8/hls streams natively
    return StreamingResponse(
        stream_generator(url, target_format),
        headers=headers,
        media_type="video/mp4"
    )