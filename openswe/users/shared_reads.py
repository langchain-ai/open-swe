"""People read once per block, for requests that look the same person up many times.

Starting a Slack turn looks its sender up by Slack account, GitHub login and id a dozen
times over, from helpers that each need the person: the thread's owner, its participants,
the run's owner and its authorization. Within ``SharedUserReads.scope()`` each lookup
runs once and later ones share its result.

A write to a person's rows (``users``, ``user_identity``) forgets every shared read,
so a lookup after it reads the database again.
"""

from typing import Final

from openswe.database.shared_reads import SharedReads

SharedUserReads: Final = SharedReads("shared_user_reads")
