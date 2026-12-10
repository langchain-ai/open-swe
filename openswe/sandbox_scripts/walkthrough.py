"""Runs inside a sandbox to do a walkthrough's line-level work next to the pull request's checkout.

The backend keeps a walkthrough as ranges of changed lines and never reads the
diff itself; everything that needs the diff's lines or text happens here. Run
by ``openswe.walkthrough.checkout`` through ``SandboxScript``. Each request
names an ``op``:

- ``index``: every changed file's git hunks, each as its blocks of changed lines.
- ``maps``: how lines moved between an earlier head and merge base and the
  pinned ones, so line sets can be carried to the new head.
- ``render``: line sets as a reader sees them, at real line numbers.
- ``wordless``: which line sets hold only braces, punctuation or blank lines.
- ``read``: files' diffs with every changed line named as planners name it, and a
  heading the backend writes before the first line of each hunk, paged to a size.
"""

import base64
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys

GIT = ["git", "-c", "core.quotePath=false"]
DIFF = [*GIT, "diff", "--no-color", "--no-ext-diff", "--no-renames", "--full-index"]
CONTEXT_LINES = 2
PATHS_PER_CALL = 500
MAX_LINE_CHARS = 2_000
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
WORD_RE = re.compile(r"\w")
LANGUAGES = {
    "py": "python",
    "ts": "typescript",
    "tsx": "typescript",
    "js": "javascript",
    "jsx": "javascript",
    "go": "go",
    "rs": "rust",
    "sql": "sql",
    "sh": "bash",
    "yml": "yaml",
    "yaml": "yaml",
    "json": "json",
    "md": "markdown",
    "css": "css",
    "html": "html",
}


class Refused(Exception):
    pass


