"""``evals/trajectories/report.py`` says why each trial errored and counts errors as Harbor does."""

import json
from pathlib import Path

from evals.trajectories.report import Trial, outcome


def _trial(job: Path, name: str, result: dict[str, object]) -> Trial:
    directory = job / name
    directory.mkdir()
    (directory / "result.json").write_text(json.dumps({"task_name": name, **result}))
    return Trial.of(directory)


def _reward(value: float) -> dict[str, object]:
    return {"verifier_result": {"rewards": {"reward": value}}}


def _exception(kind: str, message: str) -> dict[str, str]:
    return {"exception_type": kind, "exception_message": message}


def test_graded_timeout_counts_as_failed_and_errored(tmp_path: Path) -> None:
    trials = [
        _trial(tmp_path, "clean", _reward(1)),
        _trial(
            tmp_path,
            "timed-out",
            {**_reward(0), "exception_info": _exception("AgentTimeoutError", "ran 900s\nmore")},
        ),
    ]

    assert trials[1].error == "AgentTimeoutError: ran 900s"
    assert outcome(trials) == (
        "1 of 2 trials passed, 1 failed, 0 not graded; 1 errored (1 × AgentTimeoutError: ran 900s)"
    )


def test_step_exception_is_the_reason_when_the_trial_has_none(tmp_path: Path) -> None:
    trial = _trial(
        tmp_path,
        "followup",
        {
            "exception_info": None,
            "step_results": [
                {"step_name": "first", "exception_info": None},
                {
                    "step_name": "followup",
                    "exception_info": _exception("VerifierTimeoutError", "verifier ran 300s"),
                },
            ],
        },
    )

    assert trial.reward is None
    assert trial.error == "step followup: VerifierTimeoutError: verifier ran 300s"


def test_errors_group_by_reason_and_a_missing_reward_file_reads_short(tmp_path: Path) -> None:
    compose = {
        "exception_info": _exception("RuntimeError", "Robin can't run a docker-compose task")
    }
    trials = [
        _trial(tmp_path, "a", compose),
        _trial(tmp_path, "b", compose),
        _trial(
            tmp_path,
            "c",
            {"exception_info": _exception("RewardFileNotFoundError", "No reward file at /x/y")},
        ),
        _trial(tmp_path, "d", _reward(0)),
    ]

    assert outcome(trials) == (
        "0 of 4 trials passed, 1 failed, 3 not graded; 3 errored "
        "(2 × RuntimeError: Robin can't run a docker-compose task; "
        "1 × RewardFileNotFoundError: the grader ran but wrote no reward)"
    )
