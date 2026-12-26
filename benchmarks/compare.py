"""Compare a tool's output with the benchmark reference records."""

from __future__ import annotations

import json
from collections import Counter

from benchmarks._types import JsonValue


def _difference(actual: JsonValue, expected: JsonValue, path: str) -> str | None:
    """Compare parsed values recursively, preserving numeric types.

    Returns:
        str | None: The path and details of the first mismatch, or None for a match.
    """
    # type() rather than isinstance: 468 must not match 468.0, nor True match 1.
    if type(actual) is not type(expected):
        return (
            f"{path or 'output'}: expected {expected!r} ({type(expected).__name__}), "
            f"got {actual!r} ({type(actual).__name__})"
        )
    if isinstance(actual, dict) and isinstance(expected, dict):
        if actual.keys() != expected.keys():
            return f"{path or 'output'}: expected keys {sorted(expected)}, got {sorted(actual)}"
        for key in expected:
            difference = _difference(actual[key], expected[key], f"{path}.{key}")
            if difference is not None:
                return difference
        return None
    if isinstance(actual, list) and isinstance(expected, list):
        if len(actual) != len(expected):
            return f"{path or 'output'}: expected {len(expected)} records, got {len(actual)}"
        for index, (actual_item, expected_item) in enumerate(zip(actual, expected, strict=True)):
            difference = _difference(actual_item, expected_item, f"{path}[{index}]")
            if difference is not None:
                return difference
        return None
    if actual != expected:
        return f"{path}: expected {expected!r}, got {actual!r}"
    return None


def first_difference(output_text: str, expected: JsonValue) -> str | None:
    """Compare JSON output with the reference in record order.

    Whitespace, object key order and number notation can differ. Numeric types and record order must
    match.

    Returns:
        str | None: The first mismatch or decoding error, or None for a match.
    """
    try:
        actual: JsonValue = json.loads(output_text)
    except json.JSONDecodeError as error:
        return f"output is not valid JSON: {error}"
    return _difference(actual, expected, "")


def unordered_difference(output_text: str, expected: JsonValue) -> str | None:
    """Compare crawl results independently of page order.

    Canonical JSON preserves numeric types and duplicate counts across crawl orders.

    Returns:
        str | None: A description of invalid, missing, unexpected or repeated records, or None for a
            match.
    """
    try:
        actual: JsonValue = json.loads(output_text)
    except json.JSONDecodeError as error:
        return f"output is not valid JSON: {error}"
    if not isinstance(actual, list) or not isinstance(expected, list):
        return "output is not a JSON array"
    actual_records = Counter(json.dumps(record, sort_keys=True) for record in actual)
    expected_records = Counter(json.dumps(record, sort_keys=True) for record in expected)
    extra = actual_records - expected_records
    repeated = Counter(
        {record: count for record, count in extra.items() if record in expected_records}
    )
    parts = []
    for label, records in (
        ("missing", expected_records - actual_records),
        ("unexpected", extra - repeated),
        ("repeated", repeated),
    ):
        if records:
            parts.append(f"{records.total()} {label} records, the first {min(records)}")
    return "; ".join(parts) or None
