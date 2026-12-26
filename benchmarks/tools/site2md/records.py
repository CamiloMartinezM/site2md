"""Print only the record values from a site2md benchmark result."""

from __future__ import annotations

import json
from pathlib import Path

if __name__ == "__main__":
    result = json.loads(Path("result.json").read_text(encoding="utf-8"))
    print(json.dumps([record["value"] for record in result["records"]]))
