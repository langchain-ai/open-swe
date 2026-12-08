"""Where runs send their run-complete webhook."""

import pytest

from openswe import dispatch


@pytest.mark.parametrize(
    ("base", "runtime_url", "expected"),
    [
        # A deployment's own https URL.
        ("https://robin.example/webhooks/run-complete", None, True),
        # The platform refuses relative and localhost webhooks.
        ("/webhooks/run-complete", "http://localhost:2025", False),
        ("http://localhost:2024/webhooks/run-complete", "https://mda.example", False),
        ("http://localhost:2024/webhooks/run-complete", None, False),
        # `mda dev` on this machine takes a localhost one.
        ("http://localhost:2024/webhooks/run-complete", "http://localhost:2025", True),
        ("http://127.0.0.1:2024/webhooks/run-complete", "http://127.0.0.1:2025", True),
    ],
)
def test_completion_webhook_reaches_only_a_runtime_that_takes_it(
    base: str, runtime_url: str | None, expected: bool
) -> None:
    url = dispatch._resolve_completion_webhook_url(base, "secret", runtime_url=runtime_url)

    assert url == (f"{base}?token=secret" if expected else None)
