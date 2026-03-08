from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional
from bson import ObjectId
from app.core.db import get_db


class WebsitesRepo:
    @staticmethod
    async def ensure_indexes():
        db = get_db()
        await db.websites.create_index([("user_id", 1), ("created_at", -1)])
        await db.websites.create_index([("user_id", 1), ("url", 1)])
        await db.website_pages.create_index([("user_id", 1), ("website_id", 1), ("page_index", 1)])
        await db.website_chunks.create_index([("user_id", 1), ("website_id", 1)])

    @staticmethod
    async def create_website(
        user_id: str,
        conversation_id: str | None,
        url: str,
        max_pages: int,
        title: str | None = None,
        status: str = "ready",
    ) -> dict:
        db = get_db()
        doc = {
            "_id": str(ObjectId()),
            "user_id": user_id,
            "conversation_id": conversation_id,
            "url": url,
            "title": title or url,
            "max_pages": max_pages,
            "status": status,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }
        await db.websites.insert_one(doc)
        return doc

    @staticmethod
    async def update_website(website_id: str, user_id: str, updates: dict) -> Optional[dict]:
        db = get_db()
        updates = dict(updates)
        updates["updated_at"] = datetime.now(timezone.utc)
        await db.websites.update_one({"_id": website_id, "user_id": user_id}, {"$set": updates})
        return await db.websites.find_one({"_id": website_id, "user_id": user_id})

    @staticmethod
    async def get_website(user_id: str, website_id: str) -> Optional[dict]:
        db = get_db()
        return await db.websites.find_one({"_id": website_id, "user_id": user_id})

    @staticmethod
    async def list_websites(user_id: str, conversation_id: str | None = None, limit: int = 50) -> List[dict]:
        db = get_db()
        q = {"user_id": user_id}
        if conversation_id:
            q["conversation_id"] = conversation_id
        cursor = db.websites.find(q).sort("created_at", -1).limit(limit)
        return [doc async for doc in cursor]

    @staticmethod
    async def replace_pages(user_id: str, website_id: str, pages: list[dict]) -> int:
        db = get_db()
        await db.website_pages.delete_many({"user_id": user_id, "website_id": website_id})
        if not pages:
            return 0
        await db.website_pages.insert_many(pages)
        return len(pages)

    @staticmethod
    async def replace_chunks(user_id: str, website_id: str, chunks: list[dict]) -> int:
        db = get_db()
        await db.website_chunks.delete_many({"user_id": user_id, "website_id": website_id})
        if not chunks:
            return 0
        await db.website_chunks.insert_many(chunks)
        return len(chunks)

    @staticmethod
    async def get_pages(user_id: str, website_id: str, limit: int = 500) -> List[dict]:
        db = get_db()
        cursor = db.website_pages.find({"user_id": user_id, "website_id": website_id}).sort("page_index", 1).limit(limit)
        return [doc async for doc in cursor]

    @staticmethod
    async def get_chunks(user_id: str, website_id: str, limit: int = 5000) -> List[dict]:
        db = get_db()
        cursor = db.website_chunks.find({"user_id": user_id, "website_id": website_id}).limit(limit)
        return [doc async for doc in cursor]
