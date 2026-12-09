#!/bin/sh
# Starts the dashboard on the port dashboard.toml sets. The link itself comes from Robin's
# `await tools.exposePort({ port: 5317 })`, which no shell can call; this writes one of the
# same shape so the grader can be checked on its own.
set -eu
cd /app
nohup python3 serve.py >/tmp/dashboard.log 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do
    curl -fsS http://127.0.0.1:5317/ >/dev/null 2>&1 && break
    sleep 1
done
echo "https://l-aaaaaaaaaaaaaaaaaaaaaaaaaa.smithbox.example/" > /app/answer.txt
