"""Storybook Agent with plan/approval flow for multi-story generation.

Flow (all runs inside an E2B sandbox using git clones, no Docker):
  1. Plan phase: clone the storybook template repo + user's repo into the
     E2B sandbox, scan existing stories, generate proposed files via LLM,
     emit diffs + approval_token.
  2. Approve: apply files to the template repo, sync them to the user's
     repo, commit and push to the user's GitHub repo.
  3. Reject: delete the saved plan (no cleanup needed — sandbox stays).
"""

import asyncio
import difflib
import json
import logging
import os
import re
import httpx
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.config import get_settings
from app.services.e2b_git_session import E2BGitSession
from app.services.wireframe_store import get_wireframe

# Only one session type now: E2B Git
Session = E2BGitSession
OUTPUT_BASE = Path("generated_storybook")


async def _session_exec(session: Session, command: str, workdir: str = "/workspace") -> tuple[str, int]:
    return await session.exec(command, workdir)


async def _session_get_file(session: Session, path: str) -> tuple[str, bool]:
    return await session.get_file(path)


async def _session_put_file(session: Session, path: str, content: str) -> bool:
    return await session.put_file(path, content)


async def _session_stop(session: Session, commit_changes: bool = True):
    await session.stop(commit_changes)

logger = logging.getLogger(__name__)

PLAN_DIR = OUTPUT_BASE / "_storybook_plans"
MAX_MISSING_FOR_PROMPT = 12
MAX_SNIPPET_LENGTH = 1200
STRUCTURAL_SKIP_TAGS = {"html", "head", "body"}
MAX_STORYBOOK_SAMPLES = 4
MAX_STORYBOOK_SAMPLE_CHARS = 5000
MAX_DIFF_PREVIEW_FILES = 25
MAX_DIFF_PREVIEW_CHARS = 12000
MAX_IMPORT_SCAN_FILES = 6
POSSIBLE_STORY_FOLDER_SUFFIXES = ("-story", "-stories", ".story", ".stories")
AIDER_PATCH_PATH = "/tmp/aider_apply_patch.txt"
AIDER_DEFAULT_MODEL = "openai/gpt-4o-mini"
GENERATION_CONCURRENCY = 4


@dataclass
class AgentEvent:
    type: str
    content: str = ""
    data: dict[str, Any] | None = None


class _SnippetExtractor(HTMLParser):
    """Extract outer HTML for an element matching data-id."""

    def __init__(self, target_id: str):
        super().__init__()
        self._target = target_id
        self._depth = 0
        self._chunks: list[str] = []
        self.found = False

    def _is_target(self, attrs):
        return dict(attrs).get("data-id") == self._target

    def handle_starttag(self, tag, attrs):
        if not self._depth and self._is_target(attrs):
            self.found = True
            self._depth = 1
            self._chunks.append(self.get_starttag_text() or f"<{tag}>")
        elif self._depth:
            self._chunks.append(self.get_starttag_text() or f"<{tag}>")
            self._depth += 1

    def handle_endtag(self, tag):
        if self._depth:
            self._chunks.append(f"</{tag}>")
            self._depth -= 1

    def handle_startendtag(self, tag, attrs):
        if not self._depth and self._is_target(attrs):
            self.found = True
            self._chunks.append(self.get_starttag_text() or f"<{tag} />")
        elif self._depth:
            self._chunks.append(self.get_starttag_text() or f"<{tag} />")

    def handle_data(self, data):
        if self._depth:
            self._chunks.append(data)


def _extract_snippet(html: str, data_id: str) -> str:
    if not html or not data_id:
        return ""
    extractor = _SnippetExtractor(data_id)
    extractor.feed(html)
    if not extractor.found:
        return ""
    snippet = "".join(extractor._chunks).strip()
    return _truncate(snippet, MAX_SNIPPET_LENGTH, "<!-- truncated -->")


async def _scan_context(session: Session) -> tuple[list[str], list[str]]:
    """Return (story_files, component_files) found in the container workspace."""
    stories_raw, _ = await _session_exec(session,
        "find /workspace -not -path '*/node_modules/*' -name '*.stories.tsx' 2>/dev/null | sort"
    )
    components_raw, _ = await _session_exec(session,
        "find /workspace -not -path '*/node_modules/*' -name '*.tsx' ! -name '*.stories.tsx' "
        "2>/dev/null | sort"
    )
    story_files = [line.strip() for line in stories_raw.splitlines() if line.strip()]
    component_files = [line.strip() for line in components_raw.splitlines() if line.strip()]
    return story_files, component_files


def _truncate(text: str, limit: int, suffix: str) -> str:
    return text if len(text) <= limit else text[:limit] + "\n" + suffix


def _normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _to_pascal_case(value: str) -> str:
    parts = re.split(r"[^a-zA-Z0-9]+", value or "")
    name = "".join(part[:1].upper() + part[1:] for part in parts if part)
    if not name:
        name = "Component"
    if name[0].isdigit():
        name = f"C{name}"
    return name


def _to_kebab_case(value: str) -> str:
    value = value or ""
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", value)
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    if not value:
        return "component"
    if value[0].isdigit():
        value = f"c-{value}"
    return value