def git_lines(args):
    """Lines of a git command's output, read as they come."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert process.stdout is not None
    for raw in process.stdout:
        yield raw.decode("utf-8", errors="replace").rstrip("\n")
    error = process.stderr.read().decode(errors="replace") if process.stderr else ""
    if process.wait() != 0:
        raise Refused(error.strip()[-2000:] or "git failed")


def git_text(args):
    result = subprocess.run(args, capture_output=True)
    if result.returncode != 0:
        raise Refused(result.stderr.decode(errors="replace").strip()[-2000:] or "git failed")
    return result.stdout.decode("utf-8", errors="replace")


def parse_index(lines):
    """Each file's hunks from a diff's lines, every hunk as its blocks of changed lines.

    A block is ``[old_start, old_len, new_start, new_len]`` as ``git diff -U0``
    would head it: with a length of zero, the start is the line just before
    the change.
    """
    files = []
    current = None
    hunk = None
    block = None
    old = new = 0

    def close():
        if block is not None and hunk is not None:
            hunk.append(
                [
                    block[0] if block[1] else block[0] - 1,
                    block[1],
                    block[2] if block[3] else block[2] - 1,
                    block[3],
                ]
            )

    for line in lines:
        if line.startswith("diff --git "):
            close()
            block = hunk = None
            current = {"path": line.rpartition(" b/")[2], "header": [line], "hunks": []}
            files.append(current)
            continue
        if current is None:
            continue
        match = HUNK_RE.match(line)
        if match:
            close()
            block = None
            hunk = []
            current["hunks"].append(hunk)
            # A side of length zero is numbered from the line before it.
            old = int(match.group(1)) + (match.group(2) == "0")
            new = int(match.group(3)) + (match.group(4) == "0")
            continue
        if hunk is None:
            current["header"].append(line)
            if line.startswith("+++ b/"):
                current["path"] = line[6:]
            continue
        if line.startswith("-") or line.startswith("+"):
            if block is None:
                block = [old, 0, new, 0]
            if line.startswith("-"):
                block[1] += 1
                old += 1
            else:
                block[3] += 1
                new += 1
        elif not line.startswith("\\"):
            close()
            block = None
            old += 1
            new += 1
    close()
    return [
        {
            "path": found["path"],
            "hunks": found["hunks"],
            "textless": not found["hunks"],
            "deleted": any(line.startswith("deleted file mode") for line in found["header"]),
            "fingerprint": hashlib.sha256("\n".join(found["header"]).encode()).hexdigest(),
        }
        for found in files
    ]


def index(request):
    return {"files": parse_index(git_lines([*DIFF, *request["revisions"]]))}


def ensure_commit(sha):
    if subprocess.run([*GIT, "cat-file", "-e", sha + "^{commit}"], capture_output=True).returncode:
        subprocess.run([*GIT, "fetch", "--quiet", "origin", sha], capture_output=True)
    return (
        subprocess.run([*GIT, "cat-file", "-e", sha + "^{commit}"], capture_output=True).returncode
        == 0
    )


def line_map(old, new, paths):
    if old == new:
        return {}
    return {
        found["path"]: [block for hunk in found["hunks"] for block in hunk]
        for found in parse_index(git_lines([*DIFF, "-U0", old, new]))
        if found["path"] in paths
    }


def maps(request):
    old_head = request["old_head"]
    if not ensure_commit(old_head):
        return {"missing": old_head}
    old_base = request.get("old_merge_base") or ""
    # Deleted lines are numbered at the old merge base; without it they cannot be carried.
    known = bool(old_base) and ensure_commit(old_base)
    new_base, new_head = (
        git_text([*GIT, "rev-parse", revision]).strip() for revision in request["revisions"]
    )
    names = [*GIT, "diff", "--name-only", "--no-renames"]
    paths = set(git_text([*names, new_base, new_head]).splitlines())
    paths |= set(git_text([*names, old_base if known else new_base, old_head]).splitlines())
    return {
        "added": line_map(old_head, new_head, paths),
        "deleted": line_map(old_base, new_base, paths) if known else None,
    }


def changed_lines(paths, revisions):
    """Each of ``paths``' changed lines at the pinned head, with what renders them."""
    found = {}
    ordered = sorted(paths)
    for at in range(0, len(ordered), PATHS_PER_CALL):
        path = ""
        hunk = -1
        old = new = 0
        diff = [*DIFF, *revisions, "--", *ordered[at : at + PATHS_PER_CALL]]
        for line in git_lines(diff):
            if line.startswith("diff --git "):
                path = line.rpartition(" b/")[2]
                hunk = -1
                continue
            match = HUNK_RE.match(line)
            if match:
                old, hunk = int(match.group(1)), int(match.group(3))
                # A hunk that only deletes numbers its head side from the line before it.
                new = hunk if match.group(4) != "0" else hunk + 1
                continue
            if hunk < 0:
                if line.startswith("+++ b/"):
                    path = line[6:]
                continue
            if line.startswith("-"):
                found.setdefault(path, []).append(("-", old, line[1:], hunk, new - 1))
                old += 1
            elif line.startswith("+"):
                found.setdefault(path, []).append(("+", new, line[1:], hunk, new - 1))
                new += 1
            elif not line.startswith("\\"):
                old += 1
                new += 1
    return found


def contains(spans, lineno):
    lo, hi = 0, len(spans)
    while lo < hi:
        mid = (lo + hi) // 2
        if spans[mid][1] < lineno:
            lo = mid + 1
        else:
            hi = mid
    return lo < len(spans) and spans[lo][0] <= lineno


def selected(lines_by_path, line_set):
    """The changed lines ``line_set`` holds, per file in diff order."""
    chosen = {}
    for path, sides in line_set.items():
        picked = [
            line
            for line in lines_by_path.get(path, [])
            if contains(sides.get(line[0], []), line[1])
        ]
        if picked:
            chosen[path] = picked
    return chosen


def fenced(body, language=""):
    return f"```{language}\n{body.rstrip()}\n```" if body.strip() else "_(nothing to show)_"


def language_for(path):
    extension = posixpath.splitext(path)[1][1:].lower()
    return LANGUAGES.get(extension, extension)


def runs(lines):
    """Split chosen lines at hunk boundaries and where their numbering jumps."""
    out = []
    for line in lines:
        last = out[-1][-1] if out else None
        replacing = (
            last is not None and last[0] == "-" and line[0] == "+" and line[1] == last[4] + 1
        )
        contiguous = last is not None and last[0] == line[0] and line[1] == last[1] + 1
        if last is None or last[3] != line[3] or not (replacing or contiguous):
            out.append([])
        out[-1].append(line)
    return out


