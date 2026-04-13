#!/usr/bin/env python3
"""Generate Storybook from a wireframe using shadcn library + LLM.

Pipeline:
  1. Fetch wireframe (HTML + component tree) from MongoDB
  2. For each component in tree:
     a. Match against shadcn-storybook-registry
     b. MATCHED   → use shadcn component + story as-is (no generation needed)
     c. NO MATCH  → LLM generates React .tsx → forgekit generates .stories.tsx
  3. Final output: every component has a real story. Zero raw HTML.

Usage:
    python scripts/generate_storybook.py <wireframe_id>
    python scripts/generate_storybook.py <wireframe_id> --skip-llm
"""

import asyncio
import json
import re
import shutil
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

OUTPUT_BASE = PROJECT_ROOT / "generated_storybook"
SHADCN_CACHE = PROJECT_ROOT / ".shadcn-cache"
SHADCN_REPO = "https://github.com/lloydrichards/shadcn-storybook-registry.git"


# ══════════════════════════════════════════════════════════════════════
# SHADCN INDEX
# ══════════════════════════════════════════════════════════════════════

SHADCN_KEYWORD_MAP = {
    "accordion": ["accordion", "collapsible list", "expandable", "faq"],
    "alert": ["alert", "warning", "notice", "banner"],
    "alert-dialog": ["alert dialog", "confirm", "confirmation"],
    "aspect-ratio": ["aspect ratio", "media frame"],
    "avatar": ["avatar", "profile image", "user image", "user icon", "profile pic"],
    "badge": ["badge", "tag", "chip", "status indicator"],
    "breadcrumb": ["breadcrumb", "navigation path"],
    "button": ["button", "btn", "cta", "action", "submit", "click"],
    "button-group": ["button group", "action group", "toolbar buttons"],
    "calendar": ["calendar", "date picker"],
    "card": ["card", "panel", "tile", "content block", "content card"],
    "carousel": ["carousel", "slider", "slideshow"],
    "chart": ["chart", "graph", "visualization", "analytics"],
    "checkbox": ["checkbox", "check", "tick"],
    "collapsible": ["collapsible", "expandable section"],
    "command": ["command palette", "cmdk"],
    "context-menu": ["context menu", "right click menu"],
    "dialog": ["dialog", "modal", "popup", "overlay"],
    "drawer": ["drawer", "bottom sheet", "slide panel"],
    "dropdown-menu": ["dropdown menu", "options menu", "context dropdown"],
    "hover-card": ["hover card", "preview card"],
    "input": ["input", "text field", "text input", "search bar"],
    "input-group": ["input group", "field group"],
    "input-otp": ["otp", "verification code", "pin input"],
    "item": ["list item"],
    "kbd": ["keyboard shortcut", "hotkey"],
    "label": ["form label"],
    "menubar": ["menubar", "menu bar", "top menu"],
    "navigation-menu": ["navigation menu", "nav menu", "top nav", "main nav"],
    "pagination": ["pagination", "page numbers"],
    "popover": ["popover", "floating panel"],
    "progress": ["progress bar", "loading bar"],
    "radio-group": ["radio", "radio group"],
    "resizable": ["resizable", "splitter"],
    "scroll-area": ["scroll area", "scrollable"],
    "select": ["select", "dropdown select", "picker"],
    "separator": ["separator", "divider"],
    "sheet": ["sheet", "side panel", "slide over"],
    "sidebar": ["sidebar", "side bar", "side nav", "left panel", "channel sidebar"],
    "skeleton": ["skeleton", "loading placeholder"],
    "slider": ["slider", "range slider"],
    "sonner": ["toast", "notification", "snackbar"],
    "spinner": ["spinner", "loader"],
    "switch": ["switch", "toggle switch", "on off"],
    "table": ["table", "data table", "data grid"],
    "tabs": ["tabs", "tab bar", "tab panel"],
    "textarea": ["textarea", "multiline input", "message input", "composer"],
    "toggle": ["toggle button"],
    "toggle-group": ["toggle group"],
    "tooltip": ["tooltip", "hint", "info tip"],
}

TAG_MAP = {
    "input": "input",
    "textarea": "textarea",
    "button": "button",
    "select": "select",
    "table": "table",
    "nav": "navigation-menu",
    "hr": "separator",
}


