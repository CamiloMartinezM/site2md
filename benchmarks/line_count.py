"""Count the lines of a benchmark solution under the counting rules in BENCHMARKS.md."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from benchmarks._types import PythonFormatter, SourceKind

# The formatter decides how many lines a statement takes, so its version is pinned and recorded.
RUFF_VERSION = "0.17.4"
LOCAL_SERVER_MARKER = re.compile(r"\s*#\s*127\.0\.0\.1-only\s*$")


@dataclass(frozen=True)
class LineCount:
    """Keep the number of counted lines and the text of excluded lines."""

    counted: int
    local_only: tuple[str, ...]


def _count_text_lines(text: str) -> LineCount:
    """Skip blank lines, comments and local server setup.

    Returns:
        LineCount: The count and the text of the excluded local setup lines.
    """
    counted = 0
    local_only: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if LOCAL_SERVER_MARKER.search(stripped):
            local_only.append(LOCAL_SERVER_MARKER.sub("", stripped))
        else:
            counted += 1
    return LineCount(counted, tuple(local_only))


def format_with_ruff(
    source: str, *, command: Sequence[str], env: Mapping[str, str] | None = None
) -> str:
    """Run Ruff independently of project settings.

    Args:
        source: Python source to format.
        command: Command and arguments that launch the pinned Ruff version.
        env: Optional subprocess environment.

    Returns:
        str: Python source formatted at Ruff's default width of 88 columns.

    Raises:
        ValueError: If Ruff cannot format the source.
    """
    completed = subprocess.run(
        [*command, "format", "--isolated", "--stdin-filename", "solution.py", "-"],
        input=source.encode("utf-8"),
        env=None if env is None else dict(env),
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise ValueError(f"ruff could not format the source: {completed.stderr.decode('utf-8')}")
    return completed.stdout.decode("utf-8")


def count_lines(text: str, kind: SourceKind, *, format_python: PythonFormatter) -> LineCount:
    """Apply the counting rules for Python, JSON or TOML.

    Args:
        text: Source contents of one solution file.
        kind: Source language used to select the counting rules.
        format_python: Formatter applied to Python files before counting.

    Returns:
        LineCount: The count and any lines needed only for the local server.

    Raises:
        ValueError: If the JSON is invalid or Python formatting fails.
    """
    if kind == "python":
        text = format_python(text)
    elif kind == "json":
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except json.JSONDecodeError as error:
            raise ValueError(f"not valid JSON: {error}") from error
    # TOML is counted as written, so authors should keep one key per line.
    return _count_text_lines(text)
