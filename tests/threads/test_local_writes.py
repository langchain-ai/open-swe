import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openswe.threads import local_writes
from openswe.threads.local_writes import (
    _CREATES,
    _OPS_MODULES,
    LocalAgentServerWriteError,
    LocalWrites,
)


async def test_the_sealed_agent_server_creates_no_thread_run_or_cron(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operations = [
        (getattr(importlib.import_module(module), class_name), method)
        for module in _OPS_MODULES
        for class_name, method in _CREATES
    ]
    for ops, method in operations:
        # Put back after the test whatever the seal replaces.
        monkeypatch.setattr(ops, method, ops.__dict__[method])

    LocalWrites().seal()

    for ops, method in operations:
        with pytest.raises(LocalAgentServerWriteError) as refused:
            await getattr(ops, method)(None, "00000000-0000-4000-8000-000000000001")
        assert refused.value.status_code == 410


async def test_a_missing_operation_fails_the_seal_before_anything_is_sealed(monkeypatch):
    put = AsyncMock()
    threads = type("Threads", (), {"put": put, "copy": AsyncMock()})
    crons = type("Crons", (), {"put": AsyncMock()})
    modules = {"langgraph_api.grpc.ops": SimpleNamespace(Threads=threads, Crons=crons)}
    monkeypatch.setattr(local_writes.importlib, "import_module", modules.__getitem__)
    seal = LocalWrites()

    with pytest.raises(RuntimeError, match="Runs"):
        seal.seal()

    assert seal.sealed == []
    assert threads.put is put
