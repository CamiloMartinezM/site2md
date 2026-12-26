"""Render every committed file that comes from the benchmark results."""

from __future__ import annotations

from pathlib import Path

from benchmarks.catalog import load_tool, tool_ids
from benchmarks.chart import render_chart
from benchmarks.errors import HarnessError
from benchmarks.page import read_pin
from benchmarks.paths import BENCHMARKS_DOCUMENT, CHART_FILES, TOOLS_DIRECTORY
from benchmarks.report import render_generated, splice_generated
from benchmarks.results import load_results


def render_files() -> dict[Path, str]:
    """Rebuild the benchmark report and both charts in memory.

    Returns:
        dict[Path, str]: New contents keyed by destination path.

    Raises:
        HarnessError: If a definition, pin or document marker is invalid.
    """
    tools = [load_tool(TOOLS_DIRECTORY / tool_id) for tool_id in tool_ids()]
    results = load_results()
    pin = read_pin()
    generated = render_generated(tools, results, page_date=pin.downloaded, page_sha256=pin.sha256)
    try:
        document = BENCHMARKS_DOCUMENT.read_text(encoding="utf-8")
        files = {BENCHMARKS_DOCUMENT: splice_generated(document, generated)}
    except ValueError as error:
        raise HarnessError(f"{BENCHMARKS_DOCUMENT.name}: {error}") from error
    files.update({path: render_chart(tools, results, theme) for theme, path in CHART_FILES.items()})
    return files
