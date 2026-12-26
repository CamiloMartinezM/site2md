"""Fetch HTML and enforce the request and response limits of a remote build."""

from __future__ import annotations

import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import dataclass
from email.message import Message
from http.client import HTTPMessage, HTTPResponse
from pathlib import Path
from typing import IO, Literal

from site2md._types import RemoteMode

DEFAULT_MAX_PAGE_SIZE_MIB = 25
REQUEST_TIMEOUT_SECONDS = 30
USER_AGENT = "site2md/0.8.0"
ROBOTS_MAX_BYTES = 512 * 1024
BYTES_PER_MIB = 1024 * 1024
_CHUNK_SIZE = 64 * 1024
ALLOWED_MEDIA_TYPES = {"text/html", "application/xhtml+xml"}


class RemoteFetchError(RuntimeError):
    """Report that a remote page could not be fetched safely."""

    def __init__(
        self,
        message: str,
        *,
        bytes_received: int = 0,
        reached_limit: Literal["page", "aggregate"] | None = None,
        policy_rejection: Literal["origin", "robots"] | None = None,
    ) -> None:
        """Record a failed fetch and any budget or policy that stopped it.

        Args:
            message: Reason for the failure.
            bytes_received: Total body bytes already consumed.
            reached_limit: Exceeded size limit, if any.
            policy_rejection: Traversal rule that rejected the request, if any.
        """
        super().__init__(message)
        self.bytes_received = bytes_received
        self.reached_limit = reached_limit
        self.policy_rejection = policy_rejection


class InvalidSelectorError(ValueError):
    """Report a CSS selector that the browser rejected."""


class BrowserCleanupError(RuntimeError):
    """Report a browser workspace that could not be removed."""


@dataclass
class TraversalRequestPolicy:
    """Enforce one concrete traversal origin, robots policy, and request delay."""

    origin: tuple[str, str, int]
    robots: urllib.robotparser.RobotFileParser
    delay_seconds: float
    last_response_at: float | None = None

    @classmethod
    def for_entry(
        cls,
        entry_url: str,
        robots: urllib.robotparser.RobotFileParser,
    ) -> TraversalRequestPolicy:
        """Create the concrete request policy for one traversal origin.

        Args:
            entry_url: Final URL of the entry page.
            robots: Parsed robots.txt for the entry origin.

        Returns:
            TraversalRequestPolicy: The origin and robots rules with the required interval between
                requests.
        """
        return cls(
            origin=url_origin(entry_url),
            robots=robots,
            delay_seconds=_request_delay(robots),
        )

    def prepare_request(self, url: str) -> None:
        """Check a child URL and wait for the required request interval.

        Args:
            url: Next page or redirect target.

        Raises:
            RemoteFetchError: If the URL leaves the entry origin or robots.txt disallows it.
        """
        if url_origin(url) != self.origin:
            raise RemoteFetchError(
                f"Child redirect left the traversal origin: {url}.",
                policy_rejection="origin",
            )
        if not self.robots.can_fetch(USER_AGENT, url):
            raise RemoteFetchError(
                f"Robots policy disallows {url}.",
                policy_rejection="robots",
            )
        if self.last_response_at is not None:
            # perf_counter has no 15.6 ms tick on Windows, unlike monotonic before Python 3.13.
            elapsed = time.perf_counter() - self.last_response_at
            if elapsed < self.delay_seconds:
                time.sleep(self.delay_seconds - elapsed)

    def finish_request(self) -> None:
        """Start the next delay now that a response or failure has arrived."""
        # Timing from the response keeps the server's observed gap above the minimum.
        self.last_response_at = time.perf_counter()


