from fastapi import APIRouter, HTTPException

from app.services.wireframe_store import get_wireframe, get_wireframe_history, list_wireframes

router = APIRouter()


@router.get(
    "/wireframes",
    summary="List saved wireframes",
    tags=["Wireframe"],
)
async def list_all(skip: int = 0, limit: int = 20):
    return await list_wireframes(skip=skip, limit=limit)


@router.get(
    "/wireframes/{wireframe_id}",
    summary="Get a wireframe by ID",
    tags=["Wireframe"],
)
async def get_one(wireframe_id: str):
    doc = await get_wireframe(wireframe_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Wireframe not found")
    return doc


@router.get(
    "/wireframes/{wireframe_id}/history",
    summary="Get refinement history for a wireframe",
    tags=["Wireframe"],
)
async def get_history(wireframe_id: str):
    doc = await get_wireframe(wireframe_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Wireframe not found")
    return await get_wireframe_history(wireframe_id)
