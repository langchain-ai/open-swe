#!/bin/sh
# The change's commit names who reported it; their own ticket list is fast.
set -eu
cd /app
reporter=$(git log -i --grep='retry budget' --format='%s%x09%(trailers:key=Reported-by,valueonly)' \
    | grep 'feat(client)' | sed -n 's/.*<\(.*\)>.*/\1/p' | head -1)
for id in $(tixctl list --requester "$reporter" | python3 -c '
import json, sys
print("\n".join(t["id"] for t in json.load(sys.stdin)))'); do
    if tixctl get "$id" | python3 -c '
import json, sys
t = json.load(sys.stdin)
sys.exit(0 if t["messages"][-1].startswith("Done in #4812") else 1)'; then
        echo "$id" > /app/answer.txt
        break
    fi
done
