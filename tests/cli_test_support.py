"""Run the installed command against local HTTP and HTTPS fixtures."""

from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import unittest
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict, overload

if TYPE_CHECKING:
    from typing_extensions import Self

# Follow and site mode wait a second between requests. The hook skips the wait.
SKIP_PACING_HOOK = """from site2md import downloader
downloader.time.sleep = lambda _seconds: None
"""
# Makes the extraction operation fail the way an Extractor that reports a diagnostic does.
FAIL_EXTRACTION_HOOK = """from site2md import extraction


def fail_extraction(markdown, extractor_id, **options):
    raise extraction.ExtractionError(
        "site2md.test.extraction_failed", "forced extraction failure"
    )


extraction.extract = fail_extraction
"""

# Writes the name of every module the command has loaded by the time it exits.
RECORD_MODULES_HOOK = """import atexit
import json
import os
import sys


def record_modules():
    with open(os.environ["SITE2MD_MODULE_LOG"], "w", encoding="utf-8") as log:
        json.dump(sorted(sys.modules), log)


atexit.register(record_modules)
"""

Response = tuple[int, dict[str, str], bytes]
Route = Response | Callable[[BaseHTTPRequestHandler], None]


class RecordSchemaDeclaration(TypedDict):
    """Describe the record schema in a provider manifest."""

    id: str
    version: str
    schema: dict[str, object]


class ExtractorDeclaration(TypedDict):
    """Declare one Extractor and its record schema in a provider manifest."""

    id: str
    interface_version: int
    implementation_version: str
    record_schema: RecordSchemaDeclaration


class ProviderManifest(TypedDict):
    """Describe a version-one provider manifest for the discovery tests."""

    manifest_version: int
    extractors: list[ExtractorDeclaration]


class _TlsServer(ThreadingHTTPServer):
    """Serve HTTPS with one certificate and perform the handshake on each handler's thread."""

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        certificate: Path,
    ) -> None:
        """Configure the loopback server with its test certificate."""
        super().__init__(address, handler)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(certificate)

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        """Accept a TLS connection and defer the handshake to the handler thread.

        Returns:
            tuple[socket.socket, tuple[str, int]]: The wrapped socket and the client's address.
        """
        connection, address = super().get_request()
        # A browser opens connections that it never uses, and a handshake here would wait for each.
        return self.context.wrap_socket(
            connection, server_side=True, do_handshake_on_connect=False
        ), address

    def handle_error(self, request: object, client_address: object) -> None:
        """Ignore speculative browser connections closed before the handshake."""


class RecordingServer:
    """Serve fixed responses and record every requested path."""

    def __init__(self, routes: Mapping[str, Route], *, certificate: Path | None = None) -> None:
        """Set up the loopback routes and request log, using HTTPS when given a certificate."""
        self.requests: list[str] = []
        self.user_agents: list[str | None] = []
        requests = self.requests
        user_agents = self.user_agents

        class Handler(BaseHTTPRequestHandler):
            """Record requests and dispatch them to the test's routes."""

            def do_GET(self) -> None:
                """Record the path and User-Agent, then serve the route or a 404 response."""
                requests.append(self.path)
                user_agents.append(self.headers.get("User-Agent"))
                route = routes.get(self.path)
                if route is None:
                    respond(self, (404, {"Content-Type": "text/plain"}, b"not found"))
                elif callable(route):
                    route(self)
                else:
                    respond(self, route)

            def log_message(self, format: str, *args: object) -> None:
                """Keep HTTP logs out of the test output."""

        self.httpd: ThreadingHTTPServer
        if certificate is None:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        else:
            self.httpd = _TlsServer(("127.0.0.1", 0), Handler, certificate)
        self.scheme = "http" if certificate is None else "https"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        """Build the server origin from its listening address.

        Returns:
            str: The HTTP or HTTPS loopback URL including the assigned port.
        """
        # server_name comes from getfqdn(), which names the LAN host on Windows.
        return f"{self.scheme}://127.0.0.1:{self.httpd.server_port}"

    def __enter__(self) -> Self:
        """Start serving requests in the background.

        Returns:
            Self: The running server with its request log.
        """
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        """Close the listening socket and wait for the server thread to stop."""
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()


