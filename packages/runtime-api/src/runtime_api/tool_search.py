"""The run's tools, which the backend keeps and reads to it.

A run's context names the tools its catalog lists, and the run reads their specs as
it starts (``TOOL_SPECS``). The rest, such as every connected integration's, stay out
of it: the run reads its set once per process (``TOOL_SET``, ``Catalog.tool_set``),
and its ``search_tools`` finds them there by what they do with ``ToolIndex``. The run
calls one by the name a search gave it, from code mode or directly; only the grant of
a tool it calls comes from the backend (``RESOLVE``).
"""

import difflib
import math
import re
from collections import Counter
from collections.abc import Container, Iterable, Sequence
from functools import cached_property
from typing import Final, NamedTuple

from pydantic import BaseModel, JsonValue

from runtime_api.catalog import SEARCH_TOOLS, ToolSpec
from runtime_api.endpoint import QUICK_CALL_SECONDS, Endpoint
from runtime_api.operations import RunRequest

_RESULTS: Final = 10
# The best matches a search returns with their schemas; the rest come as a line each.
DETAILED: Final = 3
_BRIEF: Final = 200
_WORD: Final = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
# A `+word` the tool's name must contain, such as `+linear issue`.
_REQUIRED: Final = re.compile(r"(?:^|[\s,])\+([\w-]+(?:\.[\w-]+)*)")
# How many code names a name that is no tool's is told of, and how alike each must read.
_CLOSE: Final = 3
_CLOSE_RATIO: Final = 0.8
# An MCP tool's name and the first segment of the service it acts on:
# `mcp_<connection>_<tool>`, or for the managed tools connection,
# `mcp_lmt_<service>_<tool>`, where a built-in service's tool is
# `mcp_lmt_langsmith_<key>_<tool>` and a key may have more than one segment.
_MCP_TOOL: Final = re.compile(r"mcp_(?:lmt_(?:langsmith_)?)?(?P<service>[^_]+)_(?P<tool>.+)")
# The words that start a guess at an MCP tool's code name before its service's.
_MCP_PREFIXES: Final = (("mcp", "lmt"), ("mcp",))
# The word before a managed built-in service's.
_BUILTIN: Final = "langsmith"


class _CodeName(NamedTuple):
    """A tool code mode calls, as ``ToolIndex.close_code_names`` compares it."""

    name: str
    code_name: str
    # Its whole code name, as ``ToolIndex._code_key`` reads it.
    key: str
    # The service an MCP tool acts on, its words joined; None for any other tool.
    service: str | None
    # An MCP tool's service and tool words, without its connection's.
    service_key: str
    # An MCP tool's own words, without its service's.
    tool_key: str


def _tokens(text: str) -> list[str]:
    return [word.casefold() for word in _WORD.findall(text)]


def _text(tool: ToolSpec) -> list[str]:
    properties = tool.parameters.get("properties")
    parameters = " ".join(properties) if isinstance(properties, dict) else ""
    return [*_tokens(tool.description), *_tokens(parameters)]


class _Bm25:
    """Okapi BM25 over documents counted once, for every query that follows."""

    def __init__(self, documents: Sequence[Sequence[str]], k1: float = 1.2, b: float = 0.75):
        self._k1 = k1
        self._b = b
        self._counts = [Counter(document) for document in documents]
        average = sum(map(len, documents)) / len(documents) if documents else 0
        self._lengths = [len(document) / (average or 1) for document in documents]
        self._having = Counter(term for count in self._counts for term in count)

    def scores(self, query: Sequence[str]) -> list[float]:
        total = len(self._counts)
        scores = [0.0] * total
        for term in set(query):
            having = self._having[term]
            if not having:
                continue
            idf = math.log(1 + (total - having + 0.5) / (having + 0.5))
            for index, count in enumerate(self._counts):
                frequency = count[term]
                if frequency:
                    k1, b = self._k1, self._b
                    length = self._lengths[index]
                    scores[index] += (
                        idf * frequency * (k1 + 1) / (frequency + k1 * (1 - b + b * length))
                    )
        return scores


