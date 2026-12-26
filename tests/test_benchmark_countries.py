"""Check that the benchmark Extractor pairs fields with their own heading."""

from __future__ import annotations

import unittest

from benchmarks.tools.site2md.extractor.benchmark_countries import Countries
from site2md.extractors.v1 import ConvertedDocument, Node, SourceSection, SourceSpan


class BenchmarkCountriesTests(unittest.TestCase):
    """Exercise the standalone provider using its public document interface."""

    def test_only_fields_with_a_heading_in_the_same_section_become_records(self) -> None:
        text = "Capital: None\nPopulation: 20\nArea (km2): 5.5"
        orphan = Node("paragraph", text, {}, (), SourceSpan(0, 0, len(text), 1, 3))
        heading = Node("heading", "Example", {}, (), SourceSpan(1, 0, 11, 1, 1))
        fields = Node("paragraph", text, {}, (), SourceSpan(1, 13, 13 + len(text), 3, 5))
        other = Node("paragraph", text, {}, (), SourceSpan(2, 0, len(text), 1, 3))
        document = ConvertedDocument(
            (
                SourceSection(None, (orphan,)),
                SourceSection(None, (heading, fields)),
                SourceSection(None, (other,)),
            )
        )

        records = Countries().extract(document).records

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].provenance, (fields.span,))
        self.assertEqual(
            records[0].value,
            {"name": "Example", "capital": None, "population": 20, "area_km2": 5.5},
        )
