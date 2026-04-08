import logging

from app.prompts.refine import REFINE_SYSTEM
from app.services.openrouter import OpenRouterClient
from app.services.generator import GenerationResult
from app.services.tree_parser import parse_html_to_tree

logger = logging.getLogger(__name__)


async def refine_wireframe(
    client: OpenRouterClient,
    html_code: str,
    instruction: str,
    model: str | None = None,
) -> GenerationResult:
    """Refine an existing wireframe based on a user instruction."""
    user_message = (
        f"## Current Wireframe HTML\n```html\n{html_code}\n```\n\n"
        f"## Refinement Instruction\n{instruction}"
    )

    raw = await client.chat(REFINE_SYSTEM, user_message, model=model)
    data = client.parse_json(raw)

    raw_html = data["html_code"]
    html_code, component_tree = parse_html_to_tree(raw_html)

    result = GenerationResult(
        html_code=html_code,
        component_tree=component_tree,
    )
    logger.info("Refinement complete")
    return result
