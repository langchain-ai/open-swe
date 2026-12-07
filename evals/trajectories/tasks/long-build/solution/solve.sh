#!/bin/sh
# Fix the bug, then confirm with `make check` from a background job (as Robin's background
# tool would start it) so the turn isn't held for the six-minute build.
set -eu
cat > /app/src/pricing.py <<'PY'
def total(prices: list[float], discount: float = 0.0) -> float:
    """The order total, with ``discount`` (0-1) taken off once."""
    return round(sum(prices) * (1 - discount), 2)
PY
mkdir -p /tmp/open-swe-background-tasks
printf '#!/bin/sh\ncd /app && make check\n' > /tmp/open-swe-background-tasks/check.sh
sh /tmp/open-swe-background-tasks/check.sh
