from pydantic import BaseModel, Field
from enum import Enum


# ── Request Models ──────────────────────────────────────────────────

class GenerateRequest(BaseModel):
    """Request body for wireframe generation or refinement."""

    prompt: str = Field(
        ...,
        min_length=10,
        max_length=2000,
        description="Natural language description of the page to generate, or refinement instruction",
        json_schema_extra={
            "examples": [
                "A SaaS landing page for an AI writing assistant with hero, features, pricing tiers, and footer"
            ]
        },
    )
    wireframe_id: str | None = Field(
        default=None,
        description="ID of the existing wireframe to refine. Required when refining.",
    )
    html_code: str | None = Field(
        default=None,
        description="Existing wireframe HTML to refine. If provided, prompt is treated as a refinement instruction.",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "prompt": "A dashboard for a project management tool with sidebar navigation, stats cards, a task table, and an activity feed",
                },
                {
                    "prompt": "Add a user profile section in the sidebar",
                    "html_code": "<!DOCTYPE html>...",
                },
            ]
        }
    }


# ── Internal / LLM Response Models ─────────────────────────────────

class SectionBrief(BaseModel):
    name: str
    description: str
    content_hints: str


class ResearchResult(BaseModel):
    """Structured output from the research phase."""
    purpose: str
    audience: str
    sections: list[SectionBrief]
    layout_notes: str = ""


# ── Response Models ─────────────────────────────────────────────────

class ComponentNode(BaseModel):
    """A node in the component tree representing an HTML element / logical component."""

    id: str = Field(default="", description="Unique element ID from data-id attribute")
    name: str = Field(description="Semantic component name, e.g. 'HeroSection'")
    tag: str = Field(description="HTML tag used, e.g. 'section'")
    label: str = Field(default="", description="Human-readable label from data-label attribute")
    description: str = Field(default="", description="Brief role of this component")
    children: list["ComponentNode"] = Field(default_factory=list)


class GenerateResponse(BaseModel):
    """Complete wireframe generation result."""

    html_code: str = Field(description="Self-contained HTML wireframe with inline gray-scale CSS")
    component_tree: list[ComponentNode] = Field(description="Hierarchical component structure of the generated page")
    model_used: str = Field(description="OpenRouter model ID that was used for generation")


class ErrorResponse(BaseModel):
    """Standard error response."""
    detail: str
    error_code: str | None = None