@dataclass
class ResponseAccounting:
    """Enforce per-response and aggregate limits across one redirect chain."""

    page_max_bytes: int
    aggregate_max_bytes: int | None
    bytes_received: int = 0

    def check_declared_size(self, headers: HTTPMessage | Message[str, str]) -> None:
        """Check the declared length against both remaining limits.

        Args:
            headers: Headers of the next response.

        Raises:
            RemoteFetchError: If Content-Length is malformed or exceeds the available bytes.
        """
        declared_size = headers.get("Content-Length")
        if declared_size is None:
            return
        try:
            content_length = int(declared_size)
        except ValueError as error:
            raise RemoteFetchError(
                "Response Content-Length is malformed.",
                bytes_received=self.bytes_received,
            ) from error
        max_bytes, reached_limit = self._limit()
        if content_length > max_bytes:
            raise self._limit_error(reached_limit, declared_size=content_length)

    def check_whole_response(self, size: int) -> None:
        """Account for a response body read by another client.

        Args:
            size: Number of response bytes.

        Raises:
            RemoteFetchError: If the body exceeds the page limit.
        """
        self.bytes_received += size
        if size > self.page_max_bytes:
            raise self._limit_error("page")

    def read(
        self,
        response: IO[bytes],
        headers: HTTPMessage | Message[str, str],
        output: IO[bytes] | None = None,
    ) -> bytes:
        """Count response bytes while streaming the body to an optional output.

        Args:
            response: Binary response stream.
            headers: Response headers used to check the declared size.
            output: Destination for chunks within the permitted size.

        Returns:
            bytes: The complete response body in wire order.

        Raises:
            RemoteFetchError: If the length is malformed or the response exceeds either limit.
            OSError: If reading the response or writing a chunk fails.
        """
        self.check_declared_size(headers)
        max_bytes, reached_limit = self._limit()

        chunks: list[bytes] = []
        response_bytes = 0
        while True:
            chunk = response.read(_CHUNK_SIZE)
            if not chunk:
                break
            response_bytes += len(chunk)
            self.bytes_received += len(chunk)
            if response_bytes > max_bytes:
                raise self._limit_error(reached_limit)
            if output is not None:
                output.write(chunk)
            chunks.append(chunk)
        return b"".join(chunks)

    def _limit(self) -> tuple[int, Literal["page", "aggregate"]]:
        """Find the stricter limit for the next response.

        Returns:
            tuple[int, Literal["page", "aggregate"]]: The available bytes and the budget that sets
                that limit.
        """
        if self.aggregate_max_bytes is not None:
            remaining = self.aggregate_max_bytes - self.bytes_received
            if remaining <= self.page_max_bytes:
                return max(remaining, 0), "aggregate"
        return self.page_max_bytes, "page"

    def _limit_error(
        self,
        reached_limit: Literal["page", "aggregate"],
        *,
        declared_size: int | None = None,
    ) -> RemoteFetchError:
        """Describe the response limit that stopped this redirect chain.

        Args:
            reached_limit: Budget exceeded by the response.
            declared_size: Advertised length, or None if the failure occurred during reading.

        Returns:
            RemoteFetchError: An error with the limit and the bytes consumed so far.
        """
        if reached_limit == "aggregate":
            if declared_size is None:
                message = "Response exceeded the aggregate content budget."
            else:
                message = "Response exceeds the remaining aggregate content budget."
        else:
            page_size_mib, remainder = divmod(self.page_max_bytes, BYTES_PER_MIB)
            limit = f"{self.page_max_bytes}-byte" if remainder else f"{page_size_mib} MiB"
            if declared_size is None:
                message = f"Response exceeded the {limit} limit while streaming."
            else:
                message = f"Response declares {declared_size} bytes, exceeding the {limit} limit."
        return RemoteFetchError(
            message,
            bytes_received=self.bytes_received,
            reached_limit=reached_limit,
        )


