import os
import subprocess
from pathlib import Path

import pytest

from tests.support.user_config import UserConfigIsolation


def _stat(path: Path) -> tuple[int, int] | None:
    return (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None


@pytest.mark.parametrize("use_global_override", [True, False])
def test_global_git_config_written_by_a_subprocess_never_reaches_the_developers(
    user_config: UserConfigIsolation,
    use_global_override: bool,
) -> None:
    env = os.environ.copy()
    assert Path(env["HOME"]) == user_config.root
    assert Path(env["XDG_CONFIG_HOME"]) == user_config.root / "config"
    assert Path(env["GIT_CONFIG_GLOBAL"]) == user_config.root / ".gitconfig"
    if not use_global_override:
        del env["GIT_CONFIG_GLOBAL"]

    developer = {path: _stat(path) for path in user_config.developer_git_configs()}

    subprocess.run(["git", "config", "--global", "user.name", "Robin"], env=env, check=True)
    try:
        written = subprocess.run(
            ["git", "config", "--global", "--show-origin", "--get", "user.name"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    finally:
        subprocess.run(["git", "config", "--global", "--unset", "user.name"], env=env, check=True)

    assert written == f"file:{user_config.git_config}\tRobin\n"
    assert {path: _stat(path) for path in developer} == developer
