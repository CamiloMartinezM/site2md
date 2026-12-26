"""Read a single local benchmark page with Scrapling."""

from __future__ import annotations

import json
import sys  # 127.0.0.1-only

from scrapling.fetchers import Fetcher

if __name__ == "__main__":
    records = [
        {
            "name": country.css(".country-name")[0].get_all_text(strip=True),
            "capital": country.css(".country-capital::text").re_first(r"^(?!None$).+"),
            "population": int(country.css(".country-population::text")[0].get()),
            "area_km2": float(country.css(".country-area::text")[0].get()),
        }
        for country in Fetcher.get(sys.argv[1]).css(".country")
    ]
    print(json.dumps(records))
