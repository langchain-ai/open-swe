from openswe.agent_cost import RUN_COST_ESTIMATE_KEY_PREFIX
from openswe.threads.summary import _run_costs


def test_run_costs_reads_wrapped_and_bare_costs() -> None:
    metadata = {
        "run_cost_usd:a": {"usd": 1.5},
        "run_cost_usd:b": 0.25,
        "run_cost_usd:c": {"usd": None},
        "run_cost_estimate_usd:d": {"usd": 3.0},
        "origin": "slack",
    }

    assert _run_costs(metadata) == {"a": 1.5, "b": 0.25}
    assert _run_costs(metadata, RUN_COST_ESTIMATE_KEY_PREFIX) == {"d": 3.0}
