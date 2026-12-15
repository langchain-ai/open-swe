"""Tool: ``record_dictation_transcript``. Records the model's plain-text reading of a dictated IPA message."""

from typing import Final

from pydantic import BaseModel

MAX_TRANSCRIPT_CHARS: Final = 10_000


class RecordDictationTranscriptResult(BaseModel):
    recorded: bool
    transcript: str | None = None
    error: str | None = None


async def record_dictation_transcript(transcript: str) -> dict[str, object]:
    """Implement the `record_dictation_transcript` tool."""
    # The dashboard UI folds this tool call into the dictated user message bubble.
    text = transcript.strip()
    if not text:
        result = RecordDictationTranscriptResult(
            recorded=False, error="transcript must not be empty"
        )
    elif len(text) > MAX_TRANSCRIPT_CHARS:
        result = RecordDictationTranscriptResult(
            recorded=False,
            error=f"transcript must be at most {MAX_TRANSCRIPT_CHARS} characters",
        )
    else:
        result = RecordDictationTranscriptResult(recorded=True, transcript=text)
    return result.model_dump(mode="json", exclude_none=True)
