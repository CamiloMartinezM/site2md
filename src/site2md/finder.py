"""Find HTML files in the order used to build a local document."""

from __future__ import annotations

from pathlib import Path


def find_html_files(root_dir: Path) -> list[Path]:
    """Find HTML files under a local source directory.

    Args:
        root_dir: The root directory to search.

    Returns:
        list[Path]: The root index, other root pages by name, then nested pages
            by relative path, ignoring case when sorting.

    Raises:
        OSError: If the root directory cannot be read.
    """
    html_files = []

    def sort_key(path: Path) -> str:
        """Ignore capitalization when ordering directory entries.

        Args:
            path: Directory entry to sort.

        Returns:
            str: The lowercase name of the file or directory.
        """
        return path.name.lower()

    index_file = root_dir / "index.html"
    if index_file.exists():
        html_files.append(index_file)

    root_files = [p for p in root_dir.glob("*.html") if p.name != "index.html" and p.is_file()]
    html_files.extend(sorted(root_files, key=sort_key))

    subdirs = sorted(
        [d for d in root_dir.iterdir() if d.is_dir() and not d.name.startswith(".")], key=sort_key
    )

    for subdir in subdirs:
        subdir_files = sorted(
            subdir.rglob("*.html"), key=lambda p: str(p.relative_to(root_dir)).lower()
        )
        html_files.extend(subdir_files)

    return html_files