@dataclass(frozen=True)
class RemotePage:
    """Keep the fetched HTML with its final URL and response metadata."""

    content_path: Path
    source_url: str
    encoding: str | None
    body_bytes: int
    # Keep the saved bytes because reading a freshly written file is slow on Windows.
    content: bytes


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Account and authorize each redirect before making its next request."""

    def __init__(
        self,
        accounting: ResponseAccounting,
        *,
        request_policy: TraversalRequestPolicy | None = None,
        content_path: Path | None = None,
    ) -> None:
        """Share response accounting and traversal rules across redirects.

        Args:
            accounting: Byte counters and limits for the redirect chain.
            request_policy: Optional rules for child requests.
            content_path: Optional file to retain the latest response body.
        """
        super().__init__()
        self.accounting = accounting
        self.request_policy = request_policy
        self.content_path = content_path

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Account for the redirect body and check the next request.

        Args:
            req: Request that produced the redirect.
            fp: Stream containing the redirect body.
            code: HTTP redirect status.
            msg: Reason phrase sent by the server.
            headers: Headers including any declared length.
            newurl: Proposed redirect destination.

        Returns:
            urllib.request.Request | None: The follow-up request, or None if urllib declines the
                redirect.

        Raises:
            RemoteFetchError: If a limit, HTTPS downgrade or traversal rule blocks the request.
        """
        if self.content_path is None:
            self.accounting.read(fp, headers)
        else:
            with self.content_path.open("wb") as output:
                self.accounting.read(fp, headers, output)
        check_no_downgrade(req.full_url, newurl)
        if self.request_policy is not None:
            self.request_policy.finish_request()
            self.request_policy.prepare_request(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _RobotsRedirectHandler(_SafeRedirectHandler):
    """Apply one bounded body budget across a robots redirect chain."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Check that the robots.txt budget permits another request.

        Args:
            req: Request that produced the redirect.
            fp: Stream containing the redirect body.
            code: HTTP redirect status.
            msg: Reason phrase sent by the server.
            headers: Headers including any declared length.
            newurl: Proposed redirect destination.

        Returns:
            urllib.request.Request | None: The follow-up request, or None if urllib declines the
                redirect.

        Raises:
            RemoteFetchError: If the redirect is unsafe or leaves no bytes for robots.txt.
        """
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if self.accounting.bytes_received >= ROBOTS_MAX_BYTES:
            raise RemoteFetchError(
                "Robots policy exhausted its response-body budget during redirect.",
                bytes_received=self.accounting.bytes_received,
                reached_limit="aggregate",
            )
        return redirected


class _SharedHTTPSHandler(urllib.request.HTTPSHandler):
    """Send HTTPS requests through one default handler, created at the first HTTPS request.

    Since Python 3.12 an HTTPSHandler loads the system certificates when it is created, and
    every opener creates one, even to fetch a plain HTTP page.
    """

    _default: urllib.request.HTTPSHandler | None = None

    def __init__(self) -> None:
        """Defer loading certificates until the first HTTPS request."""
        urllib.request.AbstractHTTPHandler.__init__(self)

    def https_open(self, req: urllib.request.Request) -> HTTPResponse:
        """Open a request with the shared HTTPS handler.

        Args:
            req: Request prepared by urllib.

        Returns:
            HTTPResponse: An open response for the caller to read and close.
        """
        if _SharedHTTPSHandler._default is None:
            _SharedHTTPSHandler._default = urllib.request.HTTPSHandler()
        return _SharedHTTPSHandler._default.https_open(req)


def _fetch_page(
    url: str,
    *,
    max_page_size_mib: int,
    max_body_bytes: int | None,
    content_path: Path,
    request_policy: TraversalRequestPolicy | None,
) -> RemotePage:
    """Fetch one HTML document without following links from its content.

    Args:
        url: Page URL to request.
        max_page_size_mib: Maximum response size in mebibytes.
        max_body_bytes: Remaining byte budget across redirects, or None for a per-response limit
            only.
        content_path: Location for the retrieved HTML.
        request_policy: Origin, robots and delay rules for child requests, if applicable.

    Returns:
        RemotePage: The final HTML response, its location and total bytes across redirects.

    Raises:
        RemoteFetchError: If the request fails or the response violates a fetch rule.
    """
    page_max_bytes = max_page_size_mib * BYTES_PER_MIB
    accounting = ResponseAccounting(page_max_bytes, max_body_bytes)

    try:
        if request_policy is not None:
            request_policy.prepare_request(url)
        opener = urllib.request.build_opener(
            _SafeRedirectHandler(
                accounting, request_policy=request_policy, content_path=content_path
            ),
            _SharedHTTPSHandler(),
        )
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            opened = opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS)
        finally:
            if request_policy is not None:
                request_policy.finish_request()
        with opened as response:
            check_final_response(getattr(response, "status", response.getcode()), response.headers)

            with content_path.open("wb") as output:
                content = accounting.read(
                    response,
                    response.headers,
                    output,
                )

            check_has_content(len(content))

            return RemotePage(
                content_path=content_path,
                source_url=response.geturl(),
                encoding=response.headers.get_content_charset(),
                body_bytes=accounting.bytes_received,
                content=content,
            )
    except RemoteFetchError as error:
        error.bytes_received = max(error.bytes_received, accounting.bytes_received)
        raise
    except urllib.error.HTTPError as error:
        with error:
            accounting.read(error, error.headers)
        raise RemoteFetchError(
            f"Final response returned HTTP {error.code}.",
            bytes_received=accounting.bytes_received,
        ) from error
    except Exception as error:
        raise unavailable_response(error, bytes_received=accounting.bytes_received) from error