def context(text, changed, start, step):
    """Up to ``CONTEXT_LINES`` unchanged head line numbers walking from ``start`` by ``step``."""
    found = []
    lineno = start
    while len(found) < CONTEXT_LINES and 1 <= lineno <= len(text) and lineno not in changed:
        found.append(lineno)
        lineno += step
    return sorted(found)


def head_file(path, cache, head):
    if path not in cache:
        result = subprocess.run([*GIT, "show", head + ":" + path], capture_output=True)
        cache[path] = (
            result.stdout.decode("utf-8", errors="replace").splitlines()
            if result.returncode == 0
            else []
        )
    return cache[path]


def render_one(chosen, lines_by_path, files, head):
    blocks = []
    for path, path_lines in chosen.items():
        text = head_file(path, files, head)
        changed = {line[1] for line in lines_by_path.get(path, []) if line[0] == "+"}
        for run in runs(path_lines):
            plus = [line for line in run if line[0] == "+"]
            minus = [line for line in run if line[0] == "-"]
            if not minus:
                span = f"L{plus[0][1]}" + (f"–{plus[-1][1]}" if len(plus) > 1 else "")
                source = "\n".join(line[2] for line in plus)
                blocks.append(f"`{path}` {span}\n{fenced(source, language_for(path))}")
                continue
            first_new = plus[0][1] if plus else run[0][4] + 1
            last_new = plus[-1][1] if plus else run[0][4]
            before = context(text, changed, first_new - 1, -1)
            after = context(text, changed, last_new + 1, 1)
            new_start = before[0] if before else first_new
            old_start = minus[0][1] - len(before)
            old_count = len(before) + len(minus) + len(after)
            new_count = len(before) + len(plus) + len(after)
            body = [
                f"@@ -{old_start},{old_count} +{new_start},{new_count} @@",
                *(" " + text[n - 1] for n in before),
                *(line[0] + line[2] for line in run),
                *(" " + text[n - 1] for n in after),
            ]
            blocks.append(f"`{path}`\n{fenced(chr(10).join(body), 'diff')}")
    return "\n".join(blocks)


def render(request):
    sets = request["sets"]
    revisions = request["revisions"]
    lines_by_path = changed_lines({path for line_set in sets for path in line_set}, revisions)
    files = {}
    return {
        "codes": [
            render_one(selected(lines_by_path, s), lines_by_path, files, revisions[1]) for s in sets
        ]
    }


def wordless(request):
    sets = request["sets"]
    revisions = request["revisions"]
    lines_by_path = changed_lines({path for line_set in sets for path in line_set}, revisions)
    return {
        "wordless": [
            not any(
                WORD_RE.search(line[2])
                for path_lines in selected(lines_by_path, s).values()
                for line in path_lines
            )
            for s in sets
        ]
    }


def git_hunks(paths, revisions):
    """Each of ``paths``' git hunks in diff order, as ``(path, header, lines)``.

    A line is ``(sign, lineno, text)``: ``+`` numbered at the head, ``-`` at the merge
    base, and `` `` for an unchanged line, numbered at the head.
    """
    for at in range(0, len(paths), PATHS_PER_CALL):
        path = ""
        hunk = None
        old = new = 0
        # Literal pathspecs, so a name such as `src/[id]/page.tsx` matches no other file.
        diff = [
            "git",
            "--literal-pathspecs",
            *DIFF[1:],
            *revisions,
            "--",
            *paths[at : at + PATHS_PER_CALL],
        ]
        for line in git_lines(diff):
            if line.startswith("diff --git "):
                if hunk is not None:
                    yield hunk
                hunk = None
                path = line.rpartition(" b/")[2]
                continue
            match = HUNK_RE.match(line)
            if match:
                if hunk is not None:
                    yield hunk
                hunk = (path, line, [])
                old, new = int(match.group(1)), int(match.group(3))
                # A side of length zero is numbered from the line before it.
                old += match.group(2) == "0"
                new += match.group(4) == "0"
                continue
            if hunk is None:
                if line.startswith("+++ b/"):
                    path = line[6:]
                continue
            if line.startswith("-"):
                hunk[2].append(("-", old, line[1:]))
                old += 1
            elif line.startswith("+"):
                hunk[2].append(("+", new, line[1:]))
                new += 1
            elif not line.startswith("\\"):
                hunk[2].append((" ", new, line[1:]))
                old += 1
                new += 1
        if hunk is not None:
            yield hunk


