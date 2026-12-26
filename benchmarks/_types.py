"""Define the shared types for benchmark specifications, measurements and reports."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Literal, TypedDict

if TYPE_CHECKING:
    from typing_extensions import NotRequired

JsonValue = None | bool | int | float | str | Sequence["JsonValue"] | Mapping[str, "JsonValue"]
SourceKind = Literal["python", "json", "toml"]
ChartTheme = Literal["light", "dark"]
# The two tasks a tool can solve, and the table columns that a tool's footnote can explain.
TaskName = Literal["page", "crawl"]
FootnoteColumn = Literal["time", "lines", "size", "crawl", "gap"]
PythonFormatter = Callable[[str], str]
# Record each request's time in perf_counter seconds and its path, in log order.
RequestLog = Sequence[tuple[float, str]]


class TimeResult(TypedDict):
    """Record wall-clock measurements from hyperfine in seconds."""

    mean: float
    stddev: float
    median: float
    min: float
    max: float
    times: list[float]


class EnvironmentResult(TypedDict):
    """Identify the software used to measure a tool without recording user or hardware details."""

    os: str
    python: str
    hyperfine: str
    uv: str
    ruff: str


class InstallResult(TypedDict):
    """Record installed package versions and the size of the minimal working installation."""

    size_bytes: int
    packages: dict[str, str]


class LinesResult(TypedDict):
    """Separate counted solution lines from lines used only by the local server."""

    counted: int
    local_only: list[str]


class PageResult(TypedDict):
    """Record correctness, timing and line count for the page task."""

    matches: bool
    time: TimeResult
    lines: LinesResult


class CrawlResult(TypedDict):
    """Record correctness, request patterns and line count for one untimed crawl."""

    matches: bool
    # Only the first fetch of each expected page counts toward the 20-page budget.
    extra_pages: list[str]
    # Seconds between the two closest child-page requests, or None when there were fewer than two.
    shortest_gap: float | None
    lines: LinesResult


class ToolResult(TypedDict):
    """Describe the measurements saved in one tool's results file."""

    version: str
    date: str
    environment: EnvironmentResult
    install: InstallResult
    page: PageResult
    # Absent for a tool without a crawler, and in results files from before the crawl task.
    crawl: NotRequired[CrawlResult]
