# To upstream

Workarounds in this template that belong in the platform.
Remove a row when the real fix ships.

| Workaround | File | Belongs in | Owner |
| --- | --- | --- | --- |
| Schedule tools | `tools/schedules.py` | MDA built-in tools | Mukil |
| Own copy of the tool kit URL rule | `tools/mcp.py` | MDA SDK helper | Kyle |
| In-process backend for 7 Robin calls | `standalone/backend.py` | Robin runtime | Mukil |
| Gateway URL set by hand outside US prod | `.env` | Robin runtime | Mukil |
| Recurring runs post in the thread, not a new one | `tools/schedules.py` | MDA SDK: link a Channel Service new-thread post to its run | Kyle |
| Robin's code installed by path | `pyproject.toml` | Published package | Mukil, Eugene |

## Gaps with no workaround

- Limit which Slack users can start a run (MDA SDK, Kyle).
- Say why a run failed in Slack when a connection is missing, and refuse a deploy that names a connection the workspace lacks (MDA, Kyle).
- Push and open pull requests from the sandbox: removed for now, because the template's GitHub App stays unusable until it is installed, and an install on an org waits for an owner (MDA: one GitHub option; Kyle, Parker).
- Create the tool kit as part of deploy: today someone makes a kit and sets `TOOL_KIT_ID` by hand; deploy should create it under the deployment's ID with `PUT /v1/managed-tools/kits/{deployment_id}` (#84696) and set `TOOL_KIT_ID` (MDA deploy, Kyle).
