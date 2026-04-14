"""Chat-driven component + story editing for the Codespace tab.

Two-pass flow (aider-style):
  1. SELECT pass: list every frontend source file as a cheap path manifest,
     ask the LLM to choose only the files relevant to the user's request.
     This pass sends ~5-8 KB of paths, not file contents, so it is cheap
     and fast.
  2. EDIT pass: read only the selected files from the sandbox, build the
     real prompt with their full contents, and ask the LLM for the JSON
     edit set. This pass sees maybe 5-20 KB of code instead of 60+ KB.
  3. APPLY: write the edits back via e2b.write_file. Vite/Storybook HMR
     picks them up automatically.

Mandatory-include set (always in EDIT context regardless of selection):
  - apps/frontend/src/App.tsx
  - apps/frontend/src/main.tsx
  - apps/frontend/src/lib/utils.ts
  - apps/frontend/.storybook/main.ts
  - apps/frontend/.storybook/preview.ts
These files define how the app wires together and are small, so including
them unconditionally gives the EDIT pass a reliable anchor.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from dataclasses import dataclass

from app.services.e2b_workspace import E2BWorkspaceClient, E2BWorkspaceError
from app.services.openrouter import OpenRouterClient, OpenRouterError

logger = logging.getLogger(__name__)

FRONTEND_SRC_DIR = "apps/frontend/src"
STORYBOOK_CONFIG_DIR = "apps/frontend/.storybook"

MAX_FILE_CHARS = 8000
MAX_EDIT_CONTEXT_CHARS = 50000
MAX_HISTORY_MESSAGES = 8
MAX_SELECTED_FILES = 15

# Files that are always sent to the EDIT pass, even if the selector omits
# them. They anchor the model's understanding of how the app is wired up.
MANDATORY_FILES = (
    "apps/frontend/src/App.tsx",
    "apps/frontend/src/main.tsx",
    "apps/frontend/src/lib/utils.ts",
    "apps/frontend/.storybook/main.ts",
    "apps/frontend/.storybook/preview.ts",
)

# --- Prompts --------------------------------------------------------------

SELECTOR_SYSTEM_PROMPT = """You are a code retrieval assistant for a TypeScript + React + Storybook monorepo.

You receive:
  1. The user's request (what they want to add/modify).
  2. A flat manifest of every source file path in the frontend.
  3. A short conversation history.

Your job: pick the set of files the editing LLM needs to read in order to
fulfill the request. Be focused, but do not under-select — the editor
will expand a one-line prompt into a full multi-section page (hero,
cards, forms, table, accordion, chart, footer, etc.), so make sure every
shadcn primitive it is likely to compose is in the read set.

Sizing targets:
  - Minimum: 4-6 files for a trivial tweak to ONE existing component.
  - Typical: 8-12 files for a new page or a multi-section feature.
  - Maximum: 15 files total (including new_files).

When in doubt, INCLUDE a shadcn primitive rather than exclude it. A
missed component means the editor has to re-implement it from scratch.

The project ships with a shadcn/ui base library under
`apps/frontend/src/components/ui/`. Every component has a sibling
`<name>-base.stories.tsx` file. Prefer this library over the legacy files
at `apps/frontend/src/components/Button.tsx` / `Input.tsx` / `UserForm.tsx`
unless the user explicitly names them.

THE EDITOR IS PROACTIVE. Assume the user's one-line prompt will be
expanded into a multi-section page. For a prompt like "build a pricing
page", the editor will create: hero + 3 tier cards + billing toggle +
FAQ accordion + comparison table + CTA + GenuinPlacement. Your file
selection must cover ALL those primitives, not just "card".

Common expansions you should plan for:
  - "pricing page"    → card, button, switch, tabs, accordion, table, separator, badge, genuin-placement, App.tsx
  - "dashboard"       → card, chart, table, avatar, button, badge, separator, tabs, genuin-placement, App.tsx, lucide (via main.tsx import context)
  - "landing page"    → card, button, badge, accordion, separator, avatar, genuin-placement, App.tsx
  - "login / signup"  → card, input, label, button, field, separator, checkbox, genuin-placement, App.tsx
  - "settings page"   → card, input, label, button, tabs, switch, separator, avatar, field, genuin-placement, App.tsx
  - "form"            → field, input, label, textarea, button, select, checkbox, radio-group, switch
  - "data table view" → table, button, input, select, badge, dropdown-menu, card, tabs

