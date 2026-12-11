import re
import sys
from collections.abc import Iterable

REFERENCE = re.compile(
    r"\b(?:(?:get_)?langgraph_client|get_(?:sync_)?client|(?:Sync)?LangGraphClient|langgraph_sdk\.client)\b"
)
REASON = "No new backend langgraph_client uses: everything must be on MDA now."
# A reviewed exception, explained on the line it allows.
EXEMPT = re.compile(r"# langgraph-client: \S")
# ``url=`` as a get_client call's first argument: a name, attribute or no-argument call.
_CLIENT_URL = re.compile(r"\bget_client\(\s*url=[\w.]+(?:\(\))?\s*(?:,\s*)?")
IMPORT = re.compile(r"^\s*from\s+([\w.]+)\s+import\s+([\w\s,]+?)\s*$")


def _imported(line: str) -> tuple[str, set[str]] | None:
    """The module and names a one-line ``from ... import ...`` statement imports."""
    match = IMPORT.match(line)
    if match is None:
        return None
    return match.group(1), {name.strip() for name in match.group(2).split(",") if name.strip()}


def _in_process(line: str) -> str:
    """The line with its ``get_client`` call's ``url=`` dropped: the same client, reaching
    this deployment's Agent Server in-process instead of through its public URL."""
    return _CLIENT_URL.sub("get_client(", line.strip())


def _keeps(added: str, removed: list[str]) -> bool:
    """Whether ``added`` keeps a reference a line its hunk removed already made: the same
    line, moved or reindented, or the same import trimmed of other names, or the same
    ``get_client`` call without its ``url=``. The removed line it keeps is used up, so one
    removal never allows two additions."""
    kept = next(
        (
            index
            for index, line in enumerate(removed)
            if line.strip() == added.strip() or _in_process(line) == added.strip()
        ),
        None,
    )
    if kept is None and (imported := _imported(added)) is not None:
        kept = next(
            (
                index
                for index, line in enumerate(removed)
                if (was := _imported(line)) is not None
                and was[0] == imported[0]
                and imported[1] <= was[1]
            ),
            None,
        )
    if kept is None:
        return False
    del removed[kept]
    return True


def violations(diff: Iterable[str]) -> list[str]:
    """Each added line that references the client, unless it keeps a reference a line
    its hunk removed already made."""
    path = ""
    line_number = 0
    errors: list[str] = []
    # The lines the current hunk removed that referenced the client.
    removed: list[str] = []
    for line in diff:
        if line.startswith("+++ b/"):
            path = line[6:].strip()
        elif line.startswith("---"):
            continue
        elif line.startswith("@@ "):
            line_number = int(line.split(" +", 1)[1].split(",", 1)[0].split(" ", 1)[0])
            removed = []
        elif line.startswith("-"):
            if REFERENCE.search(line[1:]):
                removed.append(line[1:])
        elif line.startswith("+"):
            if (
                REFERENCE.search(line[1:])
                and not EXEMPT.search(line[1:])
                and not _keeps(line[1:], removed)
            ):
                errors.append(f"{path}:{line_number}: {REASON}")
            line_number += 1
        elif line.startswith(" "):
            line_number += 1
    return errors


if __name__ == "__main__":
    errors = violations(sys.stdin)
    for error in errors:
        print(error, file=sys.stderr)
    sys.exit(bool(errors))
