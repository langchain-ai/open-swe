# AGENTS.md

Managed Deep Agents creates every thread's sandbox, and nothing replaces one; the backend only connects to one by its id, and must never create one.
The one exception: a thread from before Robin dropped LangSmith's delete-after-stop timer whose sandbox that timer deleted is unbound, and its runs set `recreate_if_missing` so MDA creates a fresh one instead of refusing to (`ThreadSandbox.replace_expired` in `thread_sandbox.py`).
Every run works in an MDA sandbox: the backend never plans a run without one, and a sandbox it made before MDA owned them is handed to MDA as the next run is planned (`BackendSandbox` in `lifecycle.py`).
An unreachable existing sandbox must raise rather than be abandoned, because a fresh one would lose the thread's work.
Only the read-only reviewer and review scout may opt into abandoning one, which hands the thread to MDA for its next run.

The deployment's sandboxes are LangSmith's (`providers/langsmith.py`).
