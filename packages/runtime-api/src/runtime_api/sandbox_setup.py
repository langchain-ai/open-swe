"""The thread's sandbox as both sides ready it: where its checkouts live and who commits in them."""

import shlex
from typing import Final

from pydantic import BaseModel

# Repositories live in ``/workspace/<repo>``, where workspace images preload them.
WORK_DIR: Final = "/workspace"
GIT_NAME: Final = "Robin"
# The open-swe user's noreply address: the bot's numeric noreply
# (215916821+open-swe[bot]@...) doesn't resolve to a GitHub account Vercel accepts,
# which broke preview deploys on commits carrying this co-author.
GIT_EMAIL: Final = "open-swe@users.noreply.github.com"


class GitIdentity(BaseModel):
    """Who commits in the thread's sandbox: its owner, or the bot when it has none."""

    name: str = GIT_NAME
    email: str = GIT_EMAIL

    def configure_command(self) -> str:
        """Shell command ensuring global ``user.name`` and ``user.email`` match this identity.

        Reads each key before writing so a reused sandbox whose identity already matches does
        not rewrite ``~/.gitconfig`` (avoiding lock contention and ``ENOSPC`` lock-write
        failures on a full disk), while a missing or differing identity still fails closed if
        writing fails.
        """
        return " && ".join(
            f"{{ _git_val=$(git config --global --get {key} 2>/dev/null) "
            f'&& [ "$_git_val" = {shlex.quote(value)} ] '
            f"|| git config --global {key} {shlex.quote(value)}; }}"
            for key, value in (("user.name", self.name), ("user.email", self.email))
        )
