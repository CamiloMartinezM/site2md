"""Serve the benchmark's fixtures on 127.0.0.1 and record every request."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing_extensions import Self

ALLOW_EVERYTHING = b"User-agent: *\nAllow: /\n"


class FixtureServer:
    """Serve fixed HTML pages on a free port, and record the time and path of each request."""

    def __init__(self, pages: Mapping[str, bytes]) -> None:
        """Bind a local server to a free port and prepare its request log."""
        self.requests: list[tuple[float, str]] = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            """Record each request and serve the corresponding fixture."""

            def do_GET(self) -> None:
                """Record the request and serve a page, robots policy or 404 response."""
                # On Windows, monotonic() ticks every 15.6 ms under Python 3.10 to 3.12.
                requests.append((time.perf_counter(), self.path))
                content_type = "text/html; charset=utf-8"
                body = pages.get(self.path)
                if body is None and self.path == "/robots.txt":
                    content_type, body = "text/plain; charset=utf-8", ALLOW_EVERYTHING
                status = 200
                if body is None:
                    status, content_type, body = 404, "text/plain; charset=utf-8", b"not found"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                """Keep the default request log out of the benchmark output."""

        # Port 0 lets the system pick a free port, so parallel runs never collide.
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # A short poll interval keeps shutdown from waiting half a second.
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    @property
    def origin(self) -> str:
        """Build the base URL for this fixture server.

        Returns:
            str: The loopback HTTP address including the assigned port.
        """
        return f"http://127.0.0.1:{self._httpd.server_port}"

    def __enter__(self) -> Self:
        """Start serving requests on the background thread.

        Returns:
            Self: The running fixture server.
        """
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        """Stop the server, release the port and join the background thread."""
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join()
