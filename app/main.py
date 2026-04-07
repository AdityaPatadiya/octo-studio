import logging
import time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

from app.config import get_settings
from app.routers.generate import router as generate_router

# ── Logging ─────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-7s │ %(name)s │ %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("octo-studio")

# ── App ─────────────────────────────────────────────────────────────

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "## Vibe Coding Platform\n\n"
        "Octo Studio takes a natural-language description of a web page "
        "and generates a **production-quality wireframe** as self-contained HTML.\n\n"
        "### Pipeline\n"
        "1. **Research** — LLM analyzes the prompt for structure, audience, and sections\n"
        "2. **Generate** — LLM produces a gray-scale HTML wireframe + component tree\n\n"
        "### Wireframe Style\n"
        "All wireframes use a neutral gray palette — no brand colors. "
        "Clean, architectural, focused on layout and hierarchy."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=[
        {"name": "Wireframe", "description": "Core wireframe generation endpoints"},
    ],
)

# ── Middleware ───────────────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed = (time.perf_counter() - start) * 1000
    logger.info("%s %s → %d (%.0fms)", request.method, request.url.path, response.status_code, elapsed)
    return response


# ── Routers ─────────────────────────────────────────────────────────

app.include_router(generate_router)


# ── UI ──────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def ui():
    with open("app/ui/index.html") as f:
        return f.read()
