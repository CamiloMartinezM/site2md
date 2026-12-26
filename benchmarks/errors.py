"""Define the failures that the harness reports without a traceback."""

from __future__ import annotations


class HarnessError(Exception):
    """Report an expected failure such as a missing program or a changed page copy."""
