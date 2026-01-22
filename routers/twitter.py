import asyncio
import os
import re
import shutil
from typing import Optional, Dict, Any

import httpx
import yt_dlp
from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import StreamingResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

router = APIRouter()

# ---------------- CONFIG ----------------

COOKIES_PATH = os.path.join(os.getcwd(), "cookies.txt")
YT_DLP_BIN = shutil.which("yt-dlp") or "yt-dlp"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


# ---------------- HELPERS ----------------

def sanitize_filename(title: str) -> str:
    if not title:
        return "twitter_video"
    # Remove emojis and special chars, keep only text/numbers
    safe = re.sub(r"[^a-z0-9]", "_", title, flags=re.IGNORECASE)
    return safe[:80] or "twitter_video"


def get_twitter_metadata_sync(url: str) -> Dict[str, Any]:
    if not os.path.exists(COOKIES_PATH):
        print("⚠️ Warning: cookies.txt not found. Twitter downloads may fail.")

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "cookiefile": COOKIES_PATH,
        "user_agent": USER_AGENT,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

            raw_formats = info.get("formats", [])
            parsed_formats = []

            for f in raw_formats:
                if f.get("ext") == "mp4" and f.get("vcodec") != "none":
                    height = f.get("height") or 0
                    parsed_formats.append({
                        "id": f.get("format_id"),
                        "quality": f"{height}p" if height else "Original",
                        "resolution": f"{f.get('width')}x{height}",
                        "ext": f.get("ext"),
                        "hasAudio": f.get("acodec") != "none",
                        "filesize": f.get("filesize") or f.get("filesize_approx") or 0,
                        "height": height
                    })

            parsed_formats.sort(key=lambda x: x["height"], reverse=True)

            unique_formats = []
            seen = set()
            for f in parsed_formats:
                if f["resolution"] not in seen:
                    seen.add(f["resolution"])
                    unique_formats.append(f)

            is_gif = len(unique_formats) > 0 and not unique_formats[0]["hasAudio"]

            return {
                "id": info.get("id"),
                "title": info.get("description") or info.get("title") or "Twitter Video",
                "thumbnail": info.get("thumbnail"),
                "author": info.get("uploader"),
                "is_gif": is_gif,
                "formats": unique_formats
            }
    except Exception as e:
        print(f"Metadata Error: {e}")
        raise ValueError("Unable to fetch tweet info. Ensure cookies.txt is valid.")


async def stream_generator(url: str, format_id: str):
    # If format_id is None or 'best', yt-dlp uses 'bestvideo+bestaudio' automatically
    cmd = [
        YT_DLP_BIN,
        url,
        "--cookies", COOKIES_PATH,
        "--user-agent", USER_AGENT,
        "-o", "-",
        "--quiet",
        "--no-warnings",
        "--merge-output-format", "mp4"  # Ensure we always send back MP4
    ]

    # Only add -f if a specific format is requested
    if format_id and format_id != "best":
        cmd.extend(["-f", format_id])

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        while True:
            chunk = await process.stdout.read(64 * 1024)
            if not chunk:
                break
            yield chunk

        await process.wait()

        if process.returncode != 0:
            err = await process.stderr.read()
            print(f"Stream Error: {err.decode()}")

    except asyncio.CancelledError:
        try:
            process.terminate()
        except:
            pass
        raise


# ---------------- ENDPOINTS ----------------

@router.get("/analyze")
async def analyze(url: str = Query(...)):
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")
    try:
        return await run_in_threadpool(get_twitter_metadata_sync, url)
    except ValueError as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.get("/download")
async def download(
        url: str = Query(...),
        formatId: str = Query(None),  # Made optional
        title: str = Query("twitter_video")
):
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    safe_title = sanitize_filename(title)

    # If no format provided, default to "best"
    target_format = formatId or "best"

    headers = {
        "Content-Disposition": f'attachment; filename="{safe_title}.mp4"',
        "Content-Type": "video/mp4",
    }

    return StreamingResponse(
        stream_generator(url, target_format),
        headers=headers,
        media_type="video/mp4"
    )


# --- ADDED THIS ENDPOINT ---
@router.get("/download_best")
async def download_best(
        url: str = Query(...),
        title: str = Query("twitter_video")
):
    """
    Shortcut endpoint for downloading the best quality immediately.
    """
    return await download(url=url, title=title, formatId="best")


@router.get("/thumbnail")
async def thumbnail_proxy(url: str = Query(...)):
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers={"User-Agent": USER_AGENT})
            if resp.status_code >= 400:
                return Response(status_code=302, headers={"Location": url})
            return StreamingResponse(
                resp.aiter_bytes(),
                media_type=resp.headers.get("content-type", "image/jpeg")
            )
    except:
        return Response(status_code=302, headers={"Location": url})