from __future__ import annotations

import asyncio
import re
import subprocess
import unicodedata
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx
import yt_dlp
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

router = APIRouter()

# --- CONFIG ---
HTTP_TIMEOUT = httpx.Timeout(connect=20.0, read=7200.0, write=7200.0, pool=20.0)
CHUNK_SIZE = 1024 * 64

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

# --- HELPERS ---

def sanitize_filename(name: str) -> str:
    """
    Forces the filename to be standard English (ASCII) characters only.
    This fixes the 'latin-1' crash completely.
    """
    if not name:
        return "youtube_video"

    # 1. Turn "Björk" into "Bjork", and "你好" into "" (empty)
    # This strips all accents and non-latin characters
    try:
        name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    except Exception:
        return "youtube_video"
    
    # 2. Remove anything that isn't a-z, 0-9, dash, or underscore
    safe = re.sub(r"[^\w\-.]+", "_", name).strip("_")
    
    # 3. If the result is empty (e.g. the title was fully Bengali), return a default
    return safe[:100] or "youtube_video"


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


def get_yt_metadata_sync(url: str) -> Dict[str, Any]:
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
    width = f.get("width") or 0
    fps = f.get("fps") or 0
    filesize = f.get("filesize") or f.get("filesize_approx") or 0

    if v:
        quality = f"{height}p" if height else "video"
        if fps:
            quality += f"{int(fps)}"
    else:
        quality = "audio"

    if v and a:
        stream_type = "progressive"
        type_label = "video_audio"
    elif v and not a:
        stream_type = "video_only"
        type_label = "video_only"
    elif (not v) and a:
        stream_type = "audio_only"
        type_label = "audio_only"
    else:
        stream_type = "unknown"
        type_label = "unknown"

    return {
        "id": str(f.get("format_id")),
        "ext": (f.get("ext") or "").lower(),
        "quality": quality,
        "width": width,
        "height": height,
        "fps": fps,
        "filesize": filesize,
        "hasVideo": v,
        "hasAudio": a,
        "streamType": stream_type,
        "type": type_label,
    }


