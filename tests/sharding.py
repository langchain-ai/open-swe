import os
import re
import zlib

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep each parameter-free test identity on one CI shard."""
    shard = os.environ.get("PYTEST_SHARD")
    if not shard:
        return
    index, total = (int(part) for part in shard.split("/"))
    selected: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item in items:
        nodeid = re.sub(r"\[.*\]$", "", item.nodeid)
        keep = zlib.crc32(nodeid.encode()) % total == index - 1
        (selected if keep else deselected).append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected
