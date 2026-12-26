from __future__ import annotations

import re

from site2md.extractors.v1 import (
    ConvertedDocument,
    Extraction,
    JsonValue,
    RecordCandidate,
)

FIELDS = re.compile(r"Capital: (.*)\nPopulation: (.*)\nArea \(km2\): (.*)")


class Countries:
    def extract(self, document: ConvertedDocument) -> Extraction:
        records: list[RecordCandidate] = []
        for section in document.sections:
            name: str | None = None
            for node in section.nodes:
                text = document.plain_text(node)
                if node.kind == "heading":
                    name = text
                elif name is not None and (fields := FIELDS.fullmatch(text)):
                    capital, population, area = fields.groups()
                    value: dict[str, JsonValue] = {
                        "name": name,
                        "capital": None if capital == "None" else capital,
                        "population": int(population),
                        "area_km2": float(area),
                    }
                    records.append(RecordCandidate(value, (node.span,)))
                    name = None
        return Extraction(tuple(records))
