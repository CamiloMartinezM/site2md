"""Read country records from MarkItDown's conversion of the local page."""

from __future__ import annotations

import json
import re
import sys  # 127.0.0.1-only

from markitdown import MarkItDown

PATTERN = (
    r"### (?P<name>.+)\n\n"
    r"\*\*Capital:\*\* (?P<capital>.+)\n"
    r"\*\*Population:\*\* (?P<population>\d+)\n"
    r"\*\*Area \(km2\):\*\* (?P<area_km2>\S+)"
)

if __name__ == "__main__":
    text = MarkItDown().convert(sys.argv[1]).markdown
    records = [match.groupdict() for match in re.finditer(PATTERN, text)]
    for record in records:
        record["capital"] = None if record["capital"] == "None" else record["capital"]
        record.update(population=int(record["population"]), area_km2=float(record["area_km2"]))
    print(json.dumps(records))
