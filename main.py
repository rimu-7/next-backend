import os
import asyncio
import uvicorn

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from starlette.middleware.base import BaseHTTPMiddleware

from database import log_to_mongo
from routers import snapchat, threads, youtube, instagram, tiktok, facebook, twitter, pinterest


# ----------------------------
# App + Rate Limiter
# ----------------------------
limiter = Limiter(key_func=get_remote_address)
app = FastAPI()

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
# Set a default limit for all routes (e.g., 20 requests per minute per IP)
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["20/minute"]
)



# ----------------------------
# Security Headers Middleware
# ----------------------------
class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # optional (not security, but ok)
        response.headers["X-Powered-By"] = "FastAPI"
        return response


app.add_middleware(SecurityMiddleware)

# ----------------------------
# CORS
# IMPORTANT: do NOT use "*" with allow_credentials=True
# ----------------------------
def parse_cors_origins() -> list[str]:
    raw = os.getenv("CORS_ORIGINS", "")
    return [o.strip() for o in raw.split(",") if o.strip()]


origins = parse_cors_origins()

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex="https://6a376809bca2.ngrok-free.app/facebook",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----------------------------
# Analytics Middleware (Logs to Mongo)
# Logs only successful /api/{platform}/analyze?url=...
# ----------------------------
@app.middleware("http")
async def log_analysis_middleware(request: Request, call_next):
    response = await call_next(request)

    try:
        path = request.url.path

        # Only log successful analyze requests like:
        # /api/youtube/analyze?url=...
        if response.status_code == 200 and path.startswith("/api/") and path.endswith("/analyze"):
            target_url = request.query_params.get("url")
            if target_url:
                parts = path.strip("/").split("/")  # ["api", "{platform}", "analyze"]
                if len(parts) == 3:
                    platform_name = parts[1]

                    # fire-and-forget logging
                    asyncio.create_task(
                        log_to_mongo(
                            platform_name,
                            target_url,
                            meta={
                                "ip": request.client.host if request.client else None,
                                "ua": request.headers.get("user-agent"),
                            },
                        )
                    )

    except Exception as e:
        print(f"Analytics Middleware Error: {e}")

    return response


# ----------------------------
# Health Check (Railway)
# ----------------------------
@app.get("/")
async def root():
    return {"ok": True, "message": "API is alive"}

@app.get("/api/ping")
async def ping():
    return {"ok": True}



# ----------------------------
# Routers
# ----------------------------
app.include_router(facebook.router, prefix="/api/facebook", tags=["Facebook"])
app.include_router(instagram.router, prefix="/api/instagram", tags=["Instagram"])
app.include_router(youtube.router, prefix="/api/youtube", tags=["Youtube"])
app.include_router(pinterest.router, prefix="/api/pinterest", tags=["Pinterest"])
app.include_router(twitter.router, prefix="/api/twitter", tags=["Twitter"])
app.include_router(tiktok.router, prefix="/api/tiktok", tags=["TikTok"])
app.include_router(snapchat.router, prefix="/api/snapchat", tags=["Snapchat"])
app.include_router(threads.router, prefix="/api/threads", tags=["Threads"])


# ----------------------------
# Global Exception Handler
# ----------------------------
@app.exception_handler(Exception)
async def internal_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"error": True, "message": str(exc)},
    )


# ----------------------------
# Local Run / Railway Run
# Railway injects PORT automatically
# ----------------------------
if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
