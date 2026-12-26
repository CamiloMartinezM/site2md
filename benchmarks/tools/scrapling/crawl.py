"""Crawl the local benchmark site with Scrapling."""

from __future__ import annotations

import sys  # 127.0.0.1-only
from collections.abc import AsyncGenerator

from scrapling.spiders import LinkExtractor, Request, Response, Spider


class Countries(Spider):
    """Collect country records while visiting each local page at most once."""

    name = "countries"

    def __init__(self, url: str) -> None:
        """Start a new crawl with the entry page already queued.

        Args:
            url: Entry page on the local benchmark server.
        """
        self.start_urls = [url]
        self.seen = {url}
        super().__init__()

    async def parse(
        self, response: Response
    ) -> AsyncGenerator[dict[str, str | int | float | None] | Request, None]:
        """Read a page and queue its unseen links within the crawl limits.

        Args:
            response: The page returned by the local benchmark server.

        Returns:
            AsyncGenerator[dict[str, str | int | float | None] | Request, None]: Country records
                and follow-up requests.
        """
        for country in response.css(".country"):
            yield {
                "name": country.css(".country-name")[0].get_all_text(strip=True),
                "capital": country.css(".country-capital::text").re_first(r"^(?!None$).+"),
                "population": int(country.css(".country-population::text")[0].get()),
                "area_km2": float(country.css(".country-area::text")[0].get()),
            }
        depth = response.meta.get("depth", 0)
        for url in LinkExtractor(allow_domains="127.0.0.1").extract(response):
            if depth < 2 and url not in self.seen and len(self.seen) < 20:
                self.seen.add(url)
                yield response.follow(url, meta={"depth": depth + 1})


if __name__ == "__main__":
    Countries(sys.argv[1]).start().items.to_json("output.json")
