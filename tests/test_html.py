"""Exercise the Python HTML extraction API against local pages."""

from __future__ import annotations

import gzip
import re
import unittest
from http.server import BaseHTTPRequestHandler

from site2md.html import HtmlPage, RemoteFetchError, extract_html
from tests.cli_test_support import RecordingServer, Route

HTML = {"Content-Type": "text/html; charset=utf-8"}


class HtmlExtractionTests(unittest.TestCase):
    """Check page structure, link resolution and the single-request boundary."""

    def test_extract_from_original_page_in_order(self) -> None:
        body = """<head><title>Café</title><base href="/catalog/"></head>
        <body><nav>
          <a data-key="1" href="red?size=s#price">Red</a>
          <a data-key="2">Blue</a>
          <a data-key="3" href="/green">Green</a>
        </nav></body>""".encode()

        def choices(page: HtmlPage) -> list[tuple[str, str | None]]:
            """Verify the decoded title and pair navigation choices with their targets.

            Returns:
                list[tuple[str, str | None]]: Each data key and its resolved URL, or None
                    for a missing destination.
            """
            self.assertEqual(page.text("title"), "Café")
            return [(str(link["data-key"]), url) for link, url in page.links("nav a[data-key]")]

        with RecordingServer({"/browse": (200, HTML, body)}) as server:
            result = extract_html(f"{server.origin}/browse", choices, max_bytes=len(body))
            self.assertEqual(
                result,
                [
                    ("1", f"{server.origin}/catalog/red?size=s"),
                    ("2", None),
                    ("3", f"{server.origin}/green"),
                ],
            )
            self.assertEqual(server.requests, ["/browse"])
            self.assertEqual(server.user_agents, ["site2md/0.7.0"])

    def test_links_keep_unusable_and_repeated_destinations_within_one_section(self) -> None:
        """Keep each original element even when two resolve to the same URL."""
        body = b"""<base href="/catalog/"><base href="/ignored/">
        <a href="/outside">Outside</a>
        <section>
          <a href="#top">Top</a><a href="mailto:a@example.com">Contact</a>
          <a href="red#one">One</a><a href="/catalog/red#two">Two</a>
        </section>"""
        with RecordingServer({"/": (200, HTML, body)}) as server:
            page = extract_html(server.origin, lambda page: page)
            links = page.links(within=page.soup.select_one("section"))
            self.assertEqual(
                [(tag.get_text(), url) for tag, url in links],
                [
                    ("Top", None),
                    ("Contact", None),
                    ("One", f"{server.origin}/catalog/red"),
                    ("Two", f"{server.origin}/catalog/red"),
                ],
            )
            self.assertEqual(server.requests, ["/"])

    def test_first_url_filters_the_resolved_url_in_document_order(self) -> None:
        """Skip unusable links and match the entire destination within the requested element."""
        body = b"""<base href="/docs/"><a href="outside.pdf">Outside</a>
        <article>
          <a href="http://[">Bad</a><a href="index.pdf.txt">Index</a>
          <a href="guide.pdf#intro">Guide</a><a href="more.pdf">More</a>
        </article><a rel="next" href="?page=2">Next</a>"""
        with RecordingServer({"/": (200, HTML, body)}) as server:
            page = extract_html(server.origin, lambda page: page)
            article = page.soup.select_one("article")
            pdf = re.compile(rf"{re.escape(server.origin)}/docs/\w+\.pdf")
            self.assertEqual(page.first_url(within=article), f"{server.origin}/docs/index.pdf.txt")
            self.assertEqual(
                page.first_url(within=article, matching=pdf), f"{server.origin}/docs/guide.pdf"
            )
            self.assertEqual(page.first_url("a[rel=next]"), f"{server.origin}/docs/?page=2")
            self.assertIsNone(page.first_url("a[rel=next]", within=article))
            self.assertIsNone(page.first_url("a[rel=next]", matching=pdf))
            self.assertEqual(server.requests, ["/"])

    def test_text_normalizes_existing_whitespace_without_splitting_words(self) -> None:
        """Distinguish a missing element from an empty one and preserve inline text."""
        body = """<h2>Outside</h2><article>
          <h2>  Ca<em>fé</em> &amp;\n  茶&nbsp; </h2><h2>Later</h2><p>  </p>
        </article>""".encode()
        with RecordingServer({"/": (200, HTML, body)}) as server:
            page = extract_html(server.origin, lambda page: page)
            self.assertEqual(page.text("h2", within=page.soup.select_one("article")), "Café & 茶")
            self.assertEqual(page.text("p"), "")
            self.assertIsNone(page.text("h1"))

    def test_resolve_only_web_links_without_credentials(self) -> None:
        with RecordingServer({"/a/b": (200, HTML, b"<p>ok</p>")}) as server:
            page = extract_html(f"{server.origin}/a/b", lambda page: page)
            self.assertEqual(page.resolve_url("c"), f"{server.origin}/a/c")
            self.assertEqual(page.resolve_url("//EXAMPLE.org:80/page"), "http://example.org/page")
            for value in ("", " #here", "//", "mailto:a@b", "https://a:b@example.org", "http://["):
                with self.subTest(value=value):
                    self.assertIsNone(page.resolve_url(value))

    def test_request_preserves_escapes_and_query_but_omits_fragment(self) -> None:
        path = "/caf%C3%A9%2Fmenu?dish=mac%20and%20cheese&n=2"
        with RecordingServer({path: (200, HTML, b"<p>menu</p>")}) as server:
            url = f"{server.origin}/café%2Fmenu?dish=mac and cheese&n=2#top"
            self.assertEqual(extract_html(url, lambda page: page.soup.get_text()), "menu")
            self.assertEqual(server.requests, [path])

    def test_malformed_content_fails_before_the_callback(self) -> None:
        routes: dict[str, Route] = {
            "/charset": (200, {"Content-Type": 'text/html; charset="utf-8\x00bad"'}, b"bad"),
            "/gzip": (200, {**HTML, "Content-Encoding": "gzip"}, b"bad"),
            "/encoding": (200, {**HTML, "Content-Encoding": "unknown"}, b"bad"),
            "/truncated": _truncated,
        }
        with RecordingServer(routes) as server:
            for path in routes:
                with self.subTest(path=path), self.assertRaises(RemoteFetchError):
                    extract_html(server.origin + path, lambda _: self.fail("unexpected page"))

    def test_reject_redirect_errors_and_non_html_before_extraction(self) -> None:
        routes = {
            "/move": (302, {**HTML, "Location": "/other"}, b"redirect"),
            "/partial": (206, HTML, b"partial"),
            "/missing": (404, HTML, b"missing"),
            "/empty": (200, HTML, b""),
            "/binary": (200, {"Content-Type": "application/zip"}, b"P"),
        }
        with RecordingServer(routes) as server:
            for path in routes:
                with self.subTest(path=path), self.assertRaises(RemoteFetchError) as caught:
                    extract_html(
                        server.origin + path, lambda _: self.fail("unexpected page"), max_bytes=1
                    )
                self.assertIsNone(caught.exception.reached_limit)
            self.assertEqual(server.requests, list(routes))

    def test_limit_applies_to_declared_streamed_and_decompressed_bytes(self) -> None:
        compressed = gzip.compress(b"x" * 2048)
        with RecordingServer(
            {
                "/declared": (200, HTML, b"x" * 11),
                "/streamed": _stream,
                "/gzip": (200, {**HTML, "Content-Encoding": "gzip"}, compressed),
            }
        ) as server:
            for path, limit in (("/declared", 10), ("/streamed", 10), ("/gzip", 1024)):
                with self.subTest(path=path), self.assertRaises(RemoteFetchError) as caught:
                    extract_html(server.origin + path, lambda page: page, max_bytes=limit)
                self.assertEqual(caught.exception.reached_limit, "page")
            size = extract_html(server.origin + "/gzip", lambda page: len(page.soup.get_text()))
            self.assertEqual(size, 2048)

    def test_validate_inputs_before_making_a_request(self) -> None:
        with RecordingServer({}) as server:
            for url in ("file:///tmp/file", "ftp://example.org/", "http://user@localhost/"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    extract_html(url, lambda page: page)
            with self.assertRaises(ValueError):
                extract_html(server.origin, lambda page: page, max_bytes=0)
            with self.assertRaises(ValueError):
                extract_html(server.origin, lambda page: page, timeout=(5, -1))
            self.assertEqual(server.requests, [])

    def test_preserve_the_callers_exception(self) -> None:
        def reject(page: HtmlPage) -> None:
            """Signal a problem specific to this source."""
            raise ValueError("unrecognized catalog")

        with (
            RecordingServer({"/": (200, HTML, b"maintenance")}) as server,
            self.assertRaisesRegex(ValueError, "unrecognized catalog"),
        ):
            extract_html(server.origin, reject)


def _stream(handler: BaseHTTPRequestHandler) -> None:
    """Send HTML without declaring its length."""
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html")
    handler.end_headers()
    handler.wfile.write(b"<p>too much content</p>")


def _truncated(handler: BaseHTTPRequestHandler) -> None:
    """Close the connection before the complete document arrives."""
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html")
    handler.send_header("Content-Length", "100")
    handler.end_headers()
    handler.wfile.write(b"<p>part")
