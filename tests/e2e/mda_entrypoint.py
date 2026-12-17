"""LangGraph graph entrypoint for the E2E Managed Deep Agents server.

Serves the graph ``mda build`` compiled from the real ``mda/`` project, with the E2E's
model and sandboxes (``e2e_program.py``), as ``mda dev`` serves it.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import e2e_program  # noqa: E402

e2e_program.apply()

from _mda_entry import agent  # noqa: E402

__all__ = ["agent"]
