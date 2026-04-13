import asyncio
import json
import re
import sys
import textwrap
from html.parser import HTMLParser
from pathlib import Path

# Add project root to path so we can import app modules
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

OUTPUT_BASE = PROJECT_ROOT / "generated_storybook"


# ── HTML Snippet Extractor ────────────────────────────────────────────


class _SnippetExtractor(HTMLParser):
    """Extract outerHTML of an element by its data-id attribute."""

    def __init__(self, target_id: str):
        super().__init__()
        self._target_id = target_id
        self._capture = False
        self._depth = 0
        self._chunks: list[str] = []
        self._found = False

    @staticmethod
    def _rebuild_tag(tag, attrs, self_closing=False):
        parts = [f"<{tag}"]
        for key, val in attrs:
            if val is None:
                parts.append(f" {key}")
            else:
                escaped = val.replace("&", "&amp;").replace('"', "&quot;")
                parts.append(f' {key}="{escaped}"')
        parts.append(" />" if self_closing else ">")
        return "".join(parts)

    def handle_starttag(self, tag, attrs):
        attrs_dict = {k: v for k, v in attrs}
        if not self._capture and attrs_dict.get("data-id") == self._target_id:
            self._capture = True
            self._depth = 0
            self._found = True
        if self._capture:
            self._chunks.append(self._rebuild_tag(tag, attrs))
            self._depth += 1

    def handle_endtag(self, tag):
        if self._capture:
            self._depth -= 1
            self._chunks.append(f"</{tag}>")
            if self._depth <= 0:
                self._capture = False

    def handle_startendtag(self, tag, attrs):
        attrs_dict = {k: v for k, v in attrs}
        if not self._capture and attrs_dict.get("data-id") == self._target_id:
            self._found = True
            self._chunks.append(self._rebuild_tag(tag, attrs, self_closing=True))
            return
        if self._capture:
            self._chunks.append(self._rebuild_tag(tag, attrs, self_closing=True))

    def handle_data(self, data):
        if self._capture:
            self._chunks.append(data)

    def handle_comment(self, data):
        if self._capture:
            self._chunks.append(f"<!--{data}-->")

    @property
    def snippet(self) -> str | None:
        return "".join(self._chunks) if self._found else None


def extract_snippet(html: str, data_id: str) -> str | None:
    ext = _SnippetExtractor(data_id)
    ext.feed(html)
    return ext.snippet


# ── Component Tree Helpers ────────────────────────────────────────────


def flatten_tree(tree: list[dict]) -> list[dict]:
    """Flatten component tree, skipping body."""
    result = []
    skip = {"body"}

    def walk(node):
        if node.get("tag") not in skip and node.get("id"):
            result.append(node)
        for child in node.get("children", []):
            walk(child)

    for root in tree:
        walk(root)
    return result


def to_pascal_case(name: str) -> str:
    """Convert a component name to PascalCase for filenames."""
    # Remove chars that are invalid in filenames
    cleaned = re.sub(r"[/\\:*?\"<>|]", " ", name)
    words = re.split(r"[\s\-_]+", cleaned)
    return "".join(w.capitalize() for w in words if w)


# ── Story Generators ─────────────────────────────────────────────────


def escape_template_literal(html: str) -> str:
    """Escape backticks and ${} in HTML for JS template literals."""
    return html.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")


def generate_component_story(node: dict, html_snippet: str) -> str:
    """Generate a @storybook/html CSF story for a single component."""
    name = to_pascal_case(node.get("name", node.get("tag", "Unknown")))
    label = node.get("label", "")
    description = node.get("description", "") or label or name
    tag = node.get("tag", "div")
    escaped_html = escape_template_literal(html_snippet)

    return textwrap.dedent(f"""\
        export default {{
          title: "Wireframe/{name}",
          parameters: {{
            docs: {{
              description: {{
                component: "{description}",
              }},
            }},
          }},
          tags: ["autodocs"],
        }};

        /**
         * Default rendering of the {name} component.
         * Original tag: <{tag}>
         */
        export const Default = () => `{escaped_html}`;

        /**
         * Isolated with a max-width container.
         */
        export const Contained = () => `
          <div style="max-width: 800px; margin: 0 auto; padding: 24px;">
            {escaped_html}
          </div>
        `;
    """)


