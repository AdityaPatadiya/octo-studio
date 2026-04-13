import json
import logging

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.config import Settings, get_settings
from app.models.common import ErrorResponse
from app.models.wireframe import GenerateRequest
from app.services.openrouter import OpenRouterClient, OpenRouterError
from app.services.researcher import research_prompt
from app.services.generator import generate_wireframe
from app.services.refiner import refine_wireframe
from app.services.wireframe_store import save_wireframe, save_refinement

logger = logging.getLogger(__name__)

router = APIRouter()


def get_client(settings: Settings = Depends(get_settings)) -> OpenRouterClient:
    return OpenRouterClient(settings)


def sse_event(event: str, data: dict) -> str:
    """Format a Server-Sent Event."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@router.post(
    "/generate",
    summary="Generate or refine a wireframe from a prompt",
    description=(
        "Takes a natural language description and produces a wireframe via SSE stream.\n\n"
        "**Fresh generation**: Send only `prompt`.\n"
        "**Refinement**: Send `prompt` (instruction) + `wireframe_id` + `html_code`.\n\n"
        "SSE events:\n"
        "- `phase`: Progress updates with `{phase, message}`\n"
        "- `result`: Final wireframe with `{wireframe_id, html_code, component_tree, model_used}`\n"
        "- `error`: Error details with `{detail}`"
    ),
    responses={
        422: {"model": ErrorResponse, "description": "Validation error"},
    },
    tags=["Wireframe"],
)
async def generate(
    req: GenerateRequest,
    settings: Settings = Depends(get_settings),
    client: OpenRouterClient = Depends(get_client),
):
    is_refine = bool(req.html_code and req.wireframe_id)

    async def event_stream():
        model = settings.default_model

        try:
            if is_refine:
                # ── Refinement flow ──
                yield sse_event("phase", {
                    "phase": 1,
                    "total": 1,
                    "message": "Refining wireframe based on your instructions...",
                })

                result = await refine_wireframe(
                    client, req.html_code, req.prompt, model=model,
                )

                component_tree_dicts = [
                    node.model_dump() for node in result.component_tree
                ]

                await save_refinement(
                    wireframe_id=req.wireframe_id,
                    instruction=req.prompt,
                    html_code=result.html_code,
                    component_tree=component_tree_dicts,
                )

                yield sse_event("result", {
                    "wireframe_id": req.wireframe_id,
                    "html_code": result.html_code,
                    "component_tree": component_tree_dicts,
                    "model_used": model,
                })

            else:
                # ── Fresh generation flow ──
                yield sse_event("phase", {
                    "phase": 1,
                    "total": 2,
                    "message": "Researching your idea and analyzing structure...",
                })

                research = await research_prompt(client, req.prompt, model=model)

                yield sse_event("phase", {
                    "phase": 2,
                    "total": 2,
                    "message": "Generating wireframe HTML and component tree...",
                })

                result = await generate_wireframe(
                    client, research, req.prompt, model=model,
                )

                component_tree_dicts = [
                    node.model_dump() for node in result.component_tree
                ]

                wireframe_id = await save_wireframe(
                    prompt=req.prompt,
                    html_code=result.html_code,
                    component_tree=component_tree_dicts,
                    model_used=model,
                )

                yield sse_event("result", {
                    "wireframe_id": wireframe_id,
                    "html_code": result.html_code,
                    "component_tree": component_tree_dicts,
                    "model_used": model,
                })

        except OpenRouterError as exc:
            logger.error("OpenRouter error: %s", exc.detail)
            yield sse_event("error", {"detail": exc.detail})
        except Exception as exc:
            logger.exception("Generation error")
            yield sse_event("error", {"detail": str(exc)})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