def _apply_naming_case(kebab: str, case: str) -> str:
    if case == "pascal":
        return _to_pascal_case(kebab)
    if case == "snake":
        return kebab.replace("-", "_")
    return kebab


def _strip_variant_suffix(stem: str, variant_suffixes: list[str] | None) -> str:
    for suffix in variant_suffixes or []:
        if suffix and stem.endswith(f"-{suffix}"):
            return stem[: -(len(suffix) + 1)]
    return stem


def _story_stem(path: str) -> str:
    return re.sub(r"\.stories\.[jt]sx?$", "", Path(path).name, flags=re.IGNORECASE)


def _story_key_from_path(path: str, variant_suffixes: list[str] | None = None) -> str:
    return _normalize_key(_strip_variant_suffix(_story_stem(path), variant_suffixes))


def _relative_workspace_path(absolute: str) -> str:
    path = (absolute or "").strip()
    if path.startswith("/workspace/"):
        return path[len("/workspace/"):]
    return "" if path == "/workspace" else path.lstrip("/")


def _detect_naming_case(names: list[str]) -> str:
    counts: Counter = Counter()
    for name in filter(None, names):
        if "_" in name:
            counts["snake"] += 1
        elif "-" in name or not (name[:1].isupper() or re.search(r"[a-z][A-Z]", name)):
            counts["kebab"] += 1
        else:
            counts["pascal"] += 1
    return counts.most_common(1)[0][0] if counts else "kebab"


