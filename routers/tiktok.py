from __future__ import annotations

import asyncio
import json
import re
import subprocess
from typing import Any, Dict, List, Optional

import httpx
from curl_cffi.requests import AsyncSession
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

router = APIRouter()

# --- HELPERS (Unified with other platforms) ---

CHUNK_SIZE = 1024 * 256


def sanitize_filename(name: str) -> str:
    safe = re.sub(r"[^\w\-.]+", "_", name, flags=re.UNICODE).strip("_")
    safe = safe[:100] or "tiktok_video"
    return safe.strip("._")


def ffmpeg_installed() -> bool:
    try:
        subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True
    except Exception:
        return False


async def ffmpeg_mux_to_mp4(video_url: str, audio_url: str, cookies: dict = None):
    # Pass cookies to ffmpeg via headers if needed, but usually signed URLs work directly.
    # For safety, we rely on the signed URL being accessible.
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


# --- TIKTOK SCRAPER ---

async def get_tiktok_data(url: str):
    if "?" in url:
        url = url.split("?")[0]

    async with AsyncSession(impersonate="chrome110") as session:
        headers = {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36',
            'Referer': 'https://www.tiktok.com/'
        }

        try:
            response = await session.get(url, headers=headers)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Connection failed: {str(e)}")

        if "login" in str(response.url):
            raise HTTPException(status_code=403, detail="TikTok redirected to login.")

        cookies = session.cookies.get_dict()
        page_content = response.text
        data = None

        # Extraction Strategy: __UNIVERSAL_DATA_FOR_REHYDRATION__
        hydration_match = re.search(
            r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">([^<]+)</script>', page_content)
        if hydration_match:
            try:
                json_data = json.loads(hydration_match.group(1))
                default_scope = json_data.get("__DEFAULT_SCOPE__", {})
                video_detail = default_scope.get("webapp.video-detail", {})
                if "itemInfo" in video_detail:
                    data = video_detail["itemInfo"]["itemStruct"]
            except:
                pass

        # Fallback Strategy: SIGI_STATE
        if not data:
            sigi_match = re.search(r'<script id="SIGI_STATE" type="application/json">([^<]+)</script>', page_content)
            if sigi_match:
                try:
                    sigi_json = json.loads(sigi_match.group(1))
                    if "ItemModule" in sigi_json:
                        # Grab the first item
                        video_id = list(sigi_json["ItemModule"].keys())[0]
                        data = sigi_json["ItemModule"][video_id]
                except:
                    pass

        if not data:
            raise HTTPException(status_code=404, detail="Could not extract video data.")

        return {"metadata": data, "cookies": cookies}


# --- ROUTES ---

@router.get("/analyze")
async def analyze_tiktok(url: str = Query(...)):
    if not url or "tiktok.com" not in url:
        raise HTTPException(status_code=400, detail="Invalid URL")

    try:
        result = await get_tiktok_data(url)
        data = result["metadata"]

        video_info = data.get("video", {})
        bitrate_info = video_info.get("bitrateInfo", [])

        # 1. Parse Formats
        formats = []

        # Add the main default format
        main_url = video_info.get("playAddr") or video_info.get("downloadAddr")
        if main_url:
            formats.append({
                "id": "default",
                "quality": f"{video_info.get('height', 0)}p (Default)",
                "ext": "mp4",
                "filesize": 0,  # TikTok doesn't always give size
                "hasVideo": True,
                "hasAudio": True,  # Default playAddr usually has audio
                "url": main_url
            })

        # Add additional bitrates if available
        for idx, br in enumerate(bitrate_info):
            gear_name = br.get("GearName", f"quality_{idx}")
            play_addr = br.get("PlayAddr", {}).get("UrlList", [None])[0]
            height = br.get("PlayAddr", {}).get("Height", 0)
            data_size = br.get("PlayAddr", {}).get("DataSize", 0)

            if play_addr:
                formats.append({
                    "id": str(idx),  # Use index or gear name as ID
                    "quality": f"{height}p ({gear_name})",
                    "ext": "mp4",
                    "filesize": data_size,
                    "hasVideo": True,
                    "hasAudio": True,  # Assume these have audio unless proven otherwise
                    "url": play_addr
                })

        # Remove duplicates based on URL
        unique_formats = []
        seen_urls = set()
        for f in formats:
            if f["url"] not in seen_urls:
                seen_urls.add(f["url"])
                unique_formats.append(f)

        # Sort by quality
        unique_formats.sort(key=lambda x: int(str(x["quality"]).split('p')[0]) if 'p' in str(x["quality"]) else 0,
                            reverse=True)

        return {
            "title": data.get("desc", "TikTok Video")[:100],
            "thumbnail": video_info.get("cover") or video_info.get("originCover"),
            "duration": video_info.get("duration", 0),
            "author": data.get("author", {}).get("uniqueId"),
            "stats": {
                "views": data.get("stats", {}).get("playCount"),
                "likes": data.get("stats", {}).get("diggCount"),
            },
            "formats": unique_formats
        }

    except Exception as e:
        print(f"[TikTok] Analyze Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/download")
async def download_tiktok(
        url: str = Query(...),
        formatId: str = Query(...),
        title: str = Query("tiktok_video"),
        audioFormatId: Optional[str] = Query(None)  # Accepted for compatibility
):
    try:
        # 1. Re-scrape to get fresh cookies/signed URLs
        result = await get_tiktok_data(url)
        data = result["metadata"]
        cookies = result["cookies"]

        video_info = data.get("video", {})
        bitrate_info = video_info.get("bitrateInfo", [])

        target_url = None

        # 2. Find the URL matching the requested Format ID
        if formatId == "default":
            target_url = video_info.get("playAddr") or video_info.get("downloadAddr")
        elif formatId.isdigit() and int(formatId) < len(bitrate_info):
            # Extract from bitrate info using the index
            idx = int(formatId)
            target_url = bitrate_info[idx].get("PlayAddr", {}).get("UrlList", [None])[0]

        # Fallback: if specific format fails, use default
        if not target_url:
            target_url = video_info.get("playAddr")

        if not target_url:
            raise HTTPException(status_code=404, detail="Video URL not found")

        # Decode URL if it's unicode escaped
        try:
            target_url = target_url.encode('utf-8').decode('unicode_escape')
        except:
            pass

        filename = f"{sanitize_filename(title)}.mp4"

        # 3. Stream Setup
        # Note: TikTok streams usually contain Audio.
        # But if we theoretically found a video-only stream, we'd merge here.
        # Since TikTok scraping doesn't easily expose separate Audio-Only URLs,
        # we assume the PlayAddr is complete.

        # However, if you explicitly want to FORCE merge (e.g. if the user provided an audioFormatId),
        # we would do it here. For standard TikTok, direct stream is 99% correct.

        async def iterfile():
            headers = {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36",
                "Referer": "https://www.tiktok.com/",
                "Range": "bytes=0-"
            }
            async with httpx.AsyncClient(follow_redirects=True, verify=False, timeout=30.0, cookies=cookies) as client:
                async with client.stream("GET", target_url, headers=headers) as r:
                    r.raise_for_status()
                    async for chunk in r.aiter_bytes():
                        yield chunk

        return StreamingResponse(
            iterfile(),
            media_type="video/mp4",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    except Exception as e:
        print(f"[TikTok] Download Error: {e}")
        raise HTTPException(status_code=500, detail=f"Download failed: {str(e)}")