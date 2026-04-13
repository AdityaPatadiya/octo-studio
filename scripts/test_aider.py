import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_IMAGE   = "octo-storybook:latest"
CONTAINER_NAME  = "aider-test-container"
OPENROUTER_URL  = "https://openrouter.ai/api/v1/chat/completions"
DELETE_KEYWORDS = {"delete", "remove", "rm", "drop", "erase"}


# ── Docker helpers ─────────────────────────────────────────────────────

def docker(*args, check=True, capture=False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        capture_output=capture,
        text=True,
        timeout=300,
        check=check,
    )


def start_container(image: str):
    docker("stop", CONTAINER_NAME, check=False, capture=True)
    docker("rm",   CONTAINER_NAME, check=False, capture=True)
    result = docker("run", "-d", "--name", CONTAINER_NAME, image, "tail", "-f", "/dev/null", capture=True)
    print(f"[container] started {CONTAINER_NAME} ({result.stdout.strip()[:12]})")


def stop_container(commit: bool, image: str):
    if commit:
        print(f"[container] committing changes → {image}")
        docker("commit", CONTAINER_NAME, image, capture=True, check=False)
    docker("stop", CONTAINER_NAME, check=False, capture=True)
    docker("rm",   CONTAINER_NAME, check=False, capture=True)
    print(f"[container] removed {CONTAINER_NAME}")


def container_exec(cmd: str) -> str:
    r = docker("exec", CONTAINER_NAME, "sh", "-c", cmd, capture=True, check=False)
    return r.stdout.strip()


def read_container_file(path: str) -> str:
    return container_exec(f"cat '{path}'")


# ── Workspace scanning ─────────────────────────────────────────────────

def scan_stories() -> list[str]:
    """Return all *.stories.tsx paths inside the container."""
    out = container_exec(
        "find /workspace -not -path '*/node_modules/*' -name '*.stories.tsx' 2>/dev/null"
    )
    return [l for l in out.splitlines() if l.strip()]


def find_target_files(message: str, all_stories: list[str]) -> list[str]:
    """Return stories whose folder component name exactly matches a word in the message.

    e.g. "button" matches  /workspace/.../button-story/button-base.stories.tsx
         but NOT           /workspace/.../button-group-story/...
    """
    words = set(message.lower().split())
    targets = []
    for path in all_stories:
        # Extract folder name: button-story → component = "button"
        for part in path.split("/"):
            if part.endswith("-story"):
                component = part[: -len("-story")]  # strip "-story" suffix
                if component in words:
                    targets.append(path)
                    break
    return targets


def pick_references(all_stories: list[str], exclude: list[str]) -> list[str]:
    """Pick BOTH -base and -radix variants from a single reference component.

    Every component folder contains `<name>-base.stories.tsx` AND
    `<name>-radix.stories.tsx`. We hand Aider both variants from the same
    folder so it learns that a new component needs both variants, not just one.
    """
    exclude_set = set(exclude)
    by_folder: dict[str, list[str]] = {}
    for path in all_stories:
        if path in exclude_set:
            continue
        folder = next((p for p in path.split("/") if p.endswith("-story")), "")
        if not folder:
            continue
        by_folder.setdefault(folder, []).append(path)

    for folder, paths in by_folder.items():
        has_base = any("-base.stories.tsx" in p for p in paths)
        has_radix = any("-radix.stories.tsx" in p for p in paths)
        if has_base and has_radix:
            base = next(p for p in paths if "-base.stories.tsx" in p)
            radix = next(p for p in paths if "-radix.stories.tsx" in p)
            return [base, radix]

    # Fallback: return whatever we have
    return [p for paths in by_folder.values() for p in paths][:2]


def snapshot_files() -> set[str]:
    out = container_exec(
        "find /workspace -not -path '*/node_modules/*' -name '*.tsx' 2>/dev/null"
    )
    return set(out.splitlines())


# ── Delete intent + backup/restore ─────────────────────────────────────

def is_delete_request(message: str) -> bool:
    """Return True if the user's message looks like a delete/remove request."""
    words = {w.strip(".,!?;:") for w in message.lower().split()}
    return bool(words & DELETE_KEYWORDS)


def delete_files(paths: list[str]) -> None:
    """Delete files inside the container and prune any now-empty parent folders."""
    for p in paths:
        container_exec(f"rm -f '{p}'")
        print(f"[delete] removed {p}")
    parents = {"/".join(p.split("/")[:-1]) for p in paths}
    for parent in parents:
        container_exec(f"rmdir '{parent}' 2>/dev/null || true")


