from pydantic import BaseModel, Field


class GitHubTokenRequest(BaseModel):
    github_token: str = Field(
        ...,
        min_length=10,
        description="GitHub token with read/write repository access",
    )


class ListReposRequest(GitHubTokenRequest):
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=50, ge=1, le=100)


class CreateRepoRequest(GitHubTokenRequest):
    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    private: bool = Field(default=True)
    auto_init: bool = Field(default=True)


class ConnectWorkspaceRequest(GitHubTokenRequest):
    user_id: str = Field(..., min_length=1, max_length=100)
    repo_full_name: str = Field(
        ...,
        pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$",
        description="Repository in owner/repo format",
    )


class RepoPathRequest(BaseModel):
    path: str = Field(default=".", description="Path relative to the repository root")


class WriteFileRequest(BaseModel):
    path: str = Field(..., description="Path relative to the repository root")
    content: str = Field(default="", description="Full file content to write")


class SyncWorkspaceRequest(BaseModel):
    message: str | None = Field(
        default=None,
        description="Git commit message describing the batch of changes. Defaults to 'Sync workspace'.",
    )


class RunCommandRequest(BaseModel):
    command: str = Field(..., min_length=1, description="Command to execute in the repo")
    cwd: str | None = Field(
        default=None,
        description="Optional subdirectory path relative to repository root",
    )


class CodespaceChatMessage(BaseModel):
    role: str = Field(..., description="'user' or 'assistant'")
    content: str = Field(..., description="Message content")


class CodespaceChatRequest(BaseModel):
    message: str = Field(..., min_length=1, description="User chat message")
    history: list[CodespaceChatMessage] = Field(
        default_factory=list,
        description="Prior chat turns for multi-turn context",
    )
