"""Report a Harbor job of Robin replay tasks: each trial's reward and trajectory scores.

    uv run python -m evals.trajectories.report <job-dir> --project <tracing project>

Each trial's agent log names the Robin thread it ran in; its turns are scored together.
Prints a Markdown table, also appended to ``$GITHUB_STEP_SUMMARY`` when that is set, and
with ``--slack <file>`` writes each task's pass rate there for the run's Slack post.
Without LangSmith credentials only rewards and threads are reported. Exits nonzero when a
trial errored or never reported, so a lost replay fails CI; a low reward does not. With
``--allow-errored``, some errored trials don't fail the job, for a benchmark where a few
trials time out on every run; a trial that never reported, or a job whose every trial
errored, still fails. Harbor grades a trial whose agent timed out, so a reward alone
doesn't show the trial ran cleanly. An errored trial's row says why, and a line above the
table counts the errors by reason, so a task the harness can't run reads apart from a failure.
As in Harbor's error count, a trial that errored counts as errored even when it was graded.
"""

import argparse
import asyncio
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Self

from langsmith import AsyncClient

from evals.trajectories.score import RobinTraces

# The CLI prints the thread's URL on a line of its own once the backend accepts the run.
_THREAD = re.compile(r"^(https?://\S+/agents/([0-9a-f-]{36}))$", re.MULTILINE)
_COLUMNS = (
    "blocking_execute_seconds",
    "used_background",
    "slow_eval_seconds",
    "replied",
    "model_calls",
    "tools_per_call",
)
# The grader ran, but the task's test script exited before writing a reward: the agent's
# work failed the tests, not the harness.
_NO_REWARD = "RewardFileNotFoundError"


@dataclass(frozen=True)
class Trial:
    """One task's run in a Harbor job."""

    task: str
    reward: float | None
    started: datetime | None
    thread_url: str | None
    thread_id: str | None
    error: str | None = None

    @classmethod
    def of(cls, directory: Path) -> Self:
        result = json.loads((directory / "result.json").read_text())
        rewards = (result.get("verifier_result") or {}).get("rewards") or {}
        logs = [
            directory / "agent" / "robin.stdout",
            *sorted(directory.glob("steps/*/agent/robin.stdout")),
        ]
        found = next(
            (
                match
                for path in logs
                if path.exists() and (match := _THREAD.search(path.read_text()))
            ),
            None,
        )
        return cls(
            task=result["task_name"],
            reward=rewards.get("reward"),
            started=datetime.fromisoformat(started)
            if (started := result.get("started_at"))
            else None,
            thread_url=found.group(1) if found else None,
            thread_id=found.group(2) if found else None,
            error=_error(result),
        )

    @classmethod
    def in_job(cls, job: Path) -> list[Self]:
        return sorted(
            (cls.of(path.parent) for path in job.glob("*/result.json")),
            key=lambda trial: trial.task,
        )


def _error(result: dict) -> str | None:
    """Why a trial errored, in one line: its first exception's type and message's first line.

    Like Harbor's ``TrialResult.recorded_exceptions``, the trial's own exception comes first,
    then each step's: a multi-step replay records a step's failure on the step.
    """
    found = [("", result.get("exception_info"))] + [
        (f"step {step.get('step_name')}: ", step.get("exception_info"))
        for step in result.get("step_results") or []
    ]
    where, info = next(((where, info) for where, info in found if info), ("", None))
    if info is None:
        return None
    kind = info.get("exception_type") or "error"
    if kind == _NO_REWARD:
        return f"{where}{kind}: the grader ran but wrote no reward"
    message = (info.get("exception_message") or "").strip().splitlines()
    return f"{where}{kind}: {message[0][:120]}" if message else f"{where}{kind}"


def outcome(trials: list[Trial]) -> str:
    """One line: passes over every trial, the failures and ungraded trials, then the errors
    by reason. A graded trial that errored (an agent timeout) counts both ways."""
    passed = sum(trial.reward == 1 for trial in trials)
    failed = sum(trial.reward is not None and trial.reward != 1 for trial in trials)
    ungraded = sum(trial.reward is None for trial in trials)
    line = f"{passed} of {len(trials)} trials passed, {failed} failed, {ungraded} not graded"
    errors = Counter(trial.error for trial in trials if trial.error is not None)
    if errors:
        reasons = "; ".join(f"{n} × {reason}" for reason, n in errors.most_common())
        line += f"; {errors.total()} errored ({reasons})"
    return line


def pass_rates(trials: list[Trial], attempts: int) -> str:
    """One line per task, its passing trials over its attempts, the failing tasks first.

    An attempt that never reported counts as failed. Empty when no trial was graded, so
    the job reads as one that never ran.
    """
    if all(trial.reward is None for trial in trials):
        return ""
    rewards: dict[str, list[float | None]] = defaultdict(list)
    for trial in trials:
        rewards[trial.task].append(trial.reward)
    lines = []
    for task, runs in sorted(
        rewards.items(), key=lambda item: (item[1].count(1) == attempts, item[0])
    ):
        passed, errored, lost = runs.count(1), runs.count(None), attempts - len(runs)
        line = f"{'✅' if passed == attempts else '⚠️'} `{task}` {passed}/{attempts}"
        notes = [f"{n} {what}" for n, what in ((errored, "errored"), (lost, "never reported")) if n]
        lines.append(line + (f" ({', '.join(notes)})" if notes else ""))
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("job", type=Path, help="the Harbor job directory")
    parser.add_argument("--project", required=True, help="where the deployment traces runs")
    parser.add_argument("--slack", type=Path, help="write each task's pass rate here")
    parser.add_argument(
        "--allow-errored", action="store_true", help="don't fail when only some trials errored"
    )
    args = parser.parse_args()

    traces = (
        RobinTraces(AsyncClient(), args.project) if os.environ.get("LANGSMITH_API_KEY") else None
    )
    header = ["task", "reward", "error", "thread", "wall_seconds", *_COLUMNS]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    trials = Trial.in_job(args.job)
    # Written before the traces are read, so the grades reach Slack even if LangSmith fails.
    if args.slack is not None:
        attempts = json.loads((args.job / "config.json").read_text())["n_attempts"]
        args.slack.write_text(pass_rates(trials, attempts))
    for trial in trials:
        scores: dict[str, float | int | bool] = {}
        if traces is not None and trial.thread_id is not None:
            try:
                scores = await traces.score(*await traces.of_thread(trial.thread_id, trial.started))
            except (
                Exception
            ) as exc:  # The scores add to the grade; one missing trace loses only its row's.
                print(f"::warning::Could not score thread {trial.thread_id}: {exc!r}")
        thread = f"[thread]({trial.thread_url})" if trial.thread_url else "none"
        error = (trial.error or "").replace("|", "\\|")
        row = [trial.task, str(trial.reward), error, thread]
        row += [str(scores.get(column, "")) for column in ("wall_seconds", *_COLUMNS)]
        lines.append("| " + " | ".join(row) + " |")
    table = "\n".join(lines) + "\n"
    report = outcome(trials) + "\n\n" + table
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as out:
            out.write("## Robin replay tasks\n\n" + report)
    job = json.loads((args.job / "result.json").read_text())
    errored = job["stats"]["n_errored_trials"]
    missing = job["n_total_trials"] - len(trials)
    some_clean = errored < len(trials)
    if missing or (errored and not (args.allow_errored and some_clean)):
        raise SystemExit(f"{errored} trial(s) errored and {missing} never reported")


if __name__ == "__main__":
    asyncio.run(main())