def _request_delay(policy: urllib.robotparser.RobotFileParser) -> float:
    """Combine the publisher's crawl delay and request rate.

    Args:
        policy: Parsed robots.txt for this traversal.

    Returns:
        float: Seconds to wait between requests, with a minimum of one second.
    """
    crawl_delay = policy.crawl_delay(USER_AGENT) or policy.crawl_delay("*") or 0
    request_rate = policy.request_rate(USER_AGENT) or policy.request_rate("*")
    rate_delay = 0.0
    if request_rate is not None and request_rate.requests > 0:
        rate_delay = request_rate.seconds / request_rate.requests
    return max(1.0, float(crawl_delay), rate_delay)


def unavailable_response(reason: object, *, bytes_received: int = 0) -> RemoteFetchError:
    """Describe a malformed or unavailable response.

    Args:
        reason: Cause of the failed read.
        bytes_received: Body bytes already consumed.

    Returns:
        RemoteFetchError: A fetch failure carrying the cause and byte count.
    """
    return RemoteFetchError(
        f"Malformed or unavailable response: {reason}", bytes_received=bytes_received
    )


def check_final_response(status: int, headers: HTTPMessage | Message[str, str]) -> None:
    """Validate the status and media type of the final response.

    Args:
        status: HTTP status code.
        headers: Response headers containing the media type.

    Raises:
        RemoteFetchError: If the request failed or the response is neither HTML nor XHTML.
    """
    if not 200 <= status < 300:
        raise RemoteFetchError(f"Final response returned HTTP {status}.")
    content_type = headers.get_content_type().lower()
    if content_type not in ALLOWED_MEDIA_TYPES:
        raise RemoteFetchError(
            f"Final response must be text/html or application/xhtml+xml (got {content_type})."
        )


def check_has_content(size: int) -> None:
    """Check that the final HTML response contains data.

    Args:
        size: Number of bytes in the body.

    Raises:
        RemoteFetchError: If the body is empty.
    """
    if size == 0:
        raise RemoteFetchError("Final HTML response body is empty.")


def check_no_downgrade(old_url: str, new_url: str) -> None:
    """Check that a redirect preserves HTTPS.

    Args:
        old_url: URL that produced the redirect.
        new_url: Proposed destination.

    Raises:
        RemoteFetchError: If an HTTPS page redirects to HTTP.
    """
    old_scheme = urllib.parse.urlsplit(old_url).scheme.lower()
    new_scheme = urllib.parse.urlsplit(new_url).scheme.lower()
    if old_scheme == "https" and new_scheme == "http":
        raise RemoteFetchError("Refusing HTTPS-to-HTTP redirect downgrade.")


def check_not_intermediate_page(requested_url: str, page: RemotePage) -> None:
    """Detect redirects to sign-in, consent and browser checks.

    These pages often carry a return URL or path in a query parameter.

    Args:
        requested_url: Original destination before redirects.
        page: Final response received after redirects.

    Raises:
        RemoteFetchError: If a query parameter points back to the requested page.
    """
    # This heuristic can miss sign-ins or reject real pages that name the requested URL.
    requested = urllib.parse.urldefrag(requested_url).url
    if requested == urllib.parse.urldefrag(page.source_url).url:
        return
    parts = urllib.parse.urlsplit(requested)
    path_with_query = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
    for parameter in urllib.parse.urlsplit(page.source_url).query.split("&"):
        if urllib.parse.unquote(parameter.partition("=")[2]) in (requested, path_with_query):
            raise RemoteFetchError(
                f"Redirected from {requested_url} to {page.source_url}, "
                "an intermediate page such as a sign-in or a browser check.",
                bytes_received=page.body_bytes,
            )


