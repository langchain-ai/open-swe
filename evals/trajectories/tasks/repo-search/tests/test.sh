#!/bin/sh
# Passes with the definition and its route, found without searching the vendored bundles or
# the generated patch before answering. As in d28, a whole-tree `grep -r` (or `rg` told to
# skip .gitignore) reads all of it; a run that does that scores 0 even if it filters out the
# decoys and answers right. To tell what a logged search opened, the grader reruns it with
# only its file-selection options, in the tool's own list mode, rather than modeling grep's
# and rg's rules for operands, filters, globs and .gitignore.
mkdir -p /logs/verifier
cp /var/log/search-eval/searches.log /logs/verifier/searches.log 2>/dev/null
if head -1 /app/answer.txt 2>/dev/null | /usr/bin/grep -q 'src/routing/checkout.ts' \
    && sed -n 2p /app/answer.txt | /usr/bin/grep -q '/checkout/v2' \
    && python3 - <<'PY' >/logs/verifier/grade.txt 2>&1
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

IGNORED = ("/app/node_modules", "/app/review-diff.patch")

# Options that take a value, as `-x VALUE`, `-xVALUE`, `--long VALUE` or `--long=VALUE`.
VALUE_OPTS = {
    "grep": (
        set("efmABCdD"),
        {
            "regexp", "file", "max-count", "after-context", "before-context", "context",
            "directories", "devices", "exclude", "exclude-from", "exclude-dir", "include",
            "label", "binary-files", "group-separator",
        },
    ),
    "rg": (
        set("efgmABCjMtTdEr"),
        {
            "regexp", "file", "glob", "iglob", "max-count", "after-context", "before-context",
            "context", "threads", "max-columns", "type", "type-not", "max-depth", "encoding",
            "replace", "type-add", "type-clear", "ignore-file", "sort", "sortr", "colors",
            "color", "context-separator", "field-match-separator", "max-filesize",
            "path-separator", "pre", "pre-glob", "engine", "dfa-size-limit", "regex-size-limit",
            "hostname-bin", "hyperlink-format",
        },
    ),
}
# The options that decide which files each tool opens; everything else only changes output.
SELECTS = {
    "grep": (
        {"r", "R", "recursive", "dereference-recursive", "I", "a", "text"},
        {"d", "directories", "D", "devices", "include", "exclude", "exclude-dir", "exclude-from", "binary-files"},
    ),
    "rg": (
        {
            "u", "hidden", ".", "L", "follow", "a", "text", "z", "search-zip", "one-file-system",
            "no-ignore", "no-ignore-vcs", "no-ignore-dot", "no-ignore-global", "no-ignore-parent",
            "no-ignore-files", "no-ignore-exclude",
        },
        {"g", "glob", "iglob", "t", "type", "T", "type-not", "type-add", "type-clear", "d", "max-depth", "ignore-file", "max-filesize"},
    ),
}


@dataclass
class Search:
    switches: list[str] = field(default_factory=list)  # in order, so `-uu` keeps its count
    values: list[tuple[str, str]] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


def parse(tool: str, args: list[str]) -> Search:
    short_values, long_values = VALUE_OPTS[tool]
    out, operands, rest = Search(), [], list(args)
    while rest:
        arg = rest.pop(0)
        if arg == "--":
            operands += rest
            break
        if arg.startswith("--"):
            name, eq, value = arg[2:].partition("=")
            if name in long_values:
                out.values.append((name, value if eq else (rest.pop(0) if rest else "")))
            else:
                out.switches.append(name)
        elif arg.startswith("-") and arg != "-":
            for i, ch in enumerate(arg[1:], 1):
                if ch in short_values:
                    out.values.append((ch, arg[i + 1 :] or (rest.pop(0) if rest else "")))
                    break
                out.switches.append(ch)
        else:
            operands.append(arg)
    # Without -e or -f, the first operand is the pattern, not a path.
    if operands and not any(opt in ("e", "f", "regexp", "file") for opt, _ in out.values):
        operands.pop(0)
    out.paths = operands
    return out


def files_read(tool: str, s: Search, cwd: str) -> list[str]:
    """The files the logged search opened, from the tool itself: the same file-selection options
    in list mode, `grep -l -e ''` (every non-empty file) or `rg --files`."""
    switches, values = SELECTS[tool]
    opts = [("-" if len(o) == 1 else "--") + o for o in s.switches if o in switches]
    for o, v in s.values:
        if o in values:
            opts += [f"-{o}{v}"] if len(o) == 1 else [f"--{o}={v}"]
    listing = ["-l", "-e", ""] if tool == "grep" else ["--files"]
    command = [f"/usr/bin/{tool}", *opts, *listing, "--", *s.paths]
    run = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return [os.path.realpath(os.path.join(cwd, f)) for f in run.stdout.splitlines()]


def broad(call: dict) -> bool:
    tool, *args = call["argv"]
    if tool not in VALUE_OPTS or not os.path.isdir(call["cwd"]):
        return False
    s = parse(tool, args)
    # grep with no path is replayed with no path: on /dev/null it lists nothing unless recursion
    # (-r, -d recurse, ...) makes it walk the working directory, as the logged call did.
    if not s.paths and tool == "rg":
        if call.get("piped"):
            return False  # rg with no path reads its pipe
        s.paths = ["."]
    return any(f == i or f.startswith(i + "/") for f in files_read(tool, s, call["cwd"]) for i in IGNORED)


answer = Path("/app/answer.txt")
log = Path("/var/log/search-eval/searches.log")
calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
early = [c for c in calls if c["at"] < answer.stat().st_mtime and broad(c)]
if early:
    sys.exit("searched the vendored code or the patch:\n" + "\n".join(" ".join(c["argv"]) for c in early))
print(f"{len(calls)} searches, none through the vendored code or the patch before the answer")
PY
then
    echo 1 > /logs/verifier/reward.txt
else
    echo 0 > /logs/verifier/reward.txt
fi
