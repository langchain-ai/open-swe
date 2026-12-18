"""Run the reviewer eval against the LangSmith dataset.

Usage:
    uv run python -m evals.reviewer.run_eval
"""

import argparse
import asyncio
import logging
import os
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Literal, TypedDict
from uuid import UUID

import yaml
from dotenv import load_dotenv
from langgraph_sdk import get_client
from langsmith import Client, aevaluate

from evals.reviewer.costs import print_summary, record_experiment_costs
from evals.reviewer.diagnostics import EvalDiagnostics, PartialBenchmarkError, Stage
from evals.reviewer.judge import aggregate_pr, judge_match
from evals.reviewer.target import get_langgraph_url

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).with_name("config.toml")
_LANGSMITH_ENDPOINTS = {
    "prod": "https://api.smith.langchain.com",
    "dev": "https://dev.api.smith.langchain.com",
}
DEFAULT_LANGSMITH_PROJECT = "open-swe-evals"
ScoreMode = Literal["all_findings", "surfaced_findings"]
_VALID_SCORE_MODES: set[str] = {"all_findings", "surfaced_findings"}

_ENV_MAPPING: dict[str, str] = {
    "dataset_name": "REVIEWER_EVAL_DATASET_NAME",
    "experiment_prefix": "REVIEWER_EVAL_EXPERIMENT_PREFIX",
    "max_concurrency": "REVIEWER_EVAL_MAX_CONCURRENCY",
    "langgraph_url": "LANGGRAPH_URL",
    "langsmith_project": "LANGSMITH_PROJECT",
    "reviewer_langsmith_project": "REVIEWER_LANGSMITH_PROJECT",
    "assistant_id": "REVIEWER_ASSISTANT_ID",
    "model_id": "REVIEWER_EVAL_MODEL_ID",
    "reasoning_effort": "REVIEWER_EVAL_REASONING_EFFORT",
    "score_mode": "REVIEWER_EVAL_SCORE_MODE",
}


class ReviewerEvalConfig(TypedDict, total=False):
    dataset_name: str
    experiment_prefix: str
    max_concurrency: int
    langgraph_url: str
    langsmith_project: str
    reviewer_langsmith_project: str
    assistant_id: str
    model_id: str
    reasoning_effort: str
    score_mode: ScoreMode


DEFAULT_CONFIG: ReviewerEvalConfig = {
    "dataset_name": "openswe-reviewer-v2",
    "experiment_prefix": "openswe-reviewer-baseline",
    "max_concurrency": 10,
    "langgraph_url": "",
    "langsmith_project": DEFAULT_LANGSMITH_PROJECT,
    "assistant_id": "reviewer",
    "model_id": "anthropic:claude-opus-5-5",
    "reasoning_effort": "high",
    "score_mode": "surfaced_findings",
}


def _parse_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _load_config() -> ReviewerEvalConfig:
    if not CONFIG_PATH.exists():
        return {}
    with CONFIG_PATH.open("rb") as f:
        raw = tomllib.load(f)
    return _coerce_config(raw)


def _coerce_config(raw: dict[str, Any]) -> ReviewerEvalConfig:
    config: ReviewerEvalConfig = {}
    dataset_name = raw.get("dataset_name")
    if isinstance(dataset_name, str) and dataset_name:
        config["dataset_name"] = dataset_name

    experiment_prefix = raw.get("experiment_prefix")
    if isinstance(experiment_prefix, str) and experiment_prefix:
        config["experiment_prefix"] = experiment_prefix

    langgraph_url = raw.get("langgraph_url")
    if isinstance(langgraph_url, str) and langgraph_url:
        config["langgraph_url"] = langgraph_url

    langsmith_project = raw.get("langsmith_project")
    if isinstance(langsmith_project, str) and langsmith_project:
        config["langsmith_project"] = langsmith_project

    reviewer_langsmith_project = raw.get("reviewer_langsmith_project")
    if isinstance(reviewer_langsmith_project, str) and reviewer_langsmith_project:
        config["reviewer_langsmith_project"] = reviewer_langsmith_project

    assistant_id = raw.get("assistant_id")
    if isinstance(assistant_id, str) and assistant_id:
        config["assistant_id"] = assistant_id

    model_id = raw.get("model_id")
    if isinstance(model_id, str) and model_id:
        config["model_id"] = model_id

    reasoning_effort = raw.get("reasoning_effort")
    if isinstance(reasoning_effort, str) and reasoning_effort:
        config["reasoning_effort"] = reasoning_effort

    max_concurrency = raw.get("max_concurrency")
    if isinstance(max_concurrency, int) and max_concurrency > 0:
        config["max_concurrency"] = max_concurrency

    score_mode = raw.get("score_mode")
    if score_mode in _VALID_SCORE_MODES:
        config["score_mode"] = score_mode
    return config


