# Keep HTML extraction separate from Markdown plug-ins

Some sites put identifiers and destinations only in HTML attributes, so two pages with different destinations can produce identical Markdown. The Python API gives a caller-supplied HTML extractor the original page structure and resolves links without following them. The [Markdown plug-in contract](0002-use-converted-markdown-as-the-extractor-plugin-seam.md) stays reproducible from saved Markdown, including its record validation and source spans.
