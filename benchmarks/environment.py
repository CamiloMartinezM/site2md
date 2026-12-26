"""Install a pinned tool in an isolated uv environment and measure its size."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from benchmarks._types import InstallResult
from benchmarks.catalog import Tool
from benchmarks.errors import HarnessError
from benchmarks.paths import CACHE_DIRECTORY

PYTHON_VERSION = "3.12"
HYPERFINE_HINT = (
    "hyperfine is not installed. Install it with `winget install sharkdp.hyperfine` on Windows, "
    "or see https://github.com/sharkdp/hyperfine#installation"
)
UV_HINT = "uv is not installed. See https://docs.astral.sh/uv/getting-started/installation/"


@dataclass(frozen=True)
class Environment:
    """Keep the installation paths, Python version and variables used to run a tool."""

    directory: Path
    python: Path
    venv: Path
    python_version: str
    variables: Mapping[str, str]


def _expand(text: str, values: Mapping[str, str]) -> str:
    """Expand placeholders in a command argument or environment variable.

    Returns:
        str: The text with all named values substituted.

    Raises:
        HarnessError: If a placeholder has no corresponding value.
    """
    try:
        return text.format_map(values)
    except KeyError as error:
        raise HarnessError(f"unknown placeholder {error} in '{text}'") from error


def _measure(
    directory: Path, venv: Path, python: Path, variables: Mapping[str, str]
) -> tuple[str, InstallResult]:
    """Inspect the installation before running any setup commands.

    Returns:
        tuple[str, InstallResult]: Python version, package versions and installation size in bytes.
    """
    completed = subprocess.run(
        [
            str(python),
            "-c",
            (
                "import platform, sysconfig; print(platform.python_version()); "
                "print(sysconfig.get_path('purelib'))"
            ),
        ],
        env=dict(variables),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    python_version, site_packages = completed.stdout.splitlines()
    packages = {}
    for dist_info in sorted(Path(site_packages).glob("*.dist-info")):
        name, _, version = dist_info.name.removesuffix(".dist-info").rpartition("-")
        packages[name] = version
    # Bytecode that the interpreter writes is left out, as it is not part of what was installed.
    size = sum(
        path.stat().st_size
        for path in Path(site_packages).rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )
    # Anything else an install command unpacked into the environment, such as pandoc's archive.
    size += sum(
        path.stat().st_size
        for path in directory.rglob("*")
        if path.is_file() and venv not in path.parents
    )
    return python_version, {"size_bytes": size, "packages": packages}


def venv_program(venv: Path, name: str) -> Path:
    """Locate a console program in a virtual environment.

    Returns:
        Path: The expected executable path under Scripts on Windows or bin elsewhere.
    """
    if sys.platform == "win32":
        return venv / "Scripts" / f"{name}.exe"
    return venv / "bin" / name


def child_variables() -> dict[str, str]:
    """Isolate child processes from the active Python environment.

    Returns:
        dict[str, str]: Variables routing temporary files and uv caches to the benchmark cache.
    """
    temporary = CACHE_DIRECTORY / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    variables = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    }
    variables.update(
        {
            "UV_CACHE_DIR": str(CACHE_DIRECTORY / "uv"),
            # Keep the formatter's lock file out of the user's uv folder.
            "UV_TOOL_DIR": str(CACHE_DIRECTORY / "uv-tools"),
            # Copies, so the size on disk is the install's own and never shared with the cache.
            "UV_LINK_MODE": "copy",
            # A missing interpreter must fail rather than download into uv's own folder.
            "UV_PYTHON_DOWNLOADS": "never",
            "PYTHONIOENCODING": "utf-8",
            "TMP": str(temporary),
            "TEMP": str(temporary),
            "TMPDIR": str(temporary),
        }
    )
    return variables


def run_command(command: Sequence[str], *, variables: Mapping[str, str], cwd: Path) -> None:
    """Run a command with its output on the console.

    Args:
        command: Executable and arguments in order.
        variables: Environment passed to the child process.
        cwd: Working directory for the command.

    Raises:
        HarnessError: If the executable is missing or the command fails.
    """
    try:
        completed = subprocess.run(command, env=dict(variables), cwd=cwd, check=False)
    except FileNotFoundError as error:
        raise HarnessError(f"cannot run '{command[0]}': {error}") from error
    if completed.returncode != 0:
        raise HarnessError(
            f"command failed with exit status {completed.returncode}: {' '.join(command)}"
        )


def run_shell_command(command: str, *, variables: Mapping[str, str], cwd: Path) -> int:
    """Run the tool's command with the same shell semantics as hyperfine.

    Args:
        command: Trusted benchmark steps containing the local server URL.
        variables: Environment passed to the shell.
        cwd: Working directory for the tool.

    Returns:
        int: The exit status reported by the shell.
    """
    # The trusted tool commands need a shell for && and output redirection.
    return subprocess.run(command, shell=True, env=dict(variables), cwd=cwd, check=False).returncode


def fresh_directory(path: Path) -> Path:
    """Replace a directory inside the benchmark cache.

    Returns:
        Path: The freshly created, empty directory.

    Raises:
        HarnessError: If the target lies outside the cache.
    """
    # Validate before deleting: only something below the cache may go.
    if CACHE_DIRECTORY not in path.parents:
        raise HarnessError(f"refusing to replace {path}, which is outside the cache")
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def find_program(name: str, hint: str) -> str:
    """Look up a required program on PATH.

    Returns:
        str: The executable path selected by the system.

    Raises:
        HarnessError: If the program is missing, with a hint for installing it.
    """
    path = shutil.which(name)
    if path is None:
        raise HarnessError(hint)
    return path


def path_programs(folders: Iterable[Path]) -> list[str]:
    """Inspect the folders a tool adds to PATH.

    Returns:
        list[str]: Executable filenames to check against the isolated installation.
    """
    return [
        file.name
        for folder in folders
        for file in folder.iterdir()
        if shutil.which(file.name, path=str(folder))
    ]


def check_programs(programs: Iterable[str], *, path: str, inside: Path) -> None:
    """Verify that each program comes from the isolated installation.

    Args:
        programs: Executables used by the solution.
        path: Search path used for the benchmark.
        inside: Directory that must contain each executable.

    Raises:
        HarnessError: If a program is missing or resolves outside the allowed directory.
    """
    for program in programs:
        found = shutil.which(program, path=path)
        if found is None:
            raise HarnessError(f"'{program}' was not found on the tool's PATH")
        if inside not in Path(found).parents:
            raise HarnessError(
                f"'{program}' would run {found}, which is outside {inside}: "
                "the tool's own install must provide it, not the machine"
            )


def install_tool(tool: Tool) -> tuple[Environment, InstallResult]:
    """Install a pinned tool, measure it and run its setup commands.

    Returns:
        tuple[Environment, InstallResult]: Ready environment and measurements taken before setup.
    """
    uv = find_program("uv", UV_HINT)
    directory = fresh_directory(CACHE_DIRECTORY / "envs" / tool.id)
    venv = directory / "venv"
    python = venv_program(venv, "python")
    variables = child_variables()
    run_command(
        [uv, "venv", "--no-config", "--python", PYTHON_VERSION, str(venv)],
        variables=variables,
        cwd=directory,
    )
    values = {
        "python": str(python),
        "environment": str(directory),
        "cache": str(CACHE_DIRECTORY),
        "tool": str(tool.directory),
    }
    if tool.requirements:
        run_command(
            [uv, "pip", "install", "--no-config", "--python", str(python), *tool.requirements],
            variables=variables,
            cwd=directory,
        )
    for command in tool.install:
        run_command([_expand(part, values) for part in command], variables=variables, cwd=directory)
    python_version, install = _measure(directory, venv, python, variables)
    for command in tool.setup:
        run_command([_expand(part, values) for part in command], variables=variables, cwd=directory)
    variables = dict(variables)
    variables["PATH"] = os.pathsep.join(
        [
            str(python.parent),
            *(str(directory / part) for part in tool.path),
            variables.get("PATH", ""),
        ]
    )
    variables.update({name: _expand(value, values) for name, value in (tool.env or {}).items()})
    return Environment(directory, python, venv, python_version, variables), install