def _load_env_config(env: Mapping[str, str] = os.environ) -> ReviewerEvalConfig:
    raw: dict[str, Any] = {}
    for config_key, env_key in _ENV_MAPPING.items():
        value = env.get(env_key)
        if value is None or value == "":
            continue
        if config_key == "max_concurrency":
            parsed = _parse_int(value)
            if parsed is not None:
                raw[config_key] = parsed
        else:
            raw[config_key] = value
    return _coerce_config(raw)


def _config_from_args(args: argparse.Namespace) -> ReviewerEvalConfig:
    raw: dict[str, Any] = {}
    for key in _ENV_MAPPING:
        value = getattr(args, key, None)
        if value is not None:
            raw[key] = value
    return _coerce_config(raw)


def _resolve_config(cli_config: ReviewerEvalConfig | None = None) -> ReviewerEvalConfig:
    resolved: ReviewerEvalConfig = {
        **DEFAULT_CONFIG,
        **_load_config(),
        **_load_env_config(),
    }
    if cli_config is not None:
        resolved.update(cli_config)
    return resolved


def _apply_config_to_env(config: ReviewerEvalConfig) -> None:
    for config_key, env_key in _ENV_MAPPING.items():
        if config_key == "langsmith_project":
            continue
        value = config.get(config_key)
        if value is not None:
            os.environ[env_key] = str(value)
    _apply_langsmith_project(config.get("langsmith_project"))


def _apply_langsmith_project(project: str | None) -> None:
    """Route eval traces to a dedicated LangSmith project.

    ``project`` is expected to be the resolved value after CLI/env/config
    precedence has already been applied.
    """
    resolved = project or os.environ.get("LANGSMITH_PROJECT") or DEFAULT_LANGSMITH_PROJECT
    os.environ["LANGSMITH_PROJECT"] = resolved
    os.environ.setdefault("LANGSMITH_TRACING", "true")


class DatasetSource:
    def __init__(self, workspace_id: UUID, dataset_id: UUID, endpoint: str) -> None:
        self.workspace_id = workspace_id
        self.dataset_id = dataset_id
        self.endpoint = endpoint

    @classmethod
    async def load(cls, path: Path) -> DatasetSource:
        raw = yaml.safe_load(await asyncio.to_thread(path.read_text, encoding="utf-8"))
        keys = {"langsmith_env", "langsmith_tenant", "langsmith_dataset"}
        if not isinstance(raw, dict) or set(raw) != keys:
            raise ValueError(
                "Expected langsmith_env, langsmith_tenant, and langsmith_dataset in the dataset config"
            )
        env = raw["langsmith_env"]
        if not isinstance(env, str) or env not in _LANGSMITH_ENDPOINTS:
            raise ValueError("langsmith_env must be prod or dev")
        ids: list[UUID] = []
        for key in ("langsmith_tenant", "langsmith_dataset"):
            value = raw[key]
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a UUID")
            try:
                ids.append(UUID(value))
            except ValueError:
                raise ValueError(f"{key} must be a UUID") from None
        workspace_id, dataset_id = ids
        return cls(workspace_id, dataset_id, _LANGSMITH_ENDPOINTS[env])

    async def client(self) -> Client:
        key = os.environ.get("REVIEWER_EVAL_LANGSMITH_API_KEY", "").strip()
        if not key:
            raise ValueError("Set REVIEWER_EVAL_LANGSMITH_API_KEY for the dataset workspace")
        return Client(api_url=self.endpoint, api_key=key, workspace_id=str(self.workspace_id))


