"""Narrow parsed JSON to the shapes the harness expects, naming what was wrong."""

from __future__ import annotations

from benchmarks._types import JsonValue


def expect_object(value: JsonValue, where: str) -> dict[str, JsonValue]:
    """Check that a JSON value is an object.

    Returns:
        dict[str, JsonValue]: The original object with its string keys.

    Raises:
        TypeError: If the value at `where` is not an object.
    """
    if not isinstance(value, dict):
        raise TypeError(f"{where} must be an object")
    return value


def expect_list(value: JsonValue, where: str) -> list[JsonValue]:
    """Check that a JSON value is an array.

    Returns:
        list[JsonValue]: The array in its original order.

    Raises:
        TypeError: If the value at `where` is not an array.
    """
    if not isinstance(value, list):
        raise TypeError(f"{where} must be a list")
    return value


def expect_string(value: JsonValue, where: str) -> str:
    """Check that a JSON value is a string.

    Returns:
        str: The original string, including any whitespace.

    Raises:
        TypeError: If the value at `where` is not a string.
    """
    if not isinstance(value, str):
        raise TypeError(f"{where} must be a string")
    return value


def expect_boolean(value: JsonValue, where: str) -> bool:
    """Check that a JSON value is a boolean.

    Returns:
        bool: The original boolean value.

    Raises:
        TypeError: If the value at `where` is not a boolean.
    """
    if not isinstance(value, bool):
        raise TypeError(f"{where} must be a boolean")
    return value


def expect_number(value: JsonValue, where: str) -> float:
    """Read a JSON integer or decimal as a floating-point number.

    Returns:
        float: The number in floating-point form.

    Raises:
        TypeError: If the value at `where` is a boolean or another nonnumeric value.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{where} must be a number")
    return float(value)
