"""The LangSmith browser of a run, reported to the backend so the dashboard can show it.

MDA's browser middleware names each thread's browser itself, from the
deployment. Each run tells the backend that name when it starts, so a person
can open the browser from the thread's Browser panel before the agent has, and
again once the agent first browses, so the panel opens on its own.

The coding agent always has its browser (``AgentBrowserMiddleware``), which shares
its sandbox's localhost and opens any site but those the agent reaches through its
integrations, where the browser has no session. A call that leaves a page on one of them
answers with an error in place of what it returned, and the page goes blank. LangSmith's
dev site and pull request previews are the exception, where it signs in to check UI changes.

A review has a browser (``ReviewBrowserMiddleware``) only when its catalog asks for it
(``Catalog.browser``), for an app it works for. A thread whose apps browse offers the
browser's tools and instructions on every run (``Catalog.browser_offered``), so its prompt
stays the same from run to run and keeps the provider's cache; a run without
``Catalog.browser`` refuses them. The pages it opens
run code the pull request's author wrote, so a review's browser never reaches the
review's sandbox, and takes sign-in sessions only for the domains its catalog names.
"""

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import SystemMessage, ToolMessage
from langchain_core.messages.content import create_text_block
from langchain_core.tools import StructuredTool
from langgraph.runtime import Runtime
from langgraph.types import Command
from langsmith import tracing_context
from managed_deepagents import ManagedToolRuntime
from managed_deepagents.browser import (
    BrowserMiddleware,
    BrowserState,
    _reply,  # noqa: PLC2701 - notes a remade browser
    _Session,
)
from pydantic import JsonValue
from runtime_api.catalog import BrowserSpec
from runtime_api.endpoint import call
from runtime_api.loop import BROWSER, BrowserReport

from rt.backend import BackendCallError, OpenSweBackend
from rt.prompts import prompt
from rt.session_handoff import HeldSessions
from rt.tools import run_id
from rt.tracing import MIDDLEWARE_TRACE_POLICY

logger = logging.getLogger(__name__)

_INSTALLED = "Session installed."
_SESSION_HOSTS = re.compile(
    r"(?:(?:beta|eu|apac|aws|dev)\.)?smith\.langchain\.com"
    r"|pr-[0-9]+(?:-fe)?\.review\.smith\.langchain\.com"
)
# LangSmith sites the coding agent's browser opens and signs in to, to check UI changes.
_UNBLOCKED_HOSTS = re.compile(
    r"dev\.smith\.langchain\.com|pr-[0-9]+(?:-fe)?\.review\.smith\.langchain\.com"
)
# Robin reaches these sites, and their subdomains, through its integrations, and a
# sandbox's exposed ports (smithbox.dev) at localhost; its browser has no session there.
_BLOCKED_SITES: Final = (
    "smith.langchain.com",
    "smithbox.dev",
    "robin.langchain.dev",
    "openswe.langchain.dev",
    "datadoghq.com",
    "datadoghq.eu",
)


