"""Score Robin runs from their LangSmith traces.

    uv run python -m evals.trajectories.score <trace-id> [<trace-id> ...]
    uv run python -m evals.trajectories.score --thread <thread-id> --since 2026-11-10
    uv run python -m evals.trajectories.score <trace-id> --feedback

Prints one row per trace; ``--feedback`` also records each score on the trace's root run,
under ``trajectory.<score>``, so a dashboard or an experiment can compare them.
"""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from uuid import UUID, uuid5

from dotenv import load_dotenv
from langsmith import AsyncClient
from langsmith.types.run import Run

from evals.trajectories.scoring import Trajectory

PROJECT = "open-swe-mda-prod-production"


class RobinTraces:
    """The traces Robin writes to one LangSmith project, read through the v2 runs API."""

    def __init__(self, client: AsyncClient, project: str) -> None:
        self.client = client
        self.project = project
        self._project_id: str | None = None

    async def project_id(self) -> str:
        """The project's UUID, which the v2 queries take in place of its name."""
        if self._project_id is None:
            project = await self.client.read_project(project_name=self.project)
            self._project_id = str(project.id)
        return self._project_id

    async def of_thread(self, thread_id: str, since: datetime | None = None) -> list[str]:
        """The trace of every turn of ``thread_id`` since ``since``, or in the last day."""
        roots = self.client.runs.query_v2(
            project_ids=[await self.project_id()],
            is_root=True,
            filter=f'and(eq(metadata_key, "thread_id"), eq(metadata_value, "{thread_id}"))',
            selects=["TRACE_ID"],
            page_size=100,
            # The API wants RFC 3339 times, so a naive date is read as UTC.
            **({"min_start_time": since.replace(tzinfo=since.tzinfo or UTC)} if since else {}),
        )
        return [root.trace_id async for root in roots if root.trace_id is not None]

    async def steps(self, trace_id: str) -> list[Run]:
        """A trace's model and tool calls."""
        response = await self.client.traces.list_runs(
            trace_id,
            project_id=await self.project_id(),
            filter='or(eq(run_type, "llm"), eq(run_type, "tool"))',
            selects=[
                "NAME",
                "RUN_TYPE",
                "START_TIME",
                "END_TIME",
                "INPUTS",
                "OUTPUTS",
                "ERROR",
                "METADATA",
            ],
        )
        return response.items or []

    async def score(self, *trace_ids: str) -> dict[str, float | int | bool]:
        """The scores of ``trace_ids`` taken as one trajectory, as a thread's turns are."""
        traces = await asyncio.gather(*(self.steps(trace) for trace in trace_ids))
        return Trajectory.of(run for runs in traces for run in runs).scores()

    async def record(self, trace_id: str, scores: dict[str, float | int | bool]) -> None:
        """Keep ``scores`` as feedback on the trace's root run, once per key.

        A trace's ID is its root run's ID.
        """
        root = UUID(trace_id)
        project_id = await self.project_id()
        for key, value in scores.items():
            feedback_key = f"trajectory.{key}"
            unanswered = key == "first_reply_seconds" and not scores["replied"]
            await self.client.create_feedback(
                run_id=root,
                trace_id=root,
                session_id=project_id,
                feedback_id=uuid5(root, feedback_key),
                key=feedback_key,
                score=None if unanswered else float(value),
                comment="Robin did not reply" if unanswered else None,
            )


async def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("traces", nargs="*", help="trace IDs to score")
    parser.add_argument("--thread", help="score every turn of this Robin thread instead")
    parser.add_argument(
        "--since", help="with --thread, the earliest turn (ISO date; default: the last day)"
    )
    parser.add_argument("--project", default=PROJECT)
    parser.add_argument("--feedback", action="store_true", help="record scores on each run")
    args = parser.parse_args()

    async with AsyncClient() as client:
        traces = RobinTraces(client, args.project)
        trace_ids: list[str] = list(args.traces)
        if args.thread:
            since = datetime.fromisoformat(args.since) if args.since else None
            trace_ids += await traces.of_thread(args.thread, since)
        for trace_id in trace_ids:
            scores = await traces.score(trace_id)
            print(json.dumps({"trace": trace_id, **scores}))
            if args.feedback:
                await traces.record(trace_id, scores)


if __name__ == "__main__":
    asyncio.run(main())
