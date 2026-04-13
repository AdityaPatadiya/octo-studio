import logging
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


class GitHubError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class GitHubClient:
    """Lightweight async GitHub REST client for repo-centric operations."""

    def __init__(self, settings: Settings, token: str):
        if not token:
            raise GitHubError(401, "GitHub token is required")

        self._base_url = settings.github_api_base.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "octo-studio",
        }
        self._timeout = settings.request_timeout

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.request(
                method=method,
                url=url,
                headers=self._headers,
                params=params,
                json=payload,
            )

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise GitHubError(response.status_code, detail)

        return response

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except Exception:
            payload = None

        if isinstance(payload, dict):
            message = str(payload.get("message") or "GitHub API error")
            errors = payload.get("errors")
            if errors:
                return f"{message}: {errors}"
            return message

        return response.text[:400] or "GitHub API error"

    async def validate_token(self) -> dict[str, Any]:
        """Validate token and return basic capability checks."""
        user_resp = await self._request("GET", "/user")
        user_payload = user_resp.json()

        scopes_header = user_resp.headers.get("X-OAuth-Scopes", "")
        scopes = [scope.strip() for scope in scopes_header.split(",") if scope.strip()]

        # Verify repo read by actually attempting a minimal list query.
        can_read_repos = True
        try:
            await self._request("GET", "/user/repos", params={"per_page": 1, "page": 1})
        except GitHubError:
            can_read_repos = False

        # Write access is reliably detectable only for classic PAT scopes.
        if scopes:
            can_write_repos = "repo" in scopes or "public_repo" in scopes
            scope_check = "verified"
        else:
            can_write_repos = False
            scope_check = "unknown"

        return {
            "login": user_payload.get("login", ""),
            "id": user_payload.get("id"),
            "name": user_payload.get("name"),
            "scopes": scopes,
            "scope_check": scope_check,
            "can_read_repos": can_read_repos,
            "can_write_repos": can_write_repos,
            "note": (
                "GitHub fine-grained tokens may not expose scope headers. "
                "If scope_check is unknown, write capability is confirmed during repo creation."
            ),
        }

    async def list_repos(
        self,
        *,
        page: int = 1,
        per_page: int = 50,
        affiliation: str = "owner,collaborator,organization_member",
    ) -> dict[str, Any]:
        response = await self._request(
            "GET",
            "/user/repos",
            params={
                "page": page,
                "per_page": per_page,
                "sort": "updated",
                "direction": "desc",
                "affiliation": affiliation,
            },
        )
        repos = response.json()

        normalized = []
        for repo in repos:
            normalized.append(
                {
                    "id": repo.get("id"),
                    "name": repo.get("name"),
                    "full_name": repo.get("full_name"),
                    "private": repo.get("private", False),
                    "default_branch": repo.get("default_branch", "main"),
                    "html_url": repo.get("html_url"),
                    "clone_url": repo.get("clone_url"),
                    "permissions": repo.get("permissions", {}),
                    "updated_at": repo.get("updated_at"),
                }
            )

        return {
            "page": page,
            "per_page": per_page,
            "count": len(normalized),
            "repos": normalized,
        }

    async def create_repo(
        self,
        *,
        name: str,
        description: str | None,
        private: bool,
        auto_init: bool,
    ) -> dict[str, Any]:
        response = await self._request(
            "POST",
            "/user/repos",
            payload={
                "name": name,
                "description": description or "",
                "private": private,
                "auto_init": auto_init,
            },
        )

        repo = response.json()
        logger.info("Created repository: %s", repo.get("full_name", name))

        return {
            "id": repo.get("id"),
            "name": repo.get("name"),
            "full_name": repo.get("full_name"),
            "private": repo.get("private", False),
            "default_branch": repo.get("default_branch", "main"),
            "html_url": repo.get("html_url"),
            "clone_url": repo.get("clone_url"),
        }
