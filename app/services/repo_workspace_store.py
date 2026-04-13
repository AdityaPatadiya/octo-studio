import logging
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.database import get_db

logger = logging.getLogger(__name__)

REPO_WORKSPACES = "repo_workspaces"


async def get_user_workspace(user_id: str) -> dict | None:
    db: AsyncIOMotorDatabase = get_db()
    return await db[REPO_WORKSPACES].find_one({"_id": user_id})


async def upsert_user_workspace(
    *,
    user_id: str,
    sandbox_id: str,
    repo_full_name: str,
    repo_root: str,
    github_token: str,
) -> dict:
    db: AsyncIOMotorDatabase = get_db()
    now = datetime.now(timezone.utc)

    await db[REPO_WORKSPACES].update_one(
        {"_id": user_id},
        {
            "$set": {
                "sandbox_id": sandbox_id,
                "repo_full_name": repo_full_name,
                "repo_root": repo_root,
                "github_token": github_token,
                "updated_at": now,
            },
            "$setOnInsert": {
                "created_at": now,
            },
        },
        upsert=True,
    )

    doc = await db[REPO_WORKSPACES].find_one({"_id": user_id})
    logger.info("Updated repo workspace for user %s (repo=%s)", user_id, repo_full_name)
    return doc or {}


async def delete_user_workspace(user_id: str) -> None:
    db: AsyncIOMotorDatabase = get_db()
    await db[REPO_WORKSPACES].delete_one({"_id": user_id})
