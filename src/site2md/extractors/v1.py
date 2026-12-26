"""Define version one of the public interface for trusted Extractor providers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, Protocol

JsonScalar = None | bool | int | float | str
JsonValue = JsonScalar | Sequence["JsonValue"] | Mapping[str, "JsonValue"]


class Extractor(Protocol):
    """Interpret one complete converted document."""

    def extract(self, document: ConvertedDocument) -> Extraction:
        """Extract record candidates from a converted document.

        Args:
            document: All source sections and nodes available to the Extractor.

        Returns:
            Extraction: Ordered candidates and any provider diagnostics.
        """
        ...


@dataclass(frozen=True)
class SourceSpan:
    """Locate content within one source section of a converted document."""

    source_section: int
    start: int
    end: int
    start_line: int
    end_line: int


@dataclass(frozen=True)
class Node:
    """Represent a Markdown node independently of the Markdown engine."""

    kind: str
    text: str
    attributes: Mapping[str, JsonValue]
    children: tuple[Node, ...]
    span: SourceSpan

    def __post_init__(self) -> None:
        """Freeze nested provider-visible collections."""
        object.__setattr__(self, "attributes", _immutable_mapping(self.attributes))
        object.__setattr__(self, "children", tuple(self.children))

    def plain_text(self) -> str:
        """Collect visible text in reading order.

        Returns:
            str: This node's text or the text of its children, excluding raw HTML.
        """
        if self.kind == "html":
            return ""
        if self.text:
            return self.text
        return "".join(child.plain_text() for child in self.children)


@dataclass(frozen=True)
class SourceSection:
    """Group ordered document nodes by their source."""

    source: str | None
    nodes: tuple[Node, ...]

    def __post_init__(self) -> None:
        """Freeze the section's ordered nodes."""
        object.__setattr__(self, "nodes", tuple(self.nodes))


@dataclass(frozen=True)
class ConvertedDocument:
    """Expose the converted source sections and original Markdown to providers."""

    sections: tuple[SourceSection, ...]
    _markdown: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        """Freeze the document's ordered source sections."""
        object.__setattr__(self, "sections", tuple(self.sections))

    def walk(self, node: Node | None = None) -> tuple[Node, ...]:
        """Walk the document or one subtree in depth-first order.

        Args:
            node: Optional root to visit instead of all source sections.

        Returns:
            tuple[Node, ...]: Each visited node followed by its descendants in document order.
        """
        roots = (
            (node,)
            if node is not None
            else tuple(root for section in self.sections for root in section.nodes)
        )
        walked: list[Node] = []
        pending = list(reversed(roots))
        while pending:
            current = pending.pop()
            walked.append(current)
            pending.extend(reversed(current.children))
        return tuple(walked)

    def plain_text(self, node: Node) -> str:
        """Read the visible text of one node.

        Args:
            node: Root of the subtree to read.

        Returns:
            str: Text from the subtree with raw HTML omitted.
        """
        return node.plain_text()

    def source_text(self, span: SourceSpan) -> str:
        """Read an exact excerpt of the original Markdown.

        Args:
            span: Range of source characters to include.

        Returns:
            str: Original text from the start offset up to the exclusive end offset.
        """
        return self._markdown[span.start : span.end]

    def covering_span(self, first: Node, last: Node) -> SourceSpan:
        """Combine ordered nodes into one source span.

        Args:
            first: Node that supplies the starting offset and line.
            last: Node that supplies the ending offset and line.

        Returns:
            SourceSpan: The range covering both nodes and all intervening text.

        Raises:
            ValueError: If the nodes cross sections or the start follows the end.
        """
        if first.span.source_section != last.span.source_section:
            raise ValueError("Cannot cover nodes from different source sections")
        if first.span.start > last.span.end:
            raise ValueError("Cannot cover nodes outside document order")
        return SourceSpan(
            source_section=first.span.source_section,
            start=first.span.start,
            end=last.span.end,
            start_line=first.span.start_line,
            end_line=last.span.end_line,
        )


@dataclass(frozen=True)
class RecordCandidate:
    """Link a provider-produced value to its source evidence."""

    value: Mapping[str, JsonValue]
    provenance: tuple[SourceSpan, ...]

    def __post_init__(self) -> None:
        """Freeze the candidate's ordered provenance spans."""
        object.__setattr__(self, "provenance", tuple(self.provenance))


@dataclass(frozen=True)
class Diagnostic:
    """Describe a provider warning or error with optional source spans."""

    severity: Literal["warning", "error"]
    code: str
    message: str
    provenance: tuple[SourceSpan, ...] = ()

    def __post_init__(self) -> None:
        """Freeze the diagnostic's ordered provenance spans."""
        object.__setattr__(self, "provenance", tuple(self.provenance))


@dataclass(frozen=True)
class Extraction:
    """Collect an Extractor's ordered record candidates and diagnostics."""

    records: tuple[RecordCandidate, ...]
    diagnostics: tuple[Diagnostic, ...] = ()

    def __post_init__(self) -> None:
        """Freeze ordered provider output collections."""
        object.__setattr__(self, "records", tuple(self.records))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))


def _immutable_mapping(values: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    """Protect provider-visible JSON fields from mutation.

    Args:
        values: Fields to copy and freeze.

    Returns:
        Mapping[str, JsonValue]: A read-only mapping whose nested containers are also immutable.
    """
    return MappingProxyType({key: _immutable_json_value(value) for key, value in values.items()})


def _immutable_json_value(value: JsonValue) -> JsonValue:
    """Freeze nested mappings and sequences without changing scalar values.

    Args:
        value: Provider-visible JSON value.

    Returns:
        JsonValue: A read-only mapping, a tuple or the original scalar.
    """
    if isinstance(value, Mapping):
        return _immutable_mapping(value)
    if isinstance(value, Sequence) and not isinstance(value, str):
        return tuple(_immutable_json_value(item) for item in value)
    return value