def ensure_shadcn_cache() -> Path:
    if SHADCN_CACHE.exists() and (SHADCN_CACHE / "bases").exists():
        print("  Using cached shadcn-storybook-registry")
        return SHADCN_CACHE

    print("  Cloning shadcn-storybook-registry (one-time)...")
    if SHADCN_CACHE.exists():
        shutil.rmtree(SHADCN_CACHE)

    result = subprocess.run(
        ["git", "clone", "--depth", "1", SHADCN_REPO, str(SHADCN_CACHE)],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        print(f"  Error cloning: {result.stderr}")
        sys.exit(1)

    print("  Cloned successfully")
    return SHADCN_CACHE


def load_shadcn_index(cache_dir: Path) -> dict[str, dict]:
    components_dir = cache_dir / "bases" / "radix" / "components" / "ui"
    stories_dir = cache_dir / "registry" / "ui"
    index = {}

    for tsx_file in sorted(components_dir.glob("*.tsx")):
        name = tsx_file.stem
        story_dir = stories_dir / f"{name}-story"
        story_file = None
        if story_dir.exists():
            for pattern in [f"{name}-radix.stories.tsx", f"{name}-base.stories.tsx"]:
                candidate = story_dir / pattern
                if candidate.exists():
                    story_file = candidate
                    break
            if not story_file:
                stories = list(story_dir.glob("*.stories.tsx"))
                if stories:
                    story_file = stories[0]

        keywords = SHADCN_KEYWORD_MAP.get(name, [name.replace("-", " ")])
        index[name] = {
            "name": name,
            "component_file": tsx_file,
            "story_file": story_file,
            "keywords": keywords,
        }

    return index


# ══════════════════════════════════════════════════════════════════════
# MATCHER
# ══════════════════════════════════════════════════════════════════════

def _word_overlap_score(searchable_words: set[str], keyword: str) -> float:
    """Score how well a keyword matches based on word overlap.

    Returns a score between 0 and 1. Higher = better match.
    Multi-word keywords need ALL words to match for full score.
    Single words need exact match in the searchable set.
    """
    kw_words = set(keyword.lower().split())
    if not kw_words:
        return 0.0
    matched = kw_words & searchable_words
    return len(matched) / len(kw_words)


def match_component(node: dict, shadcn_index: dict) -> str | None:
    name = (node.get("name", "") or "").lower()
    label = (node.get("label", "") or "").lower()
    description = (node.get("description", "") or "").lower()
    tag = (node.get("tag", "") or "").lower()

    # Build a set of words from all metadata
    searchable = f"{name} {label} {description}"
    words = set(re.split(r"[\s/\-_,]+", searchable)) - {"", "the", "a", "an", "of", "for"}

    # 1. Direct tag match (only for actual semantic HTML tags, not div/span)
    if tag in TAG_MAP and tag not in {"div", "span"} and TAG_MAP[tag] in shadcn_index:
        return TAG_MAP[tag]

    # 2. Word-overlap matching against keywords
    best_match = None
    best_score = 0.0
    min_score = 0.6  # at least 60% of keyword words must match

    for comp_name, comp_info in shadcn_index.items():
        for keyword in comp_info["keywords"]:
            score = _word_overlap_score(words, keyword)
            if score >= min_score and score > best_score:
                best_score = score
                best_match = comp_name

    return best_match


# ══════════════════════════════════════════════════════════════════════
# HTML EXTRACTOR
# ══════════════════════════════════════════════════════════════════════

class _SnippetExtractor(HTMLParser):
    def __init__(self, target_id):
        super().__init__()
        self._target_id = target_id
        self._capture = False
        self._depth = 0
        self._chunks = []
        self._found = False

    @staticmethod
    def _rebuild_tag(tag, attrs, self_closing=False):
        parts = [f"<{tag}"]
        for key, val in attrs:
            if val is None:
                parts.append(f" {key}")
            else:
                parts.append(f' {key}="{val.replace(chr(34), "&quot;")}"')
        parts.append(" />" if self_closing else ">")
        return "".join(parts)

    def handle_starttag(self, tag, attrs):
        d = {k: v for k, v in attrs}
        if not self._capture and d.get("data-id") == self._target_id:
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
        d = {k: v for k, v in attrs}
        if not self._capture and d.get("data-id") == self._target_id:
            self._found = True
            self._chunks.append(self._rebuild_tag(tag, attrs, self_closing=True))
            return
        if self._capture:
            self._chunks.append(self._rebuild_tag(tag, attrs, self_closing=True))

    def handle_data(self, data):
        if self._capture:
            self._chunks.append(data)

    @property
    def snippet(self):
        return "".join(self._chunks) if self._found else None


def extract_snippet(html, data_id):
    ext = _SnippetExtractor(data_id)
    ext.feed(html)
    return ext.snippet


# ══════════════════════════════════════════════════════════════════════
# LLM GENERATOR (for unmatched components only)
# ══════════════════════════════════════════════════════════════════════

BATCH_SIZE = 6          # components per LLM call
MAX_CONCURRENCY = 5     # parallel LLM calls

COMPONENT_GEN_PROMPT = """You are a React component generator. Convert wireframe HTML into real, functional React components.

RULES:
- Modern React functional component with TypeScript + Tailwind CSS.
- The component must be REAL UI — NOT gray wireframe shapes.
- Interpret: gray bars → text, gray rectangles → images/cards, rounded rects → buttons, outlined rects → inputs.
- Infer realistic props from the wireframe structure.
- Export as named export AND default export.
- Include a TypeScript interface for props: {ComponentName}Props.
- Use sensible default prop values.
- No external dependencies beyond React and Tailwind.
- No wireframe colors (#E4E4E7, #A1A1AA) — use Tailwind classes.

You will receive a BATCH of components. Generate code for EACH one.

Response format (strict JSON):
{
  "components": [
    { "name": "ComponentName", "code": "// full .tsx code here" }
  ]
}

Return ONLY valid JSON. No markdown fences."""


def _build_batch_prompt(batch, html_code, page_prompt):
    """Build a single prompt for multiple components."""
    entries = []
    for i, (node, name) in enumerate(batch, 1):
        data_id = node.get("id", "")
        snippet = extract_snippet(html_code, data_id) if data_id else "<!-- no HTML -->"
        if not snippet:
            snippet = "<!-- no HTML -->"
        children = ", ".join(c.get("name", "") for c in node.get("children", [])) or "none"

        entries.append(f"""### Component {i}: {name}
- Tag: {node.get("tag", "div")}
- Label: {node.get("label", "")}
- Description: {node.get("description", "") or node.get("label", "")}
- Children: {children}

```html
{snippet}
```""")

    return f"""Convert each wireframe component below into React + TypeScript + Tailwind.
Page context: {page_prompt}

{"---".join(entries)}"""


async def _generate_batch(client, batch, html_code, page_prompt, semaphore, batch_idx, total_batches, model):
    """Generate components for one batch, respecting concurrency limit."""
    async with semaphore:
        names = [name for _, name in batch]
        print(f"    Batch {batch_idx}/{total_batches}: {', '.join(names[:3])}{'...' if len(names) > 3 else ''}", flush=True)

        try:
            prompt = _build_batch_prompt(batch, html_code, page_prompt)
            raw = await client.chat(COMPONENT_GEN_PROMPT, prompt, model=model)

            # Parse JSON response — strip markdown fences if present
            text = raw.strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1] if "\n" in text else text[3:]
                text = text.rsplit("```", 1)[0]

            data = json.loads(text)

            results = {}
            for item in data.get("components", []):
                results[item["name"]] = item["code"]

            print(f"    Batch {batch_idx}/{total_batches}: done ({len(results)} components)", flush=True)
            return results

        except json.JSONDecodeError as e:
            print(f"    Batch {batch_idx}/{total_batches}: JSON PARSE ERROR — {e}", flush=True)
            return {}
        except Exception as e:
            print(f"    Batch {batch_idx}/{total_batches}: ERROR — {e}", flush=True)
            return {}


