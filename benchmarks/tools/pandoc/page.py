"""Read country records from Pandoc's conversion of the local page."""

from __future__ import annotations

import json
import re
import subprocess
import sys  # 127.0.0.1-only

PATTERN = (
    r'###  (?P<name>.+)\n\n<div class="country-info">\n\n'
    r'\*\*Capital:\*\* <span class="country-capital">(?P<capital>.+)</span>\\\n'
    r'\*\*Population:\*\* <span class="country-population">(?P<population>\d+)</span>\\\n'
    r'\*\*Area \(km<sup>2</sup>\):\*\* <span class="country-area">(?P<area_km2>\S+)</span>\\'
)

if __name__ == "__main__":
    command = ["pandoc", "-f", "html", "-t", "gfm", sys.argv[1]]
    text = subprocess.check_output(command, encoding="utf-8")
    records = [match.groupdict() for match in re.finditer(PATTERN, text)]
    for record in records:
        record["name"] = record["name"].replace("\\", "")
        record["capital"] = None if record["capital"] == "None" else record["capital"]
        record.update(population=int(record["population"]), area_km2=float(record["area_km2"]))
    print(json.dumps(records))
