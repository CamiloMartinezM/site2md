"""Extract caller-defined values from a single HTML page before conversion."""

from __future__ import annotations

import gzip
import http.client
import io
import math
import re
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from functools import cached_property
from urllib.parse import quote, urljoin, urlsplit

import soupsieve
from bs4 import BeautifulSoup, ParserRejectedMarkup, Tag

from site2md._types import HtmlResult
from site2md.downloader import (
    BYTES_PER_MIB,
    DEFAULT_MAX_PAGE_SIZE_MIB,
    REQUEST_TIMEOUT_SECONDS,
    USER_AGENT,
    RemoteFetchError,
    ResponseAccounting,
    check_final_response,
    check_has_content,
    normalize_url,
)

__all__ = ["HtmlPage", "RemoteFetchError", "extract_html"]


@dataclass(frozen=True)
class HtmlPage:
    """Keep the original document tree and its source URL together."""

    url: str
    soup: BeautifulSoup

    @cached_property
    def base_url(self) -> str:
        """Resolve the first HTML base against the source URL.

        Returns:
            str: The base for relative references, defaulting to the source URL.
        """
        base = self.soup.select_one("base[href]")
        href = base.get("href") if base else None
        return urljoin(self.url, href) if isinstance(href, str) else self.url

    def resolve_url(self, reference: str | Sequence[str] | None) -> str | None:
        """Resolve a single web reference without following it.

        Args:
            reference: An attribute value from the page, such as a link's href.

        Returns:
            str | None: An absolute HTTP(S) URL without the fragment, or None
                for missing, malformed, credentialed or non-web references.
        """
        if not isinstance(reference, str):
            return None
        reference = reference.strip()
        if not reference or reference.startswith("#"):
            return None
        try:
            if reference.startswith("//") and not urlsplit(reference).netloc:
                return None
            return normalize_url(urljoin(self.base_url, reference))
        except ValueError:
            return None

    def links(
        self, selector: str = "a[href]", *, within: Tag | None = None
    ) -> Iterator[tuple[Tag, str | None]]:
        """Pair each selected element with its resolved href in document order.

        Args:
            selector: CSS selector for the elements to inspect.
            within: Search only this element's descendants. Defaults to the whole page.

        Returns:
            Iterator[tuple[Tag, str | None]]: Original elements and their destinations,
                keeping duplicates and using None for missing or unusable hrefs.

        Raises:
            soupsieve.SelectorSyntaxError: If the selector is invalid.
        """
        root = self.soup if within is None else within
        for element in soupsieve.iselect(selector, root):
            yield element, self.resolve_url(element.get("href"))

    def first_url(
        self,
        selector: str = "a[href]",
        *,
        within: Tag | None = None,
        matching: re.Pattern[str] | None = None,
    ) -> str | None:
        """Find the first usable destination without following any links.

        Args:
            selector: CSS selector for the elements to inspect.
            within: Search only this element's descendants. Defaults to the whole page.
            matching: Optional pattern that must match the entire resolved URL.

        Returns:
            str | None: The first matching URL in document order, or None if absent.

        Raises:
            soupsieve.SelectorSyntaxError: If the selector is invalid.
        """
        for _, url in self.links(selector, within=within):
            if url is not None and (matching is None or matching.fullmatch(url)):
                return url
        return None

    def text(self, selector: str, *, within: Tag | None = None) -> str | None:
        """Read the first matching element's text and collapse runs of whitespace.

        Args:
            selector: CSS selector for the element to read.
            within: Search only this element's descendants. Defaults to the whole page.

        Returns:
            str | None: Normalized text, an empty string for a blank element, or
                None if the element is missing.

        Raises:
            soupsieve.SelectorSyntaxError: If the selector is invalid.
        """
        root = self.soup if within is None else within
        element = root.select_one(selector)
        return " ".join(element.get_text().split()) if element is not None else None


def _read_html(response: http.client.HTTPResponse, max_bytes: int) -> str:
    """Check the response before reading it and bound both compressed and expanded HTML.

    Args:
        response: Open response to validate and decode.
        max_bytes: Maximum size of either the wire or decompressed response body.

    Returns:
        str: The decoded HTML, using UTF-8 when the server omits the charset.

    Raises:
        RemoteFetchError: If the page is incomplete, oversized or uses an unsupported encoding.
    """
    if response.status != 200:
        raise RemoteFetchError(f"HTTP {response.status}")
    check_final_response(response.status, response.headers)
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"identity", "gzip"}:
        raise RemoteFetchError("Unsupported HTML content encoding.")
    content = ResponseAccounting(max_bytes, None).read(response, response.headers)
    if response.length:
        raise RemoteFetchError("Incomplete HTML response.")
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as stream:
            content = stream.read(max_bytes + 1)
        ResponseAccounting(max_bytes, None).check_whole_response(len(content))
    check_has_content(len(content))
    charset = response.headers.get_content_charset() or "utf-8"
    try:
        return content.decode(charset, errors="replace")
    except (LookupError, ValueError) as error:
        raise RemoteFetchError("Invalid HTML character encoding.") from error


def extract_html(
    url: str,
    extractor: Callable[[HtmlPage], HtmlResult],
    *,
    max_bytes: int = DEFAULT_MAX_PAGE_SIZE_MIB * BYTES_PER_MIB,
    timeout: tuple[float, float] = (REQUEST_TIMEOUT_SECONDS, REQUEST_TIMEOUT_SECONDS),
) -> HtmlResult:
    """Fetch one page into memory and call the extractor on its unmodified HTML tree.

    Args:
        url: Absolute HTTP(S) URL. Redirects and links are never followed.
        extractor: A trusted callable. Its exceptions propagate to the caller.
        max_bytes: Maximum size of the response and of the decoded HTML in bytes.
        timeout: Connect and read timeouts in seconds.

    Returns:
        HtmlResult: The value returned by the extractor.

    Raises:
        ValueError: If the URL or limits are invalid.
        RemoteFetchError: If the request fails or the response is not a complete HTML page.
    """
    url = normalize_url(url)
    connect_timeout, read_timeout = timeout
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("The page size limit must be a positive number of bytes.")
    if any(t <= 0 or not math.isfinite(t) for t in timeout):
        raise ValueError("The timeouts must be positive and finite.")
    parsed = urlsplit(url)
    # A direct connection lets us reject a redirect before reading even its first body byte.
    client = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    target = quote(
        parsed.path + ("?" + parsed.query if parsed.query else ""), safe="/?%:@!$&'()*+,;="
    )
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    try:
        with closing(client(parsed.netloc, timeout=connect_timeout)) as connection:
            connection.request("GET", target, headers=headers)
            if connection.sock is not None:
                connection.sock.settimeout(read_timeout)
            with connection.getresponse() as response:
                html = _read_html(response, max_bytes)
    except (OSError, http.client.HTTPException, EOFError, zlib.error, UnicodeError) as error:
        raise RemoteFetchError(f"Could not load HTML ({type(error).__name__}).") from error
    try:
        soup = BeautifulSoup(html, "html.parser")
    except (ValueError, ParserRejectedMarkup) as error:
        raise RemoteFetchError("Could not parse HTML.") from error
    return extractor(HtmlPage(url, soup))
