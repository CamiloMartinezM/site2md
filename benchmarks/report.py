"""Render the benchmark report and share table formatting with the README."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence

from benchmarks._types import FootnoteColumn, LinesResult, TimeResult, ToolResult
from benchmarks.catalog import Tool

# Follow #40, placing the executable after its package (#72) and sorting newer tools by ID.
TOOL_ORDER = ("site2md", "site2md-executable", "scrapling", "crawl4ai", "markitdown", "pandoc")
HEADERS = (
    "Tool",
    "Version",
    "Output matches",
    "Time",
    "Lines",
    "Install size",
    "Packages",
    "Crawl output matches",
    "Extra pages",
    "Shortest gap",
    "Crawl lines",
)
NO_CRAWLER = "no crawler"


class Footnotes:
    """Number distinct notes in the order the table first cites them."""

    def __init__(self) -> None:
        """Start a table with no footnotes."""
        self._notes: list[str] = []

    def mark(self, text: str, notes: Iterable[str]) -> str:
        """Assign numbers on first use and reuse them across cells.

        Returns:
            str: The cell text followed by a marker for each cited note.
        """
        for note in notes:
            if note not in self._notes:
                self._notes.append(note)
            text += f" [^{self._notes.index(note) + 1}]"
        return text

    def render(self) -> str:
        """Format the notes cited by a table.

        Returns:
            str: Markdown footnote definitions in citation order, or an empty string.
        """
        return "".join(f"[^{number}]: {note}\n" for number, note in enumerate(self._notes, start=1))


def _distinct(results: Mapping[str, ToolResult], read: Callable[[ToolResult], str]) -> str:
    """Collect each distinct value selected from the results.

    Returns:
        str: The sorted values separated by commas.
    """
    return ", ".join(sorted({read(result) for result in results.values()}))


def _results_row(tool: Tool, result: ToolResult, footnotes: Footnotes) -> list[str]:
    """Build one tool's row in the detailed report.

    Returns:
        list[str]: Cells in header order with markers for any notes.
    """
    page = result["page"]
    cells = [
        tool.name,
        result["version"],
        "yes" if page["matches"] else "no",
        footnotes.mark(time_text(page["time"]), column_notes(tool, "time")),
        footnotes.mark(
            str(page["lines"]["counted"]),
            [*column_notes(tool, "lines"), *local_only_notes(page["lines"])],
        ),
        footnotes.mark(size_text(result["install"]["size_bytes"]), column_notes(tool, "size")),
        str(len(result["install"]["packages"])),
    ]
    crawl = result.get("crawl")
    if crawl is None:
        return [*cells, *[NO_CRAWLER] * 4]
    return [
        *cells,
        footnotes.mark("yes" if crawl["matches"] else "no", column_notes(tool, "crawl")),
        str(len(crawl["extra_pages"])),
        footnotes.mark(gap_text(crawl["shortest_gap"]), column_notes(tool, "gap")),
        footnotes.mark(str(crawl["lines"]["counted"]), local_only_notes(crawl["lines"])),
    ]


def time_text(time: TimeResult) -> str:
    """Format a runtime and its standard deviation.

    Returns:
        str: Both values in milliseconds for a mean below one second, otherwise in seconds.
    """
    if time["mean"] < 1:
        return f"{time['mean'] * 1000:.0f} ms ± {time['stddev'] * 1000:.0f} ms"
    return f"{time['mean']:.2f} s ± {time['stddev']:.2f} s"


def size_text(size_bytes: int) -> str:
    """Format the installation size in decimal megabytes.

    Returns:
        str: The size rounded to one decimal place with the MB unit.
    """
    return f"{size_bytes / 1e6:.1f} MB"


def gap_text(gap: float | None) -> str:
    """Format the shortest gap between child requests.

    Returns:
        str: Seconds to millisecond precision, or `n/a` if no gap was recorded.
    """
    return "n/a" if gap is None else f"{gap:.3f} s"


def column_notes(tool: Tool, column: FootnoteColumn) -> list[str]:
    """Select a tool's notes for a report column.

    Returns:
        list[str]: Matching notes in definition order.
    """
    return [note.text for note in tool.footnotes if note.column == column]


def local_only_notes(lines: LinesResult) -> list[str]:
    """Explain which lines only support the local fixture server.

    Returns:
        list[str]: One note listing the exclusions, or an empty list.
    """
    if not lines["local_only"]:
        return []
    named = ", ".join(f"`{line}`" for line in lines["local_only"])
    return [
        (
            f"Not counted: {named}. The harness passes the local server's 127.0.0.1 URL "
            "on the command line, and this code only reads it. "
            "A solution for the live site writes the URL inline."
        )
    ]


def measured_tools(tools: Sequence[Tool], results: Mapping[str, ToolResult]) -> list[Tool]:
    """Select tools with committed results.

    Returns:
        list[Tool]: Tools in report order, followed by any additional tools sorted by ID.
    """
    return sorted(
        (tool for tool in tools if tool.id in results),
        key=lambda tool: (
            (TOOL_ORDER.index(tool.id), "") if tool.id in TOOL_ORDER else (len(TOOL_ORDER), tool.id)
        ),
    )


def markdown_table(
    headers: Sequence[str], rows: Sequence[Sequence[str]], footnotes: Footnotes
) -> str:
    """Combine headers, rows and footnotes into one table.

    Returns:
        str: Markdown with any cited notes below the table.
    """
    lines = [
        f"| {' | '.join(headers)} |",
        f"|{'---|' * len(headers)}",
        *(f"| {' | '.join(row)} |" for row in rows),
    ]
    table = "\n".join(lines) + "\n"
    notes = footnotes.render()
    return f"{table}\n{notes}" if notes else table


def render_results(tools: Sequence[Tool], results: Mapping[str, ToolResult]) -> str:
    """Summarize all measured tools in the detailed report.

    Returns:
        str: The complete Markdown table with numbered footnotes.
    """
    footnotes = Footnotes()
    rows = [
        _results_row(tool, results[tool.id], footnotes) for tool in measured_tools(tools, results)
    ]
    return markdown_table(HEADERS, rows, footnotes)


def render_generated(
    tools: Sequence[Tool],
    results: Mapping[str, ToolResult],
    *,
    page_date: str,
    page_sha256: str,
) -> str:
    """Build the generated section of BENCHMARKS.md.

    Args:
        tools: Available tool definitions.
        results: Measurements keyed by tool ID.
        page_date: Download date of the reference page.
        page_sha256: Digest of the pinned HTML bytes.

    Returns:
        str: The page pin, environment, measurements, solutions and result links in Markdown.
    """
    measured = measured_tools(tools, results)
    versions = [
        f"| {tool.name} | {results[tool.id]['version']} | {results[tool.id]['date']} "
        f"| [{tool.id}.json](benchmarks/results/{tool.id}.json) |\n"
        for tool in measured
    ]
    solutions = "".join(f"- **{tool.name}**: {tool.solution}\n" for tool in measured)
    return (
        "### Page copy\n\n"
        f"The page copy was downloaded on {page_date}. Its SHA-256 is `{page_sha256}`.\n\n"
        "### Machine and software\n\n"
        f"- OS: {_distinct(results, lambda result: result['environment']['os'])}\n"
        "- Python in the tool environments: "
        f"{_distinct(results, lambda result: result['environment']['python'])}\n"
        f"- hyperfine: {_distinct(results, lambda result: result['environment']['hyperfine'])}\n"
        f"- uv: {_distinct(results, lambda result: result['environment']['uv'])}\n"
        f"- ruff, which formats the Python before its lines are counted: "
        f"{_distinct(results, lambda result: result['environment']['ruff'])}\n\n"
        "### Times, lines and install size\n\n"
        f"{render_results(tools, results)}\n"
        "### Solutions\n\n"
        f"{solutions}\n"
        "### Versions and raw results\n\n"
        "| Tool | Version | Date | Raw results |\n"
        "|---|---|---|---|\n"
        f"{''.join(versions)}"
    )


def splice_generated(document: str, generated: str, *, block: str = "generated") -> str:
    """Replace only the text inside a named benchmark block.

    Args:
        document: Document containing the benchmark markers.
        generated: Replacement contents for the block.
        block: Name used in the opening and closing markers.

    Returns:
        str: The updated document with both markers preserved.

    Raises:
        ValueError: If a marker is missing or the end precedes the start.
    """
    start_marker = f"<!-- benchmarks:{block}:start -->"
    end_marker = f"<!-- benchmarks:{block}:end -->"
    start = document.find(start_marker)
    end = document.find(end_marker)
    if start == -1 or end < start:
        raise ValueError(
            f"the document needs a {start_marker} line followed by an {end_marker} line"
        )
    return f"{document[: start + len(start_marker)]}\n{generated}{document[end:]}"
