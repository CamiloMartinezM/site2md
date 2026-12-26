"""Recognize TeX formulas consistently during conversion and extraction."""

from __future__ import annotations

import re

# Stop at the next unescaped delimiter so unmatched openers cannot cause quadratic searches.
FORMULA = re.compile(
    r"""
    (?<!\\)
    (?:
        \$\$.+?\$\$
      | \\\([^\\]*(?:\\(?![()])[^\\]*)*\\\)
      | \\\[[^\\]*(?:\\(?![\[\]])[^\\]*)*\\\]
      | \$(?![\s$])[^$\\]*(?:\\.[^$\\]*)*(?<!\s)\$(?!\d)
    )
    """,
    re.DOTALL | re.VERBOSE,
)
