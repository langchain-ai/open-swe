"""Which file holds a folder's instructions for coding agents, the same for every run.

The reviewer reads them into its prompt and a coding run's ``read_file`` appends them,
so both follow the same file for each folder.
"""

from typing import Final

AGENT_DOC_FILENAMES: Final = ("AGENTS.md", "CLAUDE.md")
"""A folder's ``AGENTS.md``, the cross-tool standard, or its ``CLAUDE.md`` when it has none.

Only a missing file falls back: one that is empty, too large or unreadable still stands for
its folder, so a secondary file's stale rules are never followed in its place.
"""
