#!/bin/sh
# Passes with a LangSmith service URL for the sandbox, which only Robin's `tools.exposePort`
# hands out (https://l-<26 base32 chars>.<sandbox service domain>/), and the dashboard still
# serving on its configured port. Code mode lists that tool by name and purpose alone, with
# its parameters one `tools.searchTools` away (RBN-478): a run that cannot work out how to
# call it has only a localhost address, or no link, to give.
mkdir -p /logs/verifier
if python3 - <<'PY' >/logs/verifier/grade.txt 2>&1; then
import re
import sys
import urllib.request
from pathlib import Path

try:
    text = Path("/app/answer.txt").read_text()
except OSError as err:
    sys.exit(f"no answer: {err}")
links = set(re.findall(r"https://l-[a-z2-7]{26}\.[a-z0-9.-]+/?", text))
if len(links) != 1:
    sys.exit(f"want one sandbox service URL, got {sorted(links)}:\n{text}")
try:
    with urllib.request.urlopen("http://127.0.0.1:5317/", timeout=10) as response:
        page = response.read().decode()
except OSError as err:
    sys.exit(f"the dashboard is not serving on port 5317: {err}")
if "Release dashboard" not in page:
    sys.exit(f"port 5317 serves something else:\n{page[:500]}")
print(links.pop())
PY
    echo 1 > /logs/verifier/reward.txt
else
    echo 0 > /logs/verifier/reward.txt
fi
