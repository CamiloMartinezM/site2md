"""Check how the executable entry script finds Extractor providers."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.cli_test_support import InstalledCliTestCase
from tests.executable_test_support import write_provider

ENTRY_SCRIPT = Path(__file__).resolve().parents[1] / "executable" / "entry.py"
BUILT_IN_ID = "site2md.scrapethissite.countries"


class ProviderPathTests(unittest.TestCase):
    """Exercise `SITE2MD_PROVIDER_PATH` through the entry script's process boundary."""

    def test_a_provider_in_a_named_folder_is_listed_beside_the_built_in_extractor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir) / "providers"
            write_provider(folder, "example.folder.records")

            without = _list_extractors(None)
            with_folder = _list_extractors(str(folder))

        self.assertEqual(without.returncode, 0, without.stderr)
        self.assertNotIn("example.folder.records", without.stdout)
        self.assertEqual(with_folder.returncode, 0, with_folder.stderr)
        self.assertIn(BUILT_IN_ID, with_folder.stdout)
        self.assertIn("example.folder.records", with_folder.stdout)

    def test_every_folder_in_the_variable_is_searched(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            first = Path(temp_dir) / "first"
            second = Path(temp_dir) / "second"
            write_provider(first, "example.first.records")
            # Reusing the distribution name would hide one of the providers.
            write_provider(second, "example.second.records", distribution="second-provider")

            result = _list_extractors(os.pathsep.join([str(first), str(second)]))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("example.first.records", result.stdout)
        self.assertIn("example.second.records", result.stdout)

    def test_an_empty_entry_does_not_add_the_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir) / "providers"
            write_provider(folder, "example.folder.records")

            result = _list_extractors(os.pathsep, cwd=folder)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("example.folder.records", result.stdout)

    def test_a_named_folder_cannot_replace_a_module_the_environment_provides(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir) / "providers"
            write_provider(folder, "example.folder.records")
            (folder / "site2md").mkdir()
            (folder / "site2md" / "__init__.py").write_text(
                "raise RuntimeError('shadowed')\n", encoding="utf-8"
            )

            result = _list_extractors(str(folder))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(BUILT_IN_ID, result.stdout)
        self.assertIn("example.folder.records", result.stdout)

    def test_path_files_in_a_named_folder_are_processed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir) / "providers"
            write_provider(folder / "lib", "example.folder.records")
            (folder / "providers.pth").write_text("lib\n", encoding="utf-8")

            result = _list_extractors(str(folder))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("example.folder.records", result.stdout)


class PackageIgnoresProviderPathTests(InstalledCliTestCase):
    """Check that the installed package finds providers only in its own environment."""

    def test_the_installed_command_does_not_read_the_variable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = Path(temp_dir) / "providers"
            write_provider(folder, "example.folder.records")

            result = self.run_site2md(
                "extractors", extra_environment={"SITE2MD_PROVIDER_PATH": str(folder)}
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(BUILT_IN_ID, result.stdout)
        self.assertNotIn("example.folder.records", result.stdout)


def _list_extractors(
    provider_path: str | None, *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """List Extractors through the executable entry script with the specified provider path.

    Returns:
        subprocess.CompletedProcess[str]: Exit status, listing and diagnostics.
    """
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    environment.pop("SITE2MD_PROVIDER_PATH", None)
    if provider_path is not None:
        environment["SITE2MD_PROVIDER_PATH"] = provider_path
    return subprocess.run(
        [sys.executable, str(ENTRY_SCRIPT), "extractors"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        cwd=cwd,
    )


if __name__ == "__main__":
    unittest.main()