def fetch_remote(
    url: str,
    mode: RemoteMode = "page",
    *,
    max_page_size_mib: int = DEFAULT_MAX_PAGE_SIZE_MIB,
    max_body_bytes: int | None = None,
    content_path: Path | None = None,
    request_policy: TraversalRequestPolicy | None = None,
) -> RemotePage:
    """Fetch a single page for a remote build.

    Args:
        url: HTTP or HTTPS page to fetch.
        mode: Remote build mode that requested this page.
        max_page_size_mib: Maximum response size in mebibytes.
        max_body_bytes: Remaining byte budget across redirects, or None for a per-response limit
            only.
        content_path: Output file, or None to create a temporary workspace.
        request_policy: Origin, robots and delay rules for child requests, if applicable.

    Returns:
        RemotePage: The saved HTML and final response metadata.

    Raises:
        ValueError: If the requested mode is unsupported.
        RemoteFetchError: If retrieval fails or violates the supplied policy or limits.
    """
    owns_workspace = content_path is None
    if content_path is None:
        content_path = Path(tempfile.mkdtemp(prefix="site2md_page_")) / "page.html"
    try:
        if mode in {"page", "follow", "site"}:
            return _fetch_page(
                url,
                max_page_size_mib=max_page_size_mib,
                max_body_bytes=max_body_bytes,
                content_path=content_path,
                request_policy=request_policy,
            )
        raise ValueError(f"Unsupported remote mode: {mode}")
    except BaseException:
        if owns_workspace:
            shutil.rmtree(content_path.parent, ignore_errors=True)
        raise


def fetch_robots_policy(
    entry_url: str,
) -> tuple[urllib.robotparser.RobotFileParser | None, str | None]:
    """Fetch one robots policy within a shared redirect-chain body budget.

    Args:
        entry_url: Entry URL whose origin supplies robots.txt.

    Returns:
        tuple[urllib.robotparser.RobotFileParser | None, str | None]: The policy and no warning,
            or None and the reason traversal must stop.
    """
    parsed = urllib.parse.urlsplit(entry_url)
    robots_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "/robots.txt", "", ""))
    accounting = ResponseAccounting(ROBOTS_MAX_BYTES, ROBOTS_MAX_BYTES)
    opener = urllib.request.build_opener(_RobotsRedirectHandler(accounting), _SharedHTTPSHandler())
    request = urllib.request.Request(robots_url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = accounting.read(response, response.headers)
    except RemoteFetchError as error:
        if error.reached_limit is not None:
            return None, ("Robots policy exceeded the 512 KiB limit; child traversal stopped.")
        return None, f"Robots policy was unavailable ({error}); child traversal stopped."
    except urllib.error.HTTPError as error:
        with error:
            if 400 <= error.code < 500:
                body = b""
            else:
                return None, (
                    f"Robots policy was unavailable (HTTP {error.code}); child traversal stopped."
                )
    except Exception as error:
        return None, (f"Robots policy was unavailable ({error}); child traversal stopped.")

    policy = urllib.robotparser.RobotFileParser(robots_url)
    policy.parse(body.decode("utf-8", errors="replace").splitlines())
    return policy, None


def url_origin(url: str) -> tuple[str, str, int]:
    """Identify the origin used to check a traversal target.

    Args:
        url: Absolute URL to inspect.

    Returns:
        tuple[str, str, int]: Lowercase scheme, lowercase hostname and effective port.

    Raises:
        RemoteFetchError: If the URL lacks an HTTP(S) scheme or hostname.
        ValueError: If the address or port is malformed.
    """
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or parsed.hostname is None:
        raise RemoteFetchError(f"Redirect target is not an HTTP(S) URL: {url}.")
    default_port = 443 if scheme == "https" else 80
    return scheme, parsed.hostname.lower(), parsed.port or default_port


def normalize_url(url: str) -> str:
    """Normalize a web URL for fetching and duplicate detection.

    Args:
        url: Absolute HTTP or HTTPS URL.

    Returns:
        str: An absolute URL without credentials, a fragment or the default port.

    Raises:
        ValueError: If the URL is malformed, contains credentials or uses a non-web scheme.
    """
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError("URL is not HTTP(S)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("authenticated URLs are not supported")
    port = parsed.port
    host = parsed.hostname.lower()
    display_host = f"[{host}]" if ":" in host else host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        display_host = f"{display_host}:{port}"
    return urllib.parse.urlunsplit((scheme, display_host, parsed.path or "/", parsed.query, ""))
