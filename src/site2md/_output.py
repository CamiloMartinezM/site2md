"""Publish complete documents atomically on the destination filesystem."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path


@contextmanager
def stage_output(destination: Path, contents: bytes) -> Iterator[Path]:
    """Stage a file for replacement and discard it if the caller fails.

    Args:
        destination: Final path, which determines the filesystem to use.
        contents: Complete document to flush before replacement.

    Returns:
        Iterator[Path]: The closed temporary file for the caller to move into place.

    Raises:
        OSError: If the temporary file cannot be created, written or flushed.
    """
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(contents)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        yield temporary_path
        temporary_path = None
    finally:
        if temporary_path is not None:
            # Preserve the original write or replacement failure.
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)


def write_atomic(destination: Path, contents: bytes) -> None:
    """Replace a file only after writing and flushing its complete contents.

    Args:
        destination: Final path to create or replace.
        contents: Bytes of the finished document.

    Raises:
        OSError: If staging or replacing the destination fails.
    """
    with stage_output(destination, contents) as temporary_path:
        os.replace(temporary_path, destination)
