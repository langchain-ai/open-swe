"""Runs in a thread's sandbox to list, read, stat, write or index workspace files.

Run by ``openswe.threads.files`` through ``SandboxScript``. Prints one JSON line.
"""

import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile

MAX_FILE_BYTES = 1024 * 1024
MAX_INDEX_PATHS = 20000


def ignored_paths(root, paths):
    if not paths:
        return set()
    result = subprocess.run(
        ["git", "-C", root, "check-ignore", "-z", "--stdin"],
        input="\0".join(paths).encode() + b"\0",
        capture_output=True,
    )
    return set(result.stdout.decode(errors="replace").split("\0"))


def list_directory(root, target, relative):
    entries = []
    for child in os.scandir(target):
        if child.name == ".git" or not (child.is_dir() or child.is_file()):
            continue
        path = f"{relative}/{child.name}" if relative else child.name
        entries.append({"path": path, "kind": "directory" if child.is_dir() else "file"})
    ignored = ignored_paths(root, [entry["path"] for entry in entries])
    for entry in entries:
        entry["ignored"] = entry["path"] in ignored
    return {"kind": "directory", "entries": entries}


def revision(data):
    if len(data) > MAX_FILE_BYTES or b"\0" in data:
        return None
    try:
        data.decode()
    except UnicodeDecodeError:
        return None
    return hashlib.sha256(data).hexdigest()


def read_file(target):
    size = os.path.getsize(target)
    with open(target, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    binary = b"\0" in data[:MAX_FILE_BYTES]
    return {
        "kind": "file",
        "contents": "" if binary else data[:MAX_FILE_BYTES].decode(errors="replace"),
        "binary": binary,
        "truncated": size > MAX_FILE_BYTES,
        "size": size,
        "revision": revision(data),
    }


def write_file(target, contents, expected):
    if not os.path.isfile(target):
        return {"error": "Path not found."}
    with open(target, "rb") as handle:
        if revision(handle.read(MAX_FILE_BYTES + 1)) != expected:
            return {"conflict": True}
    data = contents.encode()
    if len(data) > MAX_FILE_BYTES:
        return {"error": "File is too large to save."}
    descriptor, temporary = tempfile.mkstemp(
        dir=os.path.dirname(target), prefix="." + os.path.basename(target) + "."
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, stat.S_IMODE(os.stat(target).st_mode))
        os.replace(temporary, target)
    except OSError:
        os.unlink(temporary)
        raise
    return read_file(target)


def stat_file(root, target, within):
    """The file a preview may serve: a regular file, inside ``within`` when it is given.

    ``within`` bounds where a symlink may lead, and no segment below it may be hidden,
    so a page granted one folder reaches nothing beside it. The folder must be its own
    real path: a symlink swapped in for it would carry the grant somewhere else.
    """
    if not os.path.isfile(target):
        return {"error": "Path not found."}
    if within is not None:
        folder = os.path.normpath(os.path.join(root, within))
        if os.path.realpath(folder) != folder:
            return {"error": "Path is outside the preview's folder."}
        below = os.path.relpath(target, folder).split(os.sep)
        if below[0] == ".." or any(part.startswith(".") for part in below):
            return {"error": "Path is outside the preview's folder."}
    return {
        "root": root,
        "path": os.path.relpath(target, root).replace(os.sep, "/"),
        "absolute": target,
        "size": os.path.getsize(target),
    }


def git_paths(root, *flags):
    result = subprocess.run(
        ["git", "-C", root, "ls-files", "-z", *flags], capture_output=True, check=True
    )
    return [path for path in result.stdout.decode(errors="replace").split("\0") if path]


def walk_files(root):
    paths = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        relative = os.path.relpath(directory, root)
        paths.extend(os.path.normpath(os.path.join(relative, name)) for name in filenames)
        if len(paths) >= MAX_INDEX_PATHS:
            break
    return paths


def file_index(root):
    inside_repo = subprocess.run(
        ["git", "-C", root, "rev-parse", "--is-inside-work-tree"], capture_output=True
    )
    if inside_repo.returncode != 0:
        return {"paths": walk_files(root)[:MAX_INDEX_PATHS]}
    # `--cached` keeps tracked files deleted from the working tree until the deletion is staged.
    deleted = set(git_paths(root, "--deleted"))
    paths = git_paths(root, "--cached", "--others", "--exclude-standard")
    return {"paths": [path for path in paths if path not in deleted][:MAX_INDEX_PATHS]}


def read_request(argument):
    if argument.startswith("@"):
        path = argument[1:]
        with open(path, "rb") as handle:
            argument = handle.read()
        os.unlink(path)
    return json.loads(base64.b64decode(argument))


def main(request):
    if not os.path.isdir(request["root"]):
        return {"error": "Workspace not found."}
    root = os.path.realpath(request["root"])
    if request["mode"] == "index":
        return file_index(root)
    relative = request["path"].strip("/")
    target = os.path.realpath(os.path.join(root, relative))
    inside = os.path.commonpath([root, target]) == root
    if not inside or ".git" in os.path.relpath(target, root).split(os.sep):
        return {"error": "Path must be inside the workspace and outside .git."}
    if request["mode"] == "stat":
        return stat_file(root, target, request.get("within"))
    if request["mode"] == "write":
        return write_file(target, request["contents"], request["revision"])
    if os.path.isdir(target):
        return list_directory(root, target, relative)
    if os.path.isfile(target):
        return read_file(target)
    return {"error": "Path not found."}


try:
    print(json.dumps(main(read_request(sys.argv[1]))))
except OSError as error:
    print(json.dumps({"error": error.strerror or str(error)}))
except subprocess.CalledProcessError as error:
    print(json.dumps({"error": error.stderr.decode(errors="replace").strip() or str(error)}))
