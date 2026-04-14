import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from app.config import Settings, get_settings
from app.models.repo_workspace import (
    CodespaceChatRequest,
    ConnectWorkspaceRequest,
    CreateRepoRequest,
    GitHubTokenRequest,
    ListReposRequest,
    RepoPathRequest,
    RunCommandRequest,
    SyncWorkspaceRequest,
    WriteFileRequest,
)
from app.services.codespace_chat import process_codespace_chat
from app.services.e2b_workspace import E2BWorkspaceClient, E2BWorkspaceError
from app.services.github_repos import GitHubClient, GitHubError
from app.services.openrouter import OpenRouterClient, OpenRouterError
from app.services.repo_services_runner import run_all_services
from app.services.repo_workspace_store import (
    delete_user_workspace,
    get_user_workspace,
    upsert_user_workspace,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["GitHub + E2B"])


def _workspace_response(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": doc.get("_id"),
        "sandbox_id": doc.get("sandbox_id"),
        "repo_full_name": doc.get("repo_full_name"),
        "repo_root": doc.get("repo_root"),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


async def _require_workspace(user_id: str) -> dict[str, Any]:
    workspace = await get_user_workspace(user_id)
    if not workspace:
        raise HTTPException(
            status_code=404,
            detail="Workspace not found. Connect a workspace first.",
        )
    return workspace


async def _require_live_sandbox(client: E2BWorkspaceClient, workspace: dict[str, Any]) -> str:
    sandbox_id = str(workspace.get("sandbox_id") or "")
    if not sandbox_id:
        raise HTTPException(status_code=404, detail="Workspace has no sandbox_id")

    try:
        await client.attach_sandbox(sandbox_id)
    except E2BWorkspaceError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc

    return sandbox_id


def _workspace_error_status(exc: E2BWorkspaceError) -> int:
    detail = (exc.detail or "").lower()
    if (
        "directory not found" in detail
        or "file not found" in detail
        or "path not found" in detail
    ):
        return 404
    if "sandbox" in detail and (
        "not found" in detail
        or "expired" in detail
        or "reconnect" in detail
    ):
        return 409
    return 400


def _raise_workspace_http_error(exc: E2BWorkspaceError, *, endpoint: str) -> None:
    status = _workspace_error_status(exc)
    logger.warning("%s failed: status=%s detail=%s", endpoint, status, exc.detail)
    raise HTTPException(status_code=status, detail=exc.detail) from exc


async def _auto_sync_to_github(
    e2b: E2BWorkspaceClient,
    sandbox_id: str,
    workspace: dict[str, Any],
    *,
    message: str,
) -> dict[str, Any]:
    """Best-effort commit + push to GitHub. Never raises — failures are reported in the response."""
    token = str(workspace.get("github_token") or "")
    repo_full_name = str(workspace.get("repo_full_name") or "")
    repo_root = str(workspace.get("repo_root") or "")

    if not token or not repo_full_name or not repo_root:
        return {
            "status": "skipped",
            "reason": "Workspace is missing github_token, repo_full_name, or repo_root. Reconnect the workspace.",
        }

    try:
        result = await e2b.commit_and_push(
            sandbox_id,
            repo_root=repo_root,
            repo_full_name=repo_full_name,
            github_token=token,
            message=message,
        )
    except E2BWorkspaceError as exc:
        logger.warning("Auto-sync to GitHub failed: %s", exc.detail)
        return {
            "status": "failed",
            "error": exc.detail,
            "retry_endpoint": "/repo-flow/workspaces/{user_id}/git/sync",
        }

    return result


@router.post(
    "/repo-flow/github/token/validate",
    summary="Validate GitHub token access",
    description="Validate a GitHub token and return its user info, scopes, and read/write capability.",
)
async def validate_github_token(
    req: GitHubTokenRequest,
    settings: Settings = Depends(get_settings),
):
    try:
        client = GitHubClient(settings, req.github_token)
        token_info = await client.validate_token()
        return {
            "token_valid": True,
            "token_info": token_info,
        }
    except GitHubError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post(
    "/repo-flow/github/repos/list",
    summary="List repositories available to token",
    description="List repositories accessible to the provided GitHub token.",
)
async def list_github_repos(
    req: ListReposRequest,
    settings: Settings = Depends(get_settings),
):
    try:
        client = GitHubClient(settings, req.github_token)
        token_info = await client.validate_token()
        if not token_info.get("can_read_repos"):
            raise HTTPException(
                status_code=403,
                detail="GitHub token does not have repository read access",
            )

        repos = await client.list_repos(page=req.page, per_page=req.per_page)
        return {
            "token_info": token_info,
            "repos": repos,
        }
    except GitHubError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post(
    "/repo-flow/github/repos/create",
    summary="Create a GitHub repository",
    description="Create a new GitHub repository using the provided token.",
)
async def create_github_repo(
    req: CreateRepoRequest,
    settings: Settings = Depends(get_settings),
):
    try:
        client = GitHubClient(settings, req.github_token)
        repo = await client.create_repo(
            name=req.name,
            description=req.description,
            private=req.private,
            auto_init=req.auto_init,
        )

        return {
            "repo": repo,
        }
    except GitHubError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post(
    "/repo-flow/workspaces/connect",
    summary="Create or reconnect per-user isolated E2B workspace",
    description="Create (or reuse) a per-user E2B sandbox and clone the specified GitHub repo into it.",
)
async def connect_workspace(
    req: ConnectWorkspaceRequest,
    settings: Settings = Depends(get_settings),
):
    try:
        e2b = E2BWorkspaceClient(settings)
        existing = await get_user_workspace(req.user_id)

        if existing:
            existing_id = str(existing.get("sandbox_id") or "")
            existing_repo = str(existing.get("repo_full_name") or "")

            if existing_id and existing_repo == req.repo_full_name:
                try:
                    await e2b.attach_sandbox(existing_id)
                    # Ensure repo is present and repo_root is refreshed even on reused sandboxes.
                    repo_root = await e2b.clone_repo(
                        existing_id,
                        repo_full_name=req.repo_full_name,
                        github_token=req.github_token,
                    )
                    workspace = await upsert_user_workspace(
                        user_id=req.user_id,
                        sandbox_id=existing_id,
                        repo_full_name=req.repo_full_name,
                        repo_root=repo_root,
                        github_token=req.github_token,
                    )
                    return {
                        "reused": True,
                        "workspace": _workspace_response(workspace),
                    }
                except E2BWorkspaceError:
                    # Existing sandbox is stale/expired. Continue to create a fresh one.
                    pass

            if existing_id:
                try:
                    await e2b.stop_sandbox(existing_id)
                except E2BWorkspaceError:
                    pass

        # Fresh-sandbox path: validate the token up front so we fail fast before
        # spending time creating an E2B sandbox with a bad token.
        github = GitHubClient(settings, req.github_token)
        token_info = await github.validate_token()
        if not token_info.get("can_read_repos"):
            raise HTTPException(
                status_code=403,
                detail="GitHub token does not have repository read access",
            )

        sandbox_id = await e2b.create_sandbox(
            metadata={
                "user_id": req.user_id,
                "repo_full_name": req.repo_full_name,
            }
        )

        repo_root = await e2b.clone_repo(
            sandbox_id,
            repo_full_name=req.repo_full_name,
            github_token=req.github_token,
        )

        workspace = await upsert_user_workspace(
            user_id=req.user_id,
            sandbox_id=sandbox_id,
            repo_full_name=req.repo_full_name,
            repo_root=repo_root,
            github_token=req.github_token,
        )

        return {
            "reused": False,
            "workspace": _workspace_response(workspace),
        }

    except GitHubError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except E2BWorkspaceError as exc:
        raise HTTPException(status_code=500, detail=exc.detail) from exc


@router.get(
    "/repo-flow/workspaces/{user_id}",
    summary="Get active workspace for a user",
)
async def get_workspace(user_id: str):
    workspace = await _require_workspace(user_id)
    return _workspace_response(workspace)


@router.delete(
    "/repo-flow/workspaces/{user_id}",
    summary="Stop and remove active workspace for a user",
)
async def stop_workspace(
    user_id: str,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)

    sandbox_id = str(workspace.get("sandbox_id") or "")
    if sandbox_id:
        await e2b.stop_sandbox(sandbox_id)

    await delete_user_workspace(user_id)
    return {"user_id": user_id, "stopped": True}


@router.post(
    "/repo-flow/workspaces/{user_id}/files/list",
    summary="List files/directories under repo path",
)
async def list_workspace_files(
    user_id: str,
    req: RepoPathRequest,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)

    try:
        entries = await e2b.list_directory(
            sandbox_id,
            repo_root=str(workspace.get("repo_root") or ""),
            relative_dir=req.path,
        )
        return {
            "path": req.path,
            "entries": entries,
            "count": len(entries),
        }
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="repo-flow workspace op")