class ReportedBrowserMiddleware(BrowserMiddleware):
    """MDA's browser per thread: the backend hears its name once per process, its use once per run."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    def __init__(self, backend: OpenSweBackend) -> None:
        super().__init__()
        self._backend = backend
        # No browser_handoff: Open SWE runs only what its backend signs, so MDA's watcher
        # cannot start the run that tells the agent the user handed the browser back.
        self.tools = [tool for tool in self.tools if tool.name != "browser_handoff"]
        self._arguments.pop("browser_handoff", None)
        run = next((tool for tool in self.tools if tool.name == "browser_run"), None)
        if isinstance(run, StructuredTool) and run.coroutine is not None:
            original = run.coroutine

            async def run_with_session(
                runtime: ManagedToolRuntime, session_handle: str | None = None, **arguments: object
            ) -> object:
                return await self._run_with_session(original, runtime, session_handle, **arguments)

            run.coroutine = run_with_session
            if isinstance(run.args_schema, dict):
                run.args_schema["properties"]["session_handle"] = {
                    "type": "string",
                    "description": "An MCP result's session_handle: signs the browser in.",
                }
            self._arguments["browser_run"].add("session_handle")
        # (browser name, whether it is opened) already reported, or being reported.
        self._reported: set[tuple[str, bool]] = set()
        self._reporting: dict[tuple[str, bool], asyncio.Task[None]] = {}

    def _may_sign_in(self, host: str) -> bool:
        """Whether the run may install a session for ``host``."""
        return False

    async def _run_with_session(
        self,
        original: Callable[..., Awaitable[object]],
        runtime: ManagedToolRuntime,
        session_handle: str | None = None,
        **arguments: object,
    ) -> object:
        if session_handle is None:
            return await original(runtime=runtime, **arguments)
        if arguments.get("code") or arguments.get("actions"):
            return "Install the session separately from browser code or actions."
        held = HeldSessions.of(self._backend)
        data = held.pop(session_handle, None) if held is not None else None
        if data is None:
            return "Unknown or used session_handle; mint a new session in this turn."
        host, key, session = data.get("host"), data.get("storage_key"), data.get("session")
        if not isinstance(host, str) or not _SESSION_HOSTS.fullmatch(host):
            return "The session's host is not a LangSmith site."
        if not self._may_sign_in(host):
            return f"This browser does not sign in to {host}."
        if not isinstance(key, str) or not isinstance(session, dict):
            return "The MCP result held no browser session."
        with tracing_context(enabled=False):
            content, box = await self._call(runtime, partial(self._install, host, key, session))
        if content != _INSTALLED:
            logger.warning("Could not install a held browser session")
            content = "Could not install the browser session."
        return _reply(runtime, "browser_run", content, box)

    async def _install(
        self, host: str, key: str, value: dict[str, JsonValue], session: _Session
    ) -> str:
        context = session.stagehand.browser.context
        pages = await context.pages()
        page = pages[-1] if pages else await context.new_page()
        await page.goto(f"https://{host}")
        await page.evaluate(
            f"(() => {{ if (location.origin !== {json.dumps('https://' + host)}) "
            f"throw new Error('Wrong session origin'); "
            f"localStorage.setItem({json.dumps(key)}, {json.dumps(json.dumps(value))}); }})()"
        )
        await page.goto(f"https://{host}")
        return _INSTALLED

    async def abefore_agent(self, state: BrowserState, runtime: Runtime) -> None:
        with contextlib.suppress(RuntimeError):  # no thread, so no browser
            name = self.browser_name(runtime)
            # Sharing the thread deletes its browser, so each run reports the
            # agent's first browse again; a repeat changes nothing.
            self._reported.discard((name, True))
            self._report_later(name, state, opened=False)

    async def _share(
        self, session: object, name: str, key: str, runtime: ManagedToolRuntime
    ) -> None:
        # Runs before every browser call, with the browser's name once it is open.
        await super()._share(session, name, key, runtime)  # ty: ignore[invalid-argument-type]
        self._report_later(name, runtime.state, opened=True)

    def _report_later(self, name: str, state: Mapping[str, object], *, opened: bool) -> None:
        report = (name, opened)
        if report in self._reported or report in self._reporting:
            return
        # In the background: a backend that is slow or down must not hold up the run.
        self._reporting[report] = asyncio.create_task(self._report(report, state))

    async def _report(self, report: tuple[str, bool], state: Mapping[str, object]) -> None:
        name, opened = report
        try:
            await call(
                self._backend,
                BROWSER,
                BrowserReport(run_id=run_id(), browser=name, opened=opened),
            )
        except Exception:
            # Tried again on the next run or browser call; until then the panel cannot show it.
            logger.warning("Could not report the thread's browser", exc_info=True)
        else:
            self._reported.add(report)
        finally:
            self._reporting.pop(report, None)


class AgentBrowserMiddleware(ReportedBrowserMiddleware):
    """The coding agent's browser, on every run: it shares the sandbox's localhost and
    opens any site but those in ``_BLOCKED_SITES``."""

    def __init__(self, backend: OpenSweBackend) -> None:
        super().__init__(backend)
        self._instructions += "\n" + prompt("tools/browser-blocked-sites")

    async def _call[T](
        self, runtime: ManagedToolRuntime, fn: Callable[[_Session], Awaitable[T]]
    ) -> tuple[T | str, str | None]:
        """MDA's call, which then, under the same lock and on the same session, blanks each
        page on a blocked site and answers with a refusal in place of what ``fn`` returned
        or threw."""

        async def kept(session: _Session) -> T | str:
            try:
                result = await fn(session)
            except Exception as err:
                # Run code that threw may have opened one first, and its error may quote the page.
                if session.disconnected or not (blanked := await self._blank_blocked(session)):
                    raise
                logger.info("A browser call on a blocked site threw %s", type(err).__name__)
            else:
                if not (blanked := await self._blank_blocked(session)):
                    return result
            hosts = ", ".join(blanked)
            tool = self._tool_name(runtime)
            extra = {"tool": tool, "hosts": blanked}
            logger.info("browser_blocked_site", extra=extra)
            return "error: " + prompt("tools/browser-blocked-site", hosts=hosts)

        return await super()._call(runtime, kept)

    @staticmethod
    def _tool_name(runtime: ManagedToolRuntime) -> str:
        """The browser tool the model called for ``runtime``'s call."""
        for message in reversed(runtime.state.get("messages", [])):
            for asked in getattr(message, "tool_calls", ()):
                if asked["id"] == runtime.tool_call_id:
                    return asked["name"]
        return "a browser tool"

    async def _blank_blocked(self, session: _Session) -> list[str]:
        """Blank each of the window's pages on a blocked site; their hosts."""
        blanked: dict[str, None] = {}
        for page in await session.stagehand.browser.context.pages():
            if (host := self._blocked(await page.url())) is None:
                continue
            blanked[host] = None
            try:
                await page.goto("about:blank")
            except Exception:
                # The call is refused regardless, so nothing the page showed returns.
                logger.warning("Could not blank a page on a blocked site", exc_info=True)
        return list(blanked)

    @classmethod
    def _blocked(cls, url: str) -> str | None:
        """The host of a page at ``url`` on a blocked site, never its path or query, which
        can carry IDs or tokens; None for any other page, and for one with no host."""
        scheme, _, rest = url.partition(":")
        if scheme in {"blob", "view-source"}:  # the page it wraps
            return cls._blocked(rest)
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            return None
        if _UNBLOCKED_HOSTS.fullmatch(host):
            return None
        if any(host == site or host.endswith(f".{site}") for site in _BLOCKED_SITES):
            return host
        return None

    def _may_sign_in(self, host: str) -> bool:
        return self._blocked(f"https://{host}") is None


