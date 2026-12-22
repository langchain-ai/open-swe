"""The agent's memory layers, declared here for the mda CLI; ``agent.py`` decides per run whether
to mount them. This shadows the runtime's ``memory`` module, so it keeps its export."""

from typing import Final

from managed_deepagents import MemoryLayer, define_memory

INTERNAL_CHANNEL_PROVIDER: Final = "slack"

memory = define_memory(agent=MemoryLayer(), user=MemoryLayer())
