"""Tests for subdirectory AGENTS.md auto-loading on read_file."""

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest
from deepagents.backends.protocol import BackendProtocol
from langchain_core.messages import AIMessage, ToolMessage, message_to_dict, messages_from_dict
from langgraph.prebuilt.tool_node import ToolCallRequest
from rt.subdir_agents import SubdirAgentsReadMiddleware


class FakeReadResult:
    def __init__(
        self, *, content: str | None = None, encoding: str = "utf-8", error: str | None = None
    ) -> None:
        self.error = error
        self.file_data = None if content is None else {"content": content, "encoding": encoding}


class FakeBackend(BackendProtocol):
    def __init__(self, results: dict[str, Any]) -> None:
        self.results = results
        self.reads: list[str] = []

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> Any:
        self.reads.append(file_path)
        result = self.results.get(file_path)
        if isinstance(result, Exception):
            raise result
        if result is None:
            return FakeReadResult(error=f"File '{file_path}': file_not_found")
        return result


def _request(
    name: str, args: dict[str, object], backend: FakeBackend, *, call_id: str = "call-1"
) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": name, "args": args, "id": call_id},
        tool=None,
        runtime=MagicMock(config={"configurable": {"thread_id": "t1"}}, backend=backend),
        state={"messages": []},
    )


def _ok(name: str, content: str = "file content") -> ToolMessage:
    return ToolMessage(content=content, tool_call_id="call-1", status="success", name=name)


def _tool_result(result: object) -> ToolMessage:
    assert isinstance(result, ToolMessage)
    return result


async def test_read_file_appends_applicable_agents_in_root_to_leaf_order() -> None:
    backend = FakeBackend(
        {
            "/repo/AGENTS.md": FakeReadResult(content="root rules"),
            "/repo/pkg/AGENTS.md": FakeReadResult(content="pkg rules"),
        }
    )
    request = _request("read_file", {"file_path": "/repo/pkg/src/app.py"}, backend)

    async def handler(_req: Any) -> ToolMessage:
        return _ok("read_file")

    result = _tool_result(await SubdirAgentsReadMiddleware().awrap_tool_call(request, handler))

    assert isinstance(result.content, str)
    assert "<system-reminder>" in result.content
    assert (
        "Loaded applicable AGENTS.md / CLAUDE.md instructions for `/repo/pkg/src/app.py`"
        in result.content
    )
    assert result.content.index("Instructions from: /repo/AGENTS.md") < result.content.index(
        "Instructions from: /repo/pkg/AGENTS.md"
    )
    assert "root rules" in result.content
    assert "pkg rules" in result.content
    assert backend.reads == [
        f"{folder}/{name}"
        for folder in ("/repo", "/repo/pkg", "/repo/pkg/src")
        for name in ("AGENTS.md", "CLAUDE.md")
    ]

    request.state["messages"] = [result]
    request.tool_call["args"]["file_path"] = "/repo/pkg/src/other.py"
    again = _tool_result(await SubdirAgentsReadMiddleware().awrap_tool_call(request, handler))
    assert again.content == "file content"
    assert len(backend.reads) == 6


@pytest.mark.parametrize("direct_read", [False, True])
async def test_agents_delivery_is_scoped_to_visible_conversation_history(direct_read: bool) -> None:
    backend = FakeBackend({"/repo/pkg/AGENTS.md": FakeReadResult(content="pkg rules")})
    middleware = SubdirAgentsReadMiddleware()

    async def handler(_req: object) -> ToolMessage:
        return _ok("read_file", "pkg rules" if direct_read else "file content")

    for _conversation in ("parent", "first subagent", "sibling subagent"):
        path = "/repo/pkg/AGENTS.md" if direct_read else "/repo/pkg/a.py"
        first = _tool_result(
            await middleware.awrap_tool_call(
                _request("read_file", {"file_path": path}, backend), handler
            )
        )
        assert "pkg rules" in first.content
        if not direct_read:
            assert "system-reminder" in first.content
        resumed = _request("read_file", {"file_path": "/repo/pkg/b.py"}, backend)
        resumed.state["messages"] = messages_from_dict([message_to_dict(first)])
        second = _tool_result(await SubdirAgentsReadMiddleware().awrap_tool_call(resumed, handler))
        assert "system-reminder" not in second.content

        resumed.state["_summarization_event"] = {"cutoff_index": 1}
        after_summary = _tool_result(await middleware.awrap_tool_call(resumed, handler))
        assert "system-reminder" in after_summary.content
        assert "pkg rules" in after_summary.content