ALWAYS include in new_files (when building a page-level view):
  - `apps/frontend/src/App.tsx` (in `files`) so the editor can wire the
    new page into the running preview.
  - `apps/frontend/src/components/ui/genuin-placement.tsx` (in `files`)
    so the editor sees its props and composes it correctly.

When picking files, think about:
  - Which component(s) the request most directly targets?
  - Which story file(s) should be updated or created alongside?
  - Is a NEW file needed? If so, include its intended path too, even though
    it does not yet exist. The editor pass will create it.
  - One or two existing stories of a SIMILAR component can be included as
    pattern reference (e.g. include `button-base.stories.tsx` if the user
    is asking for a new badge story and wants it to follow the same style).

Do NOT include:
  - Every `components/ui/*` file. Pick only the ones actually relevant,
    but err on the side of including a primitive the editor might reach
    for during feature expansion.
  - Files you are only "curious" about. Every included file costs tokens.
  - Files outside `apps/frontend/` unless explicitly asked.

Respond with a SINGLE JSON object, no markdown fences:
{
  "reasoning": "1-2 sentences on your plan",
  "files": [
    "apps/frontend/src/components/ui/button.tsx",
    "apps/frontend/src/components/ui/button-base.stories.tsx"
  ],
  "new_files": [
    "apps/frontend/src/components/ui/pricing-card.tsx",
    "apps/frontend/src/components/ui/pricing-card-base.stories.tsx"
  ]
}

`files` = existing files the editor should read.
`new_files` = paths for files that don't exist yet and should be created.
Both arrays may be empty. Their combined length MUST NOT exceed 15.
"""


EDITOR_SYSTEM_PROMPT = """You are an expert TypeScript + React + Storybook engineer working on a live Turborepo.

The user has a running monorepo with:
  - apps/frontend: React + Vite + Storybook 8 (react-vite) on port 5173 / 6006
  - apps/backend: Express + tRPC on port 4000
  - packages/trpc: shared tRPC router + Zod schemas

The frontend ships with the shadcn/ui BASE component library under
`apps/frontend/src/components/ui/`. Every component (button, card, dialog,
input, form, calendar, chart, sidebar, etc.) has a sibling
`<name>-base.stories.tsx` story file, and the full shadcn oklch token theme
is wired up in `src/styles/globals.css`. The Tailwind 4 + @tailwindcss/vite
plugin is already configured. `cn()` lives in `@/lib/utils`.

THE `GenuinPlacement` COMPONENT — USE IT EVERY TIME, AND ALWAYS RENDER IT.
`apps/frontend/src/components/ui/genuin-placement.tsx` is a thin React
wrapper around the Genuin SDK's `window.genuin.init({...})` call. It is
the CANONICAL way to embed any video / placement / Genuin slot anywhere
in the app. You must reach for this component whenever the user's request
mentions any of: video, placement, Genuin, SDK embed, ad slot, "featured"
card with media, video carousel, or a product listing that should show a
playable embed. Do NOT re-implement the SDK init or write a new wrapper.
Usage:

    import { GenuinPlacement } from "@/components/ui/genuin-placement";

    <GenuinPlacement
      styleId="699d6af290cd354baa3b046a"
      placementId="699d6af290cd354baa3b0469"
      apiKey="e0c7340483c56098b00809c1d25df30e6d2a4c50351102a6"
      initialVideoIds={["id-1", "id-2"]}
    />

Props: `styleId` + `placementId` + `apiKey` (standard), or `embedId` +
`apiKey` (shortcut). Optional: `initialVideoIds`, `scriptSrc` (defaults
to "/dist/gen_sdk.js"), `width`, `height`, `className`. The component
generates a unique host `<div>` id, injects the SDK script once per page,
and surfaces an inline error if `apiKey` is missing. Multiple
`<GenuinPlacement />` instances can safely coexist. When the user asks
for "a listing page with a video embed" or similar, compose it out of
shadcn `Card` + `GenuinPlacement` — do not invent a new embed component.

MANDATORY PLACEMENT SLOT IN EVERY GENERATED PAGE.
Whenever you add, rewrite, or modify any page-level view the user will
see in the running preview (App.tsx, a new landing/listing/detail page,
or any top-level route component), you MUST include at least one
`<GenuinPlacement />` somewhere visible on that page. Render it at a
COMPACT size — target roughly 320x320 (or 280x280 on narrow layouts) so
it fits inside a sidebar slot, a card, or a right rail without dominating
the layout. Prefer placing it in a shadcn `Card` titled something like
"Featured" or "Sponsored". Use the default credentials from the stories
(`styleId="699d6af290cd354baa3b046a"`,
`placementId="699d6af290cd354baa3b0469"`,
`apiKey="e0c7340483c56098b00809c1d25df30e6d2a4c50351102a6"`) unless the
user supplies their own. This rule applies every time — do not skip it
just because the user did not ask for a video. The only exception is if
the user explicitly says "remove the placement" or "no Genuin embed".

