from __future__ import annotations

import html
import re
import urllib.parse
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from curl_cffi.requests import AsyncSession
import httpx

router = APIRouter()

# --- CONSTANTS ---
USER_AGENT = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36'


# --- HELPER: Clean URL ---
def clean_url(url_str: str) -> str:
    if not url_str: return None
    try:
        url_str = url_str.encode('utf-8').decode('unicode_escape')
    except:
        pass
    url_str = url_str.replace(r"\/", "/")
    url_str = html.unescape(url_str)
    if not url_str.startswith("http"): return None
    return url_str

def sanitize_filename(name: str) -> str:
    safe = re.sub(r"[^\w\-.]+", "_", name, flags=re.UNICODE).strip("_")
    safe = safe[:100] or "threads_video"
    return safe.strip("._")


# --- HELPER: Scrape Metadata ---
async def scrape_threads(url: str):
    # Smart Fix
    if "threads.com" in url:
        url = url.replace("threads.com", "threads.net")
    if "?" in url:
        url = url.split("?")[0]

    # Browser Impersonation
    async with AsyncSession(impersonate="chrome110") as session:
        headers = {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'User-Agent': USER_AGENT,
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-Dest': 'document',
        }

        try:
            response = await session.get(url, headers=headers)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Connection failed: {str(e)}")

        if response.status_code != 200:
            raise HTTPException(status_code=400, detail=f"Failed to fetch page. Status: {response.status_code}")

        page_content = response.text

        video_url = None
        thumbnail = None
        title = "Threads Video"

        # Strategy 1: Brute Force Regex (Most Robust for Threads)
        # Finds all "url":"https://...mp4" patterns
        json_video_candidates = re.findall(r'"url"\s*:\s*"([^"]+)"', page_content)

        # Filter and clean
        mp4_urls = [clean_url(u) for u in json_video_candidates if ".mp4" in u]
        mp4_urls = [u for u in mp4_urls if u]  # Remove Nones

        if mp4_urls:
            # Pick the longest URL (heuristic: longest usually = highest resolution/params)
            video_url = max(mp4_urls, key=len)

        # Strategy 2: OpenGraph (Fallback)
        if not video_url:
            og_video = re.search(r'<meta property="og:video" content="([^"]+)"', page_content)
            if og_video:
                video_url = clean_url(og_video.group(1))

        # Extract Meta
        og_image = re.search(r'<meta property="og:image" content="([^"]+)"', page_content)
        if og_image: thumbnail = clean_url(og_image.group(1))

        og_title = re.search(r'<meta property="og:description" content="([^"]+)"', page_content)
        if og_title: title = html.unescape(og_title.group(1))

        if not video_url:
            raise HTTPException(status_code=404, detail="No video found. Post might be an image or private.")

        return {
            "title": title[:100],
            "thumbnail": thumbnail,
            "uploader": "Threads User", # Threads doesn't make author easy to regex reliably
            "duration": None, # Threads HTML doesn't explicitly state duration
            "formats": [
                {
                    "id": "hd",
                    "quality": "HD (Auto)",
                    "ext": "mp4",
                    "filesize": 0,
                    "hasVideo": True,
                    "hasAudio": True, # Threads MP4s are usually progressive (A+V)
                    "streamType": "progressive",
                    "url": video_url
                }
            ]
        }


# --- ROUTES ---

@router.get("/analyze")
async def analyze_threads(url: str = Query(...)):
    if not url: raise HTTPException(status_code=400, detail="URL required")
    if "threads" not in url: raise HTTPException(status_code=400, detail="Invalid URL")

    try:
        return await scrape_threads(url)
    except Exception as e:
        print(f"[Threads] Analyze Error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/download")
async def download_threads(
    url: str = Query(...),
    title: str = Query("threads_video"),
    formatId: str = Query("hd"), # Accepted but ignored as we have 1 format
    audioFormatId: str = Query(None) # Accepted for compatibility
):
    try:
        # 1. Scrape fresh URL
        data = await scrape_threads(url)
        video_url = data["formats"][0]["url"]

        filename = f"{sanitize_filename(title)}.mp4"

        # 2. Stream using httpx with MATCHING HEADERS
        async def iterfile():
            # CRITICAL: Headers must match what the scraper used or what a browser sends
            headers = {
                "User-Agent": USER_AGENT,
                "Referer": "https://www.threads.net/",
            }

            async with httpx.AsyncClient(follow_redirects=True, verify=False, timeout=30.0) as client:
                async with client.stream("GET", video_url, headers=headers) as r:
                    r.raise_for_status()
                    async for chunk in r.aiter_bytes():
                        yield chunk

        return StreamingResponse(
            iterfile(),
            media_type="video/mp4",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    except Exception as e:
        print(f"[Threads] Download Failed: {e}")
        raise HTTPException(status_code=500, detail=f"Download failed: {str(e)}")