"""Extract records from a Markdown file or standard input and write the result."""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

from site2md._output import write_atomic
from site2md.extraction import ExtractionError
from site2md.extraction import extract as extract_markdown


class FileExtractionError(Exception):
    """Report a failed extraction as the lines that tell the user why."""

    def __init__(self, lines: Sequence[str]) -> None:
        """Keep the diagnostic lines in the order the command should print them.

        Args:
            lines: Failure details, one per output line.
        """
        super().__init__("\n".join(lines))
        self.lines = tuple(lines)


def _fail(message: str) -> NoReturn:
    """Raise a failure that reports one concise message.

    Args:
        message: Failure description without the error prefix.

    Raises:
        FileExtractionError: Always, with the supplied message.
    """
    raise FileExtractionError([f"error: {message}"])


@contextmanager
def _discard_provider_output() -> Iterator[None]:
    """Keep provider writes away from the command's public output streams.

    Returns:
        Iterator[None]: A single interval with both output streams redirected.
    """
    streams = (sys.stdout, sys.stderr)
    for stream in streams:
        stream.flush()

    redirected: list[tuple[int, int]] = []
    with tempfile.TemporaryFile() as sink:
        try:
            for stream in streams:
                descriptor = stream.fileno()
                saved_descriptor = os.dup(descriptor)
                redirected.append((descriptor, saved_descriptor))
                os.dup2(sink.fileno(), descriptor)
            yield
        finally:
            try:
                try:
                    # Windows has no CDLL(None); Python and its extensions share the UCRT there.
                    c_runtime = ctypes.CDLL("ucrtbase" if sys.platform == "win32" else None)
                    c_runtime.fflush(None)
                except (AttributeError, OSError, TypeError):  # no loadable C runtime: best effort
                    pass
                for stream in streams:
                    try:
                        stream.flush()
                    except (OSError, ValueError):
                        pass
            finally:
                # Restore even if flushing failed, or later errors would vanish into the sink.
                for descriptor, saved_descriptor in reversed(redirected):
                    os.dup2(saved_descriptor, descriptor)
                    os.close(saved_descriptor)


def _write_standard_output(contents: bytes) -> None:
    """Write all bytes and report sink failures without deferred flush errors.

    Bytes already accepted by a stream cannot be rolled back if a later write fails.

    Args:
        contents: Serialized document to send to standard output.

    Raises:
        OSError: If the stream cannot accept all the bytes.
    """
    remaining = memoryview(contents)
    while remaining:
        written = os.write(sys.stdout.fileno(), remaining)
        if written == 0:
            raise OSError("standard output accepted no bytes")
        remaining = remaining[written:]


def read_markdown_input(markdown_path: Path | None) -> bytes:
    """Read a complete Markdown document.

    Args:
        markdown_path: Input file, or None to read standard input.

    Returns:
        bytes: Raw input bytes before UTF-8 validation.

    Raises:
        FileExtractionError: If the input cannot be read.
    """
    try:
        if markdown_path is None:
            return sys.stdin.buffer.read()
        return markdown_path.read_bytes()
    except OSError as error:
        _fail(f"could not read Markdown input: {error}")


def write_extraction(
    extractor_id: str,
    input_bytes: bytes,
    *,
    output: Path | None,
    entry_points_only: bool,
    values_only: bool,
) -> list[str]:
    """Extract records from Markdown bytes and write JSON.

    Both extract and build --extract use the same bytes. The build command can pass its saved
    Markdown directly to avoid reading the file back on Windows.

    Args:
        extractor_id: Exact ID of the installed Extractor.
        input_bytes: Complete UTF-8 Markdown document.
        output: JSON destination, or None for standard output.
        entry_points_only: Skip distributions without an Extractor entry point.
        values_only: Write only the array of record values.

    Returns:
        list[str]: Warning lines to print on standard error in their original order.

    Raises:
        FileExtractionError: If decoding, extraction, serialization or writing fails.
    """
    try:
        markdown = input_bytes.decode("utf-8")
    except UnicodeDecodeError:
        _fail("Markdown input is not valid UTF-8")
    try:
        with _discard_provider_output():
            result = extract_markdown(markdown, extractor_id, entry_points_only=entry_points_only)
    except ExtractionError as error:
        raise FileExtractionError(
            [
                f"{diagnostic.severity}: {diagnostic.code}: {diagnostic.message}"
                for diagnostic in error.diagnostics
            ]
        ) from None
    except Exception as error:
        _fail(f"extraction failed: {error}")
    try:
        serialize = result.values_to_json if values_only else result.to_json
        serialized = serialize().encode("utf-8")
    except Exception as error:
        _fail(f"could not serialize extraction result: {error}")
    try:
        if output is None:
            _write_standard_output(serialized)
        else:
            write_atomic(output, serialized)
    except OSError as error:
        _fail(f"could not write extraction result: {error}")
    return [
        f"warning: {diagnostic['code']}: {diagnostic['message']}"
        for diagnostic in result.payload["diagnostics"]
    ]
