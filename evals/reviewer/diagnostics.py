"""Report benchmark failures without publishing benchmark data or exception text."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Stage(StrEnum):
    SETUP = "runner_setup"
    DATASET_CONFIG = "dataset_config"
    EXAMPLES = "list_examples"
    DEFINITION = "load_team_definition"
    TEAM_REPLAY = "team_replay_setup"
    COMPARISON = "github_comparison"
    REVIEW = "reviewer_dispatch"
    NORMALIZE = "normalize_findings"
    HARBOR = "harbor_batch"
    EXPERIMENT = "experiment_write_or_score"
    COSTS = "collect_costs"


@dataclass(frozen=True)
class Failure:
    stage: Stage
    error_type: str
    status: int | None
    reason: StrEnum | None = None

    @classmethod
    def capture(
        cls, stage: Stage, error: BaseException, *, reason: StrEnum | None = None
    ) -> Failure:
        name = type(error).__name__
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name):
            name = "UnknownError"
        current: BaseException | None = error
        for _ in range(8):
            if current is None:
                break
            status = getattr(current, "status_code", None)
            response_status = getattr(getattr(current, "response", None), "status_code", None)
            for code in (status, response_status):
                if type(code) is int and 100 <= code <= 599:
                    return cls(stage, name, code, reason)
            current = current.__cause__ or (
                None if current.__suppress_context__ else current.__context__
            )
        return cls(stage, name, None, reason)

    def describe(self) -> str:
        status = f" http_status={self.status}" if self.status is not None else ""
        reason = f" reason={self.reason}" if self.reason is not None else ""
        return f"stage={self.stage} error_type={self.error_type}{status}{reason}"


class PartialBenchmarkError(RuntimeError):
    pass


class EvalDiagnostics:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.stage = Stage.SETUP

    async def run(self, benchmark: Callable[[EvalDiagnostics], Awaitable[None]]) -> None:
        try:
            await benchmark(self)
        except PartialBenchmarkError:
            raise
        except (Exception, SystemExit) as exc:
            if not isinstance(exc, SystemExit) or exc.code != 0:
                self.write(Failure.capture(self.stage, exc).describe())
            raise

    def write(self, line: str) -> None:
        if self.path is not None:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(f"{line}\n")
