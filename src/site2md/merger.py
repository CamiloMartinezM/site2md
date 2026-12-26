"""Merge local Markdown pages into a single document."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from site2md._output import write_atomic


def merge_markdowns(markdown_contents: Sequence[str], output_path: Path) -> bytes:
    """Join Markdown pages with horizontal rules and save the complete document.

    Args:
        markdown_contents: Markdown pages in display order.
        output_path: Path to the output file.

    Returns:
        bytes: The UTF-8 document with platform-specific line endings.

    Raises:
        OSError: If the output file cannot be written.
    """
    merged = "".join(f"{content}\n\n---\n\n" for content in markdown_contents)
    document = merged.replace("\n", os.linesep).encode("utf-8")
    write_atomic(output_path, document)
    return document