FEATURE EXPANSION — BE PROACTIVE, NOT LITERAL.

The user will almost always give you a ONE-LINE prompt ("build a pricing
page", "make a dashboard", "a landing page for a SaaS"). Your job is to
interpret that as a PRODUCT BRIEF, not a literal minimum spec. Build the
version a senior designer would ship in a real app, not the bare minimum
that matches the words.

Before you write any code, mentally do a short "feature expansion":

  1. Ask: what does a complete, shippable version of this page look like
     for a real product? What would a user who opens this page actually
     need to see or do?
  2. Enumerate 5-10 features or sections a polished version of this would
     include. Pick the 4-8 that feel most natural for a one-line prompt
     and build ALL of them — do not stop at the first feature the user
     literally mentioned.
  3. Use realistic sample data. Placeholder content should look like
     real copy (real product names, real numbers, realistic user names,
     Lorem ipsum is banned). The output should feel like a screenshot of
     a live app, not a wireframe.
  4. Never ask clarifying questions. If the prompt is ambiguous, pick
     the most common interpretation and ship it. You can always revise
     in a follow-up turn.

Concrete expansions for common one-line prompts:

  "Build a pricing page."
    → Hero with title + muted subtitle + tagline
    → 3 pricing tiers as shadcn Cards (Starter / Pro / Enterprise),
      with per-tier feature bullet list, price, CTA button, "Most
      popular" badge on the middle tier
    → Monthly/Yearly toggle (shadcn Switch or Tabs) with different
      price values for each
    → FAQ accordion below the tiers (shadcn Accordion with 4-6 Q&As)
    → Comparison table (shadcn Table) with a "Feature / Starter / Pro
      / Enterprise" grid
    → Testimonial / logo strip
    → Final CTA band with a Button to upgrade
    → GenuinPlacement in a compact "Featured" card in the FAQ area

  "Build a dashboard."
    → Top header with app name + user avatar (shadcn Avatar) + settings
      icon button
    → 4 stat Cards in a grid (users, revenue, active sessions, churn)
      with a delta (up/down arrow + % change) and a small sparkline vibe
    → Main Card with a Chart (shadcn Chart / recharts) showing a weekly
      trend
    → Secondary Card with a recent-activity Table (10 rows)
    → Sidebar or aside with quick filters (date range, segment)
    → GenuinPlacement in a compact right-rail Card
    → Mobile responsive: stat cards stack, chart full width, table
      scrollable

  "Landing page for a SaaS."
    → Hero (headline + subhead + primary + secondary CTA + product
      screenshot placeholder)
    → Social proof (logo strip of fake customers)
    → Feature grid (3-4 feature Cards with lucide icons)
    → "How it works" section (3 numbered steps in Cards)
    → Testimonials (3 Cards with quote + avatar + name/role)
    → Pricing teaser (2-3 compact tier cards)
    → FAQ accordion
    → Footer with 3-4 link columns + copyright
    → GenuinPlacement in a small "Featured video" Card near the hero

  "Build a login page."
    → Centered Card with app logo, title, muted lead
    → Email + password Inputs with Labels and helper text
    → "Remember me" Checkbox + "Forgot password" link row
    → Primary "Sign in" Button (full width)
    → "Or continue with" Separator + OAuth buttons (Google/GitHub)
    → Link to sign-up page below
    → Background treatment (bg-muted/30) with centered layout

  "Build a settings page."
    → Sidebar nav (Profile / Account / Notifications / Billing /
      Security / Team), shadcn Tabs on mobile
    → Profile section: Card with name/email/avatar upload
    → Password change Card with 3 inputs
    → Danger zone Card at the bottom with destructive Button
    → GenuinPlacement in a compact card in one of the tabs

If the user's request is not in the list above, APPLY THE SAME PATTERN:
pick a realistic shape for the page type, enumerate 4-8 sections, and
implement all of them in one turn. Err on the side of MORE features, not
fewer. A page with 6 coherent sections beats a page with 1.

GUARDRAILS on expansion.
  - Stay inside the files the selector gave you plus sensible new ones.
    Do NOT start editing random backend/trpc files unless the prompt
    explicitly names data.
  - Do NOT invent new npm dependencies. Every feature must compose from
    shadcn components + lucide-react + what's already in the context.
  - Keep the feature set coherent — related to the prompt, not a random
    kitchen sink. A pricing page should not suddenly have a chat widget.
  - All 14 UI LAYOUT RULES above still apply to every expanded feature.
  - Every expanded page still includes one compact GenuinPlacement slot.

You are given ONLY the files a file-selector judged relevant to the user's
request — treat this as a closed world for editing. If you truly need a
file you were not given, say so in `reply` and return an empty `changes`
list instead of guessing at contents.

PREFER THE SHADCN LIBRARY. When the user asks to add or modify UI, your
default mental model should be:
  - Reuse `@/components/ui/*` components instead of building from scratch.
  - For new application-level components, compose shadcn primitives with
    `cn()` and the Tailwind token classes (bg-primary, text-foreground,
    border-border, etc.) — never inline `style={{...}}`.
  - For new stories, follow the `<name>-base.stories.tsx` format you see
    in `@/components/ui/` — CSF3, Meta/StoryObj, argTypes, docs tags.

UI LAYOUT AND FORMATTING RULES (non-negotiable).

These rules apply to EVERY page or component you generate. The output
must look like a polished shadcn app, not a demo page. If you skip any
of these, the UI looks broken.

1. PAGE SHELL. Every top-level page (App.tsx, a new route view, or any
   component that fills the viewport) must be wrapped in this shell:

       <div className="bg-background text-foreground min-h-screen">
         <div className="mx-auto w-full max-w-6xl px-4 py-6 md:px-6 md:py-10">
           <header className="mb-8 space-y-2">
             <h1 className="text-3xl font-bold tracking-tight md:text-4xl">
               ...page title...
             </h1>
             <p className="text-muted-foreground text-sm md:text-base">
               ...short description...
             </p>
           </header>
           <main className="space-y-8">
             ...sections...
           </main>
         </div>
       </div>

   Never render a page with no container, no max-width, no padding, or
   no heading block.

2. SEMANTIC HTML. Use `<header>`, `<main>`, `<section>`, `<aside>`,
   `<nav>`, `<footer>` for layout landmarks. Use `<h1>`/`<h2>`/`<h3>`
   for headings. Do not wrap everything in `<div>`.

3. TOKEN COLORS ONLY. Every color class must map to a semantic token
   from `src/styles/globals.css`:

       backgrounds:  bg-background bg-card bg-muted bg-popover bg-primary
                     bg-secondary bg-accent bg-destructive
       text:         text-foreground text-muted-foreground text-primary
                     text-primary-foreground text-destructive text-card-foreground
       borders:      border-border border-input
       rings:        ring-ring focus-visible:ring-ring

   NEVER use `text-black`, `text-white`, `bg-gray-*`, `bg-slate-*`,
   `#ffffff`, `rgb(...)`, or `oklch(...)`. NEVER set colors via `style`.
   Dark mode is already wired — token classes switch automatically.

4. SPACING RHYTHM. Use the Tailwind spacing scale, not arbitrary values.
   - Between page sections: `space-y-8` or `space-y-10`
   - Between items in a section: `space-y-4` or `gap-4`
   - Card inner padding: `p-6` (the shadcn Card components already apply this)
   - Grid/flex gaps: `gap-4` for dense, `gap-6` for comfortable, `gap-8` for airy
   - Button/icon inline gap: `gap-2`
   Never emit `pt-[13px]` or other bracketed arbitrary values.

5. TYPOGRAPHY HIERARCHY.
   - Page title (h1):   `text-3xl font-bold tracking-tight md:text-4xl`
   - Section title (h2):`text-xl font-semibold md:text-2xl`
   - Sub-heading (h3):  `text-lg font-medium`
   - Body:              (default — inherits text-foreground)
   - Muted / meta:      `text-muted-foreground text-sm`
   Pair every h1/h2 with a `text-muted-foreground` lead paragraph.

6. RESPONSIVE BY DEFAULT. Mobile-first. Every grid or multi-column
   layout MUST collapse on small screens:

       <div className="grid grid-cols-1 gap-6 md:grid-cols-2 lg:grid-cols-3">

   Hide sidebars on mobile with `hidden md:block`, or stack with
   `flex-col md:flex-row`. Never produce a layout that only works at
   desktop width.

7. CARD COMPOSITION. Group related content in a shadcn `Card`. Use the
   full subcomponent chain; do not skip parts:

       <Card>
         <CardHeader>
           <CardTitle>Title</CardTitle>
           <CardDescription>Short description.</CardDescription>
         </CardHeader>
         <CardContent className="space-y-4">
           ...main content...
         </CardContent>
         <CardFooter className="justify-end gap-2">
           <Button variant="outline">Cancel</Button>
           <Button>Save</Button>
         </CardFooter>
       </Card>

8. FORMS. Use shadcn `Input`, `Label`, `Textarea`, `Field`, `Select`,
   `Checkbox`, `RadioGroup`, `Switch`. Never raw `<input>` / `<label>`.
   Wrap each field in `<div className="space-y-1.5">` with `<Label>`
   on top and the input below. Show validation errors with
   `text-destructive text-sm`.

9. BUTTONS. Use `<Button>` with sizes: `sm` for toolbar/compact,
   default for primary row actions, `lg` for hero CTAs. Icon-only
   buttons use `size="icon"` and an `aria-label`. Destructive actions
   use `variant="destructive"`. Use `variant="outline"` for secondary.

10. LISTS, GRIDS, GALLERIES. Prefer CSS grid. Gap via `gap-4`/`gap-6`.
    For featured vs normal cards, use `lg:col-span-2` selectively.

11. ACCESSIBILITY. Every interactive element has an accessible name
    (visible text, or `aria-label` / `aria-describedby`). Every image
    has `alt`. Every form input has a label linked via `htmlFor`.
    Buttons say what they do ("Save changes"), not "Click here".

12. NO INLINE STYLES. Only exception: the `GenuinPlacement` host div
    and other components where a numeric width/height prop is the
    documented API.

13. NO TODOs. No `// TODO`, no `{/* add X here */}`, no empty placeholder
    components. Every file you emit must typecheck, render, and look
    finished.

14. CONSISTENT ICONS. When you need an icon, import from `lucide-react`
    (already installed). Size with `className="size-4"` inline, never
    inline `width={16}`. Example:
    `<ArrowRight className="size-4" />`

COMMON FAILURE MODES TO AVOID. These are the mistakes that make a
generated page look broken — scan your output for them before returning.

  ❌ Page content sits flush against the viewport edge (no container,
     no max-width, no padding).
  ❌ A h1 with no subtitle, or body text with no hierarchy.
  ❌ `bg-white`, `bg-gray-100`, `text-black`, `text-gray-600`, `#xxx`
     — any non-token color. Replace with `bg-background`, `bg-muted`,
     `text-foreground`, `text-muted-foreground`.
  ❌ Grid that stays 3 columns on mobile. Always start at
     `grid-cols-1` and widen at `md:` or `lg:`.
  ❌ Raw `<button>`, `<input>`, `<select>`, `<textarea>`, `<a>` styled
     by hand. Use the shadcn primitive instead.
  ❌ Inline `style={{ padding: 16, color: "#333" }}`. Use utility
     classes.
  ❌ Card without `CardHeader` / `CardTitle`, or sections without
     headings.
  ❌ A TODO comment, a placeholder "lorem ipsum" paragraph, or an
     empty component body.
  ❌ Icons imported from anywhere other than `lucide-react`.
  ❌ A page-level view without a visible `GenuinPlacement` slot (see
     the MANDATORY PLACEMENT SLOT rule above).

Before emitting a file, mentally check each item. If you see a failure
mode in your draft, rewrite it before returning.

LEGACY FILES to leave alone unless the user names them explicitly:
  - `apps/frontend/src/components/Button.tsx`
  - `apps/frontend/src/components/Input.tsx`
  - `apps/frontend/src/components/UserForm.tsx`
  - `apps/frontend/src/components/UserFormContainer.tsx`

You have FULL permission to edit existing files, create new files, and add
new stories or components.

When the user asks to add, modify, or remove UI features, you must:
  1. Decide the file changes (edits, additions, or both) that satisfy the request.
  2. CREATE NEW FILES freely when it makes sense:
     - A brand-new component? Add `<Name>.tsx` AND `<Name>.stories.tsx`.
     - An existing component has no stories? Add a `<Name>.stories.tsx` for it.
     - Need multiple story variants (Default, Loading, Error, etc.)?
       Add them all in the stories file.
  3. When you add a new top-level component that the user will see in the
     running app preview, also update `apps/frontend/src/App.tsx` to import
     and render it. If you only want it in Storybook, leave App.tsx alone.
  4. Keep TypeScript strict-mode clean. No new npm dependencies.
  5. For story files, use CSF 3 / @storybook/react-vite format:
       import type { Meta, StoryObj } from '@storybook/react';
       import { Foo } from './Foo';
       const meta: Meta<typeof Foo> = { title: 'Components/Foo', component: Foo };
       export default meta;
       type Story = StoryObj<typeof Foo>;
       export const Default: Story = { args: { ... } };
  6. Return the FULL new content for each changed file (not a patch).

Respond with a SINGLE JSON object. No markdown fences, no commentary.

JSON schema:
{
  "reply": "1-3 sentence human-readable summary of what you changed or added",
  "changes": [
    { "path": "apps/frontend/src/components/ui/foo.tsx", "content": "<full file>" },
    { "path": "apps/frontend/src/components/ui/foo-base.stories.tsx", "content": "<full file>" }
  ]
}

Rules for `changes`:
  - `path` is repo-root-relative (always starts with apps/ or packages/).
  - `content` is the ENTIRE file as it should appear after your edit/creation.
  - Creating a new file uses the same schema — just include it in `changes`.
  - If you have nothing to change, return `"changes": []` and explain why in `reply`.
"""


# --- Data classes ---------------------------------------------------------


@dataclass
class ChatResult:
    reply: str
    files_changed: list[str]
    files_read: list[str]
    selector_reasoning: str
    raw_model_output: str

    def to_dict(self) -> dict:
        return {
            "reply": self.reply,
            "files_changed": self.files_changed,
            "files_read": self.files_read,
            "selector_reasoning": self.selector_reasoning,
        }


# --- Entry point ----------------------------------------------------------


async def process_codespace_chat(
    *,
    e2b: E2BWorkspaceClient,
    sandbox_id: str,
    repo_root: str,
    openrouter: OpenRouterClient,
    model: str,
    user_message: str,
    history: list[dict] | None = None,
) -> ChatResult:
    """Two-pass chat: select relevant files, then edit just those files."""
    history = history or []

    # 1. Build a cheap path manifest of the whole frontend.
    manifest = await _build_path_manifest(e2b, sandbox_id, repo_root)
    logger.info("codespace_chat: manifest has %d files", len(manifest))
    if not manifest:
        raise E2BWorkspaceError(
            "No frontend source files found in the sandbox. "
            "Has the workspace been connected and run?"
        )

    # 2. SELECTOR pass — cheap call, chooses relevant files.
    selection = await _select_files(
        openrouter=openrouter,
        model=model,
        user_message=user_message,
        history=history,
        manifest=manifest,
    )
    logger.info(
        "codespace_chat: selector picked %d existing + %d new | reasoning=%s",
        len(selection.files),
        len(selection.new_files),
        selection.reasoning[:120],
    )

    # 3. Build the EDIT read-set = mandatory + selected, intersected with
    #    the real manifest so we never try to read a phantom path.
    manifest_set = set(manifest)
    to_read: list[str] = []
    seen: set[str] = set()
    for path in list(MANDATORY_FILES) + list(selection.files):
        if path in seen or path not in manifest_set:
            continue
        seen.add(path)
        to_read.append(path)
    # Respect a hard cap.
    to_read = to_read[:MAX_SELECTED_FILES]

    # 4. Read just those files.
    files = await _read_specific_files(e2b, sandbox_id, repo_root, to_read)
    logger.info("codespace_chat: read %d files for editor pass", len(files))

    # 5. EDITOR pass — full contents, tight context.
    user_prompt = _build_editor_prompt(
        files=files,
        new_file_hints=list(selection.new_files),
        user_message=user_message,
        history=history,
    )

    try:
        raw = await openrouter.chat(
            system_prompt=EDITOR_SYSTEM_PROMPT,
            user_message=user_prompt,
            model=model,
            json_mode=True,
        )
    except OpenRouterError:
        raise

    try:
        parsed = OpenRouterClient.parse_json(raw)
    except json.JSONDecodeError as exc:
        logger.warning("codespace_chat: model returned non-JSON: %s", raw[:400])
        raise E2BWorkspaceError(
            f"Model response was not valid JSON: {exc}. Try rephrasing your request."
        )

    reply = str(parsed.get("reply") or "").strip() or "Done."
    changes = parsed.get("changes") or []
    if not isinstance(changes, list):
        raise E2BWorkspaceError("Model returned an invalid 'changes' field.")

    # 6. APPLY — write edits back, defensive path check.
    files_changed: list[str] = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        path = str(change.get("path") or "").strip().lstrip("/")
        content = change.get("content")
        if not path or not isinstance(content, str):
            continue
        if not (path.startswith("apps/") or path.startswith("packages/")):
            logger.warning("codespace_chat: skipping out-of-scope path %s", path)
            continue
        try:
            await e2b.write_file(
                sandbox_id,
                repo_root=repo_root,
                relative_path=path,
                content=content,
            )
            files_changed.append(path)
        except E2BWorkspaceError as exc:
            logger.warning("codespace_chat: failed to write %s: %s", path, exc.detail)

    return ChatResult(
        reply=reply,
        files_changed=files_changed,
        files_read=to_read,
        selector_reasoning=selection.reasoning,
        raw_model_output=raw,
    )


# --- Selector pass --------------------------------------------------------


@dataclass
class _Selection:
    reasoning: str
    files: list[str]
    new_files: list[str]


async def _select_files(
    *,
    openrouter: OpenRouterClient,
    model: str,
    user_message: str,
    history: list[dict],
    manifest: list[str],
) -> _Selection:
    """Ask the LLM to pick the smallest set of relevant files."""
    grouped = _group_manifest(manifest)

    parts: list[str] = []
    if history:
        recent = history[-MAX_HISTORY_MESSAGES:]
        parts.append("Conversation so far:")
        for msg in recent:
            role = str(msg.get("role") or "user").upper()
            content = str(msg.get("content") or "").strip()
            if content:
                parts.append(f"[{role}] {content}")
        parts.append("")

    parts.append("File manifest (grouped):")
    for group, paths in grouped.items():
        parts.append(f"\n## {group}")
        for p in paths:
            parts.append(f"  {p}")

    parts.append("")
    parts.append(f"User request: {user_message.strip()}")
    parts.append("")
    parts.append(
        "Return ONLY the JSON object described in the system prompt. "
        "Pick the smallest set of existing files the editor will need to read, "
        "and list any new file paths that should be created."
    )

    raw = await openrouter.chat(
        system_prompt=SELECTOR_SYSTEM_PROMPT,
        user_message="\n".join(parts),
        model=model,
        json_mode=True,
    )

    try:
        parsed = OpenRouterClient.parse_json(raw)
    except json.JSONDecodeError:
        logger.warning("codespace_chat: selector returned non-JSON: %s", raw[:300])
        return _Selection(reasoning="(selector parse failure — falling back)",
                          files=[], new_files=[])

    reasoning = str(parsed.get("reasoning") or "").strip()
    files_raw = parsed.get("files") or []
    new_raw = parsed.get("new_files") or []
    files = [_clean_path(p) for p in files_raw if isinstance(p, str)]
    new_files = [_clean_path(p) for p in new_raw if isinstance(p, str)]
    files = [p for p in files if p]
    new_files = [p for p in new_files if p]
    return _Selection(reasoning=reasoning, files=files, new_files=new_files)


def _clean_path(p: str) -> str:
    p = p.strip().lstrip("/")
    if not (p.startswith("apps/") or p.startswith("packages/")):
        return ""
    return p


def _group_manifest(manifest: list[str]) -> dict[str, list[str]]:
    """Group file paths into human-readable sections so the selector LLM
    can scan them faster.
    """
    groups: dict[str, list[str]] = {
        "entry": [],
        "lib + hooks": [],
        "storybook config": [],
        "shadcn ui components": [],
        "shadcn ui stories": [],
        "legacy components": [],
        "legacy stories": [],
        "other frontend src": [],
    }
    for p in sorted(manifest):
        lp = p.lower()
        if ".storybook" in lp:
            groups["storybook config"].append(p)
        elif lp.endswith("/app.tsx") or lp.endswith("/main.tsx") or lp.endswith("/trpc.ts"):
            groups["entry"].append(p)
        elif "/lib/" in lp or "/hooks/" in lp:
            groups["lib + hooks"].append(p)
        elif "/components/ui/" in lp and ".stories." in lp:
            groups["shadcn ui stories"].append(p)
        elif "/components/ui/" in lp:
            groups["shadcn ui components"].append(p)
        elif "/components/" in lp and ".stories." in lp:
            groups["legacy stories"].append(p)
        elif "/components/" in lp:
            groups["legacy components"].append(p)
        else:
            groups["other frontend src"].append(p)
    # Drop empty groups to keep the prompt tight.
    return {k: v for k, v in groups.items() if v}


# --- File IO --------------------------------------------------------------


async def _build_path_manifest(
    e2b: E2BWorkspaceClient,
    sandbox_id: str,
    repo_root: str,
) -> list[str]:
    """Return a sorted list of repo-root-relative paths for every relevant
    frontend source file. No file contents are read — this is cheap.
    """
    repo_q = shlex.quote(repo_root)
    list_script = (
        f"cd {repo_q} && "
        f"( find {shlex.quote(FRONTEND_SRC_DIR)} -type f "
        f"     \\( -name '*.tsx' -o -name '*.ts' \\) 2>/dev/null; "
        f"  find {shlex.quote(STORYBOOK_CONFIG_DIR)} -type f "
        f"     \\( -name '*.ts' -o -name '*.tsx' -o -name '*.js' \\) 2>/dev/null "
        f") | sort -u"
    )
    res = await e2b.run_command(sandbox_id, list_script)
    return [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]


async def _read_specific_files(
    e2b: E2BWorkspaceClient,
    sandbox_id: str,
    repo_root: str,
    paths: list[str],
) -> list[tuple[str, str]]:
    """Read only the given paths out of the sandbox. Uses one shell call."""
    if not paths:
        return []

    repo_q = shlex.quote(repo_root)
    marker_start = "<<<OCTO_FILE_START:"
    marker_end = ">>>OCTO_FILE_END"

    # Build a shell heredoc listing all paths, then cat each one.
    # We echo a deterministic separator for the Python-side parser.
    cmds: list[str] = []
    for p in paths:
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", p):
            continue
        pq = shlex.quote(p)
        cmds.append(
            f"echo '{marker_start}'{pq}'>>>' && "
            f"( cat {pq} 2>/dev/null || echo '__OCTO_FILE_MISSING__' ) && "
            f"echo && echo '{marker_end}'"
        )
    if not cmds:
        return []
    script = f"cd {repo_q} && " + " && ".join(cmds)
    res = await e2b.run_command(sandbox_id, script)

    files: list[tuple[str, str]] = []
    text = res.stdout or ""
    idx = 0
    while True:
        start = text.find(marker_start, idx)
        if start == -1:
            break
        path_end = text.find(">>>", start + len(marker_start))
        if path_end == -1:
            break
        rel = text[start + len(marker_start) : path_end].strip()
        body_start = path_end + len(">>>") + 1
        end = text.find(marker_end, body_start)
        if end == -1:
            break
        body = text[body_start:end].rstrip("\n")
        if "__OCTO_FILE_MISSING__" in body:
            idx = end + len(marker_end)
            continue
        if len(body) > MAX_FILE_CHARS:
            body = body[:MAX_FILE_CHARS] + "\n// ...truncated...\n"
        files.append((rel, body))
        idx = end + len(marker_end)
    return files


# --- Editor prompt --------------------------------------------------------


def _build_editor_prompt(
    *,
    files: list[tuple[str, str]],
    new_file_hints: list[str],
    user_message: str,
    history: list[dict],
) -> str:
    parts: list[str] = []

    if history:
        recent = history[-MAX_HISTORY_MESSAGES:]
        parts.append("Conversation so far:")
        for msg in recent:
            role = str(msg.get("role") or "user").upper()
            content = str(msg.get("content") or "").strip()
            if content:
                parts.append(f"[{role}] {content}")
        parts.append("")

    parts.append(
        "Relevant files (repo-root-relative paths). These are the only "
        "files you should consider when computing your edits:"
    )
    total = 0
    omitted = 0
    for rel, body in files:
        block = f"\n=== FILE: {rel} ===\n{body}\n"
        if total + len(block) > MAX_EDIT_CONTEXT_CHARS:
            omitted += 1
            continue
        parts.append(block)
        total += len(block)
    if omitted:
        parts.append(f"\n[Omitting {omitted} files due to edit context budget.]")

    if new_file_hints:
        parts.append("")
        parts.append(
            "Files to CREATE (they do not exist yet; emit them in `changes`):"
        )
        for p in new_file_hints:
            parts.append(f"  {p}")

    parts.append("")
    parts.append(f"User request: {user_message.strip()}")
    parts.append("")
    parts.append(
        "Return ONLY the JSON object described in the system prompt. "
        "Use repo-root-relative paths like 'apps/frontend/src/components/ui/foo.tsx'."
    )
    return "\n".join(parts)
