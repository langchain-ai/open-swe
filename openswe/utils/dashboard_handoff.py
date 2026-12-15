from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from openswe.input_messages import FieldValue, FieldValues, InputMessageContext

DASHBOARD_HANDOFF_BODY = (
    "This follow-up was sent from Web. The conversation has moved to Web, so answer in "
    "the dashboard stream with a normal assistant message. Do not call slack_reply "
    "unless a later Slack message explicitly moves the conversation back to Slack, or "
    "an event-subscription turn explicitly directs rollout/deployment results to the "
    "Slack thread where that check was requested. That exception applies only to those results."
)
# Stamped by the proxy, never trusted from a client: another agent thread sent
# this on its person's behalf, so it must not move the conversation to Web.
RELAYED_FROM_KEY = "relayed_from_thread_id"
# Where a dashboard message carries its replies: beside the content, so they
# survive both the transcript and the SDK stream paths.
REPLIES_KEY = "replies"
# Where a dashboard message carries local speech-to-IPA dictation metadata.
DICTATION_KEY = "dictation"

_CONTEXT_LIMIT = 4_000
_SELECTION_LIMIT = 20_000
_MAX_PEAKS = 128


class PassageReply(BaseModel):
    """A passage the sender selected and replied to.

    ``before``, ``selection`` and ``after`` are contiguous in the source, so the agent
    can tell exactly which part was selected and read it in place.
    """

    model_config = ConfigDict(extra="forbid")

    source: Literal["conversation", "terminal", "file", "pull_request"]
    part: str | None = Field(default=None, max_length=1_000)
    file: str | None = Field(default=None, max_length=1_000)
    lines: str | None = Field(default=None, max_length=40, pattern=r"^\d+(-\d+)?$")
    before: str = Field(default="", max_length=_CONTEXT_LIMIT)
    selection: str = Field(min_length=1, max_length=_SELECTION_LIMIT)
    after: str = Field(default="", max_length=_CONTEXT_LIMIT)
    comment: str = Field(default="", max_length=_SELECTION_LIMIT)

    def fields(self) -> FieldValues:
        """The reply as the model reads it, source first and the comment last."""
        return {
            "source": self.source,
            "part": self.part,
            "file": self.file,
            "lines": self.lines,
            "before": self.before,
            "selection": self.selection,
            "after": self.after,
            "comment": self.comment,
        }


class DictationMetadata(BaseModel):
    """Metadata for a message dictated locally into phonetic IPA."""

    model_config = ConfigDict(extra="forbid")

    format: Literal["ipa"] = "ipa"
    duration_ms: int = Field(ge=0, le=3_600_000)
    peaks: str = Field(default="", max_length=1_000)
    ipa: str = Field(default="", max_length=_SELECTION_LIMIT)

    @field_validator("peaks")
    @classmethod
    def _validate_peaks(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            return ""
        parts = trimmed.split(",")
        if len(parts) > _MAX_PEAKS:
            raise ValueError(f"peaks must contain at most {_MAX_PEAKS} values")
        normalized: list[str] = []
        for part in parts:
            bar = int(part.strip())
            if bar < 0 or bar > 100:
                raise ValueError("each peak must be between 0 and 100")
            normalized.append(str(bar))
        return ",".join(normalized)

    def fields(self) -> FieldValues:
        """The dictation metadata as embedded inside ``<input-message>``."""
        return {
            "format": self.format,
            "duration_ms": self.duration_ms,
            **({"peaks": self.peaks} if self.peaks else {}),
            **({"ipa": self.ipa} if self.ipa else {}),
        }


_PASSAGE_REPLIES = TypeAdapter(list[PassageReply])


def passage_replies(raw: object) -> list[PassageReply]:
    """The replies a dashboard message carries; raises ``ValidationError`` on a bad one."""
    return [] if raw is None else _PASSAGE_REPLIES.validate_python(raw)


def dictation_metadata(raw: object) -> DictationMetadata | None:
    """The dictation metadata a dashboard message carries; raises ``ValidationError`` on a bad one."""
    return None if raw is None else DictationMetadata.model_validate(raw)


def dashboard_input_context(
    sender_id: str,
    relayed_from: str | None,
    replies: Sequence[PassageReply] = (),
    attached_paths: Sequence[str] = (),
    dictation: DictationMetadata | None = None,
) -> InputMessageContext:
    """The envelope of a dashboard send: typed on Web, or relayed by another agent thread."""
    data: dict[str, FieldValue | FieldValues | list[FieldValues]] = {}
    if replies:
        data["reply"] = [reply.fields() for reply in replies]
    if attached_paths:
        data["attached_file"] = [{"sandbox_path": path} for path in attached_paths]
    if dictation is not None:
        data["dictation"] = dictation.fields()
    context: InputMessageContext = {"sender_id": sender_id, "surface": "web", "kind": "human"}
    if relayed_from is not None:
        context["surface"] = "automation"
        data["relayed_from_thread"] = relayed_from
    if data:
        context["data"] = data
    return context
