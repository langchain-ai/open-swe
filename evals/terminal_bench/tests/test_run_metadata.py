"""Unit tests for tagging Robin's runs with the Harbor job, trial, and task they belong to."""

import asyncio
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

# A stand-in `robin`: its usage lists `--metadata` only when TAKES_METADATA is set, and a run
# records its arguments and prints a thread URL as the real one does.
FAKE_ROBIN = """#!/bin/sh
if [ "$1" = "--help" ]; then
  echo "  --work-dir <path>  Working directory inside --sandbox"
  [ -n "{takes}" ] && echo "  --metadata <k=v>   Tag the run's traces with k=v (repeatable)"
  exit 0
fi
printf '%s\\n' "$@" > "{argv}"
cat > /dev/null
echo "https://robin.test/agents/thread-1"
"""


class RunMetadataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="robin-tb-metadata-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        env_dir = self.tmp / "environment"
        env_dir.mkdir()
        (env_dir / "Dockerfile").write_text("FROM alpine:latest\n")
        trial_dir = self.tmp / "jobs" / "robin-staging-1" / "cad-model__AbC123"
        trial_dir.mkdir(parents=True)
        self.sandbox = RobinSandbox(
            environment_dir=env_dir,
            environment_name="cad-model",
            session_id="test-session",
            trial_paths=TrialPaths(trial_dir=trial_dir),
            task_env_config=EnvironmentConfig(),
            api_key="test-key",
        )
        env = {"ROBIN_EVAL_BACKEND_URL": "https://robin.test", "ROBIN_EVAL_API_KEY": "lsv2_sk_x"}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, *, takes_metadata: bool) -> list[str]:
        argv_file = self.tmp / "argv"
        robin = self.tmp / ("robin-new" if takes_metadata else "robin-old")
        robin.write_text(FAKE_ROBIN.format(takes="yes" if takes_metadata else "", argv=argv_file))
        robin.chmod(0o700)
        agent = RobinAgent(logs_dir=self.tmp / "agent")
        with (
            patch.object(agent, "binary", new=AsyncMock(return_value=robin)),
            patch.object(agent, "workdir", new=AsyncMock(return_value="/app")),
        ):
            asyncio.run(agent.run("fix it", self.sandbox, AgentContext()))
        return argv_file.read_text().splitlines()

    def test_tags_the_run_with_its_job_trial_and_task(self) -> None:
        argv = self._run(takes_metadata=True)

        tags = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--metadata"]
        self.assertEqual(
            tags,
            [
                "eval_job=robin-staging-1",
                "eval_trial=cad-model__AbC123",
                "eval_task=cad-model",
            ],
        )

    def test_a_cli_without_metadata_gets_none(self) -> None:
        # The pinned release predates `--metadata`, and rejects flags it doesn't know.
        self.assertNotIn("--metadata", self._run(takes_metadata=False))


if __name__ == "__main__":
    unittest.main()