async def generate_components_parallel(unmatched_with_names, html_code, page_prompt):
    """Generate all unmatched components using batched parallel LLM calls.

    Returns: dict of {name: code}
    """
    from app.config import get_settings
    from app.services.openrouter import OpenRouterClient

    settings = get_settings()
    client = OpenRouterClient(settings)
    model = settings.default_model

    # Split into batches
    batches = [unmatched_with_names[i:i + BATCH_SIZE] for i in range(0, len(unmatched_with_names), BATCH_SIZE)]
    total = len(batches)

    print(f"  {len(unmatched_with_names)} components → {total} batches (size={BATCH_SIZE}, concurrency={MAX_CONCURRENCY})")

    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

    tasks = [
        asyncio.create_task(
            _generate_batch(client, batch, html_code, page_prompt, semaphore, i + 1, total, model)
        )
        for i, batch in enumerate(batches)
    ]

    all_results = {}
    for coro in asyncio.as_completed(tasks):
        batch_results = await coro
        all_results.update(batch_results)

    return all_results


# ══════════════════════════════════════════════════════════════════════
# FORGEKIT (stories for LLM-generated components)
# ══════════════════════════════════════════════════════════════════════

def run_forgekit(components_dir: Path, stories_dir: Path) -> int:
    tmp_dir = Path(tempfile.mkdtemp(prefix="forgekit_"))
    try:
        src = tmp_dir / "src" / "components"
        src.mkdir(parents=True)

        for f in components_dir.glob("*.tsx"):
            if not f.name.endswith(".stories.tsx"):
                shutil.copy2(f, src / f.name)

        (tmp_dir / "package.json").write_text(json.dumps({
            "name": "sg", "version": "1.0.0", "private": True,
        }))
        (tmp_dir / "storybook-mcp.config.json").write_text(json.dumps({
            "framework": "react",
            "libraries": [{"name": "c", "path": "src/components", "storyTitlePrefix": "Wireframe"}],
            "componentPatterns": ["src/components/**/*.tsx", "!**/*.stories.tsx"],
        }))

        subprocess.run(
            ["npx", "forgekit-storybook-mcp", "--setup", "--force"],
            cwd=tmp_dir, capture_output=True, text=True, timeout=60,
        )
        subprocess.run(
            ["npx", "forgekit-storybook-mcp", "--init-only", "--no-tests", "--no-docs", "--no-preflight", "--force"],
            cwd=tmp_dir, capture_output=True, text=True, timeout=120,
        )

        count = 0
        for sf in src.glob("*.stories.tsx"):
            shutil.copy2(sf, stories_dir / sf.name)
            count += 1
        return count
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════