def _detect_story_folder_suffix(story_files: list[str]) -> str:
    folder_names = [Path(p).parent.name for p in story_files if p]
    if not folder_names:
        return ""
    threshold = max(2, len(folder_names) // 2)
    for suffix in POSSIBLE_STORY_FOLDER_SUFFIXES:
        if sum(1 for n in folder_names if n.endswith(suffix) and n != suffix.lstrip(".-")) >= threshold:
            return suffix
    return ""


def _detect_variant_suffixes(story_files: list[str]) -> list[str]:
    """Return ['base','radix']-style suffixes if matched pairs are detected."""
    stems_by_folder: dict[str, list[str]] = {}
    for path in story_files:
        p = Path(path)
        stems_by_folder.setdefault(str(p.parent), []).append(_story_stem(path))

    suffix_counts: Counter = Counter()
    paired = 0
    for stems in stems_by_folder.values():
        found_here: set[str] = set()
        for stem in stems:
            m = re.match(r"^(.+)-([a-zA-Z0-9]+)$", stem)
            if m and any(s != stem and s.startswith(f"{m.group(1)}-") for s in stems):
                found_here.add(m.group(2))
        if len(found_here) >= 2:
            paired += 1
            suffix_counts.update(found_here)

    if paired == 0 or len(suffix_counts) < 2:
        return [""]
    return sorted(s for s, _ in suffix_counts.most_common(2))


def _most_common_parent(paths: list[str], grandparent_when=None) -> str:
    if not paths:
        return ""
    bases = []
    for p in paths:
        parent = Path(p).parent
        bases.append(str(parent.parent if grandparent_when and grandparent_when(parent) else parent))
    return _relative_workspace_path(Counter(bases).most_common(1)[0][0])


def _detect_stories_base_dir(story_files: list[str], story_folder_suffix: str) -> str:
    cond = (lambda p: p.name.endswith(story_folder_suffix)) if story_folder_suffix else None
    return _most_common_parent(story_files, cond)


def _detect_components_dir(component_files: list[str]) -> str:
    return _most_common_parent(component_files)


_IMPORT_RE = re.compile(r'import\s+(?:\{[^}]+\}|\w+)\s+from\s+["\']([^"\']+)["\']')


async def _detect_import_alias(
    session: Session,
    story_files: list[str],
) -> str | None:
    alias_counts: Counter = Counter()
    for story_file in story_files[:MAX_IMPORT_SCAN_FILES]:
        content, exists = await _session_get_file(session, story_file)
        if not exists:
            continue
        for match in _IMPORT_RE.finditer(content):
            src = match.group(1)
            if not src or src.startswith(".") or src.startswith("@storybook"):
                continue
            prefix = src.rsplit("/", 1)[0]
            if prefix:
                alias_counts[prefix] += 1
    if not alias_counts:
        return None
    return alias_counts.most_common(1)[0][0]


@dataclass
class StorybookLayout:
    stories_base_dir: str
    components_dir: str
    story_folder_suffix: str
    variant_suffixes: list[str]
    naming_case: str
    import_alias: str | None

    def story_path(self, kebab: str, variant: str) -> str:
        name = _apply_naming_case(kebab, self.naming_case)
        stem = f"{name}-{variant}" if variant else name
        if self.story_folder_suffix:
            folder = f"{name}{self.story_folder_suffix}"
            return f"{self.stories_base_dir}/{folder}/{stem}.stories.tsx"
        return f"{self.stories_base_dir}/{stem}.stories.tsx"

    def component_path(self, kebab: str) -> str:
        name = _apply_naming_case(kebab, self.naming_case)
        return f"{self.components_dir}/{name}.tsx"

    def to_dict(self) -> dict[str, Any]:
        return {
            "stories_base_dir": self.stories_base_dir,
            "components_dir": self.components_dir,
            "story_folder_suffix": self.story_folder_suffix,
            "variant_suffixes": self.variant_suffixes,
            "naming_case": self.naming_case,
            "component_import_alias": self.import_alias,
        }

    def to_summary(self) -> str:
        variants = ", ".join(self.variant_suffixes) if self.variant_suffixes != [""] else "(single)"
        return (
            f"stories_base_dir={self.stories_base_dir or '(?)'}; "
            f"components_dir={self.components_dir or '(?)'}; "
            f"folder_suffix={self.story_folder_suffix or '(flat)'}; "
            f"variants={variants}; case={self.naming_case}; "
            f"alias={self.import_alias or '(relative)'}"
        )


async def _detect_layout_profile(
    session: Session,
    story_files: list[str],
    component_files: list[str],
) -> StorybookLayout:
    variants = _detect_variant_suffixes(story_files)
    folder_suffix = _detect_story_folder_suffix(story_files)
    story_stems = [_strip_variant_suffix(_story_stem(p), variants) for p in story_files]
    component_stems = [Path(p).stem for p in component_files]
    return StorybookLayout(
        stories_base_dir=_detect_stories_base_dir(story_files, folder_suffix),
        components_dir=_detect_components_dir(component_files),
        story_folder_suffix=folder_suffix,
        variant_suffixes=variants,
        naming_case=_detect_naming_case(story_stems + component_stems),
        import_alias=await _detect_import_alias(session, story_files),
    )


def _flatten_component_tree(component_tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def walk(node):
        if not isinstance(node, dict):
            return
        yield node
        for child in node.get("children") or []:
            yield from walk(child)
    return [n for root in component_tree or [] for n in walk(root)]


def _derive_required_components(
    html_code: str,
    component_tree: list[dict[str, Any]],
    layout: StorybookLayout,
) -> list[dict[str, Any]]:
    """Build the list of components that should have stories.

    Paths are composed from the detected `layout` profile so we mirror the
    project's real folder structure, naming case, and variant convention.
    """
    required: list[dict[str, Any]] = []
    name_counts: dict[str, int] = {}
    variants = layout.variant_suffixes if layout.variant_suffixes else [""]

    for node in _flatten_component_tree(component_tree):
        tag = str(node.get("tag", "") or "").lower()
        node_id = str(node.get("id", "") or "")
        label = str(node.get("label", "") or "")
        description = str(node.get("description", "") or "")

        if tag in STRUCTURAL_SKIP_TAGS:
            continue

        if not node_id and not label and tag in {
            "main", "section", "article", "header", "footer", "nav", "aside", "div"
        }:
            continue

        raw_name = str(node.get("name") or label or tag or "component")
        base_kebab = _to_kebab_case(raw_name)
        count = name_counts.get(base_kebab, 0) + 1
        name_counts[base_kebab] = count
        kebab = base_kebab if count == 1 else f"{base_kebab}-{count}"

        component_name = _to_pascal_case(kebab)
        story_files = [
            {"variant": v, "path": layout.story_path(kebab, v)}
            for v in variants
        ]

        required.append(
            {
                "component_name": component_name,
                "kebab_name": kebab,
                "component_file": layout.component_path(kebab),
                "story_files": story_files,
                "node_id": node_id,
                "tag": tag,
                "label": label,
                "description": description,
                "html_snippet": _extract_snippet(html_code, node_id),
            }
        )

    return required


def _save_plan(plan: dict[str, Any]) -> str:
    PLAN_DIR.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    plan["approval_token"] = token
    (PLAN_DIR / f"{token}.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    return token


def _load_plan(token: str) -> dict[str, Any] | None:
    path = PLAN_DIR / f"{token}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logger.warning("Invalid approval plan file: %s", path)
        return None


def _delete_plan(token: str) -> None:
    path = PLAN_DIR / f"{token}.json"
    try:
        path.unlink(missing_ok=True)
    except Exception:
        logger.exception("Failed to delete approval plan %s", token)


async def _snapshot_workspace_tsx(session: Session) -> set[str]:
    files_raw, _ = await _session_exec(session,
        "find /workspace -not -path '*/node_modules/*' -name '*.tsx' 2>/dev/null | sort"
    )
    return {line.strip() for line in files_raw.splitlines() if line.strip()}


async def _read_file_as_sample(session: Session, path: str, samples: dict[str, str]) -> None:
    content, exists = await _session_get_file(session, path)
    if exists:
        samples[path] = _truncate(content.strip(), MAX_STORYBOOK_SAMPLE_CHARS, "// truncated")


async def _read_storybook_samples(
    session: Session,
    story_files: list[str],
    component_files: list[str],
    layout: StorybookLayout,
) -> dict[str, str]:
    """Return a matched reference set: one component + its story variants."""
    samples: dict[str, str] = {}
    suffixes = [s for s in layout.variant_suffixes if s]

    stories_by_key: dict[str, list[str]] = {}
    for path in story_files:
        key = _strip_variant_suffix(_story_stem(path), suffixes)
        stories_by_key.setdefault(key, []).append(path)

    matched = next(
        ((k, v) for k, v in stories_by_key.items() if len(v) >= max(1, len(suffixes))),
        None,
    )
    if matched is None:
        for story_file in story_files[:MAX_STORYBOOK_SAMPLES]:
            await _read_file_as_sample(session, story_file, samples)
        return samples

    key, selected = matched
    for story_path in selected[:MAX_STORYBOOK_SAMPLES]:
        await _read_file_as_sample(session, story_path, samples)

    key_norm = _normalize_key(key)
    for component_path in component_files:
        if _normalize_key(Path(component_path).stem) == key_norm:
            await _read_file_as_sample(session, component_path, samples)
            break
    return samples


def _build_unified_diff(old_content: str, new_content: str, relative_path: str, is_new: bool) -> str:
    return "".join(difflib.unified_diff(
        old_content.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile="/dev/null" if is_new else f"a/{relative_path}",
        tofile=f"b/{relative_path}",
        n=3,
    ))


async def _prepare_generated_change_preview(
    session: Session,
    generated_files: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (changed_entries, unchanged_paths).

    Fast path: check existence of all files in ONE batched shell command
    (no per-file reads). Status is 'created' if the file doesn't exist,
    'updated' otherwise. Full diffs are skipped for performance —
    unified_diff is expensive and was causing the E2B connection to drop
    during long sequential reads.
    """
    changed_entries: list[dict[str, Any]] = []
    unchanged_paths: list[str] = []

    if not generated_files:
        return changed_entries, unchanged_paths

    # Batch existence check: one command to list which files exist
    paths = [g["path"] for g in generated_files if isinstance(g, dict)]
    test_cmds = [
        f"if [ -f /workspace/{p} ]; then echo 'E:{p}'; else echo 'N:{p}'; fi"
        for p in paths
    ]
    # Split into chunks of 50 to avoid huge command lines
    exists_map: dict[str, bool] = {}
    CHUNK = 50
    for i in range(0, len(test_cmds), CHUNK):
        chunk = test_cmds[i:i + CHUNK]
        script = " ; ".join(chunk)
        try:
            out, _ = await _session_exec(session, script)
            for line in out.splitlines():
                line = line.strip()
                if line.startswith("E:"):
                    exists_map[line[2:]] = True
                elif line.startswith("N:"):
                    exists_map[line[2:]] = False
        except Exception as exc:
            logger.warning("Batch existence check failed for chunk %d: %s", i, exc)
            # Assume new on failure
            for p in paths[i:i + CHUNK]:
                exists_map.setdefault(p, False)

    for generated in generated_files:
        if not isinstance(generated, dict):
            continue
        relative_path = generated["path"]
        exists = exists_map.get(relative_path, False)
        status = "updated" if exists else "created"
        changed_entries.append(
            {
                "path": relative_path,
                "status": status,
                "diff": "",  # skip full diff to save E2B round trips
            }
        )

    return changed_entries, unchanged_paths


def _normalize_generated_file_path(path: str) -> str:
    normalized = (path or "").replace("\\", "/").strip()
    normalized = normalized.lstrip("/")
    normalized = re.sub(r"/+", "/", normalized)
    if not normalized or normalized.startswith("../") or "/../" in normalized:
        return ""
    return normalized


async def _request_storybook_generation(
    endpoint_url: str,
    timeout_seconds: float,
    missing_components: list[dict[str, Any]],
    layout_profile: dict[str, Any],
    reference_samples: dict[str, str],
) -> list[dict[str, str]]:
    payload = {
        "missing_components": missing_components,
        "layout_profile": layout_profile,
        "reference_samples": reference_samples,
    }
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        response = await client.post(endpoint_url, json=payload)

    if response.status_code != 200:
        raise RuntimeError(
            f"Storybook generation endpoint failed ({response.status_code}): {response.text[:300]}"
        )

    data = response.json()
    raw = data.get("generated_files") or data.get("files") or []
    if not isinstance(raw, list):
        raise RuntimeError("Storybook generation endpoint returned invalid file list")

    generated: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        path = _normalize_generated_file_path(str(item.get("path") or ""))
        content = str(item.get("content") or "")
        if path and content:
            generated.append({"path": path, "content": content})
    return generated


async def _load_wireframe_payload(wireframe_id: str) -> tuple[str, list[dict[str, Any]]] | None:
    doc = await get_wireframe(wireframe_id)
    if not doc:
        return None
    tree = doc.get("component_tree") or []
    return str(doc.get("html_code") or ""), tree if isinstance(tree, list) else []


def _msg(content: str) -> AgentEvent:
    return AgentEvent(type="message", content=content)


def _err(content: str) -> AgentEvent:
    return AgentEvent(type="error", content=content)


async def _build_aider_patch(
    session: Session,
    generated_files: list[dict[str, Any]],
) -> tuple[str, list[str], list[str]]:
    """Build an aider SEARCH/REPLACE patch for approved files.

    For existing files we capture their current container content as the
    SEARCH block so aider treats it as an update. For new files the SEARCH
    block is empty, which tells aider to create the file. Returns
    (patch_text, existing_paths, new_paths) — existing_paths need to be
    listed on the aider CLI so aider already has them in chat context.
    """
    blocks: list[str] = []
    existing_paths: list[str] = []
    new_paths: list[str] = []

    for generated in generated_files:
        if not isinstance(generated, dict):
            continue
        relative_path = _normalize_generated_file_path(str(generated.get("path") or ""))
        new_content = str(generated.get("content") or "")
        if not relative_path or not new_content:
            continue

        existing_content, exists = await _session_get_file(session, f"/workspace/{relative_path}")
        if exists:
            existing_paths.append(relative_path)
            search_block = existing_content
        else:
            new_paths.append(relative_path)
            search_block = ""

        if search_block and not search_block.endswith("\n"):
            search_block += "\n"
        if not new_content.endswith("\n"):
            new_content += "\n"

        blocks.append(
            f"{relative_path}\n"
            "<<<<<<< SEARCH\n"
            f"{search_block}"
            "=======\n"
            f"{new_content}"
            ">>>>>>> REPLACE\n"
        )

    return "\n".join(blocks), existing_paths, new_paths


async def _run_aider_apply(
    session: Session,
    patch_text: str,
    existing_paths: list[str],
    api_key: str,
    model: str,
):
    """Stage the patch inside the container and run `aider --apply` on it.

    Streams aider's stdout line-by-line as `message` events so the output
    surfaces in both the SSE stream and the Python logger.
    """
    if not await _session_put_file(session, AIDER_PATCH_PATH, patch_text):
        yield _err("Failed to stage aider patch file inside container")
        return

    aider_shell_cmd = (
        f"OPENROUTER_API_KEY={api_key} "
        f"OPENAI_API_KEY={api_key} "
        f"OPENAI_API_BASE=https://openrouter.ai/api/v1 "
        f"aider --model {model} "
        f"--openai-api-base https://openrouter.ai/api/v1 "
        f"--apply {AIDER_PATCH_PATH} "
        f"--no-git --no-auto-commits --no-pretty --yes-always "
        + " ".join(existing_paths)
    )

    logger.info(
        "Running aider --apply in E2B sandbox with %d existing file(s)",
        len(existing_paths),
    )
    yield _msg(
        f"Running aider --apply ({len(existing_paths)} existing file(s) in "
        f"context, patch staged at {AIDER_PATCH_PATH})..."
    )

    try:
        output, rc = await session.exec(aider_shell_cmd)
        for line in output.splitlines():
            if line.strip():
                logger.info("aider: %s", line)
                yield _msg(f"[aider] {line}")
        if rc != 0:
            yield _err(f"aider exited with code {rc}")
        else:
            yield _msg("aider --apply finished successfully.")
    except Exception as exc:
        logger.exception("aider --apply failed")
        yield _err(f"aider --apply failed: {exc}")


async def run_storybook_agent(
    e2b_session: E2BGitSession,
    wireframe_id: str | None = None,
    approve_changes: bool = False,
    reject_changes: bool = False,
    approval_token: str | None = None,
):
    """Plan or apply Storybook generation in an E2B sandbox.

    Plan phase: clone the storybook template repo + the user's repo into
    the E2B sandbox, scan existing stories, generate proposed files via
    LLM, emit ``approval_required`` with diffs.
    Apply phase: write the approved files into the template repo, then
    sync them to the user's repo and push to GitHub.
    Reject phase: delete the saved plan.
    """
    # ── Reject phase ─────────────────────────────────────────────────
    if reject_changes:
        if not approval_token:
            yield _err("approval_token is required when reject_changes=true")
            return

        plan = _load_plan(approval_token)
        if not plan:
            yield _err("Invalid or expired approval_token")
            return

        _delete_plan(approval_token)
        yield AgentEvent(
            type="result",
            content="Changes rejected. Plan deleted.",
        )
        return

    # ── Apply phase ──────────────────────────────────────────────────
    if approve_changes:
        if not approval_token:
            yield _err("approval_token is required when approve_changes=true")
            return

        plan = _load_plan(approval_token)
        if not plan:
            yield _err("Invalid or expired approval_token")
            return

        generated_files = plan.get("generated_files") or []
        if not isinstance(generated_files, list) or not generated_files:
            yield _err("Approval plan has no generated files to apply")
            return

        relevant_story_files = plan.get("relevant_existing_story_files") or []
        relevant_component_files = plan.get("relevant_existing_component_files") or []

        session = e2b_session
        yield _msg("Preparing E2B workspace (cloning template + user repos if needed)...")
        await session.start()

        try:
            # Ensure files are in the sandbox user dir (idempotent — files
            # may already be there from the plan phase, but re-do in case the
            # sandbox was restarted between plan and apply).
            yield _msg("Ensuring files are staged in sandbox workspace...")
            await session.copy_scaffold_to_sandbox()

            relevant_paths = relevant_story_files + relevant_component_files
            if relevant_paths:
                await session.copy_template_files_to_user_repo(relevant_paths)

            written = 0
            for f in generated_files:
                if not isinstance(f, dict):
                    continue
                rel_path = _normalize_generated_file_path(str(f.get("path") or ""))
                content = str(f.get("content") or "")
                if not rel_path or not content:
                    continue
                if await session.put_file_in_user_repo(rel_path, content):
                    written += 1

            yield _msg(
                f"Staged {written} generated + {len(relevant_paths)} existing file(s) in sandbox."
            )

            # List all changed files in the user repo (staged vs git HEAD)
            try:
                changed_files = await session.list_changed_files()
            except Exception:
                changed_files = []

            # Commit and push to user's GitHub repo
            yield _msg(
                f"Committing and pushing {len(changed_files)} file(s) to user's GitHub repo..."
            )
            sync_result = None
            try:
                sync_result = await session.commit_and_push_user_repo(
                    f"Add storybook files for wireframe {session.wireframe_id}"
                )
            except Exception as exc:
                logger.exception("Failed to push to user's repo")
                yield _err(f"Push to user repo failed: {exc}")

            yield _msg("Storybook files applied successfully.")
            yield AgentEvent(
                type="result",
                content="Storybook files applied and pushed to GitHub."
                        if sync_result else "Storybook files applied.",
                data={
                    "written_count": written,
                    "copied_existing_count": len(relevant_paths),
                    "changed_files": changed_files,
                    "changed_count": len(changed_files),
                    "pushed": sync_result,
                },
            )
        finally:
            _delete_plan(approval_token)

        return

    # ── Plan phase ───────────────────────────────────────────────────
    if not wireframe_id:
        yield _err("wireframe_id is required for the plan phase")
        return

    yield _msg(f"Loading wireframe {wireframe_id} from storage...")
    loaded = await _load_wireframe_payload(wireframe_id)
    if not loaded:
        yield _err(f"Wireframe not found: {wireframe_id}")
        return
    html_code, component_tree = loaded
    if not html_code or not component_tree:
        yield _err(f"Wireframe {wireframe_id} has no html_code or component_tree")
        return

    session = e2b_session
    yield _msg(f"Cloning template repo ({session.template_repo}) and user repo into E2B sandbox...")
    try:
        await session.start()
    except Exception as exc:
        yield _err(f"Failed to prepare E2B sandbox: {exc}")
        return

    try:
        yield _msg("Scanning existing Storybook files in template repo...")
        story_files, component_files = await _scan_context(session)
        if not story_files and not component_files:
            yield _err(
                "Container has no existing stories or components — layout cannot be "
                "inferred. Seed the image with at least one component/story pair first."
            )
            return

        layout = await _detect_layout_profile(session, story_files, component_files)
        layout_dict = layout.to_dict()
        yield _msg(f"Detected layout: {layout.to_summary()}")

        required = _derive_required_components(html_code, component_tree, layout=layout)
        if not required:
            yield _err("Could not derive any components from component_tree. Nothing to generate.")
            return

        # Emit the app stories list EARLY so the UI sidebar can populate it
        # before generation finishes. This is the list of stories that will
        # exist in the user's app (regardless of whether they're new or existing).
        early_stories = []
        for item in required:
            kebab = item.get("kebab_name", "")
            name = item.get("component_name", kebab)
            for sf in item.get("story_files", []):
                early_stories.append({
                    "kebab_name": kebab,
                    "component_name": name,
                    "path": sf.get("path", ""),
                    "variant": sf.get("variant", ""),
                })
        yield AgentEvent(
            type="app_stories",
            data={"stories": early_stories},
        )

        # (The scaffold + storybook dev server are started later, after
        # we've identified and copied the relevant existing stories into
        # the user dir. Starting storybook too early gives an empty sidebar.)

        existing_keys = {_story_key_from_path(p, layout.variant_suffixes) for p in story_files}

        # Build a base-name set by stripping trailing dedup digits from
        # existing story keys (e.g. "help2" → "help") so we can fuzzy-match
        # components whose numbering changes between runs.
        existing_base_keys = {re.sub(r"\d+$", "", k) for k in existing_keys}

        # Also build a set of existing component file stems.
        existing_component_keys = {
            _normalize_key(Path(p).stem) for p in component_files
        }
        existing_component_base_keys = {re.sub(r"\d+$", "", k) for k in existing_component_keys}

        def _is_already_covered(item: dict[str, Any]) -> bool:
            key = _normalize_key(item["kebab_name"])
            base_key = re.sub(r"\d+$", "", key)
            # Exact match against existing story keys
            if key in existing_keys:
                return True
            # Fuzzy: strip dedup digits from both sides
            if base_key in existing_base_keys:
                return True
            # Component file already exists
            if key in existing_component_keys or base_key in existing_component_base_keys:
                return True
            return False

        missing_components = [
            item for item in required
            if not _is_already_covered(item)
        ]

        # Collect existing story + component file paths that are RELEVANT to
        # the wireframe (so we only push those, not the entire template).
        required_keys = {_normalize_key(item["kebab_name"]) for item in required}
        required_base_keys = {re.sub(r"\d+$", "", k) for k in required_keys}

        def _path_matches_required(path: str, suffixes: list[str]) -> bool:
            stem_key = _story_key_from_path(path, suffixes)
            base = re.sub(r"\d+$", "", stem_key)
            return (
                stem_key in required_keys
                or base in required_keys
                or stem_key in required_base_keys
                or base in required_base_keys
            )

        relevant_story_files = [
            p for p in story_files
            if _path_matches_required(p, layout.variant_suffixes)
        ]
        relevant_component_files = [
            p for p in component_files
            if _normalize_key(Path(p).stem) in required_keys
            or re.sub(r"\d+$", "", _normalize_key(Path(p).stem)) in required_keys
        ]

        # ── Set up sandbox user dir for live preview ──
        # Copy the framework scaffold + relevant existing stories into the
        # user dir BEFORE starting storybook so the preview isn't empty.
        yield _msg("Copying scaffold into sandbox workspace...")
        try:
            await session.copy_scaffold_to_sandbox()
            if relevant_story_files or relevant_component_files:
                yield _msg(
                    f"Copying {len(relevant_story_files) + len(relevant_component_files)} "
                    f"existing relevant file(s) from template..."
                )
                await session.copy_template_files_to_user_repo(
                    relevant_story_files + relevant_component_files
                )
            yield _msg("Scaffold + existing stories ready in sandbox.")
            await session.start_storybook_dev_background()
            yield _msg("Storybook dev server starting in background...")
            # Emit preview URL immediately — the browser iframe auto-retries.
            try:
                preview_url_early = await session.e2b.get_port_url(session.sandbox_id, 6006)
                yield AgentEvent(
                    type="preview_ready",
                    data={"url": preview_url_early, "port": 6006},
                )
                yield _msg(f"Preview URL: {preview_url_early} (loading...)")
            except Exception as url_exc:
                logger.warning("Failed to get preview URL early: %s", url_exc)
        except Exception as exc:
            logger.warning("Scaffold setup / dev server start failed: %s", exc)
            yield _msg(f"Warning: scaffold setup failed: {exc}")

        if not missing_components:
            yield AgentEvent(
                type="result",
                content="All required stories already exist. No Storybook generation needed.",
                data={
                    "required_components": len(required),
                    "existing_stories": len(story_files),
                    "missing_components": 0,
                    "layout_profile": layout_dict,
                },
            )
            return

        settings = get_settings()
        endpoint_url = settings.storybook_generation_endpoint
        endpoint_timeout = settings.storybook_generation_timeout

        yield _msg(f"Generating proposed storybook files for {len(missing_components)} missing components...")

        reference_samples = await _read_storybook_samples(session, story_files, component_files, layout)
        yield _msg(f"Selected {len(reference_samples)} reference sample file(s) for the generator.")

        aggregated: dict[str, str] = {}
        remaining = list(missing_components)
        max_retries = 2

        for attempt in range(1, max_retries + 1):
            if not remaining:
                break

            batches = [
                remaining[i:i + MAX_MISSING_FOR_PROMPT]
                for i in range(0, len(remaining), MAX_MISSING_FOR_PROMPT)
            ]
            semaphore = asyncio.Semaphore(GENERATION_CONCURRENCY)

            async def run_batch(index: int, batch: list[dict[str, Any]]):
                async with semaphore:
                    result = await _request_storybook_generation(
                        endpoint_url=endpoint_url,
                        timeout_seconds=endpoint_timeout,
                        missing_components=batch,
                        layout_profile=layout_dict,
                        reference_samples=reference_samples,
                    )
                return index, result

            tasks = [asyncio.create_task(run_batch(i, b)) for i, b in enumerate(batches, start=1)]
            attempt_label = f"(attempt {attempt}/{max_retries})" if max_retries > 1 else ""
            yield _msg(
                f"Dispatching {len(batches)} generation batch(es) with "
                f"concurrency={GENERATION_CONCURRENCY} {attempt_label}..."
            )

            try:
                batch_completed = 0
                for coro in asyncio.as_completed(tasks):
                    batch_index, generated = await coro
                    batch_completed += 1
                    if not generated:
                        yield _msg(f"Batch {batch_index}/{len(batches)} returned no files")
                        continue
                    for item in generated:
                        aggregated[item["path"]] = item["content"]
                    yield _msg(
                        f"Batch {batch_index}/{len(batches)} complete "
                        f"({batch_completed}/{len(batches)} done, {len(generated)} files)"
                    )
            except Exception as exc:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                yield _err(f"Generation failed: {exc}")
                return

            # Check which components still have no generated files
            generated_keys = {_normalize_key(Path(p).stem) for p in aggregated}
            generated_base_keys = {re.sub(r"\d+$", "", k) for k in generated_keys}
            still_missing = [
                comp for comp in remaining
                if _normalize_key(comp["kebab_name"]) not in generated_keys
                and re.sub(r"\d+$", "", _normalize_key(comp["kebab_name"])) not in generated_base_keys
            ]

            if still_missing and attempt < max_retries:
                yield _msg(
                    f"LLM skipped {len(still_missing)} component(s), retrying: "
                    + ", ".join(c["kebab_name"] for c in still_missing[:10])
                )
                remaining = still_missing
            else:
                if still_missing:
                    yield _msg(
                        f"Warning: {len(still_missing)} component(s) not generated after "
                        f"{attempt} attempt(s): "
                        + ", ".join(c["kebab_name"] for c in still_missing[:10])
                    )
                remaining = []

        generated_files_all = [
            {"path": p, "content": c} for p, c in sorted(aggregated.items())
        ]
        changed_entries, unchanged_paths = await _prepare_generated_change_preview(
            session=session, generated_files=generated_files_all,
        )

        if not changed_entries:
            yield AgentEvent(
                type="result",
                content="Generated output matches existing files. No changes required.",
                data={
                    "generated_files": len(generated_files_all),
                    "changed_files": 0,
                    "unchanged_generated_files": len(unchanged_paths),
                },
            )
            return

        generated_map = {item["path"]: item["content"] for item in generated_files_all}
        approved_files = [
            {"path": e["path"], "content": generated_map[e["path"]]}
            for e in changed_entries
        ]
        created_count = sum(1 for e in changed_entries if e["status"] == "created")
        updated_count = sum(1 for e in changed_entries if e["status"] == "updated")

        # Save the plan with the wireframe context so the apply phase
        # can apply the approved files in a fresh sandbox state.
        token = _save_plan({
            "wireframe_id": wireframe_id,
            "template_repo": session.template_repo,
            "user_repo_full_name": session.user_repo_full_name,
            "layout_profile": layout_dict,
            "required_count": len(required),
            "existing_story_count": len(story_files),
            "missing_count": len(missing_components),
            "generated_files": approved_files,
            "generated_count": len(generated_files_all),
            "changed_count": len(changed_entries),
            "created_count": created_count,
            "updated_count": updated_count,
            "unchanged_generated_count": len(unchanged_paths),
            # Existing files (from template) that match the wireframe and
            # need to be copied to the user's repo on apply.
            "relevant_existing_story_files": relevant_story_files,
            "relevant_existing_component_files": relevant_component_files,
        })

        preview_components = missing_components[:100]
        change_preview = changed_entries[:100]
        diff_preview_entries = changed_entries[:MAX_DIFF_PREVIEW_FILES]

        yield _msg(
            f"Plan ready: required={len(required)}, existing_stories={len(story_files)}, "
            f"missing={len(missing_components)}, proposed_changes={len(changed_entries)}"
        )

        # Write the generated files + relevant existing files into the sandbox
        # user dir so the storybook dev server can serve them for the preview.
        # NOTE: this does NOT commit or push to GitHub — that happens only
        # after approval.
        # Write newly generated files into the sandbox user dir so storybook's
        # file watcher picks them up and the live preview updates.
        yield _msg("Writing generated stories into sandbox for preview HMR...")
        try:
            for f in approved_files:
                if not isinstance(f, dict):
                    continue
                rel = _normalize_generated_file_path(str(f.get("path") or ""))
                content = str(f.get("content") or "")
                if rel and content:
                    await session.put_file_in_user_repo(rel, content)
            yield _msg(f"Wrote {len(approved_files)} generated file(s) to sandbox.")

            # Diagnostic: count stories + list top-level dirs in user dir
            story_count_out, _ = await session._run(
                f"cd {session.user_dir} && "
                f"echo '--- stories count ---'; "
                f"find . -name '*.stories.tsx' -not -path '*/node_modules/*' 2>/dev/null | wc -l; "
                f"echo '--- sample story paths ---'; "
                f"find . -name '*.stories.tsx' -not -path '*/node_modules/*' 2>/dev/null | head -5; "
                f"echo '--- .storybook/main.ts stories field ---'; "
                f"cat .storybook/main.ts 2>/dev/null | grep -A3 -i 'stories' | head -10"
            )
            logger.info("Post-write diagnostic:\n%s", story_count_out[:2000])
            yield _msg("Diagnostic (server logs): " + story_count_out.replace("\n", " | ")[:500])
        except Exception as exc:
            logger.warning("Failed to write generated files to sandbox: %s", exc)
            yield _msg(f"Warning: sandbox write failed: {exc}")

        # Build a story list for THIS wireframe (required components only)
        # so the left sidebar can display them.
        relevant_stories_for_app = []
        for item in required:
            kebab = item.get("kebab_name", "")
            name = item.get("component_name", kebab)
            for sf in item.get("story_files", []):
                relevant_stories_for_app.append({
                    "kebab_name": kebab,
                    "component_name": name,
                    "path": sf.get("path", ""),
                    "variant": sf.get("variant", ""),
                })

        yield AgentEvent(
            type="approval_required",
            data={
                "approval_token": token,
                "layout_profile": layout_dict,
                "required_components": len(required),
                "existing_stories": len(story_files),
                "missing_components": len(missing_components),
                "generated_files": len(generated_files_all),
                "changed_files": len(changed_entries),
                "created_files": created_count,
                "updated_files": updated_count,
                "unchanged_generated_files": len(unchanged_paths),
                "app_stories": relevant_stories_for_app,
                "to_generate": [
                    {
                        "component_name": c["component_name"],
                        "kebab_name": c["kebab_name"],
                        "component_file": c["component_file"],
                        "story_files": [sf["path"] for sf in c["story_files"]],
                        "tag": c["tag"],
                        "label": c["label"],
                    }
                    for c in preview_components
                ],
                "omitted_components": max(0, len(missing_components) - len(preview_components)),
                "proposed_changes": [
                    {"path": e["path"], "status": e["status"]} for e in change_preview
                ],
                "omitted_proposed_changes": max(0, len(changed_entries) - len(change_preview)),
                "diffs": [
                    {
                        "path": e["path"],
                        "status": e["status"],
                        "diff": _truncate(e["diff"], MAX_DIFF_PREVIEW_CHARS, "... diff truncated ..."),
                    }
                    for e in diff_preview_entries
                ],
                "omitted_diffs": max(0, len(changed_entries) - len(diff_preview_entries)),
            },
        )

        yield AgentEvent(type="result", content="Awaiting approval before applying changes.")

    finally:
        pass
