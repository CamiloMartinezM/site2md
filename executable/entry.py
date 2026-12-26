"""Add Extractor provider folders before starting the standalone CLI."""

from __future__ import annotations

import os
import site


def main() -> int:
    """Append the folders in SITE2MD_PROVIDER_PATH before running the CLI.

    Returns:
        int: Exit status of the selected site2md command.
    """
    for folder in os.environ.get("SITE2MD_PROVIDER_PATH", "").split(os.pathsep):
        # addsitedir("") would add the working directory.
        if folder:
            site.addsitedir(folder)

    # Extractor discovery needs the updated sys.path before the CLI loads.
    from site2md.main import main as run_cli

    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
