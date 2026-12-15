#!/usr/bin/env bash
# The Managed Deep Agents runtime the E2E backend runs every Open SWE thread
# on: the real mda/ project, compiled by `mda build` and served by `langgraph dev`
# as `mda dev` serves it. Two things differ: the model is the scripted fake
# (mda_entrypoint.py), and run-completion webhooks may target the loopback
# harness, which `mda dev` refuses.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
E2E="$ROOT/tests/e2e"
BUILD="$E2E/.mda-build"
PORT="${E2E_MDA_PORT:-2025}"

# Locally the build is `langsmith mda build`, from this checkout
# (scripts/langsmith-mda). CI sets E2E_MDA_CLI_PREBUILT=1 after installing the Rust
# `mda` CLI (ci_test_robin.yaml), and builds with that until its workflow moves.
MDA=("$ROOT/../scripts/langsmith-mda")
if [[ "${E2E_MDA_CLI_PREBUILT:-0}" == 1 ]]; then
  MDA=(mda)
fi
# mda/README.md, "Agent Server version".
MDA_LANGGRAPH_API_VERSION="$(cat "$ROOT/mda/langgraph-api-version" 2>/dev/null || true)"
export MDA_LANGGRAPH_API_VERSION
(cd "$ROOT/mda" && uv run --locked "${MDA[@]}" build --out "$BUILD")

# The generated config, serving mda_entrypoint.py instead of the generated entry.
# langgraph-api is pinned to the version the build targets, as `mda dev` does.
API_VERSION="$(
  python3 - "$BUILD" <<'EOF'
import json
import sys
from pathlib import Path

build = Path(sys.argv[1])
config = json.loads((build / "langgraph.json").read_text())
config.pop("env", None)
config["graphs"] = {graph: "../mda_entrypoint.py:agent" for graph in config["graphs"]}
config["webhooks"] = {"url": {"disable_loopback": False, "require_https": False}}
(build / "langgraph.e2e.json").write_text(json.dumps(config, indent=2))
print(config["_INTERNAL_docker_tag"].split("-py")[0])
EOF
)"

cd "$BUILD"
# `mda dev` gives each build a loopback handoff secret, which MDA needs to record a
# thread's sandbox binding; the generated `env` is dropped above, so set one here.
exec env MDA_LOCAL_DEV=1 \
  MDA_HANDOFF_SECRET="${MDA_HANDOFF_SECRET:-$(python3 -c 'import secrets; print(secrets.token_hex(32))')}" \
  FF_TRANSCRIPT_API=true \
  MDA_EXPERIMENTAL_FEATURES=media_offload \
  OPEN_SWE_BACKEND_URL="${E2E_BASE:-http://127.0.0.1:${E2E_PORT:-2024}}" \
  LANGSMITH_TRACING=false \
  uv run --project "$ROOT/mda" --locked \
  --with "langgraph-cli[inmem]" --with "langgraph-api[inmem]==${API_VERSION}" \
  langgraph dev --config langgraph.e2e.json --port "$PORT" \
  --no-browser --no-reload --allow-blocking