@router.post(
    "/repo-flow/workspaces/{user_id}/files/read",
    summary="Read a file from repository workspace",
)
async def read_workspace_file(
    user_id: str,
    req: RepoPathRequest,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)

    try:
        content = await e2b.read_file(
            sandbox_id,
            repo_root=str(workspace.get("repo_root") or ""),
            relative_path=req.path,
        )
        return {
            "path": req.path,
            "content": content,
        }
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="repo-flow workspace op")


@router.post(
    "/repo-flow/workspaces/{user_id}/files/write",
    summary="Create or modify a file in repository workspace",
)
async def write_workspace_file(
    user_id: str,
    req: WriteFileRequest,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)

    try:
        result = await e2b.write_file(
            sandbox_id,
            repo_root=str(workspace.get("repo_root") or ""),
            relative_path=req.path,
            content=req.content,
        )
        return result
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="repo-flow workspace op")


@router.delete(
    "/repo-flow/workspaces/{user_id}/files",
    summary="Delete a file or directory in repository workspace",
)
async def delete_workspace_path(
    user_id: str,
    req: RepoPathRequest,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)

    try:
        result = await e2b.delete_path(
            sandbox_id,
            repo_root=str(workspace.get("repo_root") or ""),
            relative_path=req.path,
        )
        return result
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="repo-flow workspace op")