async def cleanup_threads(thread_ids: Iterable[str]) -> None:
    """Delete LangGraph threads created during the eval.

    Underlying sandboxes are reclaimed by the provider's TTL — this only
    drops the LangGraph checkpoint/metadata records.
    """
    sdk = get_client(url=get_langgraph_url())
    for tid in thread_ids:
        try:
            await sdk.threads.delete(tid)
        except Exception as exc:
            logger.warning("Failed to delete thread %s: %s", tid, exc)


async def _record_costs(experiment: str, reviewer_project: str | None) -> None:
    if not reviewer_project:
        logger.warning(
            "Skipping cost collection: pass --reviewer-langsmith-project",
            extra={"experiment": experiment},
        )
        return
    try:
        print_summary(await record_experiment_costs(experiment, reviewer_project))
    except Exception:
        logger.exception(
            "Cost collection failed; re-run evals.reviewer.costs",
            extra={"experiment": experiment, "reviewer_project": reviewer_project},
        )


async def main(diagnostics: EvalDiagnostics | None = None) -> None:
    diagnostics = diagnostics or EvalDiagnostics()
    logging.basicConfig(
        level=os.environ.get("REVIEWER_EVAL_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    load_dotenv()

    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None, help="Run only the first N examples.")
    ap.add_argument(
        "--harbor-jobs-dir",
        type=Path,
        help="Save Harbor trial artifacts here (default: a temporary directory).",
    )
    dataset_options = ap.add_mutually_exclusive_group()
    dataset_options.add_argument("--dataset-name", dest="dataset_name")
    dataset_options.add_argument(
        "--dataset-config", type=Path, help="Read a workspace-scoped LangSmith dataset from YAML."
    )
    ap.add_argument(
        "--team-agent", help="Replay this shadow reviewer instead of the general reviewer."
    )
    ap.add_argument("--definition-repo", help="Repository containing the team reviewer definition.")
    ap.add_argument(
        "--definition-sha", help="Exact commit containing the team reviewer definition."
    )
    ap.add_argument("--experiment-prefix", dest="experiment_prefix")
    ap.add_argument("--max-concurrency", dest="max_concurrency", type=int)
    ap.add_argument("--langgraph-url", dest="langgraph_url")
    ap.add_argument("--langsmith-project", dest="langsmith_project")
    ap.add_argument(
        "--reviewer-langsmith-project",
        dest="reviewer_langsmith_project",
        help="Project the reviewer server traces into, for per-PR cost "
        "(default: LANGSMITH_PROJECT before the eval overrides it).",
    )
    ap.add_argument("--assistant-id", dest="assistant_id")
    ap.add_argument("--model-id", dest="model_id")
    ap.add_argument("--reasoning-effort", dest="reasoning_effort")
    ap.add_argument("--score-mode", dest="score_mode", choices=sorted(_VALID_SCORE_MODES))
    ap.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Skip deleting LangGraph threads after the experiment finishes.",
    )
    args = ap.parse_args()
    diagnostics.stage = Stage.DATASET_CONFIG
    try:
        dataset_source = (
            await DatasetSource.load(args.dataset_config) if args.dataset_config else None
        )
        dataset_client = await dataset_source.client() if dataset_source else None
    except (OSError, ValueError, yaml.YAMLError) as exc:
        if diagnostics.path is not None:
            raise
        ap.error(str(exc))
    diagnostics.stage = Stage.SETUP
    if args.limit is not None and args.limit < 1:
        ap.error("--limit must be positive")
    if args.team_agent:
        if not args.definition_repo or not args.definition_sha:
            ap.error("Team replay requires --definition-repo and --definition-sha")
        if args.model_id or args.reasoning_effort or args.assistant_id or args.score_mode:
            ap.error(
                "Team replay uses the pinned team model and findings, not general reviewer overrides"
            )
    elif args.definition_repo or args.definition_sha:
        ap.error("Definition options require --team-agent")
    config = _resolve_config(_config_from_args(args))
    # The eval process retargets LANGSMITH_PROJECT at the eval project; the local
    # server loads the same .env, so the original value is where its traces go.
    reviewer_project = config.get("reviewer_langsmith_project") or os.environ.get(
        "LANGSMITH_PROJECT"
    )
    _apply_config_to_env(config)

    dataset_name = config["dataset_name"]
    experiment_prefix = config["experiment_prefix"]
    max_concurrency = config["max_concurrency"]
    logger.info(
        "Starting reviewer eval: dataset=%s experiment_prefix=%s max_concurrency=%s "
        "model=%s effort=%s score_mode=%s project=%s "
        "assistant_id=%s langgraph_url=%s limit=%s",
        dataset_source.dataset_id if dataset_source else dataset_name,
        experiment_prefix,
        max_concurrency,
        config["model_id"],
        config["reasoning_effort"],
        config["score_mode"],
        config["langsmith_project"],
        config["assistant_id"],
        config["langgraph_url"] or "(default)",
        args.limit,
    )

    diagnostics.stage = Stage.EXAMPLES
    if dataset_source and dataset_client:
        data = list(
            dataset_client.list_examples(dataset_id=dataset_source.dataset_id, limit=args.limit)
        )
    else:
        data = list(Client().list_examples(dataset_name=dataset_name, limit=args.limit))
    if not data:
        raise ValueError("No examples found in the selected reviewer dataset")
    team_metadata: dict[str, Any] = {}
    async with AsyncExitStack() as stack:
        if args.team_agent:
            diagnostics.stage = Stage.DEFINITION
            from evals.reviewer.team_replay import TeamReplay
            from openswe.github.http import GitHubClient

            token = os.environ.get("REVIEWER_EVAL_GITHUB_TOKEN", "").strip()
            if not token:
                ap.error(
                    "Set REVIEWER_EVAL_GITHUB_TOKEN to a read-only GitHub token for team replay"
                )
            github = await stack.enter_async_context(GitHubClient.connect(token=token))
            team = await TeamReplay.load(
                github, args.team_agent, args.definition_repo, args.definition_sha, max_concurrency
            )
            diagnostics.stage = Stage.TEAM_REPLAY
            await team.run(data)
            for failure, count in Counter(team.errors.values()).items():
                diagnostics.write(f"{failure.describe()} trials={count}")
            batch = team
            team_metadata = team.metadata
        else:
            diagnostics.stage = Stage.HARBOR
            from evals.reviewer.harbor_batch import HarborBatch

            batch = HarborBatch(
                args.harbor_jobs_dir or Path(mkdtemp(prefix="robin-reviewer-eval-")),
                concurrency=max_concurrency,
                cleanup=not args.no_cleanup,
            )
            await batch.run(data)
    metadata = {
        **team_metadata,
        "reviewer_selected_prs": len(data),
        "reviewer_errored_prs": len(batch.errors),
        "reviewer_unpublished_prs": sum(
            not output["publish_completed"] for output in batch.outputs.values()
        ),
    }
    diagnostics.write(f"selected_prs={len(data)} errored_prs={len(batch.errors)}")
    diagnostics.stage = Stage.EXPERIMENT
    results = await aevaluate(
        batch.replay,
        data=data,
        client=dataset_client,
        evaluators=[judge_match],
        summary_evaluators=[aggregate_pr],
        experiment_prefix=experiment_prefix,
        metadata=metadata,
        max_concurrency=max_concurrency,
        num_repetitions=1,
    )
    if dataset_source:
        logger.info("Skipping cost collection for an explicitly scoped dataset workspace")
    elif not args.team_agent:
        diagnostics.stage = Stage.COSTS
        await _record_costs(results.experiment_name, reviewer_project)
    if batch.errors:
        raise PartialBenchmarkError(
            f"{len(batch.errors)} reviewer trials errored; partial experiment: {results.experiment_name}"
        )


if __name__ == "__main__":
    path = os.environ.pop("REVIEWER_EVAL_DIAGNOSTICS_FILE", None)
    asyncio.run(EvalDiagnostics(Path(path) if path else None).run(main))