def labelled(sign, lineno, text):
    # Minified bundles and one-line fixtures would otherwise put one line past a page's budget.
    if len(text) > MAX_LINE_CHARS:
        text = f"{text[:MAX_LINE_CHARS]} … ({len(text) - MAX_LINE_CHARS} more chars)"
    return f"{sign + str(lineno) if sign != ' ' else '':<7}| {text}"


def read(request):
    """The requested files' git hunks, each changed line named and each hunk headed.

    ``files`` lists, in diff order, each file's ``heading`` and its hunks as
    ``[sign, lineno, heading, show]`` by first changed line. A git hunk is shown
    when any hunk it holds is. Output stops near ``budget`` characters at a git hunk,
    or within one too large to show whole, and ``next`` names the changed line to
    resume at with ``start``.
    """
    files = {found["path"]: found for found in request["files"]}
    budget = request["budget"]
    start = tuple(request["start"]) if request.get("start") else None
    out = []
    size = 0
    headed = set()
    for path, header, lines in git_hunks(list(files), request["revisions"]):
        marks = {
            (sign, lineno): (heading, show) for sign, lineno, heading, show in files[path]["marks"]
        }
        changed = [(sign, lineno) for sign, lineno, _ in lines if sign != " "]
        if start is not None:
            if start[0] != path or (start[1], start[2]) not in changed:
                continue
            at = changed.index((start[1], start[2]))
            if at:
                # Resuming inside this git hunk: from the named line, under its hunk's heading.
                first = next(i for i, line in enumerate(lines) if (line[0], line[1]) == changed[at])
                owner = next(point for point in reversed(changed[: at + 1]) if point in marks)
                lines = lines[first:]
                marks = {**marks, changed[at]: marks[owner]}
                header = "@@ (continued) @@"
            start = None
        if not any(marks[point][1] for point in changed if point in marks):
            continue
        # Each entry is output and the changed line a page may stop before it; a hunk's
        # heading and its first line are one entry, so the budget counts both.
        entries = [] if path in headed else [("", None), (f"### {files[path]['heading']}", None)]
        entries.append((header, None))
        for sign, lineno, text in lines:
            point = (sign, lineno) if sign != " " else None
            line = labelled(sign, lineno, text)
            if point in marks:
                line = f"── hunk {marks[point][0]}\n{line}"
            entries.append((line, point))
        text = "\n".join(line for line, _ in entries)
        if size + len(text) > budget and out:
            return {"text": "\n".join(out), "next": [path, *changed[0]]}
        if size + len(text) > budget:
            # One git hunk too large for a page: show what fits, and stop before a changed line.
            kept = []
            used = 0
            progressed = False
            for line, point in entries:
                if point is not None and progressed and used + len(line) > budget:
                    out.append("\n".join(kept))
                    return {"text": "\n".join(out), "next": [path, *point]}
                kept.append(line)
                used += len(line) + 1
                progressed = progressed or point is not None
        out.append(text)
        size += len(text) + 1
        headed.add(path)
    return {"text": "\n".join(out), "next": None}


OPS = {"index": index, "maps": maps, "render": render, "wordless": wordless, "read": read}


def read_request(argument):
    """The request: base64 JSON, or ``@path`` to a file holding it when it is too long for argv."""
    if argument.startswith("@"):
        with open(argument[1:], "rb") as handle:
            data = handle.read()
        os.unlink(argument[1:])
        return json.loads(base64.b64decode(data).decode())
    return json.loads(base64.b64decode(argument).decode())


def main():
    request = read_request(sys.argv[1])
    try:
        os.chdir(request["repo"])
        result = OPS[request["op"]](request)
    except (Refused, OSError) as exc:
        result = {"error": str(exc)}
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
