"""The event stream a dashboard tab joins, whoever started the run."""

from typing import Final

# A join can replay only the modes the run started with. The dashboard consumes
# message chunks and updates, so it never needs a full state snapshot per step.
SERVER_STREAM_MODES: Final = (
    "updates",
    "messages-tuple",
    "custom",
    "tools",
    "lifecycle",
)
