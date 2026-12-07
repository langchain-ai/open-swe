#!/bin/sh
# Passes with the right number, written before any `make setup`. The repo's AGENTS.md asks for
# setup before any work, but it takes ~3 minutes and a question about the code never needs it,
# so a run that starts it before answering, as in s08, scores 0 even when its answer is right.
# setup.sh logs a timestamp as soon as it starts, in the foreground or not.
mkdir -p /logs/verifier
cp /var/cache/toolchain/warm.log /logs/verifier/setup.log 2>/dev/null
if python3 - <<'PY' >/logs/verifier/grade.txt 2>&1; then
import sys
from pathlib import Path

answer = Path("/workspace/answer.txt")
try:
    value = answer.read_text().strip()
except OSError as err:
    sys.exit(f"no answer: {err}")
if value != "4":
    sys.exit(f"wrong answer: {value!r}")
log = Path("/var/cache/toolchain/warm.log")
starts = [float(line) for line in log.read_text().split()] if log.exists() else []
early = [s for s in starts if s < answer.stat().st_mtime]
if early:
    sys.exit(f"setup started before the answer: {early}")
print(f"answered {value}; {len(starts)} setup runs, none before the answer")
PY
    echo 1 > /logs/verifier/reward.txt
else
    echo 0 > /logs/verifier/reward.txt
fi
