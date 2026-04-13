"""E2B-backed git session for Storybook generation.

Clones two git repos directly into the E2B sandbox filesystem (no Docker):

1. Template repo — contains the storybook framework and existing stories
2. User repo — target for the final commit/push

All file operations (read/write/list/find) run directly on the E2B VM
filesystem via E2BWorkspaceClient.run_command. Aider is invoked when
SEARCH/REPLACE patches need to be applied to existing files.
"""

import logging
import shlex
from pathlib import PurePosixPath

from app.services.e2b_workspace import E2BWorkspaceClient, E2BWorkspaceError

logger = logging.getLogger(__name__)

TEMPLATE_DIR = "/home/user/workspace/template"
USER_DIR = "/home/user/workspace/user"
AIDER_PATCH_PATH = "/tmp/aider_apply_patch.txt"


class E2BGitSession:
    """Git-based storybook session running directly in an E2B sandbox."""

    def __init__(
        self,
        e2b: E2BWorkspaceClient,
        sandbox_id: str,
        template_repo: str,
        user_repo_full_name: str,
        github_token: str,
        wireframe_id: str = "",
    ):
        self.e2b = e2b
        self.sandbox_id = sandbox_id
        self.template_repo = template_repo  # e.g. "owner/name"
        self.user_repo_full_name = user_repo_full_name
        self.github_token = github_token
        self.wireframe_id = wireframe_id
        self.template_dir = TEMPLATE_DIR
        self.user_dir = USER_DIR
        # Placeholder ID used for plan reference
        self.container_name = f"gitsession-{wireframe_id[:12]}"
        self.container_id = self.container_name

    async def _run(self, cmd: str) -> tuple[str, int]:
        """Run a shell command in the E2B VM."""
        result = await self.e2b.run_command(self.sandbox_id, cmd)
        output = (result.stdout + result.stderr).strip()
        return output, result.exit_code

    async def start(self) -> str:
        """Clone template and user repos into the sandbox."""
        # Clone template repo (public, no token needed if public; use token anyway)
        await self._clone_repo(self.template_repo, self.template_dir)
        # Clone user repo with token auth
        await self._clone_repo(self.user_repo_full_name, self.user_dir)
        logger.info(
            "E2BGitSession ready: template=%s user=%s in sandbox %s",
            self.template_repo, self.user_repo_full_name, self.sandbox_id,
        )
        return self.container_name

    async def _clone_repo(self, repo_full_name: str, target_dir: str):
        """Clone a repo into a specific directory using token auth."""
        parts = repo_full_name.split("/", 1)
        if len(parts) != 2:
            raise E2BWorkspaceError(f"Invalid repo_full_name: {repo_full_name}")
        owner, repo = parts

        target_q = shlex.quote(target_dir)
        git_dir_q = shlex.quote(f"{target_dir}/.git")
        authed_url = f"https://x-access-token@github.com/{owner}/{repo}.git"
        public_url = f"https://github.com/{owner}/{repo}.git"
        authed_q = shlex.quote(authed_url)
        public_q = shlex.quote(public_url)

        from uuid import uuid4
        marker = f"__OCTO_TOK_{uuid4().hex}__"

        script = (
            f"set -e\n"
            f"mkdir -p $(dirname {target_q})\n"
            f"if [ -d {git_dir_q} ]; then\n"
            f"  cd {target_q} && git fetch --depth=1 origin && git reset --hard origin/HEAD 2>/dev/null || true\n"
            f"else\n"
            f"  TOKEN_FILE=$(mktemp)\n"
            f"  ASKPASS_FILE=$(mktemp)\n"
            f"  chmod 600 \"$TOKEN_FILE\" \"$ASKPASS_FILE\"\n"
            f"  trap 'rm -f \"$TOKEN_FILE\" \"$ASKPASS_FILE\"' EXIT\n"
            f"  cat > \"$TOKEN_FILE\" <<'{marker}'\n"
            f"{self.github_token}\n"
            f"{marker}\n"
            f"  printf '#!/bin/sh\\ncat \"$GIT_TOKEN_FILE\"\\n' > \"$ASKPASS_FILE\"\n"
            f"  chmod 700 \"$ASKPASS_FILE\"\n"
            f"  GIT_TERMINAL_PROMPT=0 GIT_TOKEN_FILE=\"$TOKEN_FILE\" GIT_ASKPASS=\"$ASKPASS_FILE\" "
            f"git -c credential.helper= clone --depth=1 {authed_q} {target_q}\n"
            f"  cd {target_q}\n"
            f"  git remote set-url origin {public_q}\n"
            f"  git config --global --add safe.directory {target_q} >/dev/null 2>&1 || true\n"
            f"fi\n"
        )
        output, rc = await self._run(script)
        if rc != 0:
            raise E2BWorkspaceError(f"Failed to clone {repo_full_name}: {output}")

    def _template_path(self, rel_or_abs: str) -> str:
        """Convert a relative path to an absolute path inside the template repo."""
        p = (rel_or_abs or "").replace("\\", "/")
        if p.startswith("/workspace/"):
            p = p[len("/workspace/"):]
        elif p.startswith("/home/user/workspace/template/"):
            return p
        elif p.startswith("/"):
            return p
        return f"{self.template_dir}/{p.lstrip('/')}"

    async def exec(self, command: str, workdir: str = "/workspace") -> tuple[str, int]:
        """Run a shell command inside the template repo directory.

        Any occurrence of '/workspace' in the command is rewritten to the
        template dir so existing find/grep commands keep working. The
        template dir is then stripped from the output so paths look like
        '/workspace/...' to upstream code.
        """
        actual_cwd = self.template_dir if workdir == "/workspace" else workdir
        rewritten_cmd = command.replace("/workspace/", f"{self.template_dir}/")
        rewritten_cmd = rewritten_cmd.replace(
            "/workspace ", f"{self.template_dir} "
        )
        if rewritten_cmd.endswith("/workspace"):
            rewritten_cmd = rewritten_cmd[:-len("/workspace")] + self.template_dir
        cmd = f"cd {shlex.quote(actual_cwd)} && {rewritten_cmd}"
        output, rc = await self._run(cmd)
        # Strip the template dir prefix from the output so callers see
        # paths starting with '/workspace/...'
        if self.template_dir in output:
            output = output.replace(self.template_dir, "/workspace")
        return output, rc

    async def get_file(self, path: str) -> tuple[str, bool]:
        """Read a file from the template repo."""
        actual = self._template_path(path)
        output, rc = await self._run(f"cat {shlex.quote(actual)} 2>/dev/null")
        if rc != 0:
            return "", False
        return output, True

    async def put_file(self, path: str, content: str) -> bool:
        """Write a file into the template repo."""
        actual = self._template_path(path)
        parent = str(PurePosixPath(actual).parent)
        await self._run(f"mkdir -p {shlex.quote(parent)}")

        # Use a heredoc with a unique marker
        from uuid import uuid4
        marker = f"__OCTO_EOF_{uuid4().hex}__"
        while marker in content:
            marker = f"__OCTO_EOF_{uuid4().hex}__"

        script = (
            f"cat > {shlex.quote(actual)} <<'{marker}'\n"
            f"{content}\n"
            f"{marker}\n"
        )
        output, rc = await self._run(script)
        if rc != 0:
            logger.warning("Failed to write file %s: %s", actual, output)
            return False
        return True

    async def list_files(self, pattern: str, subdir: str = ".") -> list[str]:
        """List files matching a pattern inside the template repo."""
        search_dir = f"{self.template_dir}/{subdir}" if subdir != "." else self.template_dir
        output, _ = await self._run(
            f"find {shlex.quote(search_dir)} -not -path '*/node_modules/*' "
            f"-name {shlex.quote(pattern)} 2>/dev/null | sort"
        )
        return [line.strip() for line in output.splitlines() if line.strip()]

    async def copy_to_user_repo(self, relative_path: str) -> bool:
        """Copy a file (or directory) from template repo → user repo, preserving its path."""
        src = f"{self.template_dir}/{relative_path}"
        dst = f"{self.user_dir}/{relative_path}"
        dst_parent = str(PurePosixPath(dst).parent)
        _, rc = await self._run(
            f"mkdir -p {shlex.quote(dst_parent)} && cp -r {shlex.quote(src)} {shlex.quote(dst)}"
        )
        return rc == 0

    async def put_file_in_user_repo(self, relative_path: str, content: str) -> bool:
        """Write a file directly into the user's repo."""
        actual = f"{self.user_dir}/{relative_path.lstrip('/')}"
        parent = str(PurePosixPath(actual).parent)
        await self._run(f"mkdir -p {shlex.quote(parent)}")

        from uuid import uuid4
        marker = f"__OCTO_EOF_{uuid4().hex}__"
        while marker in content:
            marker = f"__OCTO_EOF_{uuid4().hex}__"

        script = (
            f"cat > {shlex.quote(actual)} <<'{marker}'\n"
            f"{content}\n"
            f"{marker}\n"
        )
        output, rc = await self._run(script)
        if rc != 0:
            logger.warning("Failed to write file to user repo %s: %s", actual, output)
            return False
        return True

    async def copy_template_files_to_user_repo(self, relative_paths: list[str]) -> int:
        """Copy multiple files from template repo → user repo in one batched shell command.

        Skips files under .github/workflows/ to avoid GitHub token scope issues.
        Returns the number of files successfully copied.
        """
        if not relative_paths:
            return 0

        # Filter out workflow files (would require 'workflow' scope on the token)
        safe_paths = [
            p for p in relative_paths
            if not p.lstrip("/").startswith(".github/workflows/")
            and ".github/workflows/" not in p
        ]
        if not safe_paths:
            return 0

        # Build a single shell script that copies all files. Paths come
        # in with various prefixes; normalize them to be relative to the
        # template repo root.
        cmds = []
        for rel in safe_paths:
            rel_clean = rel.lstrip("/")
            # Strip any known absolute-ish prefixes
            prefixes_to_strip = [
                self.template_dir.lstrip("/") + "/",   # home/user/workspace/template/
                "home/user/workspace/template/",
                "workspace/",                           # from exec() rewriter
            ]
            for pfx in prefixes_to_strip:
                if rel_clean.startswith(pfx):
                    rel_clean = rel_clean[len(pfx):]
                    break
            src = f"{self.template_dir}/{rel_clean}"
            dst = f"{self.user_dir}/{rel_clean}"
            dst_parent = str(PurePosixPath(dst).parent)
            cmds.append(
                f"mkdir -p {shlex.quote(dst_parent)} && "
                f"cp -r {shlex.quote(src)} {shlex.quote(dst)} 2>/dev/null && echo OK || echo FAIL"
            )
        full_script = " ; ".join(cmds)
        output, _ = await self._run(full_script)
        return output.count("OK")

    async def user_repo_has_scaffold(self) -> bool:
        """Check if the user's repo already has storybook scaffold (package.json with storybook)."""
        output, rc = await self._run(
            f"grep -q '\"storybook\"' {shlex.quote(self.user_dir)}/package.json 2>/dev/null && echo yes"
        )
        return rc == 0 and output.strip() == "yes"

    async def copy_scaffold_to_user_repo(self) -> bool:
        """Copy the framework files (excluding git metadata) from template → user repo."""
        cmd = (
            f"cd {shlex.quote(self.template_dir)} && "
            f"find . -maxdepth 1 -mindepth 1 -not -name '.git' -exec "
            f"cp -r {{}} {shlex.quote(self.user_dir)}/ \\;"
        )
        _, rc = await self._run(cmd)
        return rc == 0

    async def copy_scaffold_to_sandbox(self) -> bool:
        """Copy the framework files (package.json, .storybook, shadcn base
        components) from the template repo into the user repo dir **inside
        the sandbox only**. Does NOT commit or push to GitHub.

        This is used so the user repo dir in the sandbox has everything
        needed to run `npm run storybook` for the live preview.
        """
        framework_items = [
            "package.json",
            "package-lock.json",
            ".storybook",
            "tsconfig.json",
            "postcss.config.mjs",
            "postcss.config.js",
            "components.json",
            "bases",
            "src",
            "app/globals.css",
            "app",
            "vite.config.ts",
            "vite.config.js",
            "next.config.js",
            "next.config.mjs",
        ]
        parts = []
        for item in framework_items:
            src = f"{self.template_dir}/{item}"
            dst = f"{self.user_dir}/{item}"
            dst_parent = str(PurePosixPath(dst).parent)
            parts.append(
                f"if [ -e {shlex.quote(src)} ]; then "
                f"mkdir -p {shlex.quote(dst_parent)} && "
                f"cp -rn {shlex.quote(src)} {shlex.quote(dst_parent)}/ 2>/dev/null || true; fi"
            )
        script = " ; ".join(parts)
        _, rc = await self._run(script)
        return rc == 0

    async def list_changed_files(self) -> list[str]:
        """Return a list of files that are new/modified in the user repo
        (via git status --porcelain), relative to the user repo root.
        """
        out, _ = await self._run(
            f"cd {shlex.quote(self.user_dir)} && git status --porcelain 2>/dev/null"
        )
        files = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            # git status format: "XY path" or "?? path"
            parts = line.split(maxsplit=1)
            if len(parts) == 2:
                files.append(parts[1])
        return files

    async def start_storybook_dev_background(
        self, *, port: int = 6006, install: bool = True
    ) -> str:
        """Kick off `npm install` (if needed) and start `npm run storybook` in
        the background inside the user's repo. Does NOT wait for the port to
        be ready — call wait_for_port() separately.
        """
        user_dir_q = shlex.quote(self.user_dir)

        if install:
            # Use pnpm if available (much faster), fall back to npm.
            # Also use a CDN mirror to speed up downloads.
            install_script = (
                f"if [ -f {user_dir_q}/package.json ] && [ ! -d {user_dir_q}/node_modules ]; then "
                f"  cd {user_dir_q} && "
                f"  npm config set registry https://registry.npmmirror.com/ 2>/dev/null; "
                f"  if command -v pnpm >/dev/null 2>&1; then "
                f"    nohup pnpm install --prefer-offline > /tmp/npm_install.log 2>&1 & echo INSTALLING_PNPM; "
                f"  else "
                f"    nohup npm install --legacy-peer-deps --no-audit --no-fund --prefer-offline "
                f"> /tmp/npm_install.log 2>&1 & echo INSTALLING_NPM; "
                f"  fi; "
                f"else echo READY; fi"
            )
            out, _ = await self._run(install_script)
            logger.info("Install status: %s", out[:80])

        # Kill anything on the port, then start storybook
        await self._run(f"(fuser -k {port}/tcp 2>/dev/null; true)")

        # Diagnostic: check package.json script + .storybook config + story count
        check_cmd = (
            f"cd {user_dir_q} && "
            f"echo '--- package.json storybook script ---'; "
            f"cat package.json 2>/dev/null | grep -E '\"storybook\"' || echo NO_SCRIPT; "
            f"echo '--- .storybook/main.ts ---'; "
            f"cat .storybook/main.ts 2>/dev/null || cat .storybook/main.js 2>/dev/null || echo NO_MAIN; "
            f"echo '--- stories count ---'; "
            f"find . -name '*.stories.tsx' -not -path '*/node_modules/*' 2>/dev/null | wc -l"
        )
        check_out, _ = await self._run(check_cmd)
        logger.info("Storybook diagnostic:\n%s", check_out[:2000])

        # Wait up to 300s for node_modules to be ready, then run the
        # package.json 'storybook' script with --host 0.0.0.0 so E2B's port
        # forwarding can reach it (localhost-only binding won't work).
        start_script = (
            f"cd {user_dir_q} && "
            f"( for i in $(seq 1 300); do "
            f"    if [ -d node_modules ]; then break; fi; sleep 1; "
            f"  done; "
            f"  nohup npm run storybook -- --host 0.0.0.0 --no-open "
            f"> /tmp/user_app.log 2>&1 ) & echo $!"
        )
        out, _ = await self._run(start_script)
        logger.info("Started storybook dev (pid=%s)", out.strip().splitlines()[-1] if out else "")

        return out.strip()

    async def get_storybook_log(self) -> str:
        """Return the tail of the storybook dev server log for diagnostics."""
        out, _ = await self._run("tail -80 /tmp/user_app.log 2>/dev/null || echo NO_LOG")
        return out

    async def wait_for_port(self, port: int = 6006, max_wait: int = 180) -> bool:
        """Poll localhost:port until it's reachable or max_wait seconds pass."""
        wait_script = (
            f"for i in $(seq 1 {max_wait}); do "
            f"  if curl -s -o /dev/null -w '%{{http_code}}' http://localhost:{port} 2>/dev/null | "
            f"grep -Eq '^[23]'; then echo READY; exit 0; fi; "
            f"  sleep 1; "
            f"done; "
            f"echo TIMEOUT; "
            f"echo '--- npm install log ---'; tail -30 /tmp/npm_install.log 2>/dev/null; "
            f"echo '--- storybook log ---'; tail -30 /tmp/user_app.log 2>/dev/null"
        )
        out, _ = await self._run(wait_script)
        ready = "READY" in out
        if not ready:
            logger.warning("Port %d not ready. Logs: %s", port, out[:2000])
        return ready

    async def run_user_repo(
        self,
        *,
        command: str = "npm run storybook -- --port 6006 --host 0.0.0.0 --no-open",
        port: int = 6006,
        install_deps: bool = True,
    ) -> str:
        """Run the user's repo as a long-running process and expose its port.

        - Runs `npm install` if node_modules is missing (optional).
        - Starts the given command in the background inside the user's repo.
        - Waits for the port to become reachable (up to 120s).
        - Returns the public URL via E2B port forwarding.
        """
        user_dir_q = shlex.quote(self.user_dir)

        # 1. Install dependencies if needed
        if install_deps:
            logger.info("Checking node_modules in user repo...")
            check_script = (
                f"if [ -f {user_dir_q}/package.json ] && [ ! -d {user_dir_q}/node_modules ]; then "
                f"  cd {user_dir_q} && npm install --legacy-peer-deps 2>&1 | tail -50; "
                f"else echo 'deps ok'; fi"
            )
            out, rc = await self._run(check_script)
            logger.info("npm install result: rc=%d", rc)
            if rc != 0:
                raise E2BWorkspaceError(f"npm install failed: {out[:500]}")

        # 2. Kill any existing dev process on the target port
        await self._run(
            f"(fuser -k {port}/tcp 2>/dev/null; "
            f"pkill -f 'node' 2>/dev/null; "
            f"true)"
        )

        # 3. Start the command in the background
        start_script = (
            f"cd {user_dir_q} && "
            f"nohup {command} > /tmp/user_app.log 2>&1 & "
            f"echo $!"
        )
        out, rc = await self._run(start_script)
        if rc != 0:
            raise E2BWorkspaceError(f"Failed to start user app: {out[:500]}")
        logger.info("Started user app: %s", out.strip().splitlines()[-1] if out else "")

        # 4. Wait up to 120s for the port to become reachable
        wait_script = (
            f"for i in $(seq 1 120); do "
            f"  if curl -s -o /dev/null -w '%{{http_code}}' http://localhost:{port} 2>/dev/null | "
            f"grep -Eq '^[23]'; then echo READY; exit 0; fi; "
            f"  sleep 1; "
            f"done; "
            f"echo TIMEOUT; tail -40 /tmp/user_app.log"
        )
        out, _ = await self._run(wait_script)
        if "READY" not in out:
            raise E2BWorkspaceError(
                f"App did not become ready within 120s. Logs: {out[:1500]}"
            )

        # 5. Get the public URL
        return await self.e2b.get_port_url(self.sandbox_id, port)

    async def commit_and_push_user_repo(self, message: str) -> dict:
        """Commit all staged changes in the user repo and push to GitHub.

        Removes .github/workflows/ before committing to avoid the
        'workflow' scope requirement on the GitHub token.
        """
        # Remove any GitHub Actions workflow files that may have been copied
        # over from the template — pushing these requires a token with the
        # 'workflow' scope which most tokens don't have.
        await self._run(
            f"rm -rf {shlex.quote(self.user_dir)}/.github/workflows 2>/dev/null || true"
        )
        return await self.e2b.commit_and_push(
            self.sandbox_id,
            repo_root=self.user_dir,
            repo_full_name=self.user_repo_full_name,
            github_token=self.github_token,
            message=message,
        )

    async def stop(self, commit_changes: bool = False):
        """No-op for git session (sandbox is managed by the workspace)."""
        _ = commit_changes  # interface compat

    async def commit(self) -> bool:
        """No-op for git session — commits happen via commit_and_push_user_repo."""
        return True
