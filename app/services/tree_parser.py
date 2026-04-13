"""Parse an HTML wireframe into a clean parent-child ComponentNode tree.

Two responsibilities:
1. Assign globally unique IDs (UUIDs) to every element that has a data-id,
   replacing the LLM-generated descriptive id. The original descriptive id
   is preserved as data-name for readability.
2. Build a parent-child component tree from the processed HTML.
"""

import re
from uuid import uuid4
from html.parser import HTMLParser
from app.models.wireframe import ComponentNode

# Tags we always include in the tree (structural)
STRUCTURAL_TAGS = {"body", "header", "nav", "main", "section", "aside", "footer", "article", "form"}

# Tags we skip entirely — never traverse inside these
SKIP_BLOCK_TAGS = {"head", "style", "script", "title"}

# Void/self-closing tags — skip, no children
VOID_TAGS = {"meta", "link", "br", "hr", "!doctype"}

# Regex to detect if a data-id value is already a UUID (hex string, 12+ chars)
_UUID_PATTERN = re.compile(r'^[0-9a-f]{12,32}$')


def assign_unique_ids(html: str) -> str:
    """Replace all descriptive data-id values with UUIDs.

    - If data-id is already a UUID (from a previous pass), leave it unchanged.
    - Otherwise, replace it with a new UUID and preserve the original as data-name.
    - If data-name already exists (refinement), keep it as-is.
    """
    def _replace(match):
        full_match = match.group(0)
        original_id = match.group(1)

        # Already a UUID from a previous generation — don't touch
        if _UUID_PATTERN.match(original_id):
            return full_match

        uid = uuid4().hex[:12]

        # Check if data-name already exists right after this attribute
        # (avoid duplicating it on refinement passes)
        return f'data-id="{uid}" data-name="{original_id}"'

    # First, replace data-id values that are descriptive (not UUIDs)
    result = re.sub(r'data-id="([^"]*)"', _replace, html)

    # Clean up any double data-name attributes from multiple refinement passes
    # e.g., data-name="header-logo" data-name="header-logo" → data-name="header-logo"
    result = re.sub(r'(data-name="[^"]*")\s+data-name="[^"]*"', r'\1', result)

    return result


def _build_name(tag: str, attrs: dict) -> str:
    if attrs.get("data-section"):
        return attrs["data-section"]
    if attrs.get("data-label"):
        return attrs["data-label"]
    if attrs.get("data-name"):
        return attrs["data-name"].replace("-", " ").replace("_", " ").title()
    return tag


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__()
        self._tag_stack: list[str] = []
        self._node_stack: list[ComponentNode] = []
        self.roots: list[ComponentNode] = []
        self._skip_depth = 0

    def _should_include(self, tag: str, attrs: dict) -> bool:
        if tag in STRUCTURAL_TAGS:
            return True
        if "data-id" in attrs:
            return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        tag_lower = tag.lower()

        if tag_lower in SKIP_BLOCK_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0 or tag_lower in VOID_TAGS:
            return

        self._tag_stack.append(tag_lower)
        attrs_dict = {k: (v or "") for k, v in attrs}

        if self._should_include(tag_lower, attrs_dict):
            node = ComponentNode(
                id=attrs_dict.get("data-id", ""),
                name=_build_name(tag_lower, attrs_dict),
                tag=tag_lower,
                label=attrs_dict.get("data-label", ""),
                description=attrs_dict.get("data-section", ""),
                children=[],
            )

            if self._node_stack:
                self._node_stack[-1].children.append(node)
            else:
                self.roots.append(node)

            self._node_stack.append(node)

    def handle_endtag(self, tag: str):
        tag_lower = tag.lower()

        if tag_lower in SKIP_BLOCK_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0 or tag_lower in VOID_TAGS:
            return

        if self._tag_stack and self._tag_stack[-1] == tag_lower:
            self._tag_stack.pop()

        if self._node_stack and self._node_stack[-1].tag == tag_lower:
            self._node_stack.pop()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]):
        tag_lower = tag.lower()
        if self._skip_depth > 0 or tag_lower in VOID_TAGS:
            return

        attrs_dict = {k: (v or "") for k, v in attrs}
        if self._should_include(tag_lower, attrs_dict):
            node = ComponentNode(
                id=attrs_dict.get("data-id", ""),
                name=_build_name(tag_lower, attrs_dict),
                tag=tag_lower,
                label=attrs_dict.get("data-label", ""),
                description=attrs_dict.get("data-section", ""),
                children=[],
            )
            if self._node_stack:
                self._node_stack[-1].children.append(node)
            else:
                self.roots.append(node)


def parse_html_to_tree(html: str) -> tuple[str, list[ComponentNode]]:
    """Assign unique IDs to all elements, then parse into a component tree.

    Returns:
        (processed_html, component_tree)
        - processed_html: HTML with UUIDs as data-id, originals moved to data-name
        - component_tree: parent-child hierarchy with unique UUIDs as ids
    """
    processed = assign_unique_ids(html)
    builder = _TreeBuilder()
    builder.feed(processed)
    return processed, builder.roots
