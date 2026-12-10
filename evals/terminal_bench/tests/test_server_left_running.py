"""Unit tests for ending a trial once Robin replied and only a server it started is left."""

import asyncio
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harbor.models.agent.context import AgentContext
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from harbor_adapter import RobinAgent, RobinSandbox

# A stand-in `robin` that prints a thread URL and then waits, as the real one does while the
# thread still has background work.
WAITING_ROBIN = """#!/bin/sh
[ "$1" = "--help" ] && exit 0
cat > /dev/null
echo "https://robin.test/agents/thread-1"
exec sleep 60
"""

RUN_ID = "01900000-0000-7000-8000-000000000001"
IDLE = {
    "runs": [RUN_ID],
    "running": False,
    "awaiting_delivery": False,
    "background_work": True,
    "workers": [],
}


class ServerLeftRunningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="robin-tb-server-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        env_dir = self.tmp / "task" / "environment"
        env_dir.mkdir(parents=True)
        (env_dir / "Dockerfile").write_text("FROM alpine:latest\n")
        self.task_toml = self.tmp / "task" / "task.toml"
        trial_dir = self.tmp / "jobs" / "job-1" / "share-link__AbC123"
        trial_dir.mkdir(parents=True)
        self.sandbox = RobinSandbox(
            environment_dir=env_dir,
            environment_name="share-link",
            session_id="test-session",
            trial_paths=TrialPaths(trial_dir=trial_dir),
            task_env_config=EnvironmentConfig(),
            api_key="test-key",
        )
        env = {"ROBIN_EVAL_BACKEND_URL": "https://robin.test", "ROBIN_EVAL_API_KEY": "lsv2_sk_x"}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.robin = self.tmp / "robin"
        self.robin.write_text(WAITING_ROBIN)
        self.robin.chmod(0o700)

    def _agent(self) -> RobinAgent:
        agent = RobinAgent(logs_dir=self.tmp / "agent")
        agent.IDLE_POLL_SEC = 0.05
        agent.IDLE_GRACE_SEC = 0.2
        return agent

    def _run(
        self,
        agent: RobinAgent,
        activity: dict[str, object],
        timeout: float,
        *,
        status: str = "success",
    ) -> AgentContext:
        context = AgentContext()
        responses = {
            "https://robin.test/dashboard/api/threads/thread-1/workers": activity,
            f"https://robin.test/dashboard/api/threads/thread-1/runs/{RUN_ID}": {"status": status},
        }
        with (
            patch.object(agent, "binary", new=AsyncMock(return_value=self.robin)),
            patch.object(agent, "workdir", new=AsyncMock(return_value="/app")),
            patch(
                "urllib.request.urlopen",
                side_effect=lambda request, **_: io.BytesIO(
                    json.dumps(responses[request.full_url]).encode()
                ),
            ),
        ):
            asyncio.run(asyncio.wait_for(agent.run("go", self.sandbox, context), timeout))
        return context

    def test_an_opted_in_task_ends_once_only_background_work_is_left(self) -> None:
        self.task_toml.write_text("[metadata]\nleaves_server_running = true\n")
        for status in ("success", "interrupted"):
            with self.subTest(status=status):
                context = self._run(self._agent(), IDLE, timeout=10, status=status)

                self.assertEqual(
                    context.metadata["robin_thread_url"], "https://robin.test/agents/thread-1"
                )

    def test_a_failed_run_with_background_work_is_an_agent_error(self) -> None:
        self.task_toml.write_text("[metadata]\nleaves_server_running = true\n")
        agent = self._agent()

        with self.assertRaisesRegex(RuntimeError, "Robin run ended with status error"):
            self._run(agent, IDLE, timeout=10, status="error")

    def test_other_tasks_wait_for_the_cli(self) -> None:
        self.task_toml.write_text("[metadata]\nsource = 'x'\n")

        with self.assertRaises(TimeoutError):
            self._run(self._agent(), IDLE, timeout=1)

    def test_an_opted_in_task_waits_while_robin_still_runs(self) -> None:
        self.task_toml.write_text("[metadata]\nleaves_server_running = true\n")

        with self.assertRaises(TimeoutError):
            self._run(self._agent(), {**IDLE, "running": True}, timeout=1)

    def test_only_background_work(self) -> None:
        only = RobinAgent.only_background_work
        self.assertTrue(only(IDLE))
        self.assertFalse(only({**IDLE, "background_work": False}))
        self.assertFalse(only({**IDLE, "awaiting_delivery": True}))
        self.assertFalse(only({**IDLE, "workers": [{"active": True}]}))
        # An older backend without the fields never ends a trial early.
        self.assertFalse(only({"settled": False, "workers": []}))


if __name__ == "__main__":
    unittest.main()
