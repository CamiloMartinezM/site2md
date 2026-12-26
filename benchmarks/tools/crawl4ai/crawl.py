"""Crawl the benchmark site with Crawl4AI's HTTP strategy."""

from __future__ import annotations

import asyncio
import json
import sys  # 127.0.0.1-only

from crawl4ai import (
    AsyncWebCrawler,
    BFSDeepCrawlStrategy,
    CrawlerRunConfig,
    FilterChain,
    JsonCssExtractionStrategy,
    URLPatternFilter,
)
from crawl4ai.async_crawler_strategy import AsyncHTTPCrawlerStrategy

SCHEMA = {
    "baseSelector": ".country",
    "fields": [
        {"name": "name", "selector": ".country-name", "type": "text"},
        {"name": "capital", "selector": ".country-capital", "type": "text"},
        {"name": "population", "selector": ".country-population", "type": "text"},
        {"name": "area_km2", "selector": ".country-area", "type": "text"},
    ],
}


async def main() -> None:
    """Print country records from up to twenty local pages as JSON."""
    config = CrawlerRunConfig(
        extraction_strategy=JsonCssExtractionStrategy(SCHEMA),
        deep_crawl_strategy=BFSDeepCrawlStrategy(
            max_depth=2,
            max_pages=20,
            filter_chain=FilterChain([URLPatternFilter(sys.argv[1], reverse=True)]),
        ),
    )
    async with AsyncWebCrawler(crawler_strategy=AsyncHTTPCrawlerStrategy()) as crawler:
        pages = await crawler.arun(sys.argv[1], config=config)
    records = [record for page in pages for record in json.loads(page.extracted_content)]
    for record in records:
        if record["capital"] == "None":
            record["capital"] = None
        record["population"] = int(record["population"])
        record["area_km2"] = float(record["area_km2"])
    print(json.dumps(records))


if __name__ == "__main__":
    asyncio.run(main())
