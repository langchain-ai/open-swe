"""Schedule reviewer tasks in Harbor without importing Harbor into Robin."""

import asyncio
import json
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import mkdtemp
from typing import cast

from langsmith.schemas import Example

from evals.reviewer.target import drain_thread_ids, review_pr


class HarborBatch:
    def __init__(self, jobs_dir: Path, *, concurrency: int, cleanup: bool) -> None:
        jobs_dir.mkdir(parents=True, exist_ok=True)
        self.directory = Path(mkdtemp(prefix="reviewer-", dir=jobs_dir)).resolve()
        self.concurrency = concurrency
        self.cleanup = cleanup
        self.outputs: dict[str, dict[str, object]] = {}
        self.errors: dict[str, str] = {}

    async def run(self, examples: list[Example]) -> None:
        if not examples:
            raise ValueError("No reviewer examples selected")
        tasks = self.directory / "tasks"
        expected: dict[str, str] = {}
        for example in examples:
            task_id = str(example.id)
            inputs = example.inputs
            url = str(inputs["pr_url"])
            if task_id in expected or url in expected.values():
                raise ValueError(f"Duplicate benchmark PR: {url}")
            expected[task_id] = url
            task = tasks / task_id
            (task / "environment").mkdir(parents=True)
            (task / "task.toml").write_text("""[agent]
timeout_sec = 2700
""")
            (task / "instruction.md").write_text(json.dumps(inputs))

        project = Path(__file__).resolve().parents[2]
        env = {
            **{
                k: v
                for k, v in os.environ.items()
                if k not in {"VIRTUAL_ENV", "REVIEWER_EVAL_LANGSMITH_API_KEY"}
            },
            "PYTHONPATH": str(project),
            "REVIEWER_HARBOR_CLEANUP": "1" if self.cleanup else "0",
        }
        print(f"Harbor reviewer artifacts: {self.directory}", flush=True)
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        assert task is not None
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                "uv",
                "run",
                "--locked",
                "--python",
                "3.13",
                "--project",
                str(project / "evals/terminal_bench"),
                "harbor",
                "run",
                "--path",
                str(tasks),
                "--jobs-dir",
                str(self.directory),
                "--job-name",
                "trials",
                "--n-concurrent",
                str(self.concurrency),
                "--disable-verification",
                "--agent",
                "evals.reviewer.harbor_adapter:ReviewerAgent",
                "--env",
                "evals.reviewer.harbor_adapter:ReviewerEnvironment",
                cwd=self.directory,
                env=env,
                start_new_session=True,
            )
        )
        try:
            process = await asyncio.shield(launch)
            code = await process.wait()
        except asyncio.CancelledError:
            loop.add_signal_handler(signal.SIGTERM, lambda: None)
            process = await launch
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.send_signal(signal.SIGINT)
                try:
                    await asyncio.wait_for(process.wait(), timeout=45)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            raise
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
        if code:
            raise RuntimeError(f"Harbor exited {code}; see {self.directory}")
        self.collect(expected)
        print(
            f"Harbor returned {len(self.outputs)} reviewer outputs; {len(self.errors)} trials errored",
            flush=True,
        )

    def collect(self, expected: dict[str, str]) -> None:
        pending = expected.copy()
        outcomes: dict[str, dict[str, object]] = {}
        errors: dict[str, str] = {}
        for path in (self.directory / "trials").glob("*/result.json"):
            trial = json.loads(path.read_text())
            task_id = trial["task_name"]
            output = ((trial.get("agent_result") or {}).get("metadata") or {}).get("review")
            url = pending.get(task_id)
            if url is None:
                raise RuntimeError(f"Unexpected or repeated reviewer trial: {path}")
            del pending[task_id]
            if (error := trial.get("exception_info")) is not None:
                if not isinstance(error, dict) or not isinstance(error.get("exception_type"), str):
                    raise RuntimeError(f"Invalid reviewer trial exception: {path}")
                errors[url] = f"{error['exception_type']}: {error.get('exception_message') or ''}"
                continue
            if (
                not isinstance(output, dict)
                or output.get("pr_url") != url
                or not isinstance(output.get("thread_id"), str)
                or not isinstance(output.get("comments"), list)
                or not isinstance(output.get("publish_completed"), bool)
                or (output["publish_completed"] is False and output["comments"])
            ):
                raise RuntimeError(f"Incomplete or unexpected reviewer trial: {path}")
            outcomes[url] = output
        if pending:
            raise RuntimeError(f"Missing {len(pending)} Harbor trials; see {self.directory}")
        self.outputs = outcomes
        self.errors = errors

    async def replay(self, inputs: dict[str, object]) -> dict[str, object]:
        url = str(inputs["pr_url"])
        if url in self.errors:
            raise RuntimeError(self.errors[url])
        return self.outputs[url]

    @staticmethod
    async def worker(output_path: Path) -> None:
        from evals.reviewer.run_eval import cleanup_threads

        task = asyncio.current_task()
        if task is not None:
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            inputs = cast(dict[str, object], json.load(sys.stdin))
            result = await review_pr(inputs)
            output_path.write_text(json.dumps(result))
        finally:
            if os.environ["REVIEWER_HARBOR_CLEANUP"] == "1":
                await cleanup_threads(drain_thread_ids())


if __name__ == "__main__":
    asyncio.run(HarborBatch.worker(Path(sys.argv[1])))
