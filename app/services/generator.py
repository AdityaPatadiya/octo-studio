import json
import logging

from app.models.wireframe import ComponentNode, ResearchResult
from app.prompts.generation import GENERATION_SYSTEM
from app.services.openrouter import OpenRouterClient
from app.services.tree_parser import parse_html_to_tree

logger = logging.getLogger(__name__)


class GenerationResult:
    def __init__(self, html_code: str, component_tree: list[ComponentNode]):
        self.html_code = html_code
        self.component_tree = component_tree


async def generate_wireframe(
    client: OpenRouterClient,
    research: ResearchResult,
    original_prompt: str,
    model: str | None = None,
) -> GenerationResult:
    """Generate an HTML wireframe and component tree from a research brief."""
    user_message = (
        f"## Research Brief\n{json.dumps(research.model_dump(), indent=2)}\n\n"
        f"## Original User Request\n{original_prompt}"
    )

    raw = await client.chat(GENERATION_SYSTEM, user_message, model=model)
    data = client.parse_json(raw)

    raw_html = data["html_code"]
    html_code, component_tree = parse_html_to_tree(raw_html)

    result = GenerationResult(
        html_code=html_code,
        component_tree=component_tree,
    )
    logger.info("Generation complete: %d top-level components", len(result.component_tree))
    return result
