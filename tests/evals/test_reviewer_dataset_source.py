import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import requests

from evals.reviewer import harbor_batch, run_eval, summary
from evals.reviewer.diagnostics import EvalDiagnostics, PartialBenchmarkError

WORKSPACE = "aedfe2e3-3811-49a1-974c-9ed2943e0260"
DATASET = "bef81337-b67c-47db-a3f9-7f100602a4ce"


class TestReviewerDatasetSource:
    @pytest.mark.parametrize("errored", [False, True])
    async def test_routes_examples_and_experiment_to_same_client(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, errored: bool
    ) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(
            f"langsmith_env: prod\nlangsmith_tenant: {WORKSPACE}\nlangsmith_dataset: {DATASET}\n"
        )
        monkeypatch.setenv("LANGSMITH_API_KEY", "ambient-test-key")
        monkeypatch.setenv("REVIEWER_EVAL_LANGSMITH_API_KEY", "dataset-test-key")
        monkeypatch.setattr(
            sys,
            "argv",
            ["run_eval", "--dataset-config", str(config), "--limit", "1"],
        )
        monkeypatch.setattr(run_eval, "_apply_config_to_env", Mock())
        example = object()
        client = Mock()
        client.list_examples.return_value = iter([example])
        client_factory = Mock(return_value=client)
        monkeypatch.setattr(run_eval, "Client", client_factory)
        errors = {"private-pr": "private-error"} if errored else {}
        batch = Mock(run=AsyncMock(), errors=errors, outputs={})
        monkeypatch.setattr(harbor_batch, "HarborBatch", Mock(return_value=batch))
        evaluate = AsyncMock(return_value=SimpleNamespace(experiment_name="test"))
        monkeypatch.setattr(run_eval, "aevaluate", evaluate)

        diagnostics = tmp_path / "diagnostics.txt"
        run = EvalDiagnostics(diagnostics)
        if errored:
            with pytest.raises(PartialBenchmarkError):
                await run.run(run_eval.main)
        else:
            await run.run(run_eval.main)
        assert diagnostics.read_text() == f"selected_prs=1 errored_prs={int(errored)}\n"

        client_factory.assert_called_once_with(
            api_url="https://api.smith.langchain.com",
            api_key="dataset-test-key",
            workspace_id=WORKSPACE,
        )
        client.list_examples.assert_called_once_with(dataset_id=UUID(DATASET), limit=1)
        batch.run.assert_awaited_once_with([example])
        assert evaluate.call_args.kwargs["client"] is client
        assert evaluate.call_args.kwargs["data"] == [example]

    async def test_example_listing_failure_reports_status_but_not_error_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["run_eval", "--limit", "1"])
        client = Mock()
        monkeypatch.setattr(run_eval, "Client", Mock(return_value=client))
        response = requests.Response()
        response.status_code = 403

        def fail_listing(**kwargs: object) -> None:
            try:
                raise requests.HTTPError("private endpoint or response", response=response)
            except requests.HTTPError as exc:
                raise RuntimeError("private benchmark data\n::error::unsafe output") from exc

        client.list_examples.side_effect = fail_listing
        diagnostics = tmp_path / "diagnostics.txt"
        with pytest.raises(RuntimeError, match="private benchmark data"):
            await EvalDiagnostics(diagnostics).run(run_eval.main)
        assert (
            diagnostics.read_text()
            == "stage=list_examples error_type=RuntimeError http_status=403\n"
        )

    async def test_summary_routes_to_configured_dataset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(
            f"langsmith_env: prod\nlangsmith_tenant: {WORKSPACE}\nlangsmith_dataset: {DATASET}\n"
        )
        monkeypatch.setenv("REVIEWER_EVAL_LANGSMITH_API_KEY", "dataset-test-key")
        monkeypatch.setattr(sys, "argv", ["summary", "smoke", "--dataset-config", str(config)])
        client = Mock()
        client.read_dataset.return_value = SimpleNamespace(id=UUID(DATASET))
        client.list_projects.return_value = iter([])
        client_factory = Mock(return_value=client)
        monkeypatch.setattr(run_eval, "Client", client_factory)

        await summary.main()

        client_factory.assert_called_once_with(
            api_url="https://api.smith.langchain.com",
            api_key="dataset-test-key",
            workspace_id=WORKSPACE,
        )
        client.read_dataset.assert_called_once_with(dataset_id=UUID(DATASET))
        client.list_projects.assert_called_once_with(
            reference_dataset_id=UUID(DATASET), name_contains="smoke-"
        )
        assert "No experiment named" in capsys.readouterr().out

    async def test_rejects_arbitrary_endpoint(self, tmp_path: Path) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(
            f"langsmith_tenant: {WORKSPACE}\nlangsmith_dataset: {DATASET}\n"
            "langsmith_env: https://example.com\n"
        )
        with pytest.raises(ValueError, match="langsmith_env must be prod or dev"):
            await run_eval.DatasetSource.load(config)

    @pytest.mark.parametrize("field", ["langsmith_tenant", "langsmith_dataset"])
    async def test_rejects_invalid_id(self, tmp_path: Path, field: str) -> None:
        config = tmp_path / "config.yaml"
        fields = {
            "langsmith_env": "prod",
            "langsmith_tenant": WORKSPACE,
            "langsmith_dataset": DATASET,
        }
        fields[field] = "not-a-uuid"
        config.write_text("".join(f"{key}: {value}\n" for key, value in fields.items()))
        with pytest.raises(ValueError, match=f"{field} must be a UUID"):
            await run_eval.DatasetSource.load(config)

    async def test_requires_dedicated_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        source = run_eval.DatasetSource(
            UUID(WORKSPACE), UUID(DATASET), "https://api.smith.langchain.com"
        )
        monkeypatch.setenv("LANGSMITH_API_KEY", "ambient-test-key")
        monkeypatch.delenv("REVIEWER_EVAL_LANGSMITH_API_KEY", raising=False)
        with pytest.raises(ValueError, match="REVIEWER_EVAL_LANGSMITH_API_KEY"):
            await source.client()
