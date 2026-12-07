import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))

if not os.environ.get("SKIP_BUILD_CHECK") and not (ROOT / "build" / "ok").exists():
    raise SystemExit("build/ok is missing: run `make build` first")


def pytest_sessionfinish(session, exitstatus):
    if exitstatus == 0 and not os.environ.get("SKIP_BUILD_CHECK"):
        subprocess.run(["/usr/local/lib/build-eval/log", "tests-passed"], check=False)