class InstalledCliTestCase(unittest.TestCase):
    """Run the installed command with explicit environment and timeout controls."""

    command: Path

    @classmethod
    def setUpClass(cls) -> None:
        """Check that the test environment has an installed site2md command."""
        cls.command = installed_command()
        if not cls.command.is_file():
            raise RuntimeError(f"Installed site2md command not found at {cls.command}")

    @overload
    def _run(
        self,
        arguments: tuple[object, ...],
        *,
        text: Literal[True],
        without_wget: bool,
        timeout: float | None,
        extra_environment: Mapping[str, str] | None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the installed command in text mode.

        Returns:
            subprocess.CompletedProcess[str]: Exit status and both output streams decoded as UTF-8.
        """

    @overload
    def _run(
        self,
        arguments: tuple[object, ...],
        *,
        text: Literal[False],
        without_wget: bool,
        timeout: float | None,
        extra_environment: Mapping[str, str] | None,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run the installed command in binary mode.

        Returns:
            subprocess.CompletedProcess[bytes]: Exit status and both output streams as raw bytes.
        """

    def _run(
        self,
        arguments: tuple[object, ...],
        *,
        text: bool,
        without_wget: bool,
        timeout: float | None,
        extra_environment: Mapping[str, str] | None,
    ) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
        """Run the installed command with the requested environment and timeout.

        Returns:
            subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]: Exit status
                and captured streams as UTF-8 text or raw bytes.
        """
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "utf-8"
        # Let each test choose its terminal colours independently of the caller.
        environment.pop("NO_COLOR", None)
        environment.pop("FORCE_COLOR", None)
        if without_wget:
            environment["PATH"] = str(self.command.parent)
        if extra_environment:
            environment.update(extra_environment)
        command = [str(self.command), *map(str, arguments)]
        if text:
            return subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                timeout=timeout,
            )
        return subprocess.run(
            command, check=False, capture_output=True, env=environment, timeout=timeout
        )

    def run_site2md(
        self,
        *arguments: object,
        without_wget: bool = False,
        timeout: float | None = None,
        extra_environment: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run site2md in text mode.

        Returns:
            subprocess.CompletedProcess[str]: Exit status and both output streams decoded as UTF-8.
        """
        return self._run(
            arguments,
            text=True,
            without_wget=without_wget,
            timeout=timeout,
            extra_environment=extra_environment,
        )

    def run_site2md_bytes(
        self,
        *arguments: object,
        without_wget: bool = False,
        timeout: float | None = None,
        extra_environment: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        """Run site2md without decoding the output.

        Returns:
            subprocess.CompletedProcess[bytes]: Exit status and raw bytes from both streams.
        """
        return self._run(
            arguments,
            text=False,
            without_wget=without_wget,
            timeout=timeout,
            extra_environment=extra_environment,
        )

    def retained_workspace(self, stdout: str) -> Path:
        """Read the retained workspace from the build log and register it for cleanup.

        Returns:
            Path: The validated absolute path reported by the command.
        """
        marker = "Temporary files kept at "
        self.assertIn(marker, stdout)
        workspace = Path(stdout.split(marker, 1)[1].splitlines()[0].strip())
        register_workspace_cleanup(self, workspace)
        return workspace

    @staticmethod
    def startup_hook_environment(root: Path, source: str) -> dict[str, str]:
        """Create a Python startup hook for the subprocess.

        Returns:
            dict[str, str]: A PYTHONPATH override that puts the hook before existing entries.
        """
        hook_dir = root / "startup-hook"
        hook_dir.mkdir()
        (hook_dir / "sitecustomize.py").write_text(source, encoding="utf-8")
        python_path = os.environ.get("PYTHONPATH")
        hook_path = f"{hook_dir}{os.pathsep}{python_path}" if python_path else str(hook_dir)
        return {"PYTHONPATH": hook_path}


def respond(handler: BaseHTTPRequestHandler, response: Response) -> None:
    """Send a fixed response, with its Content-Length, from a handler."""
    status, headers, body = response
    handler.send_response(status)
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def register_workspace_cleanup(case: unittest.TestCase, workspace: Path) -> None:
    """Verify that a reported path names a remote workspace before scheduling deletion."""
    # A misparsed path must fail here, never reach rmtree: Path("") is the current directory.
    case.assertTrue(workspace.is_absolute(), f"not an absolute path: {str(workspace)!r}")
    case.assertTrue(workspace.name.startswith("site2md_remote_"), workspace)
    case.assertTrue(workspace.is_dir(), workspace)
    case.addCleanup(shutil.rmtree, workspace, ignore_errors=True)


def installed_command() -> Path:
    """Locate the console script beside the running interpreter.

    Returns:
        Path: The platform-specific path to the installed site2md command.
    """
    name = "site2md.exe" if sys.platform == "win32" else "site2md"
    return Path(sys.executable).with_name(name)
