"""Run the site2md command line."""

from __future__ import annotations

import gc
import importlib
import sys
import types
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, get_args

from site2md._types import RemoteMode

# Defer to Cyclopts when a parameter annotation has no plain converter.
_PLAIN_VALUES: dict[str, Callable[[str], object]] = {
    "str": str,
    "str | None": str,
    "Path": Path,
    "Path | None": Path,
    "int | None": int,
    "list[str] | None": str,
    "RemoteMode": str,
}


class _DeferredModule(types.ModuleType):
    """Stand in for a module until an attribute of it is read, and import it then."""

    def __getattr__(self, name: str) -> object:
        """Load the real module on the first access to a missing attribute.

        Args:
            name: Attribute requested by the caller.

        Returns:
            object: The requested attribute from the imported module.
        """
        if sys.modules.get(self.__name__) is self:
            del sys.modules[self.__name__]
        module = importlib.import_module(self.__name__)
        self.__dict__.update(module.__dict__)
        return getattr(module, name)


def _plain_arguments(command: Callable[..., None], tokens: Sequence[str]) -> dict[str, Any] | None:
    """Bind a simple command line without importing Cyclopts.

    Plain means one positional value, `--name value`, `--flag` and `--no-flag`, with no option
    repeated unless it takes a list. Everything else, such as `--name=value`, `--help`, a missing
    value or one that is not valid, goes to cyclopts, which also words the error messages.

    Args:
        command: Command whose signature defines the accepted parameters.
        tokens: Arguments following the command name.

    Returns:
        dict[str, Any] | None: Bound parameter values, or None to delegate parsing to Cyclopts.
    """
    annotations = command.__annotations__
    positional = command.__code__.co_varnames[: command.__code__.co_argcount]
    # Any, because the values are bound by name at run time, as cyclopts binds them.
    bound: dict[str, Any] = {}
    remaining = iter(tokens)
    for token in remaining:
        value: Any
        if not token.startswith("-"):
            name, value = positional[0] if positional else "", token
        elif not token.startswith("--") or "_" in token:
            return None
        else:
            name, value = token[2:].replace("-", "_"), True
            if name.startswith("no_") and annotations.get(name[3:]) == "bool":
                name, value = name[3:], False
            elif annotations.get(name) != "bool":
                value = next(remaining, "")
                if value.startswith("-"):
                    return None
        annotation = annotations.get(name)
        if annotation != "bool":
            if (
                annotation not in _PLAIN_VALUES
                or not value
                or (annotation == "int | None" and not (value.isascii() and value.isdigit()))
                or (annotation == "RemoteMode" and value not in get_args(RemoteMode))
            ):
                return None
            value = _PLAIN_VALUES[annotation](value)
        if annotation == "list[str] | None":
            bound.setdefault(name, []).append(value)
        elif name in bound:
            return None
        else:
            bound[name] = value
    return bound if all(name in bound for name in positional) else None


def _run_with_cyclopts() -> int:
    """Parse and run a command with Cyclopts.

    Returns:
        int: Zero on success, one for a build usage error or two for an extraction usage error.
    """
    # Imported here so that a plain build command line never loads cyclopts.
    import cyclopts

    app = cyclopts.App(name="site2md")
    # Repeat the docstring summaries so Cyclopts can display help without importing each command.
    app.command(
        "site2md.commands.extract:extract",
        name="extract",
        help="Extract structured records from a Markdown file or standard input.",
    )
    app.command(
        "site2md.commands.extractors:extractors",
        name="extractors",
        help="List installed Extractors using static provider metadata.",
    )
    app.command(
        "site2md.commands.build:build",
        name="build",
        help="Build a single Markdown file from a local HTML directory or remote page.",
        help_epilogue=(
            "Page mode rejects traversal-only options. Follow mode requires at least "
            "one --follow-selector. Follow mode rejects --max-depth and --include-query. "
            "Site mode rejects --follow-selector. --browser needs page mode. "
            "--wait-for needs --browser. "
            "--browser-profile needs --browser and an existing folder. Local input rejects every "
            "remote-only option. --extract-output, --entry-points-only and --values-only require "
            "--extract. Incompatible options and non-positive budgets fail before any "
            "network request."
        ),
    )
    try:
        app(exit_on_error=False)
    except cyclopts.CycloptsError:
        if sys.argv[1:2] in (["extract"], ["extractors"]):
            return 2
        return 1
    return 0


def main() -> int:
    """Run the selected command, using the lightweight parser for plain builds.

    Returns:
        int: The command's exit status, with zero indicating success.
    """
    # A run builds a few large trees and exits, so collecting often costs time and frees little.
    gc.set_threshold(100_000, 10, 10)
    if "soupsieve" not in sys.modules:
        # Defer Soup Sieve grammar compilation until a selector is needed.
        sys.modules["soupsieve"] = _DeferredModule("soupsieve")
    try:
        if sys.argv[1:2] == ["build"]:
            # Imported here so that the other commands never load build's modules.
            from site2md.commands.build import build

            arguments = _plain_arguments(build, sys.argv[2:])
            if arguments is not None:
                build(**arguments)
                return 0
        return _run_with_cyclopts()
    finally:
        # Interpreter shutdown would otherwise walk every object once more.
        gc.freeze()


if __name__ == "__main__":
    raise SystemExit(main())
