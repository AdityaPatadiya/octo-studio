import logging
from datetime import datetime, timezone
from uuid import uuid4

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.database import get_db

logger = logging.getLogger(__name__)

WIREFRAMES = "wireframes"
HISTORY = "history"


async def save_wireframe(
    prompt: str,
    html_code: str,
    component_tree: list[dict],
    model_used: str,
) -> str:
    """Save a new wireframe and return its ID."""
    db: AsyncIOMotorDatabase = get_db()
    wireframe_id = uuid4().hex

    doc = {
        "_id": wireframe_id,
        "prompt": prompt,
        "html_code": html_code,
        "component_tree": component_tree,
        "model_used": model_used,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    await db[WIREFRAMES].insert_one(doc)

    # Save initial generation as first history entry
    await _save_history_entry(
        db, wireframe_id,
        action="generate",
        prompt=prompt,
        html_code=html_code,
        component_tree=component_tree,
    )

    logger.info("Wireframe saved: %s", wireframe_id)
    return wireframe_id


async def save_refinement(
    wireframe_id: str,
    instruction: str,
    html_code: str,
    component_tree: list[dict],
) -> None:
    """Update a wireframe with a refinement and append to history."""
    db: AsyncIOMotorDatabase = get_db()

    await db[WIREFRAMES].update_one(
        {"_id": wireframe_id},
        {
            "$set": {
                "html_code": html_code,
                "component_tree": component_tree,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )

    await _save_history_entry(
        db, wireframe_id,
        action="refine",
        prompt=instruction,
        html_code=html_code,
        component_tree=component_tree,
    )

    logger.info("Refinement saved for wireframe: %s", wireframe_id)


async def get_wireframe(wireframe_id: str) -> dict | None:
    """Fetch a wireframe by ID."""
    db: AsyncIOMotorDatabase = get_db()
    return await db[WIREFRAMES].find_one({"_id": wireframe_id})


async def get_wireframe_history(wireframe_id: str) -> list[dict]:
    """Fetch all history entries for a wireframe, ordered by timestamp."""
    db: AsyncIOMotorDatabase = get_db()
    cursor = db[HISTORY].find(
        {"wireframe_id": wireframe_id}
    ).sort("created_at", 1)
    return await cursor.to_list(length=None)


async def list_wireframes(skip: int = 0, limit: int = 20) -> list[dict]:
    """List wireframes ordered by most recently updated."""
    db: AsyncIOMotorDatabase = get_db()
    cursor = db[WIREFRAMES].find(
        {},
        {"html_code": 0, "component_tree": 0},  # exclude large fields
    ).sort("updated_at", -1).skip(skip).limit(limit)
    return await cursor.to_list(length=limit)


async def _save_history_entry(
    db: AsyncIOMotorDatabase,
    wireframe_id: str,
    action: str,
    prompt: str,
    html_code: str,
    component_tree: list[dict],
) -> None:
    """Append a history entry for a wireframe."""
    entry = {
        "wireframe_id": wireframe_id,
        "action": action,
        "prompt": prompt,
        "html_code": html_code,
        "component_tree": component_tree,
        "created_at": datetime.now(timezone.utc),
    }
    await db[HISTORY].insert_one(entry)