def sort_formats(cleaned: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def bucket(x: Dict[str, Any]) -> int:
        st = x.get("streamType")
        if st == "progressive": return 0
        if st == "video_only": return 1
        if st == "audio_only": return 2
        return 3

    return sorted(
        cleaned,
        key=lambda x: (
            bucket(x),
            -(x.get("height") or 0),
            -(x.get("fps") or 0),
            -(x.get("filesize") or 0),
        ),
    )


def pick_best_progressive(cleaned_sorted: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    prog = [x for x in cleaned_sorted if x["streamType"] == "progressive" and x["hasVideo"] and x["hasAudio"]]
    if not prog: return None
    return sorted(prog, key=lambda x: (-(x.get("height") or 0), -(x.get("filesize") or 0)))[0]


def pick_best_video_mp4(raw_formats: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    vids = [
        f for f in raw_formats
        if is_downloadable(f) and has_video(f) and not has_audio(f) and (f.get("ext") or "").lower() == "mp4"
    ]
    if not vids: return None
    return sorted(vids, key=lambda f: (-(f.get("height") or 0), -(f.get("filesize") or f.get("filesize_approx") or 0)))[0]


def pick_best_audio_m4a(raw_formats: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    auds = [
        f for f in raw_formats
        if is_downloadable(f) and not has_video(f) and has_audio(f) and (f.get("ext") or "").lower() in ("m4a", "mp4")
    ]
    if not auds: return None
    return sorted(auds, key=lambda f: (-(f.get("abr") or 0), -(f.get("tbr") or 0)))[0]


def find_raw_format(raw_formats: List[Dict[str, Any]], fmt_id: str) -> Optional[Dict[str, Any]]:
    fmt_id = str(fmt_id)
    return next((f for f in raw_formats if str(f.get("format_id")) == fmt_id), None)


async def proxy_stream(download_url: str, request: Request):
    headers: Dict[str, str] = {}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        async with client.stream("GET", download_url, headers=headers) as r:
            async for chunk in r.aiter_bytes(chunk_size=CHUNK_SIZE):
                yield chunk


async def ffmpeg_mux_to_mp4(video_url: str, audio_url: str):
    headers = "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel", "error",
        "-headers", headers, "-i", video_url,
        "-headers", headers, "-i", audio_url,
        "-c", "copy",
        "-f", "mp4",
        "-movflags", "frag_keyframe+empty_moov", 
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=None
    )

    if proc.stdout is None:
        raise RuntimeError("ffmpeg stdout not available")

    try:
        while True:
            chunk = await proc.stdout.read(CHUNK_SIZE)
            if not chunk:
                break
            yield chunk
    except Exception:
        proc.kill()
        raise
    finally:
        if proc.returncode is None:
            try:
                proc.terminate()
                await proc.wait()
            except ProcessLookupError:
                pass


# --- ROUTES ---

@router.get("/analyze")
async def analyze(url: str = Query(...)):
    try:
        metadata = await run_in_threadpool(get_yt_metadata_sync, url)
        raw_formats = metadata.get("formats", []) or []
        
        cleaned = [clean_format(f) for f in raw_formats if is_downloadable(f)]
        cleaned_sorted = sort_formats(cleaned)

        best_prog = pick_best_progressive(cleaned_sorted)
        best_video_mp4 = pick_best_video_mp4(raw_formats)
        best_audio_m4a = pick_best_audio_m4a(raw_formats)

        max_height = max((x.get("height") or 0 for x in cleaned_sorted), default=0)

        return {
            "title": metadata.get("title"),
            "thumbnail": metadata.get("thumbnail"),
            "duration": metadata.get("duration_string"),
            "maxResolution": f"{max_height}p" if max_height else None,
            "recommended": {
                "bestProgressive": best_prog,
                "bestMux": {
                    "videoFormatId": str(best_video_mp4.get("format_id")) if best_video_mp4 else None,
                    "audioFormatId": str(best_audio_m4a.get("format_id")) if best_audio_m4a else None,
                    "needsFfmpeg": True,
                },
            },
            "formats": cleaned_sorted,
        }
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": True, "message": str(e)})


@router.get("/download")
async def download(
    request: Request,
    url: str = Query(...),
    formatId: str = Query(...),
    title: str = Query("youtube_video"),
    audioFormatId: Optional[str] = Query(None),
):
    try:
        metadata = await run_in_threadpool(get_yt_metadata_sync, url)
        raw_formats = metadata.get("formats", []) or []

        target = find_raw_format(raw_formats, formatId)
        if not target:
            raise HTTPException(status_code=404, detail="Format not found")

        # --- FIX: Sanitize Filename ---
        # 1. Clean the filename to be purely ASCII (No Bengali, No Emojis)
        safe_name = sanitize_filename(title)
        filename = f"{safe_name}.mp4"
        
        # 2. Encode it for the header (standard requirement)
        encoded_filename = quote(filename)
        
        # 3. Use the safe header string
        content_disposition = f"attachment; filename*=utf-8''{encoded_filename}"

        if has_video(target) and has_audio(target):
            return StreamingResponse(
                proxy_stream(target["url"], request),
                media_type="video/mp4",
                headers={"Content-Disposition": content_disposition},
            )

        if has_video(target) and not has_audio(target):
            if not ffmpeg_installed():
                raise HTTPException(status_code=500, detail="ffmpeg not installed")

            audio = find_raw_format(raw_formats, audioFormatId) if audioFormatId else pick_best_audio_m4a(raw_formats)
            if not audio:
                raise HTTPException(status_code=422, detail="Audio stream not found")

            stream = ffmpeg_mux_to_mp4(target["url"], audio["url"])
            return StreamingResponse(
                stream,
                media_type="video/mp4",
                headers={"Content-Disposition": content_disposition},
            )

        raise HTTPException(status_code=422, detail="Unsupported format")

    except Exception as e:
        print(f"Download Error: {e}")
        raise HTTPException(status_code=500, detail="Download failed due to server error.")