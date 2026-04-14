"""Starts the user's cloned monorepo services (frontend, backend, storybook)
inside an E2B sandbox and returns the public URLs for each port.

The reference repo layout (https://github.com/AdityaPatadiya/storybook-template)
is a Turborepo with:
  - apps/frontend — Vite on port 5173 (needs VITE_API_URL env to reach backend)
  - apps/backend  — Express + tRPC on port 4000 (needs CORS_ORIGIN env)
  - apps/frontend storybook on port 6006
Setup: `pnpm install` → `pnpm db:push` → start each service in background.
"""

from __future__ import annotations

import logging
import shlex
from dataclasses import dataclass

from app.services.e2b_workspace import E2BWorkspaceClient, E2BWorkspaceError

logger = logging.getLogger(__name__)

FRONTEND_PORT = 5173
BACKEND_PORT = 4000
STORYBOOK_PORT = 6006


@dataclass
class ServiceInfo:
    name: str
    port: int
    url: str
    ready: bool
    log_tail: str = ""


@dataclass
class RunServicesResult:
    frontend: ServiceInfo
    backend: ServiceInfo
    storybook: ServiceInfo

    def to_dict(self) -> dict:
        return {
            "frontend": _svc_dict(self.frontend),
            "backend": _svc_dict(self.backend),
            "storybook": _svc_dict(self.storybook),
        }


def _svc_dict(s: ServiceInfo) -> dict:
    return {
        "name": s.name,
        "port": s.port,
        "url": s.url,
        "ready": s.ready,
        "log_tail": s.log_tail,
    }


