"""Per-person preferences stored on the ``users`` row."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from runtime_api.models import SUPPORTED_MODELS

# How much Robin writes in the dashboard while it works, before its answer.
type ProgressUpdates = Literal["quiet", "balanced", "detailed"]


type PersonalListeningChannelId = Annotated[
    str, StringConstraints(pattern=r"^(?:[CG][A-Z0-9]{2,31})?$")
]


class InvalidPersonalListeningChannel(ValueError):
    pass


class UserPreferences(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # The person's Slack DM with the bot is one conversation instead of a thread per message.
    concierge_mode: bool = False
    personal_listening_channel_id: str = ""
    thread_title_instructions: str = ""
    default_thread_model: str = ""
    default_thread_effort: str = ""
    progress_updates: ProgressUpdates = "quiet"
    baby_sit_on_auto_merge: bool = False
    experimental_proactivity: bool = False
    # The private thread Robin's proactive check-ins report in, and when one last started.
    proactive_thread_id: str = ""
    proactive_checked_at: str = ""


class AgentPreferencesPatch(BaseModel):
    """How Robin works for this person, saved from the profile form or a preferences patch."""

    # How Robin titles the threads this person starts; blank keeps Robin's own style.
    thread_title_instructions: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=2_000)] | None
    ) = None
    progress_updates: ProgressUpdates | None = None
    personal_listening_channel_id: PersonalListeningChannelId | None = None
    default_thread_model: str | None = None
    default_thread_effort: str | None = None

    @field_validator("default_thread_effort")
    @classmethod
    def validate_default_thread_effort(cls, value: str | None) -> str | None:
        if value and not any(value in model["efforts"] for model in SUPPORTED_MODELS):
            raise ValueError("Choose a supported reasoning effort")
        return value

    @field_validator("default_thread_model")
    @classmethod
    def validate_default_thread_model(cls, value: str | None) -> str | None:
        if value and not any(
            model["id"] == value
            and not model.get("hidden")
            and model.get("can_be_personal_default", model.get("can_be_default", True))
            for model in SUPPORTED_MODELS
        ):
            raise ValueError("Choose a supported default model, or Auto")
        return value


class UserPreferencesPatch(AgentPreferencesPatch):
    concierge_mode: bool | None = None
    baby_sit_on_auto_merge: bool | None = Field(
        default=None, json_schema_extra={"agent_feature_flag": True}
    )
    experimental_proactivity: bool | None = Field(
        default=None, json_schema_extra={"agent_feature_flag": True}
    )
    proactive_thread_id: str | None = None
    proactive_checked_at: str | None = None