class ToolIndex:
    """A run's tools as ``search_tools`` and code mode reach them: all but those the
    graph excludes, which the model calls neither from code nor after a search.

    Built once per set and searched for every query in the run.
    """

    def __init__(self, tools: Sequence[ToolSpec], excluded: Iterable[str] = ()) -> None:
        kept_out = set(excluded)
        searchable = [tool for tool in tools if tool.name not in kept_out]
        self._candidates = [tool for tool in searchable if tool.name != SEARCH_TOOLS]
        # Ranked apart: in one text, a long description dilutes a match on the name, and
        # an integration's main tool has the longest description.
        self._names = _Bm25([_tokens(tool.name) for tool in self._candidates])
        self._texts = _Bm25([_text(tool) for tool in self._candidates])
        # The first tool called by each name: its own, or ``tools.<name>`` from code mode.
        self._by_name: dict[str, ToolSpec] = {}
        for tool in searchable:
            self._by_name.setdefault(tool.name, tool)
            if tool.code_name is not None:
                self._by_name.setdefault(tool.code_name, tool)

    @property
    def tools(self) -> list[ToolSpec]:
        """Every tool a search may return."""
        return self._candidates

    def search(self, query: str, among: Container[str] | None = None) -> list[ToolSpec]:
        """The tools that best match ``query``: the one it names exactly, then those whose
        name matches, then those whose description or parameter names do, each by BM25.

        Each ``+word`` keeps only the tools whose name or ``code_name`` contains it, so
        a search for a service that is not connected finds nothing rather than another's.
        ``among`` names the only tools it may return.
        """
        required = {word.casefold() for word in _REQUIRED.findall(query)}
        terms = _tokens(query)
        names = self._names.scores(terms)
        texts = self._texts.scores(terms)
        named = self.resolve(query.strip().removeprefix("+"))
        ranked = sorted(
            (
                (tool is not named, -name, -text, tool.name, tool)
                for tool, name, text in zip(self._candidates, names, texts, strict=True)
                if (required or name > 0 or text > 0 or tool is named)
                and (among is None or tool.name in among)
                and all(
                    word in tool.name.casefold() or word in (tool.code_name or "").casefold()
                    for word in required
                )
            ),
            key=lambda ranking: ranking[:4],
        )
        return [ranking[-1] for ranking in ranked[:_RESULTS]]

    def resolve(self, name: str) -> ToolSpec | None:
        """The tool a run calls as ``name``: its own name, or ``tools.<name>`` from code mode."""
        return self._by_name.get(name)

    def close_code_names(self, name: str, excluding: Container[str] = ()) -> list[str]:
        """The code names nearest ``name``, which resolves to no tool, compared but for case,
        ``_``, ``-`` and a word said twice over (``notion_notion``): the one that reads the
        same, else up to three MCP tools of the service ``name`` names that are alike
        enough. A name that names no service gets only the tools whose own words it is.
        Never another service's tool, which could act on the wrong system. ``excluding``
        names tools the caller may not call."""
        tools = [tool for tool in self._code_names if tool.name not in excluding]
        key = self._code_key(name)
        if exact := [tool for tool in tools if tool.key == key]:
            return self._listed(exact)
        words = _tokens(name)
        prefix = next(
            (p for p in _MCP_PREFIXES if tuple(words[: len(p)]) == p and len(words) > len(p)),
            (),
        )
        rest = words[len(prefix) :]
        if rest[:1] == [_BUILTIN] and len(rest) > 1:
            rest = rest[1:]
        services = {tool.service for tool in tools if tool.service}
        # The service the name starts with, spelled in as many words as it takes (`GitHub`).
        starts = [(run, service) for service in services if (run := self._run(rest, service))]
        if starts:
            run, service = max(starts)
            after = rest[run:]
            guess = self._joined([service, *after[self._run(after, service) :]])
            scoped = [tool for tool in tools if tool.service == service]
        elif prefix:
            # It names a service none of the run's tools act on.
            return []
        elif in_name := {
            service
            for service in services
            if any(self._run(words[at:], service) for at in range(len(words)))
        }:
            guess = self._joined(words)
            scoped = [tool for tool in tools if tool.service in in_name]
        else:
            return self._listed([tool for tool in tools if tool.tool_key == key])
        close = difflib.get_close_matches(
            guess, {tool.service_key for tool in scoped}, n=_CLOSE, cutoff=_CLOSE_RATIO
        )
        return self._listed(
            [tool for match in close for tool in scoped if tool.service_key == match]
        )

    @cached_property
    def _code_names(self) -> list[_CodeName]:
        """Each tool code mode calls, as ``close_code_names`` compares it."""
        code_names: list[_CodeName] = []
        for tool in self._candidates:
            if tool.code_name is None:
                continue
            key = self._code_key(tool.code_name)
            mcp = _MCP_TOOL.fullmatch(tool.name)
            if mcp is None:
                code_names.append(_CodeName(tool.name, tool.code_name, key, None, key, key))
                continue
            words = _tokens(f"{mcp['service']}_{mcp['tool']}")
            # A built-in key of more than one word, such as `google_calendar`, shows as
            # the words its tool's own name repeats; otherwise the service is one segment.
            spelled = next(
                (
                    size
                    for size in range(1, len(words) // 2 + 1)
                    if words[size : 2 * size] == words[:size]
                ),
                len(_tokens(mcp["service"])),
            )
            service = "".join(words[:spelled])
            own = words[spelled:]
            # A managed tool's own name often starts with its service's, as `notion-fetch`.
            own = own[self._run(own, service) :]
            code_names.append(
                _CodeName(
                    tool.name,
                    tool.code_name,
                    key,
                    service,
                    self._joined([service, *own]),
                    self._joined(own),
                )
            )
        return code_names

    @staticmethod
    def _run(words: Sequence[str], service: str) -> int:
        """How many of ``words``, from the first, spell ``service``; 0 when they don't."""
        spelled = ""
        for count, word in enumerate(words, 1):
            spelled += word
            if spelled == service:
                return count
            if not service.startswith(spelled):
                return 0
        return 0

    @staticmethod
    def _listed(tools: Iterable[_CodeName]) -> list[str]:
        return list(dict.fromkeys(tool.code_name for tool in tools))[:_CLOSE]

    @classmethod
    def _code_key(cls, name: str) -> str:
        return cls._joined(_tokens(name))

    @staticmethod
    def _joined(words: Sequence[str]) -> str:
        return "".join(word for at, word in enumerate(words) if at == 0 or words[at - 1] != word)

    @staticmethod
    def match(tool: ToolSpec) -> ToolMatch:
        """``tool`` as a search shows it to the model."""
        return ToolMatch(
            name=tool.name,
            description=tool.description,
            parameters=tool.parameters,
            code_name=tool.code_name,
        )

    @staticmethod
    def brief(tool: ToolSpec) -> ToolBrief:
        """``tool`` as a search lists it below its best matches: what it is, not its schema."""
        line = tool.description.strip().split("\n", 1)[0]
        return ToolBrief(
            name=tool.name,
            description=line if len(line) <= _BRIEF else f"{line[: _BRIEF - 1]}…",
            code_name=tool.code_name,
        )


class ToolMatch(BaseModel):
    """One tool a search found, as the model reads it."""

    name: str
    description: str
    parameters: dict[str, JsonValue]
    # How code mode calls it, as ``tools.<code_name>``; None when code cannot call it.
    code_name: str | None = None


class ToolBrief(BaseModel):
    """One more tool a search found, without its schema: a search of its exact name
    returns that."""

    name: str
    description: str
    code_name: str | None = None


class ToolLookup(RunRequest):
    # The name the run called it by: its own, or the one code mode calls it by.
    name: str


class ToolNames(RunRequest):
    names: list[str]


class ToolSpecs(BaseModel):
    # Each with the run's grant of it.
    tools: list[ToolSpec] = []


class ResolvedTool(BaseModel):
    # With the run's grant of it; None when the run has no tool by that name.
    tool: ToolSpec | None = None
    pending: bool = False


class KeptTools(BaseModel):
    """Every tool the run may call, without its grants, as the backend keeps them by
    ``digest`` (``Catalog.tool_set``), and those the graph excludes."""

    digest: str
    tools: list[ToolSpec] = []
    excluded: list[str] = []


class LateTools(BaseModel):
    """MCP tools not in the immutable startup catalog."""

    tools: list[ToolSpec] = []
    pending: bool = False


# Each only reads, so it is safe to send again.
TOOL_SPECS = Endpoint(
    "tool_specs", ToolNames, ToolSpecs, seconds=QUICK_CALL_SECONDS, delivery="idempotent"
)
RESOLVE = Endpoint(
    "resolve_tool", ToolLookup, ResolvedTool, seconds=QUICK_CALL_SECONDS, delivery="idempotent"
)
# The run's own set, as its token names it; read once per digest by each process.
TOOL_SET = Endpoint(
    "tool_set", RunRequest, KeptTools, seconds=QUICK_CALL_SECONDS, delivery="idempotent"
)
LATE_TOOLS = Endpoint("late_tools", RunRequest, LateTools, seconds=20, delivery="idempotent")
