"""Markdown summary of a reviewer eval experiment, for a GitHub Actions job summary."""

import argparse
import asyncio
from pathlib import Path

from langsmith import Client
from langsmith.schemas import Dataset

from evals.reviewer.run_eval import DatasetSource

METRICS = (
    "core_f2",
    "core_precision",
    "core_recall",
    "strict_f2",
    "f1",
    "precision",
    "recall",
    "tp",
    "fp",
    "fn",
    "n_candidates",
    "n_goldens",
    "cost_usd",
)


class ExperimentSummary:
    """The experiment on ``dataset`` whose name starts with ``prefix``, as Markdown."""

    def __init__(self, client: Client, dataset: Dataset, prefix: str) -> None:
        self.client = client
        self.dataset = dataset
        self.prefix = prefix

    def markdown(self) -> str:
        prefix = f"{self.prefix}-"
        projects = self.client.list_projects(
            reference_dataset_id=self.dataset.id, name_contains=prefix
        )
        found = next((p for p in projects if p.name.startswith(prefix)), None)
        if found is None:
            return f"### Reviewer evals\n\nNo experiment named `{prefix}*` was recorded.\n"
        project = self.client.read_project(project_id=found.id, include_stats=True)
        stats = project.feedback_stats or {}
        metadata = (project.extra or {}).get("metadata", {})
        lines = [
            f"### Reviewer evals: [{project.name}]({project.url})",
            "",
            f"{project.run_count} PRs from `{self.dataset.name}`.",
            "",
        ]
        if isinstance(agent := metadata.get("team_reviewer"), str):
            lines += [
                f"Team reviewer: {agent}; definition: {metadata['definition_sha']}; "
                f"requested model: {metadata['requested_model']}; returned models: "
                f"{', '.join(metadata['returned_models']) or 'none'}.",
                "",
            ]
        if isinstance(selected := metadata.get("reviewer_selected_prs"), int):
            errors = metadata["reviewer_errored_prs"]
            unpublished = metadata["reviewer_unpublished_prs"]
            lines += [
                f"{selected - errors}/{selected} PRs returned review outputs "
                f"({errors} errored, {unpublished} did not publish and were scored as misses).",
                "",
            ]
            if errors:
                lines += ["**Partial experiment: not a complete benchmark.**", ""]
        lines += ["| metric | mean |", "|---|---|"]
        metrics = ("recall", "tp", "fn", "n_goldens") if isinstance(agent, str) else METRICS
        for key in metrics:
            value = (stats.get(key) or {}).get("avg")
            if isinstance(value, int | float):
                lines.append(f"| `{key}` | {value:.3f} |")
        total = metadata.get("cost_total_usd")
        if isinstance(total, int | float):
            priced = metadata.get("cost_priced_prs", 0)
            lines += ["", f"Reviewer cost for {priced} PRs: ${total:.2f}"]
        return "\n".join(lines) + "\n"


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("prefix")
    dataset_options = parser.add_mutually_exclusive_group(required=True)
    dataset_options.add_argument("--dataset-name")
    dataset_options.add_argument("--dataset-config", type=Path)
    args = parser.parse_args()
    if args.dataset_config:
        source = await DatasetSource.load(args.dataset_config)
        client = await source.client()
        dataset = client.read_dataset(dataset_id=source.dataset_id)
    else:
        client = Client()
        dataset = client.read_dataset(dataset_name=args.dataset_name)
    print(ExperimentSummary(client, dataset, args.prefix).markdown())


if __name__ == "__main__":
    asyncio.run(main())
