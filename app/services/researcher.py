import logging

from app.models.wireframe import ResearchResult
from app.prompts.research import RESEARCH_SYSTEM
from app.services.openrouter import OpenRouterClient

logger = logging.getLogger(__name__)


async def research_prompt(client: OpenRouterClient, prompt: str, model: str | None = None) -> ResearchResult:
    """Analyze a user prompt and return a structured research brief."""
    raw = await client.chat(RESEARCH_SYSTEM, prompt, model=model)
    data = client.parse_json(raw)
    result = ResearchResult(**data)
    logger.info("Research complete: %d sections identified", len(result.sections))
    return result