def generate_full_page_story(html_code: str) -> str:
    """Generate a story that renders the entire wireframe page."""
    escaped = escape_template_literal(html_code)

    return textwrap.dedent(f"""\
        export default {{
          title: "Wireframe/FullPage",
          parameters: {{
            layout: "fullscreen",
            docs: {{
              description: {{
                component: "The complete wireframe page as generated.",
              }},
            }},
          }},
          tags: ["autodocs"],
        }};

        /**
         * Full page wireframe rendered in an iframe.
         */
        export const Default = () => {{
          const iframe = document.createElement("iframe");
          iframe.style.width = "100%";
          iframe.style.height = "100vh";
          iframe.style.border = "none";
          iframe.srcdoc = `{escaped}`;
          return iframe;
        }};
    """)


# ── Storybook Project Scaffold ───────────────────────────────────────


def write_storybook_config(out_dir: Path):
    """Write minimal @storybook/html project config."""

    sb_dir = out_dir / ".storybook"
    sb_dir.mkdir(exist_ok=True)

    (sb_dir / "main.js").write_text(textwrap.dedent("""\
        /** @type {import('@storybook/html-vite').StorybookConfig} */
        const config = {
          stories: ["../stories/**/*.stories.@(js|ts)"],
          framework: "@storybook/html-vite",
          addons: ["@storybook/addon-docs"],
        };
        export default config;
    """))

    (sb_dir / "preview.js").write_text(textwrap.dedent("""\
        /** @type {import('@storybook/html').Preview} */
        const preview = {
          parameters: {
            layout: "centered",
            backgrounds: {
              default: "light",
              values: [
                { name: "light", value: "#FAFAFA" },
                { name: "white", value: "#FFFFFF" },
                { name: "dark", value: "#1a1a1a" },
              ],
            },
          },
        };
        export default preview;
    """))

    (out_dir / "package.json").write_text(json.dumps({
        "name": "wireframe-storybook",
        "version": "1.0.0",
        "private": True,
        "scripts": {
            "storybook": "storybook dev -p 6006",
            "build-storybook": "storybook build",
        },
        "devDependencies": {
            "storybook": "^8.6.0",
            "@storybook/html": "^8.6.0",
            "@storybook/html-vite": "^8.6.0",
            "@storybook/addon-docs": "^8.6.0",
        },
    }, indent=2))


# ── Main ──────────────────────────────────────────────────────────────


async def fetch_wireframe(wireframe_id: str) -> dict:
    """Fetch wireframe from MongoDB."""
    from app.database import connect_db, close_db, get_db

    await connect_db()
    try:
        db = get_db()
        doc = await db["wireframes"].find_one({"_id": wireframe_id})
        if not doc:
            print(f"Error: Wireframe '{wireframe_id}' not found in database.")
            sys.exit(1)
        return doc
    finally:
        await close_db()


def run(wireframe_id: str):
    print(f"Wireframe: {wireframe_id}")

    # Fetch from MongoDB
    print("[1/4] Fetching wireframe from database...")
    wireframe = asyncio.run(fetch_wireframe(wireframe_id))

    html_code = wireframe["html_code"]
    component_tree = wireframe["component_tree"]
    prompt = wireframe.get("prompt", "")

    # Flatten tree
    nodes = flatten_tree(component_tree)
    print(f"[2/4] Found {len(nodes)} components in tree")

    # Setup output
    out_dir = OUTPUT_BASE / wireframe_id
    stories_dir = out_dir / "stories"
    stories_dir.mkdir(parents=True, exist_ok=True)

    # Write Storybook config
    print("[3/4] Writing Storybook project config...")
    write_storybook_config(out_dir)

    # Generate stories
    print("[4/4] Generating stories...")
    generated = 0
    skipped = 0

    for node in nodes:
        name = to_pascal_case(node.get("name", "Unknown"))
        data_id = node.get("id", "")

        snippet = extract_snippet(html_code, data_id) if data_id else None

        if not snippet:
            skipped += 1
            continue

        story_code = generate_component_story(node, snippet)
        story_path = stories_dir / f"{name}.stories.js"

        # Handle duplicate names by appending tag
        if story_path.exists():
            story_path = stories_dir / f"{name}_{node.get('tag', 'el')}.stories.js"

        story_path.write_text(story_code, encoding="utf-8")
        generated += 1

    # Full page story
    full_page_story = generate_full_page_story(html_code)
    (stories_dir / "FullPage.stories.js").write_text(full_page_story, encoding="utf-8")

    print(f"\nDone!")
    print(f"  Generated: {generated} component stories + 1 full page story")
    if skipped:
        print(f"  Skipped:   {skipped} (no HTML snippet found)")
    print(f"  Output:    {out_dir}")
    print(f"\nTo run Storybook:")
    print(f"  cd {out_dir}")
    print(f"  npm install")
    print(f"  npm run storybook")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python scripts/generate_html_stories.py <wireframe_id>")
        sys.exit(1)

    run(sys.argv[1])
