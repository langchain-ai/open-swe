"""Pin the libraries the image's install adds or upgrades to their uv.lock versions.

The image build installs open-swe with `uv pip install -c /api/constraints.txt -e .`,
which ignores uv.lock and takes the newest release of anything it installs. Run before
that step, this asks uv which libraries the install would add or upgrade, then appends
their uv.lock versions to the constraints file, so the install takes the versions tests
ran against. Libraries the base image already has at a version open-swe accepts are left
alone: the langgraph-api image chose those.

    python3 pin_from_lock.py PROJECT_DIR /api/constraints.txt
"""

import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

_NAME = re.compile(r"^[A-Za-z0-9._-]+")
# A line of `uv pip install --dry-run` output for a library it would install.
_WOULD_INSTALL = re.compile(r"^ \+ ([A-Za-z0-9._-]+)==", re.MULTILINE)


@dataclass(frozen=True)
class LockedProject:
    """A project directory holding pyproject.toml and uv.lock."""

    root: Path

    def requirements(self) -> list[str]:
        """The project's dependencies, with local path sources pointed at their files."""
        pyproject = tomllib.loads((self.root / "pyproject.toml").read_text())
        sources = pyproject.get("tool", {}).get("uv", {}).get("sources", {})
        requirements = []
        for requirement in pyproject["project"]["dependencies"]:
            match = _NAME.match(requirement)
            name = match.group() if match else ""
            path = sources.get(name, {}).get("path")
            if path and (self.root / path).exists():
                requirement = f"{name} @ {(self.root / path).resolve().as_uri()}"
            requirements.append(requirement)
        return requirements

    def locked_versions(self) -> dict[str, set[str]]:
        """The versions uv.lock resolves each PyPI library to."""
        versions: dict[str, set[str]] = {}
        for package in tomllib.loads((self.root / "uv.lock").read_text())["package"]:
            if "registry" in package.get("source", {}):
                versions.setdefault(package["name"], set()).add(package["version"])
        return versions

    def would_install(self, constraints: Path) -> set[str]:
        """The libraries installing the project under these constraints adds or changes."""
        dry_run = subprocess.run(
            ["uv", "pip", "install", "--dry-run", "-c", str(constraints), *self.requirements()],
            capture_output=True,
            text=True,
            check=True,
        )
        names = _WOULD_INSTALL.findall(dry_run.stdout + dry_run.stderr)
        return {re.sub(r"[-_.]+", "-", name).lower() for name in names}

    def pin(self, constraints: Path) -> list[str]:
        """Append the lock's version of each library the install would change.

        Pinning a library to an older version can pull in a dependency the newest one
        didn't need, so this resolves again until the install changes nothing unpinned.
        """
        locked = self.locked_versions()
        # Every library already handled, including those left unpinned: local packages,
        # which uv.lock has no PyPI version for, and libraries it holds at several versions.
        seen: set[str] = set()
        pins: list[str] = []
        for _ in range(10):
            new = self.would_install(constraints) - seen
            if not new:
                return sorted(pins)
            forked = sorted(name for name in new if len(locked.get(name, ())) > 1)
            if forked:
                print(f"Left unpinned, uv.lock holds several versions: {', '.join(forked)}")
            added = [
                f"{name}=={next(iter(locked[name]))}"
                for name in sorted(new)
                if len(locked.get(name, ())) == 1
            ]
            with constraints.open("a") as file:
                file.write("".join(f"{pin}\n" for pin in added))
            pins += added
            seen |= new
        raise RuntimeError("Pinning to uv.lock kept changing what the install would add")


if __name__ == "__main__":
    pinned = LockedProject(Path(sys.argv[1])).pin(Path(sys.argv[2]))
    print(f"Pinned {len(pinned)} libraries to uv.lock: {', '.join(pinned)}")
