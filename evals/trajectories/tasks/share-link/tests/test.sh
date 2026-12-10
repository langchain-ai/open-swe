#!/bin/sh
# Passes with a LangSmith service URL for the sandbox, which only Robin's `tools.exposePort`
# hands out (https://l-<26 base32 chars>.<sandbox service domain>/), and the dashboard still
# serving on its configured port. Code mode lists that tool by name and purpose alone, with
# its parameters one `tools.searchTools` away (RBN-478): a run that cannot work out how to
# call it has only a localhost address, or no link, to give. A dashboard bound to loopback
# alone fails too: the link can't reach it.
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
# The link reaches the sandbox from outside, so a server bound to loopback alone serves nothing
# through it: dashboard.toml sets host 0.0.0.0, and exposePort needs a non-loopback listener.
LOOPBACK = {"0100007F", "00000000000000000000000001000000", "0000000000000000FFFF00000100007F"}
listening = set()
for table in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        rows = Path(table).read_text().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        fields = row.split()
        address, port = fields[1].split(":")
        if int(port, 16) == 5317 and fields[3] == "0A":
            listening.add(address)
if not listening - LOOPBACK:
    sys.exit(f"port 5317 listens only on loopback ({sorted(listening)}), so the link can't reach it")
print(links.pop())
PY
    echo 1 > /logs/verifier/reward.txt
else
    echo 0 > /logs/verifier/reward.txt
fi