@pytest.mark.parametrize(
    ("files", "read", "delivered"),
    [
        ({"CLAUDE.md": "claude rules"}, "a.py", "claude rules"),
        ({"AGENTS.md": "agents rules", "CLAUDE.md": "claude rules"}, "a.py", "agents rules"),
        ({"AGENTS.md": " \n", "CLAUDE.md": "claude rules"}, "a.py", None),
        ({"AGENTS.md": RuntimeError("unavailable"), "CLAUDE.md": "claude rules"}, "a.py", None),
        ({"AGENTS.md": "agents rules", "CLAUDE.md": "claude rules"}, "CLAUDE.md", "agents rules"),
        ({"CLAUDE.md": "claude rules"}, "CLAUDE.md", None),
    ],
    ids=[
        "no AGENTS.md",
        "AGENTS.md wins",
        "blank AGENTS.md",
        "unreadable AGENTS.md",
        "CLAUDE.md read beside AGENTS.md",
        "CLAUDE.md read as its folder's file",
    ],
)
async def test_claude_md_stands_in_only_for_a_missing_agents_md(
    files: dict[str, str | Exception], read: str, delivered: str | None
) -> None:
    backend = FakeBackend(
        {
            f"/repo/{name}": FakeReadResult(content=found) if isinstance(found, str) else found
            for name, found in files.items()
        }
    )
    request = _request("read_file", {"file_path": f"/repo/{read}"}, backend)

    async def handler(_req: object) -> ToolMessage:
        return _ok("read_file")

    result = _tool_result(await SubdirAgentsReadMiddleware().awrap_tool_call(request, handler))

    assert ("<system-reminder>" in result.content) is (delivered is not None)
    for rules in ("agents rules", "claude rules"):
        assert (rules in result.content) is (rules == delivered), rules
    request.state["messages"] = [result]
    request.tool_call["args"]["file_path"] = "/repo/b.py"
    again = _tool_result(await SubdirAgentsReadMiddleware().awrap_tool_call(request, handler))
    assert again.content == "file content"


@pytest.mark.parametrize(
    ("args", "appended"),
    [
        ({}, False),
        ({"offset": -1, "limit": "1000"}, False),
        ({"limit": 5}, True),
        ({"offset": 3}, True),
    ],
    ids=["whole file", "whole file in loose args", "first lines only", "from a later line"],
)
async def test_reading_an_instruction_file_appends_it_only_when_lines_were_skipped(
    args: dict[str, object], appended: bool
) -> None:
    backend = FakeBackend({"/repo/AGENTS.md": FakeReadResult(content="agents rules")})
    request = _request("read_file", {"file_path": "/repo/AGENTS.md", **args}, backend)

    async def handler(_req: object) -> ToolMessage:
        return _ok("read_file")

    result = _tool_result(await SubdirAgentsReadMiddleware().awrap_tool_call(request, handler))

    assert ("agents rules" in result.content) is appended
    assert result.additional_kwargs["robin_loaded_agents"] == ["/repo/AGENTS.md"]


@pytest.mark.parametrize(
    "failure",
    [FakeReadResult(error="unavailable"), RuntimeError("unavailable")],
)
async def test_failed_ancestor_read_is_retried(failure: FakeReadResult | RuntimeError) -> None:
    backend = FakeBackend(
        {
            "/repo/AGENTS.md": FakeReadResult(content="root rules"),
            "/repo/pkg/AGENTS.md": failure,
        }
    )
    middleware = SubdirAgentsReadMiddleware()
    request = _request("read_file", {"file_path": "/repo/pkg/a.py"}, backend)

    async def handler(_req: object) -> ToolMessage:
        return _ok("read_file")

    first = _tool_result(await middleware.awrap_tool_call(request, handler))
    assert "root rules" in first.content
    assert "pkg rules" not in first.content
    request.state["messages"] = [first]
    backend.results["/repo/pkg/AGENTS.md"] = FakeReadResult(content="pkg rules")
    retried = _tool_result(await middleware.awrap_tool_call(request, handler))
    assert "pkg rules" in retried.content
    assert "root rules" not in retried.content


async def test_failed_direct_read_does_not_suppress_ancestor_instructions() -> None:
    backend = FakeBackend({"/repo/pkg/AGENTS.md": FakeReadResult(content="pkg rules")})
    middleware = SubdirAgentsReadMiddleware()
    request = _request("read_file", {"file_path": "/repo/pkg/AGENTS.md"}, backend)

    async def failed(_req: object) -> ToolMessage:
        return _ok("read_file", "unavailable").model_copy(update={"status": "error"})

    first = _tool_result(await middleware.awrap_tool_call(request, failed))
    request.state["messages"] = [first]
    request.tool_call["args"]["file_path"] = "/repo/pkg/a.py"

    async def handler(_req: object) -> ToolMessage:
        return _ok("read_file")

    retried = _tool_result(await middleware.awrap_tool_call(request, handler))
    assert "pkg rules" in retried.content


