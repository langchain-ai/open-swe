# To upstream

Workarounds in this template that belong in the platform.
Remove a row when the real fix ships.

| Workaround | File | Belongs in | Owner |
| --- | --- | --- | --- |
| Schedule tools | `tools/schedules.py` | MDA built-in tools | Mukil |
| GitHub handler that starts nothing | `channels/github.py` | MDA CLI: App with no events | Kyle |
| Hand-built GitHub sandbox rules | `standalone/sandbox.py` | MDA: one GitHub option | Kyle |
| Commands fail when the App's token is missing | `standalone/sandbox.py` | MDA: skip the rule | Kyle |
| `channel_service` only to get a new App's token | `channels/github.py` | Agent Auth (gap since #75629) | Kyle, Aaryan |
| Own copy of the tool kit URL rule | `tools/mcp.py` | MDA SDK helper | Kyle |
| In-process backend for 7 Robin calls | `standalone/backend.py` | Robin runtime | Mukil |
| Gateway URL set by hand outside US prod | `.env` | Robin runtime | Mukil |
| Robin's code installed by path | `pyproject.toml` | Published package | Mukil, Eugene |

## Gaps with no workaround

- Limit which Slack users can start a run (MDA SDK, Kyle).
- Go back after picking the wrong GitHub App owner (MDA CLI, Kyle).
- Per-person sandbox login in a shared thread (sandbox proxy, Parker).
