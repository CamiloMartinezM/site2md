"""Module for merging multiple Markdown contents into a single file"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from site2md._output import write_atomic


def merge_markdowns(markdown_contents: Sequence[str], output_path: Path) -> bytes:
    """Concatenates a list of Markdown strings into a single file.

    Args:
        markdown_contents: List of markdown strings.
        output_path: Path to the output file.

    Returns:
        The bytes written, so that a caller needn't read the file back.

    Raises:
        OSError: If the output file cannot be written.
    """
    merged = "".join(f"{content}\n\n---\n\n" for content in markdown_contents)
    document = merged.replace("\n", os.linesep).encode("utf-8")
    write_atomic(output_path, document)
    return document
