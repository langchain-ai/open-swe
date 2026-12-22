"""What the agent replies in Slack when it can't call the model, by cause; a cause left out
keeps the default reply."""

from typing import Final

from runtime_api.model_errors import ModelFailureReplies

MODEL_FAILURE_REPLIES: Final[ModelFailureReplies] = {}
