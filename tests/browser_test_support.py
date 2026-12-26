"""Prepare isolated browser sessions for the --browser tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from site2md.browser import find_browser
from site2md.downloader import RemoteFetchError
from tests.cli_test_support import InstalledCliTestCase, RecordingServer, Route

# The folder of a test root that holds all the temporary files of the run under test.
TEMP_FOLDER = "tmp"
HTML = {"Content-Type": "text/html; charset=utf-8"}
PLAIN_PAGE = b"<html><body><main><h1>Plain</h1><p>No script here.</p></main></body></html>"
# Raises the interruption at the moment the build asks the browser to load the page.
INTERRUPT_AT_NAVIGATION_HOOK = """import json

dumps = json.dumps


def interrupted_dumps(value, *arguments, **options):
    if isinstance(value, dict) and value.get("method") == "Page.navigate":
        raise KeyboardInterrupt
    return dumps(value, *arguments, **options)


json.dumps = interrupted_dumps
"""
SHORT_TIMEOUT_HOOK = """from site2md import downloader

downloader.REQUEST_TIMEOUT_SECONDS = 3
"""
# Record browser commands and replies in order to check their timing.
RECORD_DEVTOOLS_HOOK = """import json
from pathlib import Path

LOG = Path(__file__).with_name("devtools.log")
dumps, loads = json.dumps, json.loads


def record(direction, message):
    if isinstance(message, dict) and "method" in message:
        with LOG.open("a", encoding="utf-8") as log:
            log.write(f"{direction} {message['method']}\\n")


def recording_dumps(value, *arguments, **options):
    record("sent", value)
    return dumps(value, *arguments, **options)


def recording_loads(text, *arguments, **options):
    message = loads(text, *arguments, **options)
    record("read", message)
    return message


json.dumps = recording_dumps
json.loads = recording_loads
"""
# Reads the command line of every process, so that a test can tell whether a browser is left.
_WINDOWS_PROCESS_QUERY = (
    "Get-CimInstance Win32_Process | Where-Object "
    "{ $_.CommandLine -and $_.CommandLine.Contains($env:SITE2MD_PROCESS_FOLDER) } "
    "| ForEach-Object { $_.ProcessId }"
)
# Cache warm starts because first launch can take minutes on a fresh CI runner.
_STARTED_BROWSERS: set[str] = set()


class BrowserTestCase(InstalledCliTestCase):
    """Run the installed command with --browser, or skip where no browser is installed."""

    @classmethod
    def setUpClass(cls) -> None:
        """Warm up the browser or skip locally if no browser is installed."""
        super().setUpClass()
        try:
            program = find_browser()
        except RemoteFetchError as error:
            if os.environ.get("CI") == "true":
                # A runner without a browser must fail, or the checks would pass without running.
                raise RuntimeError(f"CI has no browser: {error}") from error
            raise unittest.SkipTest(str(error)) from error
        _start_once(program)

    def assert_failed_without_replacing_output(
        self, result: subprocess.CompletedProcess[str], output: Path
    ) -> None:
        """Check the build failed without replacing the file or printing a traceback."""
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(output.read_text(encoding="utf-8"), "previous")
        self.assertNotIn("Traceback", result.stderr)

    def assert_every_request_has_the_site2md_user_agent(self, server: RecordingServer) -> None:
        """Check that each browser request appends the site2md version to its User-Agent."""
        without_suffix = [
            user_agent
            for user_agent in server.user_agents
            if not (user_agent or "").endswith(" site2md/0.8.0")
        ]
        self.assertEqual(without_suffix, [])

    def new_test_root(self) -> Path:
        """Create an isolated root and register it for cleanup.

        Returns:
            Path: The test folder containing the run's temporary directory.
        """
        root = Path(tempfile.mkdtemp(prefix="site2md_test_"))
        self.addCleanup(_remove_test_root, root)
        (root / TEMP_FOLDER).mkdir()
        return root

    def never_answers(self) -> Route:
        """Simulate a server that accepts a request and stalls.

        Returns:
            Route: A handler that waits for test cleanup without replying.
        """
        release = threading.Event()
        self.addCleanup(release.set)

        def route(handler: BaseHTTPRequestHandler) -> None:
            """Wait for cleanup, with a timeout in case the test hangs."""
            release.wait(30)

        return route

    @staticmethod
    def temp_environment(root: Path) -> dict[str, str]:
        """Keep browser and CLI temporary files under the test root.

        Returns:
            dict[str, str]: TMPDIR, TMP and TEMP pointing to the same temporary folder.
        """
        folder = str(root / TEMP_FOLDER)
        return {"TMPDIR": folder, "TMP": folder, "TEMP": folder}

    def assert_no_browser_left(self, root: Path, *, kept: Sequence[str] = ()) -> None:
        """Check for leftover browsers and unexpected files in the temporary folder."""
        # The processes of a browser end a moment after it does.
        deadline = time.monotonic() + 10
        running = _processes_naming(root)
        while running and time.monotonic() < deadline:
            time.sleep(0.2)
            running = _processes_naming(root)
        self.assertEqual(running, [], "browser processes are left")
        # Everything counts, not only the run's own folders: a browser also leaves files of its own.
        left = sorted(path.name for path in (root / TEMP_FOLDER).iterdir())
        self.assertEqual(left, sorted(kept), "files of the run are left")


def _processes_naming(folder: Path) -> list[str]:
    """Find running processes that reference a folder.

    Returns:
        list[str]: Process IDs whose command lines contain the folder path.
    """
    if sys.platform == "win32":
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_PROCESS_QUERY],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "SITE2MD_PROCESS_FOLDER": str(folder)},
        )
        return result.stdout.split()
    found = []
    for command_file in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            command_line = command_file.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:  # the process ended while we looked
            continue
        if str(folder) in command_line and command_file.parent.name != str(os.getpid()):
            found.append(command_file.parent.name)
    return found


def _remove_test_root(root: Path) -> None:
    """Remove a folder that a test made, which is named site2md_test_ and a random string."""
    assert root.is_absolute()
    assert root.name.startswith("site2md_test_"), root
    shutil.rmtree(root, ignore_errors=True)


def _start_once(program: str) -> None:
    """Warm up the browser so its first launch does not count against a test timeout."""
    if program in _STARTED_BROWSERS:
        return
    _STARTED_BROWSERS.add(program)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        subprocess.run(
            [
                program,
                "--headless",
                "--no-first-run",
                "--no-default-browser-check",
                "--edge-skip-compat-layer-relaunch",
                f"--user-data-dir={profile}",
                "--dump-dom",
                "about:blank",
            ],
            check=False,
            capture_output=True,
            timeout=300,
        )
