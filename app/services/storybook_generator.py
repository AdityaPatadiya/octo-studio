import json
import logging
import re
from typing import Any

import httpx

from app.services.openrouter import OpenRouterClient

logger = logging.getLogger(__name__)

STORYBOOK_GENERATOR_MAX_RETRIES = 2

STORYBOOK_GENERATOR_SYSTEM = """You generate Storybook files that mirror an existing project's layout exactly.

Input fields:
- layout_profile: describes the detected folder structure, naming case, story
  variant pattern, and component import alias used by the project. Treat it as
  authoritative metadata — do not second-guess it.
- reference_samples: verbatim content of one real component plus its story
  variants from the same project. These are your gold-standard template —
  mirror their imports, Meta shape, title prefix, argTypes, StoryObj pattern,
  prop style, and overall code structure.
- missing_components: list of new components to create. Each entry has:
    - component_name: PascalCase React symbol (e.g. "SearchBar")
    - kebab_name: kebab-case identifier for file paths (e.g. "search-bar")
    - component_file: the exact workspace-relative path for the component
    - story_files: list of {variant, path} entries — one per story variant
      required (may be a single {"variant": "", "path": "..."} entry for
      flat-layout projects)
    - tag, label, description, html_snippet: wireframe metadata

Output rules:
- Return ONLY valid JSON. No markdown fences. No commentary.
- Schema:
{
  "generated_files": [
    {"path": "<one of the input paths>", "content": "..."}
  ]
}
- For every entry in missing_components, emit:
    1 file at its `component_file` path, PLUS
    1 file at EACH path in its `story_files` list.
  Use the paths verbatim — do not rename, relocate, or invent extras.
- Component content: a real React component. Infer typed props from label +
  tag + html_snippet. Match the component style shown in reference_samples
  (e.g. forwardRef usage, class merging, variant handling).
- Story content: mirror reference_samples exactly — same Meta import path,
  same title prefix, same argTypes shape, same StoryObj definitions. Adapt
  the component symbol and args to the new component. When story_files has
  multiple variants, the difference between variants must match the
  difference you see between the reference variants — do not invent it.
- Imports: when layout_profile.component_import_alias is set, import the
  component as `<alias>/<kebab_name>` in story files; otherwise use a
  relative import.
"""


def _normalize_path(value: str) -> str:
    normalized = (value or "").replace("\\", "/").strip()
    normalized = normalized.lstrip("/")
    normalized = re.sub(r"/+", "/", normalized)
    if not normalized:
        return ""
    if normalized.startswith("../") or "/../" in normalized:
        return ""
    return normalized


def _normalize_generated_files(data: dict[str, Any]) -> list[dict[str, str]]:
    raw_files = data.get("generated_files") or data.get("files") or []
    if not isinstance(raw_files, list):
        return []

    normalized_files: list[dict[str, str]] = []
    for item in raw_files:
        if not isinstance(item, dict):
            continue

        path = _normalize_path(str(item.get("path") or ""))
        content = str(item.get("content") or "")
        if not path or not content:
            continue

        normalized_files.append({"path": path, "content": content})

    return normalized_files


async def generate_storybook_files(
    client: OpenRouterClient,
    missing_components: list[dict[str, Any]],
    layout_profile: dict[str, Any] | None = None,
    reference_samples: dict[str, str] | None = None,
    model: str | None = None,
) -> list[dict[str, str]]:
    payload_json = json.dumps(
        {
            "layout_profile": layout_profile or {},
            "reference_samples": reference_samples or {},
            "missing_components": missing_components,
        },
        indent=2,
    )

    last_error: Exception | None = None
    for attempt in range(1, STORYBOOK_GENERATOR_MAX_RETRIES + 1):
        try:
            raw = await client.chat(
                STORYBOOK_GENERATOR_SYSTEM,
                payload_json,
                model=model,
                json_mode=True,
            )
            data = client.parse_json(raw)
            generated_files = _normalize_generated_files(data)
            logger.info(
                "Storybook generator produced %d file(s) (attempt %d)",
                len(generated_files), attempt,
            )
            return generated_files
        except (json.JSONDecodeError, httpx.TransportError) as exc:
            last_error = exc
            logger.warning(
                "Storybook generator attempt %d/%d failed: %s",
                attempt, STORYBOOK_GENERATOR_MAX_RETRIES, exc,
            )

    assert last_error is not None
    raise last_error
