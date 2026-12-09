"""Which tools run without the thread's sandbox.

Every tool call waits for the thread to be bound to its sandbox and for the sandbox to boot
(``rt.managed_sandbox``): the backend may run the call there, and its proxy callback answers
only for a sandbox a thread is bound to. A tool marked where it is made (``SandboxUse.free``)
does not wait: it runs in this process and reaches neither the sandbox nor anything the
backend runs there. A tool no one marked waits, so a new tool never skips the wait unchecked.

A free tool's result can still reach the sandbox: the agent's ``FilesystemMiddleware``, which
wraps every tool call, writes a long result to a file there (``SandboxUse.offloads``), so a
free call whose result it will write waits once it has run.
"""

from typing import Final

from deepagents.middleware.filesystem import NUM_CHARS_PER_TOKEN
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from langgraph.types import Command

# The longest tool result the agent's FilesystemMiddleware keeps in the conversation, at
# create_deep_agent's default token limit; it writes a longer one to a file in the sandbox
# whole and leaves a preview and the file's path.
TOOL_RESULT_INLINE_CHARS: Final = NUM_CHARS_PER_TOKEN * 20_000


class SandboxUse:
    """Whether a tool's calls wait for the thread's sandbox."""

    _FREE: Final = "open_swe_sandbox_free"

    @classmethod
    def free[T: BaseTool](cls, tool: T) -> T:
        """``tool``, marked as reaching neither the thread's sandbox nor its binding."""
        tool.metadata = {**(tool.metadata or {}), cls._FREE: True}
        return tool

    @classmethod
    def waits(cls, tool: BaseTool | None) -> bool:
        """Whether a call of ``tool`` waits for the sandbox: any tool not marked free does."""
        return tool is None or (tool.metadata or {}).get(cls._FREE) is not True

    @staticmethod
    def offloads(result: ToolMessage | Command) -> bool:
        """Whether the agent's ``FilesystemMiddleware`` may write ``result`` to the sandbox.

        It writes a message whose text blocks, joined as it joins them, run past
        ``TOOL_RESULT_INLINE_CHARS``. A message with any other block (an image, a file) counts
        too: the middleware can write those blocks there as well (``offload_binary_content``).
        """
        if isinstance(result, ToolMessage):
            messages: object = [result]
        else:
            messages = result.update.get("messages") if isinstance(result.update, dict) else None
        for message in messages if isinstance(messages, list) else []:
            if not isinstance(message, ToolMessage):
                continue
            blocks = message.content_blocks
            if any(block["type"] != "text" for block in blocks):
                return True
            text = "\n".join(str(block.get("text", "")) for block in blocks)
            if len(text) > TOOL_RESULT_INLINE_CHARS:
                return True
        return False
