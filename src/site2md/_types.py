"""Define types shared across site2md modules."""

from __future__ import annotations

from typing import Any, Literal, Protocol, TypeVar

HtmlResult = TypeVar("HtmlResult")

RemoteMode = Literal["page", "follow", "site"]

RemoteBuildStage = Literal[
    "validation",
    "fetch",
    "conversion",
    "destination",
    "cleanup",
    "interruption",
    "unexpected",
]

TraversalControl = Literal["continue", "stop"]

# The browser defines a different message shape for each DevTools method.
DevToolsMessage = dict[str, Any]


class PositionedMarkoNode(Protocol):
    """Describe a Marko node with source coordinates."""

    source_span: tuple[int, int]