def flatten_tree(tree):
    result = []
    def walk(n):
        if n.get("tag") != "body" and n.get("id"):
            result.append(n)
        for c in n.get("children", []):
            walk(c)
    for r in tree:
        walk(r)
    return result


def to_pascal(name):
    cleaned = re.sub(r"[/\\:*?\"<>|]", " ", name)
    return "".join(w.capitalize() for w in re.split(r"[\s\-_]+", cleaned) if w)


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════

async def fetch_wireframe(wid):
    from app.database import connect_db, close_db, get_db
    await connect_db()
    try:
        doc = await get_db()["wireframes"].find_one({"_id": wid})
        if not doc:
            print(f"Error: Wireframe '{wid}' not found.")
            sys.exit(1)
        return doc
    finally:
        await close_db()


async def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("wireframe_id")
    parser.add_argument("--skip-llm", action="store_true", help="Only show matches, skip LLM generation")
    args = parser.parse_args()

    wid = args.wireframe_id

    print(f"\n{'='*60}")
    print(f"  STORYBOOK GENERATOR")
    print(f"  Wireframe: {wid}")
    print(f"{'='*60}")

    # ── 1. Fetch wireframe ────────────────────────────────────────────
    print("\n[1/5] Fetching wireframe...")
    wf = await fetch_wireframe(wid)
    html_code = wf["html_code"]
    tree = wf["component_tree"]
    prompt = wf.get("prompt", "")
    nodes = flatten_tree(tree)
    print(f"  {len(nodes)} components in tree")

    # ── 2. Load shadcn ────────────────────────────────────────────────
    print("\n[2/5] Loading shadcn library...")
    cache = ensure_shadcn_cache()
    shadcn = load_shadcn_index(cache)
    print(f"  {len(shadcn)} shadcn components available")

    # ── 3. Match ──────────────────────────────────────────────────────
    print("\n[3/5] Matching components...")
    matched = []   # (node, shadcn_name)
    unmatched = []  # node

    for node in nodes:
        m = match_component(node, shadcn)
        if m and shadcn[m]["story_file"]:
            matched.append((node, m))
        else:
            unmatched.append(node)

    print(f"\n  MATCHED ({len(matched)}) — will use existing shadcn stories:")
    for node, sn in matched:
        print(f"    {node.get('name','?'):30s} → shadcn/{sn}")

    print(f"\n  UNMATCHED ({len(unmatched)}) — need LLM → .tsx → forgekit → .stories.tsx:")
    for node in unmatched:
        print(f"    {node.get('name','?'):30s} ({node.get('tag','?')})")

    # ── 4. Prepare output (clean start) ───────────────────────────────
    out_dir = OUTPUT_BASE / wid
    comp_dir = out_dir / "components"       # LLM-generated .tsx
    stories_dir = out_dir / "stories"       # ALL stories end up here
    shadcn_dir = out_dir / "shadcn"         # shadcn source components (reference)

    # Clean old stories to avoid stale raw-HTML files
    if stories_dir.exists():
        shutil.rmtree(stories_dir)
    if comp_dir.exists():
        shutil.rmtree(comp_dir)
    if shadcn_dir.exists():
        shutil.rmtree(shadcn_dir)

    comp_dir.mkdir(parents=True, exist_ok=True)
    stories_dir.mkdir(exist_ok=True)
    shadcn_dir.mkdir(exist_ok=True)

    # ── 5a. Copy shadcn stories for matched components ────────────────
    print(f"\n[4/5] Copying {len(matched)} shadcn stories...")
    copied_components = set()
    for node, sn in matched:
        info = shadcn[sn]

        # Copy component source (for reference, avoid duplicates)
        if sn not in copied_components:
            if info["component_file"].exists():
                shutil.copy2(info["component_file"], shadcn_dir / f"{sn}.tsx")
            if info["story_file"] and info["story_file"].exists():
                shutil.copy2(info["story_file"], stories_dir / f"{sn}.stories.tsx")
            copied_components.add(sn)

    print(f"  Copied {len(copied_components)} unique shadcn component + story pairs")

    # ── 5b. Generate new components via LLM (batched + parallel) ─────
    if unmatched and not args.skip_llm:
        print(f"\n  Generating {len(unmatched)} components via LLM (batched + parallel)...")

        # Prepare names (handle duplicates)
        seen_names = set()
        unmatched_with_names = []
        for node in unmatched:
            name = to_pascal(node.get("name", "Unknown"))
            if name in seen_names:
                name = f"{name}{node.get('tag', 'El').capitalize()}"
            seen_names.add(name)
            unmatched_with_names.append((node, name))

        results = await generate_components_parallel(unmatched_with_names, html_code, prompt)

        generated = 0
        for node, name in unmatched_with_names:
            code = results.get(name)
            if code:
                (comp_dir / f"{name}.tsx").write_text(code, encoding="utf-8")
                generated += 1

        print(f"  Generated {generated}/{len(unmatched_with_names)} new components")

        # ── 5c. Run forgekit on new components ────────────────────────
        new_count = len(list(comp_dir.glob("*.tsx")))
        if new_count > 0:
            print(f"\n[5/5] Running forgekit on {new_count} new components...")
            new_stories = run_forgekit(comp_dir, stories_dir)
            print(f"  Generated {new_stories} stories via forgekit")
        else:
            print("\n[5/5] No new components to generate stories for")

    elif args.skip_llm:
        print("\n  Skipping LLM generation (--skip-llm)")
        print("\n[5/5] Skipped")
    else:
        print("\n[5/5] All components matched — no LLM needed!")

    # ── Summary ───────────────────────────────────────────────────────
    total_stories = len(list(stories_dir.glob("*.stories.tsx")))
    shadcn_count = len(list(shadcn_dir.glob("*.tsx")))
    new_count = len(list(comp_dir.glob("*.tsx")))

    print(f"\n{'='*60}")
    print(f"  DONE!")
    print(f"{'='*60}")
    print(f"  Output:          {out_dir}")
    print(f"  Shadcn reused:   {shadcn_count} components (in shadcn/)")
    print(f"  LLM generated:   {new_count} components (in components/)")
    print(f"  Total stories:   {total_stories} (in stories/)")
    print(f"  Raw HTML files:  0")
    print(f"\n  {out_dir.name}/")
    print(f"  ├── shadcn/       ← existing shadcn components (reference)")
    print(f"  ├── components/   ← new LLM-generated components")
    print(f"  └── stories/      ← ALL stories (shadcn + forgekit, no raw HTML)")


if __name__ == "__main__":
    asyncio.run(main())
