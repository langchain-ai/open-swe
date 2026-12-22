from collections.abc import Iterator, Sequence
from typing import Self

import pytest
import rt.models
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatResult
from langchain_core.tools import BaseTool
from runtime_api.catalog import ModelSpec

# What the next model calls answer, in turn; then "done".
REPLIES: list[AIMessage] = []
# Each model call's messages and the tools it was offered.
REQUESTS: list[tuple[list[BaseMessage], list[str]]] = []


def _replies() -> Iterator[AIMessage]:
    while True:
        yield REPLIES.pop(0) if REPLIES else AIMessage("done")


class _Recorded(GenericFakeChatModel):
    offered: list[str] = []

    def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
        names = [tool.name for tool in tools if isinstance(tool, BaseTool)]
        return self.model_copy(update={"offered": names})

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        REQUESTS.append((list(messages), list(self.offered)))
        return super()._generate(messages, stop, run_manager, **kwargs)


def _scripted(spec: ModelSpec) -> BaseChatModel:
    return _Recorded(messages=_replies())


# The agent builds its models as it is imported.
rt.models.build_model = _scripted  # ty: ignore[invalid-assignment]


@pytest.fixture(autouse=True)
def _no_hosted_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPEN_SWE_BACKEND_URL", raising=False)
    REPLIES.clear()
    REQUESTS.clear()