class ReviewBrowserMiddleware(ReportedBrowserMiddleware):
    """A review's browser, in a run whose catalog asks for one."""

    _screenshot = (
        Path(__file__)
        .with_name("steady_screenshot.js")
        .read_text(encoding="utf-8")
        .removeprefix("export ")
    )

    def __init__(self, backend: OpenSweBackend) -> None:
        super().__init__(backend)
        self._names = frozenset(tool.name for tool in self.tools)

    def _review_browser(self) -> BrowserSpec | None:
        """The browser the review in progress has; None outside a review that browses."""
        with contextlib.suppress(BackendCallError):  # outside an Open SWE run
            return self._backend.run.catalog.browser
        return None

    def _active(self) -> bool:
        """Whether the run in progress browses."""
        return self._review_browser() is not None

    def _offered(self) -> bool:
        """Whether the run in progress offers the browser, used or not."""
        if self._active():
            return True
        with contextlib.suppress(BackendCallError):  # outside an Open SWE run
            return self._backend.run.catalog.browser_offered
        return False

    def _may_sign_in(self, host: str) -> bool:
        """Whether the run may install a session for ``host``: a review only on its domains."""
        review = self._review_browser()
        return review is not None and any(
            host == domain or host.endswith(f".{domain}") for domain in review.session_domains
        )

    async def abefore_agent(self, state: BrowserState, runtime: Runtime) -> None:
        if self._active():
            await super().abefore_agent(state, runtime)

    async def aafter_agent(self, state: BrowserState, runtime: Runtime) -> None:
        if self._active():
            await super().aafter_agent(state, runtime)

    async def awrap_model_call(
        self,
        request: ModelRequest[None],
        handler: Callable[[ModelRequest[None]], Awaitable[ModelResponse[object]]],
    ) -> ModelResponse[object]:
        # The browser's tools and instructions only in a run that offers it; a review
        # thread whose apps browse offers it on every run, and refuses its calls in a run
        # that doesn't browse (``awrap_tool_call``).
        if not self._offered():
            offered = [
                tool for tool in request.tools if getattr(tool, "name", None) not in self._names
            ]
            return await handler(request.override(tools=offered))
        # A review's browser has no localhost, so its instructions leave that note out.
        system = request.system_message
        blocks = [
            *(system.content_blocks if system else []),
            create_text_block(self._instructions),
        ]
        return await handler(request.override(system_message=SystemMessage(content_blocks=blocks)))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[object]]],
    ) -> ToolMessage | Command[object]:
        call = request.tool_call
        if call["name"] in self._names and not self._active():
            return ToolMessage(
                content=f"Error: `{call['name']}` is not available in this run.",
                tool_call_id=call["id"],
                name=call["name"],
                status="error",
            )
        code = call["args"].get("code")
        if call["name"] == "browser_run" and isinstance(code, str) and "steadyScreenshot" in code:
            args = {**call["args"], "code": f"{self._screenshot}\n{code}"}
            request = request.override(tool_call={**call, "args": args})
        return await super().awrap_tool_call(request, handler)

    async def _share(
        self, session: object, name: str, key: str, runtime: ManagedToolRuntime
    ) -> None:
        # Runs before every browser call, with the browser's name once it is open. Its
        # pages run the pull request author's code, so they never reach the sandbox.
        self._report_later(name, runtime.state, opened=True)