async def run_all_services(
    e2b: E2BWorkspaceClient,
    sandbox_id: str,
    repo_root: str,
) -> RunServicesResult:
    """Install deps, configure env, and start all three services in the sandbox."""
    repo_q = shlex.quote(repo_root)

    # 1. Resolve public URLs up-front so we can wire them into env files.
    frontend_url = await e2b.get_port_url(sandbox_id, FRONTEND_PORT)
    backend_url = await e2b.get_port_url(sandbox_id, BACKEND_PORT)
    storybook_url = await e2b.get_port_url(sandbox_id, STORYBOOK_PORT)
    logger.info(
        "Resolved service URLs: frontend=%s backend=%s storybook=%s",
        frontend_url, backend_url, storybook_url,
    )

    # 2. Write .env files for frontend (VITE_API_URL) and backend (CORS_ORIGIN),
    #    and patch vite.config.ts + .storybook/main.ts so the E2B public host
    #    is accepted by Vite's allowedHosts check (Vite 5.4+).
    storybook_main_path = f"{repo_root}/apps/frontend/.storybook/main.ts"
    storybook_main_content = (
        "import type { StorybookConfig } from '@storybook/react-vite';\n"
        "\n"
        "const config: StorybookConfig = {\n"
        "  stories: ['../src/**/*.stories.@(ts|tsx)'],\n"
        "  addons: ['@storybook/addon-essentials'],\n"
        "  framework: {\n"
        "    name: '@storybook/react-vite',\n"
        "    options: {},\n"
        "  },\n"
        "  typescript: {\n"
        "    reactDocgen: 'react-docgen-typescript',\n"
        "  },\n"
        "  async viteFinal(config) {\n"
        "    config.server = { ...(config.server || {}), host: true, allowedHosts: true };\n"
        "    return config;\n"
        "  },\n"
        "};\n"
        "\n"
        "export default config;\n"
    )
    # Absolute SQLite path so Prisma resolves it consistently regardless of cwd.
    db_file = f"{repo_root}/packages/db/prisma/dev.db"
    db_url = f"file:{db_file}"

    env_script = (
        f"set -e\n"
        f"mkdir -p {repo_q}/apps/frontend {repo_q}/apps/backend "
        f"{repo_q}/apps/frontend/.storybook {repo_q}/packages/db/prisma\n"
        f"cat > {repo_q}/apps/frontend/.env <<'__OCTO_ENV_EOF__'\n"
        f"VITE_API_URL={backend_url}/trpc\n"
        f"__OCTO_ENV_EOF__\n"
        f"cat > {repo_q}/apps/backend/.env <<'__OCTO_ENV_EOF__'\n"
        f"PORT=4000\n"
        f"CORS_ORIGIN=*\n"
        f"DATABASE_URL={db_url}\n"
        f"__OCTO_ENV_EOF__\n"
        f"cat > {repo_q}/packages/db/.env <<'__OCTO_ENV_EOF__'\n"
        f"DATABASE_URL={db_url}\n"
        f"__OCTO_ENV_EOF__\n"
        # Root .env so `pnpm db:push` (run from repo root) picks it up too.
        f"cat > {repo_q}/.env <<'__OCTO_ENV_EOF__'\n"
        f"DATABASE_URL={db_url}\n"
        f"__OCTO_ENV_EOF__\n"
        # Patch vite.config.ts: ensure server/preview include host + allowedHosts.
        # Idempotent — only inserts if not present.
        f"if ! grep -q 'allowedHosts' {repo_q}/apps/frontend/vite.config.ts 2>/dev/null; then "
        f"  sed -i 's/port: 5173,$/port: 5173, host: true, allowedHosts: true,/g' "
        f"{repo_q}/apps/frontend/vite.config.ts; "
        f"fi\n"
        f"cat > {shlex.quote(storybook_main_path)} <<'__OCTO_SB_EOF__'\n"
        f"{storybook_main_content}"
        f"__OCTO_SB_EOF__\n"
        # Patch packages/trpc/src/openapi.ts so the OpenAPI document's baseUrl
        # points at the public backend URL instead of http://localhost:4000.
        # Swagger UI reads this as the request URL when running /docs.
        f"if [ -f {repo_q}/packages/trpc/src/openapi.ts ]; then "
        f"  sed -i \"s|baseUrl: 'http://localhost:4000/api'|baseUrl: '{backend_url}/api'|g\" "
        f"    {repo_q}/packages/trpc/src/openapi.ts; "
        f"fi\n"
    )
    res = await e2b.run_command(sandbox_id, env_script)
    if res.exit_code != 0:
        raise E2BWorkspaceError(
            f"Failed to write env/config files: {(res.stderr or res.stdout)[:400]}"
        )

    # 3. Kill anything currently bound to our ports. Use multiple strategies
    #    because pnpm spawns child processes that survive a simple fuser -k.
    kill_script = (
        f"(fuser -k -9 {FRONTEND_PORT}/tcp {BACKEND_PORT}/tcp {STORYBOOK_PORT}/tcp 2>/dev/null; true);"
        f"pkill -9 -f 'storybook' 2>/dev/null || true;"
        f"pkill -9 -f 'vite' 2>/dev/null || true;"
        f"pkill -9 -f 'tsx watch' 2>/dev/null || true;"
        f"pkill -9 -f 'octo_static_server' 2>/dev/null || true;"
        f"sleep 1;"
        f"(fuser -k -9 {FRONTEND_PORT}/tcp {BACKEND_PORT}/tcp {STORYBOOK_PORT}/tcp 2>/dev/null; true);"
        f"true"
    )
    await e2b.run_command(sandbox_id, kill_script)

    # 4. pnpm install + build workspace packages + db:push.
    #    The backend imports @octo/db and @octo/trpc from their dist/ folders,
    #    so those packages must be built before the backend can start.
    install_script = (
        f"set -e\n"
        f"cd {repo_q}\n"
        f"corepack enable >/dev/null 2>&1 || true\n"
        f"corepack prepare pnpm@latest --activate >/dev/null 2>&1 || true\n"
        f"if ! command -v pnpm >/dev/null 2>&1; then "
        f"  npm install -g pnpm >/tmp/pnpm_bootstrap.log 2>&1 || true; "
        f"fi\n"
        f"if [ ! -d node_modules ]; then "
        f"  pnpm install --prefer-offline > /tmp/pnpm_install.log 2>&1; "
        f"fi\n"
        f"pnpm db:push > /tmp/db_push.log 2>&1 || true\n"
        f"pnpm --filter @octo/db build > /tmp/build_db.log 2>&1\n"
        f"pnpm --filter @octo/trpc build > /tmp/build_trpc.log 2>&1\n"
        # Build Storybook to static files. Serving the built output via a
        # plain HTTP server avoids Storybook dev-server host validation
        # (the 'Invalid host' error on E2B subdomains).
        f"pnpm --filter @octo/frontend build-storybook > /tmp/build_storybook.log 2>&1\n"
        f"echo INSTALL_DONE\n"
    )
    res = await e2b.run_command(sandbox_id, install_script)
    if res.exit_code != 0 or "INSTALL_DONE" not in (res.stdout or ""):
        tail_cmd = (
            "echo '--- pnpm_install ---'; tail -40 /tmp/pnpm_install.log 2>/dev/null; "
            "echo '--- db_push ---'; tail -20 /tmp/db_push.log 2>/dev/null; "
            "echo '--- build_db ---'; tail -30 /tmp/build_db.log 2>/dev/null; "
            "echo '--- build_trpc ---'; tail -30 /tmp/build_trpc.log 2>/dev/null; "
            "echo '--- build_storybook ---'; tail -40 /tmp/build_storybook.log 2>/dev/null"
        )
        tail_res = await e2b.run_command(sandbox_id, tail_cmd)
        raise E2BWorkspaceError(
            f"pnpm install/build failed: {(res.stderr or res.stdout)[:400]} | logs: {tail_res.stdout[:1500]}"
        )

    # Write a tiny Node static-file server. Used to serve the built
    # Storybook output (storybook-static/). Node's built-in http has no
    # host-header check, so it works with any E2B subdomain.
    static_server_path = "/tmp/octo_static_server.js"
    static_server_js = (
        "const http = require('http');\n"
        "const fs = require('fs');\n"
        "const path = require('path');\n"
        "const root = path.resolve(process.argv[2]);\n"
        "const port = parseInt(process.argv[3], 10);\n"
        "const mime = {'.html':'text/html','.js':'application/javascript',"
        "'.css':'text/css','.json':'application/json','.svg':'image/svg+xml',"
        "'.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg',"
        "'.gif':'image/gif','.ico':'image/x-icon','.woff':'font/woff',"
        "'.woff2':'font/woff2','.ttf':'font/ttf','.map':'application/json',"
        "'.txt':'text/plain','.webp':'image/webp'};\n"
        "http.createServer((req, res) => {\n"
        "  let p = decodeURIComponent(req.url.split('?')[0]);\n"
        "  if (p.endsWith('/')) p += 'index.html';\n"
        "  const f = path.join(root, p);\n"
        "  if (!f.startsWith(root)) { res.writeHead(403); return res.end(); }\n"
        "  fs.readFile(f, (err, data) => {\n"
        "    if (err) { res.writeHead(404); return res.end('not found'); }\n"
        "    res.writeHead(200, {\n"
        "      'Content-Type': mime[path.extname(f)] || 'application/octet-stream',\n"
        "      'Access-Control-Allow-Origin': '*',\n"
        "    });\n"
        "    res.end(data);\n"
        "  });\n"
        "}).listen(port, '0.0.0.0', () => console.log('serving', root, 'on', port));\n"
    )
    write_server_script = (
        f"cat > {static_server_path} <<'__OCTO_JS_EOF__'\n"
        f"{static_server_js}"
        f"__OCTO_JS_EOF__\n"
    )
    await e2b.run_command(sandbox_id, write_server_script)

    storybook_static_dir = f"{repo_root}/apps/frontend/storybook-static"

    # 5. Start backend, frontend, and static storybook server in background.
    #    Backend env is exported inline because `tsx` does not auto-load .env.
    #    (The @octo/db package uses dotenv to read packages/db/.env internally.)
    start_script = (
        f"set -e\n"
        f"cd {repo_q}\n"
        f"PORT={BACKEND_PORT} CORS_ORIGIN='*' DATABASE_URL={shlex.quote(db_url)} "
        f"nohup pnpm --filter @octo/backend dev "
        f"> /tmp/svc_backend.log 2>&1 & echo BACKEND_PID=$!\n"
        f"nohup pnpm --filter @octo/frontend dev -- --host 0.0.0.0 --port {FRONTEND_PORT} "
        f"> /tmp/svc_frontend.log 2>&1 & echo FRONTEND_PID=$!\n"
        f"nohup node {static_server_path} {shlex.quote(storybook_static_dir)} {STORYBOOK_PORT} "
        f"> /tmp/svc_storybook.log 2>&1 & echo STORYBOOK_PID=$!\n"
    )
    res = await e2b.run_command(sandbox_id, start_script)
    logger.info("Started services: %s", res.stdout.strip())

    # 6. Poll each port for readiness.
    frontend_ready, frontend_tail = await _wait_for_port(
        e2b, sandbox_id, FRONTEND_PORT, "/tmp/svc_frontend.log", max_wait=180
    )
    backend_ready, backend_tail = await _wait_for_port(
        e2b, sandbox_id, BACKEND_PORT, "/tmp/svc_backend.log", max_wait=180
    )
    storybook_ready, storybook_tail = await _wait_for_port(
        e2b, sandbox_id, STORYBOOK_PORT, "/tmp/svc_storybook.log", max_wait=240
    )

    return RunServicesResult(
        frontend=ServiceInfo("frontend", FRONTEND_PORT, frontend_url, frontend_ready, frontend_tail),
        backend=ServiceInfo("backend", BACKEND_PORT, backend_url, backend_ready, backend_tail),
        storybook=ServiceInfo("storybook", STORYBOOK_PORT, storybook_url, storybook_ready, storybook_tail),
    )


async def _wait_for_port(
    e2b: E2BWorkspaceClient,
    sandbox_id: str,
    port: int,
    log_path: str,
    *,
    max_wait: int = 180,
) -> tuple[bool, str]:
    """Poll localhost:port inside the sandbox until reachable or max_wait elapses."""
    wait_script = (
        f"for i in $(seq 1 {max_wait}); do "
        f"  if curl -s -o /dev/null -w '%{{http_code}}' http://localhost:{port} 2>/dev/null | "
        f"grep -Eq '^[234]'; then echo READY; exit 0; fi; "
        f"  sleep 1; "
        f"done; "
        f"echo TIMEOUT"
    )
    res = await e2b.run_command(sandbox_id, wait_script)
    ready = "READY" in (res.stdout or "")
    tail_res = await e2b.run_command(sandbox_id, f"tail -40 {shlex.quote(log_path)} 2>/dev/null || true")
    tail = (tail_res.stdout or "")[:2000]
    if not ready:
        logger.warning("Port %d did not become ready. Log tail: %s", port, tail[:600])
    return ready, tail