@router.post(
    "/repo-flow/workspaces/{user_id}/git/sync",
    summary="Commit + push all pending sandbox changes to GitHub",
    description="Stage all pending changes, commit them, and push to the current branch on GitHub.",
)
async def sync_workspace_to_github(
    user_id: str,
    req: SyncWorkspaceRequest,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)

    sync = await _auto_sync_to_github(
        e2b,
        sandbox_id,
        workspace,
        message=req.message or "Sync workspace",
    )

    if sync.get("status") == "failed":
        raise HTTPException(status_code=502, detail=sync)

    return {"user_id": user_id, "sync": sync}


@router.post(
    "/repo-flow/workspaces/{user_id}/commands/run",
    summary="Run a command in repository workspace",
    description="Run a shell command inside the user's repository workspace.",
)
async def run_workspace_command(
    user_id: str,
    req: RunCommandRequest,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)

    try:
        result = await e2b.run_repo_command(
            sandbox_id,
            repo_root=str(workspace.get("repo_root") or ""),
            command=req.command,
            relative_cwd=req.cwd,
        )
        return {
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="repo-flow workspace op")


@router.post(
    "/repo-flow/workspaces/{user_id}/services/run-all",
    summary="Run all monorepo services (frontend + backend + storybook)",
    description=(
        "Installs dependencies, runs db:push, and starts the user's cloned "
        "monorepo services inside their E2B sandbox. Returns the public URLs "
        "for the frontend (5173), backend (4000), and storybook (6006)."
    ),
)
async def run_workspace_services(
    user_id: str,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)
    repo_root = str(workspace.get("repo_root") or "")
    if not repo_root:
        raise HTTPException(409, "Workspace has no repo_root. Reconnect.")

    try:
        result = await run_all_services(e2b, sandbox_id, repo_root)
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="run-all services")
    except Exception as exc:
        logger.exception("run-all services failed")
        raise HTTPException(500, f"Failed to start services: {exc}") from exc

    return result.to_dict()


@router.post(
    "/repo-flow/workspaces/{user_id}/chat",
    summary="Chat-driven component + story editing",
    description=(
        "Sends the user's chat message to the LLM with the current component "
        "and story files as context. The model returns a set of file edits "
        "which are written back to the sandbox. Vite/Storybook HMR picks up "
        "the changes and the running preview updates automatically."
    ),
)
async def codespace_chat(
    user_id: str,
    req: CodespaceChatRequest,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)
    repo_root = str(workspace.get("repo_root") or "")
    if not repo_root:
        raise HTTPException(409, "Workspace has no repo_root. Reconnect.")

    openrouter = OpenRouterClient(settings)
    try:
        result = await process_codespace_chat(
            e2b=e2b,
            sandbox_id=sandbox_id,
            repo_root=repo_root,
            openrouter=openrouter,
            model=settings.default_model,
            user_message=req.message,
            history=[m.model_dump() for m in req.history],
        )
    except OpenRouterError as exc:
        raise HTTPException(status_code=502, detail=exc.detail) from exc
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="codespace chat")

    return result.to_dict()


@router.get(
    "/repo-flow/workspaces/{user_id}/ports/{port}",
    summary="Get public URL for a port in the sandbox",
    description="Returns a public URL to access a port running inside the E2B sandbox.",
)
async def get_port_url(
    user_id: str,
    port: int,
    settings: Settings = Depends(get_settings),
):
    workspace = await _require_workspace(user_id)
    e2b = E2BWorkspaceClient(settings)
    sandbox_id = await _require_live_sandbox(e2b, workspace)

    try:
        url = await e2b.get_port_url(sandbox_id, port)
        return {"port": port, "url": url}
    except E2BWorkspaceError as exc:
        _raise_workspace_http_error(exc, endpoint="repo-flow workspace op")
