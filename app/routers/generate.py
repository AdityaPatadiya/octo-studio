import logging

from fastapi import APIRouter, Depends, HTTPException

from app.config import Settings, get_settings
from app.models import GenerateRequest, GenerateResponse, ErrorResponse
from app.services.openrouter import OpenRouterClient, OpenRouterError
from app.services.researcher import research_prompt
from app.services.generator import generate_wireframe

logger = logging.getLogger(__name__)

router = APIRouter()


def get_client(settings: Settings = Depends(get_settings)) -> OpenRouterClient:
    return OpenRouterClient(settings)


@router.post(
    "/generate",
    response_model=GenerateResponse,
    summary="Generate a wireframe from a prompt",
    description=(
        "Takes a natural language description of a web page and produces:\n"
        "1. A fully self-contained HTML wireframe (gray-scale, minimal CSS)\n"
        "2. A hierarchical component tree\n"
        "3. A research summary of the analysis\n\n"
        "The pipeline runs in two LLM passes via OpenRouter:\n"
        "- **Research**: Analyzes the prompt for structure, audience, and sections\n"
        "- **Generation**: Produces the HTML wireframe and component tree"
    ),
    responses={
        422: {"model": ErrorResponse, "description": "Validation error"},
        500: {"model": ErrorResponse, "description": "LLM or server error"},
        502: {"model": ErrorResponse, "description": "OpenRouter upstream error"},
    },
    tags=["Wireframe"],
)
async def generate(
    req: GenerateRequest,
    settings: Settings = Depends(get_settings),
    client: OpenRouterClient = Depends(get_client),
):
    model = settings.default_model

    # Phase 1: Research
    try:
        research = await research_prompt(client, req.prompt, model=model)
    except OpenRouterError as exc:
        raise HTTPException(status_code=502, detail=f"Research phase failed: {exc.detail}")
    except Exception as exc:
        logger.exception("Research phase error")
        raise HTTPException(status_code=500, detail=f"Research phase failed: {exc}")

    # Phase 2: Generate
    try:
        result = await generate_wireframe(client, research, req.prompt, model=model)
    except OpenRouterError as exc:
        raise HTTPException(status_code=502, detail=f"Generation phase failed: {exc.detail}")
    except Exception as exc:
        logger.exception("Generation phase error")
        raise HTTPException(status_code=500, detail=f"Generation phase failed: {exc}")

    return GenerateResponse(
        html_code=result.html_code,
        component_tree=result.component_tree,
        model_used=model,
    )
