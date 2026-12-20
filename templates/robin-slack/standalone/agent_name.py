import os

DEFAULT_AGENT_NAME = "Assistant"


def agent_name() -> str:
    return os.environ.get("AGENT_NAME", "").strip() or DEFAULT_AGENT_NAME
