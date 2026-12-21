"""Satisfy the Agent Server's graph requirement without serving any Robin runs."""

from typing import NoReturn

from langgraph.graph import START, StateGraph
from pydantic import BaseModel


class PlaceholderState(BaseModel):
    pass


def refuse(state: PlaceholderState) -> NoReturn:
    raise RuntimeError("Robin runs only on Managed Deep Agents")


graph = StateGraph(PlaceholderState).add_node("refuse", refuse).add_edge(START, "refuse").compile()
