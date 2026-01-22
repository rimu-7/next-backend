import os
import datetime
from pathlib import Path

from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

# Load .env for LOCAL only (Railway uses real env vars)
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

MONGO_URL = os.getenv("MONGO_URL")
DB_NAME = os.getenv("DB_NAME", "downloader_db")

if not MONGO_URL:
    raise RuntimeError(
        "MongoDB env not set. Please set MONGO_URL (and DB_NAME) in Railway Variables or .env"
    )

client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]

history_collection = db["analysis_history"]
users_collection = db["users"]


# --- HISTORY LOGS ---
async def log_to_mongo(platform: str, url: str, meta: dict | None = None):
    try:
        doc = {
            "platform": platform,
            "url": url,
            "timestamp": datetime.datetime.utcnow(),
        }
        if meta:
            doc["meta"] = meta
        await history_collection.insert_one(doc)
    except Exception as e:
        print(f"Mongo Log Error: {e}")


async def fetch_analysis_history(limit: int = 100):
    logs = []
    cursor = history_collection.find({}).sort("timestamp", -1).limit(limit)
    async for document in cursor:
        document["_id"] = str(document["_id"])
        logs.append(document)
    return logs


# --- USER MANAGEMENT ---
async def create_user(username: str, hashed_password: str):
    user = {"username": username, "password": hashed_password}
    await users_collection.insert_one(user)


async def get_user(username: str):
    return await users_collection.find_one({"username": username})
