# site2md 0.8.0

Version 0.8.0 adds a typed Python API for extracting values from HTML before conversion. It also makes local builds safer when replacing an existing file.

## Extract from HTML in Python

A product ID in a `data-id` attribute can disappear during Markdown conversion. With `extract_html`, a function you supply can read that ID and its link from the same element.

```python
from site2md.html import HtmlPage, extract_html


def products(page: HtmlPage) -> list[tuple[str, str | None]]:
    """Pair each product ID with its destination in document order."""
    return [(str(link["data-id"]), url) for link, url in page.links("a[data-id]")]


items = extract_html("https://example.com/catalog", products)
```

- `page.soup` exposes the Beautiful Soup tree. `text()` reads the first match and collapses whitespace. An empty element gives `""` and a missing element gives `None`.
- `links()` keeps duplicates and yields `None` for a missing or unusable destination. `first_url()` finds the first usable link and accepts an optional regular expression. Pass `within` to search a single section.
- `resolve_url()` resolves a reference against the page's first HTML base or its source URL. It drops fragments and rejects fragment-only references. A link can lead to another host. Check the destination before requesting it.

Each call fetches one HTTP or HTTPS page into memory. It accepts a nonempty HTTP 200 response containing HTML or XHTML, rejects redirects and runs no JavaScript. The default connection and read timeouts are 30 seconds each. The 25 MiB limit applies to both the transferred body and the expanded HTML.

An invalid URL or limit raises `ValueError`. A failed fetch raises `site2md.html.RemoteFetchError`. Exceptions from your function pass through unchanged.

See the [Python examples](../README.md#extract-from-html-in-python) and [ADR 0007](adr/0007-extract-from-html-before-conversion.md). Existing Markdown Extractors still read the converted document and use the same provider interface.

## Changes for existing users

- Local builds stage the complete Markdown file in the destination directory before replacing the output. Other hard links retain the old contents. Replacing a symbolic link replaces the link itself. The new file inherits the temporary file's permissions, typically `0600` on Unix.
- `build` and `extract` reject directories as output files before reading inputs or fetching pages. Long paths in build messages stay on one line when copied from the terminal.
- Failed page and robots requests release their HTTP responses. The User-Agent is `site2md/0.8.0`, also used as the suffix on browser requests.
- Rebuilding a standalone ZIP or tar archive preserves the previous archive if the build fails.

Python 3.10 or later is still required for the package. Runtime dependencies are unchanged. The new [development setup](../README.md#development-install) covers the benchmark tools and executable build as well as the package and tests.
