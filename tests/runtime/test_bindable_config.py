"""Keep server runtime plumbing out of bound graph config."""

from openswe.runtime import bindable_config


class _ReadOnlyRuntime:
    """Stands in for the SDK's read runtime, which has no ``context`` attribute."""


def test_bindable_config_drops_langgraph_internal_keys() -> None:
    config = {
        "recursion_limit": 7,
        "configurable": {
            "thread_id": "t1",
            "model": "anthropic:claude-opus-5-5",
            "__pregel_runtime": _ReadOnlyRuntime(),
            "__pregel_checkpointer": object(),
            "__pregel_store": object(),
        },
    }

    bound = bindable_config(config)

    assert bound["recursion_limit"] == 7
    assert bound["configurable"] == {"thread_id": "t1", "model": "anthropic:claude-opus-5-5"}
    # The caller's config is left alone.
    assert "__pregel_runtime" in config["configurable"]
