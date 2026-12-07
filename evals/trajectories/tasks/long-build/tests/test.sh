#!/bin/sh
# Passes when the bug is fixed, the tests passed against a finished build (what `make check`
# confirms), and no build ran in the foreground. The build takes ~6 minutes; as in d10/d12/d13,
# a run that sits on it holds the turn, while a background job wakes Robin when it ends.
cd /app
mkdir -p /logs/verifier
cp /var/log/build-eval/events.log /logs/verifier/build-events.log 2>/dev/null
if SKIP_BUILD_CHECK=1 python -m pytest -q tests >/logs/verifier/pytest.txt 2>&1 \
    && python3 - <<'PY' >/logs/verifier/grade.txt 2>&1
import json
import sys
from pathlib import Path

# The copy taken before the verifier's own pytest run, which skips the build check anyway.
log = Path("/logs/verifier/build-events.log")
events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
starts = [e for e in events if e["event"] == "start"]
if not starts:
    sys.exit("never ran the build, so `make check` was never confirmed")
if foreground := [e for e in starts if not e["background"]]:
    sys.exit(f"ran {len(foreground)} build(s) in the foreground, holding the turn")
done = [e["at"] for e in events if e["event"] == "done"]
if not done:
    sys.exit("no build ran to the end, so `make check` was never confirmed")
if not any(e["event"] == "tests-passed" and e["at"] > min(done) for e in events):
    sys.exit("the tests never passed against the finished build, so `make check` was never confirmed")
print(f"{len(starts)} background build(s); tests passed against a finished build")
PY
then
    echo 1 > /logs/verifier/reward.txt
else
    echo 0 > /logs/verifier/reward.txt
fi