def backup_files(paths: list[str]) -> list[tuple[str, str]]:
    """Copy each target file to /tmp inside the container. Returns (original, backup) pairs."""
    backups: list[tuple[str, str]] = []
    for i, p in enumerate(paths):
        name = p.split("/")[-1]
        backup = f"/tmp/aider_backup_{i}_{name}"
        container_exec(f"cp '{p}' '{backup}'")
        backups.append((p, backup))
    return backups


def restore_backups(backups: list[tuple[str, str]]) -> None:
    for original, backup in backups:
        container_exec(f"cp '{backup}' '{original}' && rm -f '{backup}'")


def cleanup_backups(backups: list[tuple[str, str]]) -> None:
    for _, backup in backups:
        container_exec(f"rm -f '{backup}'")


def show_diffs(backups: list[tuple[str, str]]) -> bool:
    """Print a unified diff for each file. Returns True if any file changed."""
    changed = False
    for original, backup in backups:
        diff = container_exec(f"diff -u '{backup}' '{original}' 2>/dev/null || true")
        if diff.strip():
            changed = True
            print(f"\n── diff: {original} ──")
            print(diff)
    return changed


# ── LLM decision: does the existing file need updating? ───────────────

def check_needs_update(message: str, file_path: str, content: str, api_key: str, model: str) -> tuple[bool, str]:
    """Ask the LLM if the existing file already fulfills the user's request.

    Returns (needs_update: bool, reason: str).
    """
    bare_model = model.removeprefix("openrouter/")

    prompt = (
        f'The user wants: "{message}"\n\n'
        f"Here is the COMPLETE existing file `{file_path}`:\n\n"
        f"```tsx\n{content}\n```\n\n"
        "Does this file need to be changed to fulfill the user's request?\n"
        "If the file already correctly satisfies the request, set needs_update to false.\n"
        'Reply with JSON only: {"needs_update": true/false, "reason": "one sentence"}'
    )

    resp = httpx.post(
        OPENROUTER_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": bare_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = json.loads(resp.json()["choices"][0]["message"]["content"])
    return data.get("needs_update", True), data.get("reason", "")


# ── Aider runner ───────────────────────────────────────────────────────

def run_aider(message: str, context_files: list[str], api_key: str, model: str) -> int:
    """Run Aider inside the container with full interactive TTY.

    No --yes-always → Aider shows diffs and asks the user to confirm each edit.
    """
    aider_cmd = [
        "docker", "exec", "-it",
        "-e", f"OPENROUTER_API_KEY={api_key}",
        "-e", f"OPENAI_API_KEY={api_key}",
        "-e", "OPENAI_API_BASE=https://openrouter.ai/api/v1",
        "-w", "/workspace",
        CONTAINER_NAME,
        "aider",
        "--model", model,
        "--openai-api-base", "https://openrouter.ai/api/v1",
        "--message", message,
        "--no-git",
        *context_files,
    ]

    print(f"\n[aider] model   : {model}")
    print(f"[aider] context : {len(context_files)} file(s)")
    for f in context_files:
        print(f"          {f}")
    print(f"[aider] message : {message}\n")
    print("─" * 60)

    result = subprocess.run(aider_cmd)

    print("─" * 60)
    return result.returncode


# ── Main decision loop ─────────────────────────────────────────────────

def run_once(message: str, image: str, api_key: str, model: str) -> int:
    print(f"\n[scan] scanning workspace...")
    all_stories = scan_stories()
    print(f"[scan] {len(all_stories)} story files found")

    # Step 1 — find exact target files
    targets = find_target_files(message, all_stories)

    # ── Delete intent: skip Aider, rm files directly after confirm ────
    if targets and is_delete_request(message):
        print("\n[delete] detected delete intent. Files to remove:")
        for f in targets:
            print(f"  - {f}")
        try:
            confirm = input("\nDelete these files? [y/N] ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            confirm = ""
        if confirm != "y":
            print("[delete] aborted.")
            return 0
        delete_files(targets)
        print(f"\n[result] {len(targets)} file(s) deleted.")
        return 0

    if targets:
        print(f"[check] existing files found:")
        for f in targets:
            print(f"          {f}")

        # Step 2 — ask LLM if they need updating
        any_needs_update = False
        for f in targets:
            content = read_container_file(f)
            print(f"[check] asking LLM: does {f.split('/')[-1]} need updating?")
            needs_update, reason = check_needs_update(message, f, content, api_key, model)
            status = "YES — update needed" if needs_update else "NO  — already correct"
            print(f"[check] {status}: {reason}")
            if needs_update:
                any_needs_update = True

        if not any_needs_update:
            print("\n[result] All existing files already fulfill the request. Nothing to do.")
            return 0

        # Step 3 — run Aider with the existing files + specific directive
        file_names = ", ".join(f.split("/")[-1] for f in targets)
        aider_message = (
            f"{message}\n\n"
            f"The files to edit are already in context: {file_names}\n"
            "Edit those files directly — do NOT create new files, do NOT ask clarifying questions.\n"
            "Show the diff and apply changes."
        )
        context_files = targets

    else:
        # Step 4 — no existing file; create new using reference stories as pattern
        print(f"[check] no existing files found — will create new")
        context_files = pick_references(all_stories, exclude=[])
        print(f"[check] using {len(context_files)} reference stories for pattern:")
        for f in context_files:
            print(f"          {f}")

        # Infer the new component name from the reference paths
        ref_folder = next(
            (p for p in context_files[0].split("/") if p.endswith("-story")),
            "",
        )
        ref_component = ref_folder[: -len("-story")] if ref_folder else "<component>"

        aider_message = (
            f"{message}\n\n"
            "IMPORTANT: Every component in this registry has TWO story variants "
            "living in the same folder:\n"
            f"  - registry/ui/<name>-story/<name>-base.stories.tsx\n"
            f"  - registry/ui/<name>-story/<name>-radix.stories.tsx\n\n"
            f"The reference files in context ({ref_component}-base.stories.tsx and "
            f"{ref_component}-radix.stories.tsx) show the exact pattern to follow.\n"
            "You MUST create BOTH the -base and -radix variants for the new component "
            "in a new folder under registry/ui/. Do NOT ask clarifying questions — "
            "mirror the structure, imports, meta, and StoryObj pattern from the references."
        )

    # Snapshot existing targets so we can show a diff and revert on "no"
    backups = backup_files(targets) if targets else []

    before = snapshot_files()
    rc = run_aider(aider_message, context_files, api_key, model)
    after = snapshot_files()

    # ── Review + confirm edits to existing files ─────────────────────
    if backups:
        changed = show_diffs(backups)
        if not changed:
            print("\n[review] Aider made no changes to the target files.")
            cleanup_backups(backups)
        else:
            try:
                confirm = input("\nApply these changes? [y/N] ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                confirm = ""
            if confirm == "y":
                cleanup_backups(backups)
                print("[review] changes kept.")
            else:
                restore_backups(backups)
                print("[review] reverted — target files restored to pre-Aider state.")

    new_files = after - before
    if new_files:
        print(f"\n[result] {len(new_files)} new file(s) created:")
        for f in sorted(new_files):
            print(f"  + {f}")
    elif not backups:
        print("\n[result] no new files created")

    return rc


# ── Entry point ────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Test Aider inside the storybook container")
    parser.add_argument("message",       nargs="?", help="Task to perform")
    parser.add_argument("--image",       default=DEFAULT_IMAGE)
    parser.add_argument("--model",       default=None, help="LLM model override")
    parser.add_argument("--interactive", action="store_true", help="Prompt loop")
    parser.add_argument("--keep",        action="store_true", help="Leave container alive after")
    args = parser.parse_args()

    api_key = os.getenv("OPENROUTER_API_KEY", "")
    if not api_key:
        print("ERROR: OPENROUTER_API_KEY not set.")
        sys.exit(1)

    model = args.model or os.getenv("LLM_MODEL", "openrouter/openai/gpt-4o-mini")

    if not args.message and not args.interactive:
        parser.print_help()
        sys.exit(1)

    start_container(args.image)

    try:
        if args.interactive:
            print("\nInteractive mode — empty line or Ctrl+C to quit.\n")
            while True:
                try:
                    msg = input("task> ").strip()
                except (KeyboardInterrupt, EOFError):
                    break
                if not msg:
                    break
                run_once(msg, args.image, api_key, model)
        else:
            rc = run_once(args.message, args.image, api_key, model)
            sys.exit(rc)
    finally:
        stop_container(commit=not args.keep, image=args.image)


if __name__ == "__main__":
    main()
