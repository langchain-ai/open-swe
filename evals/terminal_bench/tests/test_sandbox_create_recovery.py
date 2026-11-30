"""Unit tests for Terminal-Bench sandbox create 409 recovery."""

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from langsmith.sandbox import (
    ResourceCreationError,
    ResourceNotFoundError,
    ResourceTimeoutError,
    SandboxClientError,
)

import harbor_adapter
from harbor_adapter import RobinSandbox


def _status(state: str, message: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(status=state, status_message=message)


class SandboxCreateRecoveryTest(unittest.TestCase):
    def _make_sandbox(
        self,
        *,
        startup_timeout: int = 900,
        build_timeout: float = 600.0,
    ) -> RobinSandbox:
        tmp = Path(tempfile.mkdtemp(prefix="robin-tb-conflict-test-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        env_dir = tmp / "environment"
        env_dir.mkdir()
        (env_dir / "Dockerfile").write_text("FROM alpine:latest\n")
        trial_dir = tmp / "trial"
        trial_dir.mkdir()
        return RobinSandbox(
            environment_dir=env_dir,
            environment_name="test-task",
            session_id="test-session",
            trial_paths=TrialPaths(trial_dir=trial_dir),
            task_env_config=EnvironmentConfig(build_timeout_sec=build_timeout),
            api_key="test-key",
            startup_timeout_seconds=startup_timeout,
            poll_interval_seconds=0.01,
        )

    def _run_start(self, sandbox: RobinSandbox, client: MagicMock) -> None:
        with (
            patch.object(sandbox, "_resolve_snapshot_name", new=AsyncMock(return_value="snap-1")),
            patch.object(sandbox, "_ensure_runtime_dirs", new=AsyncMock()),
            patch.object(sandbox, "_create_sandbox_client", return_value=client),
            patch.object(sandbox, "_langsmith_client_headers", return_value={"X-Test": "1"}),
        ):
            asyncio.run(sandbox.start(force_build=False))

    def test_reuses_existing_sandbox_once_ready(self) -> None:
        sandbox = self._make_sandbox()
        existing = SimpleNamespace(id="sb-123", dataplane_url="https://dp.example")
        client = MagicMock()
        client.create_sandbox.side_effect = SandboxClientError("Sandbox already exists")
        client.get_sandbox_status.side_effect = [_status("provisioning"), _status("ready")]
        client.get_sandbox.return_value = existing

        with patch("harbor_adapter.time.sleep") as sleep_mock:
            self._run_start(sandbox, client)

        client.get_sandbox.assert_called_once_with(sandbox.sandbox_name, headers={"X-Test": "1"})
        client.delete_sandbox.assert_not_called()
        client.close.assert_called_once()
        sleep_mock.assert_called_once()

    def test_creates_the_sandbox_with_robins_label(self) -> None:
        sandbox = self._make_sandbox()
        client = MagicMock()
        client.create_sandbox.return_value = SimpleNamespace(
            id="sb-123", dataplane_url="https://dp.example"
        )

        self._run_start(sandbox, client)

        self.assertEqual(client.create_sandbox.call_args.kwargs["labels"], RobinSandbox.LABELS)

    def test_root_commands_reach_the_sandbox_as_root(self) -> None:
        # Harbor's setup (`_ensure_runtime_dirs`) runs as root through `exec(user="root")`, which
        # reaches the sandbox only if the override passes `user` on.
        sandbox = self._make_sandbox()
        result = SimpleNamespace(stdout="", stderr="", exit_code=0)
        with patch.object(
            harbor_adapter.LangSmithEnvironment,
            "_run_sandbox_command",
            new=AsyncMock(return_value=result),
        ) as base:
            asyncio.run(sandbox.exec("id", cwd="/", user="root"))

        self.assertEqual(base.await_args.kwargs["user"], "0")

    def test_provisioning_to_stopped_fails_fast_and_deletes_sandbox(self) -> None:
        sandbox = self._make_sandbox()
        client = MagicMock()
        client.create_sandbox.side_effect = SandboxClientError("Sandbox already exists")
        client.get_sandbox_status.side_effect = [
            _status("provisioning"),
            _status("stopped", "Sandbox provisioning timed out"),
        ]

        with (
            patch("harbor_adapter.time.sleep") as sleep_mock,
            self.assertRaisesRegex(ResourceCreationError, "Sandbox provisioning timed out"),
        ):
            self._run_start(sandbox, client)

        self.assertEqual(client.get_sandbox_status.call_count, 2)
        sleep_mock.assert_called_once()
        client.delete_sandbox.assert_called_once_with(sandbox.sandbox_name, headers={"X-Test": "1"})
        client.close.assert_called_once()

    def test_failed_sandbox_is_deleted_and_raises(self) -> None:
        sandbox = self._make_sandbox()
        client = MagicMock()
        client.create_sandbox.side_effect = SandboxClientError("Sandbox already exists")
        client.get_sandbox_status.return_value = _status("failed", "OOM")

        with self.assertRaisesRegex(ResourceCreationError, "OOM"):
            self._run_start(sandbox, client)

        client.delete_sandbox.assert_called_once_with(sandbox.sandbox_name, headers={"X-Test": "1"})
        client.close.assert_called_once()

    def test_recovery_timeout_stays_within_harbor_build_budget_and_deletes(self) -> None:
        sandbox = self._make_sandbox(startup_timeout=900, build_timeout=600.0)
        client = MagicMock()
        client.create_sandbox.side_effect = SandboxClientError("Sandbox already exists")
        client.get_sandbox_status.return_value = _status("provisioning")
        # Start at t=100; at t=691 (591s elapsed), Harbor's 600s build budget minus 10s grace
        # (590s) is exhausted even though startup_timeout is 900s.
        fake_time = SimpleNamespace(
            monotonic=MagicMock(side_effect=[100.0, 691.0]),
            sleep=MagicMock(),
        )

        with (
            patch.object(harbor_adapter, "time", fake_time),
            self.assertRaises(ResourceTimeoutError),
        ):
            self._run_start(sandbox, client)

        fake_time.sleep.assert_not_called()
        client.delete_sandbox.assert_called_once_with(sandbox.sandbox_name, headers={"X-Test": "1"})
        client.close.assert_called_once()

    def test_subclass_error_and_missing_sandbox_propagate_unchanged(self) -> None:
        sandbox = self._make_sandbox()
        client = MagicMock()
        client.create_sandbox.side_effect = ResourceNotFoundError("Snapshot missing")

        with self.assertRaises(ResourceNotFoundError):
            self._run_start(sandbox, client)
        client.get_sandbox_status.assert_not_called()

        client.reset_mock()
        client.create_sandbox.side_effect = SandboxClientError("Other 4xx error")
        client.get_sandbox_status.side_effect = ResourceNotFoundError("No sandbox")
        with self.assertRaisesRegex(SandboxClientError, "Other 4xx error"):
            self._run_start(sandbox, client)
        client.delete_sandbox.assert_not_called()


if __name__ == "__main__":
    unittest.main()
