import asyncio
import inspect
import logging
import os
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from uuid import uuid4

from app.config import Settings

logger = logging.getLogger(__name__)


class E2BWorkspaceError(Exception):
    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


@dataclass
class E2BCommandResult:
    exit_code: int
    stdout: str
    stderr: str


class E2BWorkspaceClient:
    """Thin orchestration wrapper around an E2B Sandbox SDK."""

    _sandbox_class: Any | None = None
    _sandboxes: dict[str, Any] = {}

    def __init__(self, settings: Settings):
        self.settings = settings

    @staticmethod
    def _build_call_kwargs(
        target: Any,
        *,
        template: str | None,
        metadata: dict[str, Any] | None,
        timeout_seconds: float | int | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}

        try:
            signature = inspect.signature(target)
        except Exception:
            signature = None

        if signature is None:
            return kwargs

        parameters = signature.parameters
        has_var_kwargs = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()
        )

        if template and ("template" in parameters or has_var_kwargs):
            kwargs["template"] = template
        if metadata and ("metadata" in parameters or has_var_kwargs):
            kwargs["metadata"] = metadata
        normalized_timeout = E2BWorkspaceClient._normalize_timeout(timeout_seconds)
        if normalized_timeout is not None and ("timeout" in parameters or has_var_kwargs):
            kwargs["timeout"] = normalized_timeout

        return kwargs

    @staticmethod
    def _normalize_timeout(timeout_seconds: float | int | None) -> int | None:
        if timeout_seconds is None:
            return None

        try:
            timeout = int(float(timeout_seconds))
        except (TypeError, ValueError):
            return None

        return timeout if timeout > 0 else None

    @staticmethod
    def _is_sandbox_missing_message(message: str) -> bool:
        text = (message or "").strip().lower()
        return (
            "sandbox was not found" in text
            or "sandbox not found" in text
            or "likely due to sandbox timeout" in text
        )

    @classmethod
    def _evict_cached_sandbox(cls, sandbox_id: str) -> None:
        cls._sandboxes.pop(sandbox_id, None)

    def _normalize_sdk_exception(self, exc: Exception) -> E2BWorkspaceError:
        detail = (str(exc) or exc.__class__.__name__).strip()
        if self._is_sandbox_missing_message(detail):
            return E2BWorkspaceError(
                "Sandbox was not found or expired. Call /repo-flow/workspaces/connect to create or reconnect a live sandbox."
            )
        return E2BWorkspaceError(detail)

    @staticmethod
    def _command_result_from_exception(exc: Exception) -> E2BCommandResult | None:
        exit_code = getattr(exc, "exit_code", None)
        if exit_code is None:
            return None

        stdout = str(getattr(exc, "stdout", "") or "")
        stderr = str(getattr(exc, "stderr", "") or "")
        error = getattr(exc, "error", None)
        if error and not stderr:
            stderr = str(error)

        return E2BCommandResult(
            exit_code=int(exit_code),
            stdout=stdout,
            stderr=stderr,
        )

    @classmethod
    def _resolve_sandbox_class(cls):
        if cls._sandbox_class is not None:
            return cls._sandbox_class

        try:
            from e2b import Sandbox as SandboxClass  # type: ignore

            cls._sandbox_class = SandboxClass
            return cls._sandbox_class
        except Exception:
            pass

        try:
            from e2b_code_interpreter import Sandbox as SandboxClass  # type: ignore

            cls._sandbox_class = SandboxClass
            return cls._sandbox_class
        except Exception as exc:
            raise E2BWorkspaceError(
                "E2B SDK is not installed. Add e2b-code-interpreter to requirements."
            ) from exc

    @staticmethod
    def _extract_sandbox_id(sandbox: Any) -> str:
        sandbox_id = (
            getattr(sandbox, "sandbox_id", None)
            or getattr(sandbox, "id", None)
            or getattr(sandbox, "sandboxId", None)
        )
        if not sandbox_id:
            raise E2BWorkspaceError("Could not determine sandbox ID from E2B object")
        return str(sandbox_id)

    @staticmethod
    def _normalize_command_result(raw_result: Any) -> E2BCommandResult:
        if isinstance(raw_result, str):
            return E2BCommandResult(exit_code=0, stdout=raw_result, stderr="")

        if isinstance(raw_result, tuple) and len(raw_result) >= 2:
            stdout = str(raw_result[0] or "")
            stderr = str(raw_result[1] or "")
            exit_code = int(raw_result[2]) if len(raw_result) > 2 else (0 if not stderr else 1)
            return E2BCommandResult(exit_code=exit_code, stdout=stdout, stderr=stderr)

        if isinstance(raw_result, dict):
            stdout = str(raw_result.get("stdout", "") or "")
            stderr = str(raw_result.get("stderr", "") or "")
            exit_code = raw_result.get("exit_code")
            if exit_code is None:
                exit_code = raw_result.get("returncode")
            if exit_code is None:
                exit_code = 0 if not stderr else 1
            return E2BCommandResult(exit_code=int(exit_code), stdout=stdout, stderr=stderr)

        stdout = str(getattr(raw_result, "stdout", "") or "")
        stderr = str(getattr(raw_result, "stderr", "") or "")
        exit_code = getattr(raw_result, "exit_code", None)
        if exit_code is None:
            exit_code = getattr(raw_result, "returncode", None)
        if exit_code is None:
            exit_code = 0 if not stderr else 1

        return E2BCommandResult(exit_code=int(exit_code), stdout=stdout, stderr=stderr)

    @staticmethod
    def sanitize_relative_path(path: str) -> str:
        normalized = (path or ".").replace("\\", "/").strip()
        if not normalized:
            return "."

        pure = PurePosixPath(normalized)
        if pure.is_absolute():
            raise E2BWorkspaceError("Absolute paths are not allowed")
        if any(part == ".." for part in pure.parts):
            raise E2BWorkspaceError("Path traversal is not allowed")

        cleaned = str(pure)
        return cleaned if cleaned else "."

    def repo_abspath(self, repo_root: str, relative_path: str) -> str:
        relative = self.sanitize_relative_path(relative_path)
        if relative == ".":
            return repo_root.rstrip("/")
        return f"{repo_root.rstrip('/')}/{relative}"

    def knows_sandbox(self, sandbox_id: str) -> bool:
        return sandbox_id in self._sandboxes

    async def attach_sandbox(self, sandbox_id: str) -> Any:
        if not sandbox_id:
            raise E2BWorkspaceError("Missing sandbox_id for reconnect")
        if not self.settings.e2b_api_key:
            raise E2BWorkspaceError("E2B_API_KEY is not configured")

        os.environ["E2B_API_KEY"] = self.settings.e2b_api_key
        timeout = self._normalize_timeout(self.settings.e2b_timeout_seconds)

        sandbox = self._sandboxes.get(sandbox_id)
        if sandbox is not None:
            # Sandbox is already cached — return it directly without
            # making a redundant connect() API call. The cached sandbox
            # holds an active connection.
            return sandbox

        sandbox_class = self._resolve_sandbox_class()
        connect_method = getattr(sandbox_class, "connect", None)
        if not callable(connect_method):
            raise E2BWorkspaceError(
                "E2B SDK does not support connecting to an existing sandbox by ID"
            )

        kwargs: dict[str, Any] = {}
        if timeout is not None:
            kwargs["timeout"] = timeout

        try:
            sandbox = await asyncio.to_thread(connect_method, sandbox_id, **kwargs)
        except TypeError:
            sandbox = await asyncio.to_thread(connect_method, sandbox_id)
        except Exception as exc:
            raise self._normalize_sdk_exception(exc) from exc

        self._sandboxes[sandbox_id] = sandbox
        return sandbox

    async def create_sandbox(self, metadata: dict[str, Any] | None = None) -> str:
        if not self.settings.e2b_api_key:
            raise E2BWorkspaceError("E2B_API_KEY is not configured")

        # The E2B SDK reads API credentials from process environment.
        os.environ["E2B_API_KEY"] = self.settings.e2b_api_key

        sandbox_class = self._resolve_sandbox_class()

        create_method = getattr(sandbox_class, "create", None)
        if callable(create_method):
            kwargs = self._build_call_kwargs(
                create_method,
                template=self.settings.e2b_template,
                metadata=metadata,
                timeout_seconds=self.settings.e2b_timeout_seconds,
            )
            sandbox = await asyncio.to_thread(create_method, **kwargs)
        else:
            kwargs = self._build_call_kwargs(
                sandbox_class,
                template=self.settings.e2b_template,
                metadata=metadata,
                timeout_seconds=self.settings.e2b_timeout_seconds,
            )
            sandbox = await asyncio.to_thread(sandbox_class, **kwargs)

        sandbox_id = self._extract_sandbox_id(sandbox)
        self._sandboxes[sandbox_id] = sandbox

        logger.info("Created E2B sandbox: %s", sandbox_id)
        return sandbox_id

    async def stop_sandbox(self, sandbox_id: str) -> None:
        sandbox = self._sandboxes.get(sandbox_id)

        # Best-effort remote cleanup even if local process has no cached handle.
        if not sandbox:
            try:
                sandbox_class = self._resolve_sandbox_class()
                kill_method = getattr(sandbox_class, "kill", None)
                if callable(kill_method):
                    await asyncio.to_thread(kill_method, sandbox_id)
            except Exception:
                pass
            return

        for method_name in ("kill", "close", "shutdown"):
            method = getattr(sandbox, method_name, None)
            if callable(method):
                await asyncio.to_thread(method)
                break

        self._sandboxes.pop(sandbox_id, None)
        logger.info("Stopped E2B sandbox: %s", sandbox_id)

    async def run_command(
        self,
        sandbox_id: str,
        command: str,
        *,
        cwd: str | None = None,
    ) -> E2BCommandResult:
        def _run(sandbox: Any) -> E2BCommandResult:
            commands_api = getattr(sandbox, "commands", None)
            if not commands_api or not hasattr(commands_api, "run"):
                raise E2BWorkspaceError("Sandbox does not expose commands.run")

            run_method = commands_api.run
            kwargs: dict[str, Any] = {}

            try:
                signature = inspect.signature(run_method)
            except Exception:
                signature = None

            if signature is not None:
                if cwd is not None and "cwd" in signature.parameters:
                    kwargs["cwd"] = cwd
                if "timeout" in signature.parameters:
                    timeout = self._normalize_timeout(self.settings.e2b_timeout_seconds)
                    if timeout is not None:
                        kwargs["timeout"] = timeout

            try:
                raw = run_method(command, **kwargs)
            except TypeError:
                try:
                    raw = run_method(command)
                except Exception as exc:
                    exit_result = self._command_result_from_exception(exc)
                    if exit_result is not None:
                        return exit_result
                    raise self._normalize_sdk_exception(exc) from exc
            except Exception as exc:
                exit_result = self._command_result_from_exception(exc)
                if exit_result is not None:
                    return exit_result
                raise self._normalize_sdk_exception(exc) from exc

            return self._normalize_command_result(raw)

        for attempt in (1, 2):
            sandbox = await self.attach_sandbox(sandbox_id)
            try:
                return await asyncio.to_thread(_run, sandbox)
            except E2BWorkspaceError as exc:
                if attempt == 1 and self._is_sandbox_missing_message(exc.detail):
                    self._evict_cached_sandbox(sandbox_id)
                    continue
                raise

        raise E2BWorkspaceError(
            "Sandbox was not found or expired. Call /repo-flow/workspaces/connect to create or reconnect a live sandbox."
        )

    async def clone_repo(
        self,
        sandbox_id: str,
        *,
        repo_full_name: str,
        github_token: str,
    ) -> str:
        parts = repo_full_name.split("/", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise E2BWorkspaceError("repo_full_name must be in the form owner/repo")

        owner, repo = parts
        repo_root = f"{self.settings.e2b_workspace_root.rstrip('/')}/repos/{owner}/{repo}"
        owner_dir = f"{self.settings.e2b_workspace_root.rstrip('/')}/repos/{owner}"

        authed_url = f"https://x-access-token@github.com/{owner}/{repo}.git"
        public_origin_url = f"https://github.com/{owner}/{repo}.git"

        owner_dir_q = shlex.quote(owner_dir)
        repo_root_q = shlex.quote(repo_root)
        git_dir_q = shlex.quote(f"{repo_root}/.git")
        authed_url_q = shlex.quote(authed_url)
        public_origin_q = shlex.quote(public_origin_url)

        token_marker = f"__OCTO_TOKEN_{uuid4().hex}__"
        while token_marker in github_token:
            token_marker = f"__OCTO_TOKEN_{uuid4().hex}__"

        # Token is written to a 0600 temp file and fed to git via GIT_ASKPASS so
        # it never appears in the clone process argv or /proc listings.
        command = (
            f"set -e\n"
            f"mkdir -p {owner_dir_q}\n"
            f"if [ -d {git_dir_q} ]; then\n"
            f"  echo 'repo_exists'\n"
            f"else\n"
            f"  TOKEN_FILE=$(mktemp)\n"
            f"  ASKPASS_FILE=$(mktemp)\n"
            f"  chmod 600 \"$TOKEN_FILE\" \"$ASKPASS_FILE\"\n"
            f"  trap 'rm -f \"$TOKEN_FILE\" \"$ASKPASS_FILE\"' EXIT\n"
            f"  cat > \"$TOKEN_FILE\" <<'{token_marker}'\n"
            f"{github_token}\n"
            f"{token_marker}\n"
            f"  printf '#!/bin/sh\\ncat \"$GIT_TOKEN_FILE\"\\n' > \"$ASKPASS_FILE\"\n"
            f"  chmod 700 \"$ASKPASS_FILE\"\n"
            f"  GIT_TERMINAL_PROMPT=0 GIT_TOKEN_FILE=\"$TOKEN_FILE\" GIT_ASKPASS=\"$ASKPASS_FILE\" "
            f"git -c credential.helper= clone {authed_url_q} {repo_root_q}\n"
            f"fi\n"
            f"cd {repo_root_q}\n"
            f"git remote set-url origin {public_origin_q}\n"
            f"git config --global --add safe.directory {repo_root_q} >/dev/null 2>&1 || true\n"
        )

        result = await self.run_command(sandbox_id, command)
        if result.exit_code != 0:
            raise E2BWorkspaceError(
                f"Failed to clone repo in sandbox: {result.stderr or result.stdout}"
            )

        return repo_root

    async def list_directory(
        self,
        sandbox_id: str,
        *,
        repo_root: str,
        relative_dir: str = ".",
    ) -> list[dict[str, str]]:
        absolute_dir = self.repo_abspath(repo_root, relative_dir)
        absolute_dir_q = shlex.quote(absolute_dir)

        command = (
            f"if [ -d {absolute_dir_q} ]; then ls -1Ap {absolute_dir_q}; "
            f"else echo 'Directory not found'; exit 2; fi"
        )
        result = await self.run_command(sandbox_id, command)
        if result.exit_code != 0:
            raise E2BWorkspaceError(result.stderr or result.stdout)

        entries: list[dict[str, str]] = []
        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            entry_type = "directory" if line.endswith("/") else "file"
            name = line[:-1] if entry_type == "directory" else line
            entries.append({"name": name, "type": entry_type})

        return entries

    async def read_file(
        self,
        sandbox_id: str,
        *,
        repo_root: str,
        relative_path: str,
    ) -> str:
        absolute_path = self.repo_abspath(repo_root, relative_path)
        absolute_path_q = shlex.quote(absolute_path)

        command = (
            f"if [ -f {absolute_path_q} ]; then cat {absolute_path_q}; "
            f"else echo 'File not found'; exit 2; fi"
        )
        result = await self.run_command(sandbox_id, command)
        if result.exit_code != 0:
            raise E2BWorkspaceError(result.stderr or result.stdout)
        return result.stdout

    async def write_file(
        self,
        sandbox_id: str,
        *,
        repo_root: str,
        relative_path: str,
        content: str,
    ) -> dict[str, Any]:
        absolute_path = self.repo_abspath(repo_root, relative_path)
        parent_dir = str(PurePosixPath(absolute_path).parent)

        marker = f"__OCTO_EOF_{uuid4().hex}__"
        while marker in content:
            marker = f"__OCTO_EOF_{uuid4().hex}__"

        parent_dir_q = shlex.quote(parent_dir)
        absolute_path_q = shlex.quote(absolute_path)

        command = (
            f"mkdir -p {parent_dir_q} && "
            f"cat > {absolute_path_q} <<'{marker}'\n"
            f"{content}\n"
            f"{marker}"
        )

        result = await self.run_command(sandbox_id, command)
        if result.exit_code != 0:
            raise E2BWorkspaceError(result.stderr or result.stdout)

        return {
            "path": relative_path,
            "bytes_written": len(content.encode("utf-8")),
        }

    async def delete_path(
        self,
        sandbox_id: str,
        *,
        repo_root: str,
        relative_path: str,
    ) -> dict[str, Any]:
        relative = self.sanitize_relative_path(relative_path)
        if relative == ".":
            raise E2BWorkspaceError("Refusing to delete repository root")

        absolute_path = f"{repo_root.rstrip('/')}/{relative}"
        absolute_path_q = shlex.quote(absolute_path)

        command = (
            f"if [ -e {absolute_path_q} ]; then rm -rf {absolute_path_q}; "
            f"else echo 'Path not found'; exit 2; fi"
        )
        result = await self.run_command(sandbox_id, command)
        if result.exit_code != 0:
            raise E2BWorkspaceError(result.stderr or result.stdout)

        return {
            "path": relative_path,
            "deleted": True,
        }

    async def commit_and_push(
        self,
        sandbox_id: str,
        *,
        repo_root: str,
        repo_full_name: str,
        github_token: str,
        message: str,
    ) -> dict[str, Any]:
        parts = repo_full_name.split("/", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise E2BWorkspaceError("repo_full_name must be in the form owner/repo")

        owner, repo = parts
        authed_url = f"https://x-access-token@github.com/{owner}/{repo}.git"

        repo_root_q = shlex.quote(repo_root)
        authed_url_q = shlex.quote(authed_url)
        message_q = shlex.quote(message)

        token_marker = f"__OCTO_TOKEN_{uuid4().hex}__"
        while token_marker in github_token:
            token_marker = f"__OCTO_TOKEN_{uuid4().hex}__"

        command = (
            f"set -e\n"
            f"cd {repo_root_q}\n"
            f"git config user.email 'octo@octo.studio'\n"
            f"git config user.name 'Octo Studio'\n"
            f"git add -A\n"
            f"if git diff --cached --quiet; then\n"
            f"  echo '__OCTO_NOTHING_TO_COMMIT__'\n"
            f"  exit 0\n"
            f"fi\n"
            f"git commit -m {message_q}\n"
            f"TOKEN_FILE=$(mktemp)\n"
            f"ASKPASS_FILE=$(mktemp)\n"
            f"chmod 600 \"$TOKEN_FILE\" \"$ASKPASS_FILE\"\n"
            f"trap 'rm -f \"$TOKEN_FILE\" \"$ASKPASS_FILE\"' EXIT\n"
            f"cat > \"$TOKEN_FILE\" <<'{token_marker}'\n"
            f"{github_token}\n"
            f"{token_marker}\n"
            f"printf '#!/bin/sh\\ncat \"$GIT_TOKEN_FILE\"\\n' > \"$ASKPASS_FILE\"\n"
            f"chmod 700 \"$ASKPASS_FILE\"\n"
            f"BRANCH=$(git rev-parse --abbrev-ref HEAD)\n"
            f"GIT_TERMINAL_PROMPT=0 GIT_TOKEN_FILE=\"$TOKEN_FILE\" GIT_ASKPASS=\"$ASKPASS_FILE\" "
            f"git -c credential.helper= push {authed_url_q} HEAD:\"$BRANCH\"\n"
            f"COMMIT_SHA=$(git rev-parse HEAD)\n"
            f"echo \"__OCTO_PUSHED__$COMMIT_SHA:$BRANCH\"\n"
        )

        result = await self.run_command(sandbox_id, command)
        if result.exit_code != 0:
            raise E2BWorkspaceError(
                f"git push failed: {(result.stderr or result.stdout).strip()}"
            )

        stdout = result.stdout or ""
        if "__OCTO_NOTHING_TO_COMMIT__" in stdout:
            return {"status": "nothing_to_commit", "commit_sha": None, "branch": None}

        commit_sha: str | None = None
        branch: str | None = None
        for line in stdout.splitlines():
            if line.startswith("__OCTO_PUSHED__"):
                payload = line[len("__OCTO_PUSHED__"):]
                if ":" in payload:
                    commit_sha, branch = payload.split(":", 1)
                break

        return {"status": "pushed", "commit_sha": commit_sha, "branch": branch}

    async def run_repo_command(
        self,
        sandbox_id: str,
        *,
        repo_root: str,
        command: str,
        relative_cwd: str | None = None,
    ) -> E2BCommandResult:
        cwd = repo_root if not relative_cwd else self.repo_abspath(repo_root, relative_cwd)
        return await self.run_command(sandbox_id, command, cwd=cwd)

    async def get_port_url(self, sandbox_id: str, port: int) -> str:
        """Get the public URL for a port running inside the sandbox."""
        sandbox = await self.attach_sandbox(sandbox_id)
        get_host = getattr(sandbox, "get_host", None)
        if callable(get_host):
            host = await asyncio.to_thread(get_host, port)
            return f"https://{host}"
        raise E2BWorkspaceError("E2B SDK does not support get_host for port forwarding")