async def test_parallel_reads_in_one_step_append_each_agents_file_once() -> None:
    backend = FakeBackend({"/repo/AGENTS.md": FakeReadResult(content="root rules")})
    middleware = SubdirAgentsReadMiddleware()
    issuer = AIMessage(
        content="",
        id="ai-1",
        tool_calls=[
            {"name": "read_file", "args": {"file_path": f"/repo/{name}"}, "id": name}
            for name in ("a.md", "b.md", "c.md")
        ],
    )

    async def read(name: str) -> ToolMessage:
        request = _request("read_file", {"file_path": f"/repo/{name}"}, backend, call_id=name)
        request.state["messages"] = [issuer]

        async def handler(_req: object) -> ToolMessage:
            await asyncio.sleep(0)
            return ToolMessage(content=name, tool_call_id=name, status="success", name="read_file")

        return _tool_result(await middleware.awrap_tool_call(request, handler))

    results = await asyncio.gather(*(read(name) for name in ("a.md", "b.md", "c.md")))

    assert sum("root rules" in str(result.content) for result in results) == 1
    assert backend.reads == ["/repo/AGENTS.md", "/repo/CLAUDE.md"]


async def test_the_next_step_does_not_inherit_a_previous_steps_claims() -> None:
    backend = FakeBackend({"/repo/AGENTS.md": FakeReadResult(content="root rules")})
    middleware = SubdirAgentsReadMiddleware()

    async def read(ai_id: str) -> ToolMessage:
        call_id = f"{ai_id}-call"
        request = _request("read_file", {"file_path": "/repo/a.md"}, backend, call_id=call_id)
        request.state["messages"] = [
            AIMessage(content="", id=ai_id, tool_calls=[request.tool_call])
        ]

        async def handler(_req: object) -> ToolMessage:
            return ToolMessage(
                content="a", tool_call_id=call_id, status="success", name="read_file"
            )

        return _tool_result(await middleware.awrap_tool_call(request, handler))

    first, second = await read("ai-1"), await read("ai-2")

    # The second step's state does not hold the first result (it was summarized away, say),
    # so it must load the instructions again rather than trust a stale claim.
    assert "root rules" in str(first.content)
    assert "root rules" in str(second.content)


async def test_instructions_are_looked_for_while_the_file_is_read() -> None:
    backend = FakeBackend({"/repo/AGENTS.md": FakeReadResult(content="root rules")})
    middleware = SubdirAgentsReadMiddleware()
    request = _request("read_file", {"file_path": "/repo/a.py"}, backend)
    looked_while_reading: list[list[str]] = []

    async def handler(_req: object) -> ToolMessage:
        # The read yields while it runs, as a sandbox read does.
        for _ in range(5):
            await asyncio.sleep(0)
        looked_while_reading.append(list(backend.reads))
        return _ok("read_file")

    result = _tool_result(await middleware.awrap_tool_call(request, handler))

    assert looked_while_reading == [["/repo/AGENTS.md", "/repo/CLAUDE.md"]]
    assert "root rules" in result.content


@pytest.mark.parametrize("undeliverable", ["error", "image"])
async def test_a_read_in_a_step_that_cannot_deliver_leaves_its_instructions_to_a_sibling(
    undeliverable: str,
) -> None:
    """Reads in a step run together, so a sibling has already chosen what to look for when
    the read that cannot carry the instructions (it failed, or returned an image) ends."""
    backend = FakeBackend({"/repo/AGENTS.md": FakeReadResult(content="root rules")})
    middleware = SubdirAgentsReadMiddleware()
    names = ("first.md", "second.md")
    issuer = AIMessage(
        content="",
        id="ai-1",
        tool_calls=[
            {"name": "read_file", "args": {"file_path": f"/repo/{name}"}, "id": name}
            for name in names
        ],
    )
    both_started = asyncio.Barrier(2)
    first_done = asyncio.Event()

    async def read(name: str) -> ToolMessage:
        request = _request("read_file", {"file_path": f"/repo/{name}"}, backend, call_id=name)
        request.state["messages"] = [issuer]

        async def handler(_req: object) -> ToolMessage:
            await both_started.wait()
            if name == "first.md":
                first_done.set()
                if undeliverable == "error":
                    return ToolMessage(
                        content="not found", tool_call_id=name, status="error", name="read_file"
                    )
                return ToolMessage(
                    content=[{"type": "image", "base64": "aGk=", "mime_type": "image/png"}],
                    tool_call_id=name,
                    status="success",
                    name="read_file",
                )
            await first_done.wait()
            return ToolMessage(content=name, tool_call_id=name, status="success", name="read_file")

        return _tool_result(await middleware.awrap_tool_call(request, handler))

    first, second = await asyncio.gather(*(read(name) for name in names))

    assert "root rules" not in str(first.content)
    assert str(second.content).count("root rules") == 1
    assert backend.reads.count("/repo/AGENTS.md") == 1
