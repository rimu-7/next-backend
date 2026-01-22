from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
import yt_dlp
import re
import httpx
import asyncio

router = APIRouter()


def get_fb_metadata_sync(url: str):
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'dump_single_json': True,
        'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        return ydl.extract_info(url, download=False)


@router.get("/analyze")
async def analyze_facebook(url: str):
    if not url:
        raise HTTPException(status_code=400, detail="URL required")

    try:
        loop = asyncio.get_event_loop()
        metadata = await loop.run_in_executor(None, get_fb_metadata_sync, url)

        formats = []
        if 'formats' in metadata:
            valid_formats = [
                f for f in metadata['formats']
                if f.get('vcodec') != 'none' and f.get('acodec') != 'none'
            ]

            for f in valid_formats:
                formats.append({
                    "id": f.get('format_id'),
                    "quality": f.get('format_note') or f"{f.get('height')}p",
                    "ext": "mp4",
                    "size": f.get('filesize') or f.get('filesize_approx') or 0
                })

            formats.sort(key=lambda x: x['size'], reverse=True)

        return {
            "title": metadata.get('title') or "Facebook Video",
            "thumbnail": metadata.get('thumbnail'),
            "duration": metadata.get('duration_string'),
            "formats": formats
        }
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to analyze Facebook link.")


@router.get("/download")
async def download_facebook(url: str, formatId: str, title: str = "fb_video"):
    safe_title = re.sub(r'[^a-zA-Z0-9]', '_', title)[:100]
    filename = f"{safe_title}.mp4"

    try:
        loop = asyncio.get_event_loop()
        metadata = await loop.run_in_executor(None, get_fb_metadata_sync, url)

        target_format = next((f for f in metadata['formats'] if f['format_id'] == formatId), None)
        if not target_format:
            target_format = metadata['formats'][-1]

        download_url = target_format['url']

        async def stream_generator():
            async with httpx.AsyncClient() as client:
                async with client.stream("GET", download_url) as r:
                    async for chunk in r.aiter_bytes():
                        yield chunk

        return StreamingResponse(
            stream_generator(),
            media_type="video/mp4",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Download failed")