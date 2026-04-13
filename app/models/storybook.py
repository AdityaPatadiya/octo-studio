from typing import Any

from pydantic import BaseModel, Field, model_validator


class StorybookRequest(BaseModel):
    user_id: str = Field(
        ...,
        description="User ID of the connected E2B workspace (required).",
    )
    wireframe_id: str | None = Field(
        default=None,
        description="Wireframe ID whose html_code + component_tree drive story generation.",
    )
    approve_changes: bool = Field(
        default=False,
        description="Set true to apply a previously planned change set.",
    )
    reject_changes: bool = Field(
        default=False,
        description="Set true to reject changes and delete the saved plan.",
    )
    approval_token: str | None = Field(
        default=None,
        description="Token returned by `approval_required` event, required when approve_changes or reject_changes is true.",
    )

    @model_validator(mode="after")
    def validate_payload(self):
        if self.approve_changes and self.reject_changes:
            raise ValueError("Cannot both approve and reject changes")

        if (self.approve_changes or self.reject_changes) and not self.approval_token:
            raise ValueError("approval_token is required when approve_changes or reject_changes is true")

        if not self.approve_changes and not self.reject_changes and not self.wireframe_id:
            raise ValueError("wireframe_id is required for the plan phase")
        return self


class StorybookGenerationRequest(BaseModel):
    missing_components: list[dict[str, Any]] = Field(
        ...,
        description="List of component tasks to generate storybook files for.",
    )
    layout_profile: dict[str, Any] = Field(
        default_factory=dict,
        description="Detected project layout (dirs, naming case, variants, alias).",
    )
    reference_samples: dict[str, str] = Field(
        default_factory=dict,
        description="Matched reference set: one real component + its story variants.",
    )
