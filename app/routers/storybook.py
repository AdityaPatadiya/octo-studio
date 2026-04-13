import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from app.config import Settings, get_settings
from app.models.storybook import StorybookGenerationRequest, StorybookRequest
from app.services.e2b_git_session import E2BGitSession
from app.services.e2b_workspace import E2BWorkspaceClient
from app.services.openrouter import OpenRouterClient, OpenRouterError
from app.services.repo_workspace_store import get_user_workspace
from app.services.storybook_agent import run_storybook_agent
from app.services.storybook_generator import generate_storybook_files

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Storybook"])


def get_client(settings: Settings = Depends(get_settings)) -> OpenRouterClient:
    return OpenRouterClient(settings)


def sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@router.post(
    "/storybook/generate",
    summary="Generate Storybook files",
    description=(
        "Generates Storybook component/story files from a list of missing components. "
        "This endpoint is used by the Storybook agent apply phase."
    ),
)
async def storybook_generate(
    req: StorybookGenerationRequest,
    settings: Settings = Depends(get_settings),
    client: OpenRouterClient = Depends(get_client),
):
    try:
        generated_files = await generate_storybook_files(
            client=client,
            missing_components=req.missing_components,
            layout_profile=req.layout_profile,
            reference_samples=req.reference_samples,
            model=settings.storybook_generator_model,
        )
        return {
            "generated_files": generated_files,
            "count": len(generated_files),
        }
    except OpenRouterError as exc:
        raise HTTPException(status_code=502, detail=exc.detail) from exc
    except Exception as exc:
        logger.exception("Storybook generation endpoint error")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post(
    "/storybook/agent",
    summary="Storybook generation agent (E2B sandbox)",
    description=(
        "Runs inside the user's E2B workspace. Clones a storybook template "
        "repo, scans existing stories, generates missing ones, and pushes "
        "them to the user's GitHub repo.\n\n"
        "Modes:\n"
        "1) Plan: `wireframe_id` + `user_id`. Scans, generates, emits `approval_required`.\n"
        "2) Approve: `approve_changes=true` + `approval_token` + `user_id`. Applies "
        "changes and pushes to the user's GitHub repo.\n"
        "3) Reject: `reject_changes=true` + `approval_token`. Deletes the plan.\n\n"
        "SSE events: `message`, `approval_required`, `result`, `error`"
    ),
)
async def storybook_agent(
    req: StorybookRequest,
    settings: Settings = Depends(get_settings),
):
    if not req.user_id:
        raise HTTPException(400, "user_id is required. Connect a workspace in the Codespace tab first.")
    if not settings.storybook_template_repo:
        raise HTTPException(500, "STORYBOOK_TEMPLATE_REPO not configured in .env")

    workspace = await get_user_workspace(req.user_id)
    if not workspace:
        raise HTTPException(404, "No workspace found. Connect a workspace first.")
    sandbox_id = str(workspace.get("sandbox_id") or "")
    if not sandbox_id:
        raise HTTPException(409, "Workspace has no sandbox. Reconnect.")

    e2b = E2BWorkspaceClient(settings)
    gh_token = str(workspace.get("github_token", ""))
    user_repo = str(workspace.get("repo_full_name", ""))
    if not user_repo:
        raise HTTPException(409, "Workspace has no repo. Reconnect.")

    e2b_session = E2BGitSession(
        e2b=e2b,
        sandbox_id=sandbox_id,
        template_repo=settings.storybook_template_repo,
        user_repo_full_name=user_repo,
        github_token=gh_token,
        wireframe_id=req.wireframe_id or "apply",
    )

    async def event_stream():
        try:
            async for event in run_storybook_agent(
                e2b_session=e2b_session,
                wireframe_id=req.wireframe_id,
                approve_changes=req.approve_changes,
                reject_changes=req.reject_changes,
                approval_token=req.approval_token,
            ):
                payload = event.data if event.data is not None else {"content": event.content}
                yield sse_event(event.type, payload)
        except Exception as exc:
            logger.exception("Storybook agent error")
            yield sse_event("error", {"detail": str(exc)})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/storybook/preview/{user_id}",
    summary="Run the user's repo and return a preview URL",
    description=(
        "Runs `npm install` if needed, then starts the user's repo (default: "
        "`npm run storybook`) inside their E2B sandbox, waits for the port "
        "to be reachable, and returns the public URL."
    ),
)
async def storybook_preview(
    user_id: str,
    settings: Settings = Depends(get_settings),
):
    workspace = await get_user_workspace(user_id)
    if not workspace:
        raise HTTPException(404, "No workspace found. Connect a workspace first.")
    sandbox_id = str(workspace.get("sandbox_id") or "")
    if not sandbox_id:
        raise HTTPException(409, "Workspace has no sandbox. Reconnect.")

    e2b = E2BWorkspaceClient(settings)
    from app.services.e2b_git_session import E2BGitSession as _E2BGitSession  # local import
    session = _E2BGitSession(
        e2b=e2b,
        sandbox_id=sandbox_id,
        template_repo=settings.storybook_template_repo or "",
        user_repo_full_name=str(workspace.get("repo_full_name", "")),
        github_token=str(workspace.get("github_token", "")),
        wireframe_id="preview",
    )

    try:
        url = await session.run_user_repo()
        return {"url": url, "port": 6006}
    except Exception as exc:
        logger.exception("Failed to start user app")
        raise HTTPException(500, f"Failed to start app: {exc}") from exc
