"""The part of a run's state a backend tool needs from the runtime."""

from langgraph.prebuilt import InjectedState
from runtime_api.tool_messages import MessageView


class StateKeys(InjectedState):
    """Inject a state dict, asking the runtime for only the keys the tool reads."""

    def __init__(self, *keys: str, messages: MessageView | None = None) -> None:
        super().__init__()
        # Older runtimes ignore the view and send the conversation in full.
        self.keys = (*keys, "messages") if messages is not None else keys
        self.messages = messages
