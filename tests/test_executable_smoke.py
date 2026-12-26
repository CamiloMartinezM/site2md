"""Test the smoke checks that compare the standalone executable with the package."""

from __future__ import annotations

import os
import sys
import textwrap
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

from executable.smoke import run_smoke
from tests.browser_test_support import BrowserTestCase
from tests.executable_test_support import new_smoke_workspace

ENTRY_SCRIPT = Path(__file__).resolve().parents[1] / "executable" / "entry.py"
PACKAGE = [sys.executable, "-m", "site2md.main"]
# The entry script run by Python is the executable minus the freezing.
UNFROZEN = [sys.executable, str(ENTRY_SCRIPT)]


class SmokeComparisonTests(unittest.TestCase):
    """Run the smoke steps against stand-ins for the executable."""

    def setUp(self) -> None:
        """Prepare a temporary installation and working directory."""
        self.root, self.providers, self.work = new_smoke_workspace(self)

    def smoke(self, executable: Sequence[str], *, with_browser: bool = False) -> list[str]:
        """Run smoke checks against a stand-in executable.

        Returns:
            list[str]: Reported problems, or an empty list when all checks pass.
        """
        return run_smoke(
            PACKAGE, executable, providers=self.providers, work=self.work, with_browser=with_browser
        )

    def test_an_executable_that_behaves_like_the_package_has_no_problems(self) -> None:
        self.assertEqual(self.smoke(UNFROZEN), [])

    def test_an_extraction_that_differs_from_the_packages_is_reported(self) -> None:
        wrapper = self.root / "tampering.py"
        wrapper.write_text(
            textwrap.dedent(
                f"""\
                import subprocess
                import sys

                command = [sys.executable, {str(ENTRY_SCRIPT)!r}, *sys.argv[1:]]
                result = subprocess.run(command, check=False)
                if sys.argv[1] == "extract":
                    sys.stdout.write(" ")
                raise SystemExit(result.returncode)
                """
            ),
            encoding="utf-8",
        )

        problems = self.smoke([sys.executable, str(wrapper)])

        self.assertEqual(
            [problem.split(":")[0] for problem in problems],
            ["extract with the built-in Extractor", "extract with an Extractor provider"],
        )
        self.assertIn("differs", problems[0])

    def test_a_failing_executable_is_reported_at_every_step(self) -> None:
        problems = self.smoke([sys.executable, "-c", "raise SystemExit(3)"])

        self.assertEqual(
            [problem.split(":")[0] for problem in problems],
            [
                "build",
                "extract with the built-in Extractor",
                "extract with an Extractor provider",
                "extractors",
            ],
        )
        self.assertIn("exited 3", problems[0])

    def test_an_executable_that_ignores_the_provider_variable_is_reported(self) -> None:
        # The package ignores SITE2MD_PROVIDER_PATH and therefore cannot find the provider.
        problems = self.smoke(PACKAGE)

        self.assertEqual(
            [problem.split(":")[0] for problem in problems],
            ["extract with an Extractor provider", "extractors"],
        )
        self.assertIn("exited 1", problems[0])
        self.assertIn("smoke.headings", problems[1])

    def test_a_machine_without_a_browser_skips_the_browser_step_and_a_runner_in_ci_fails_it(
        self,
    ) -> None:
        without_browser = {"SITE2MD_BROWSER": str(self.root / "no-such-browser")}

        with mock.patch.dict(os.environ, {**without_browser, "CI": ""}):
            skipped = self.smoke(UNFROZEN, with_browser=True)
        with mock.patch.dict(os.environ, {**without_browser, "CI": "true"}):
            in_ci = self.smoke(UNFROZEN, with_browser=True)

        self.assertEqual(skipped, [])
        self.assertEqual(len(in_ci), 1)
        self.assertTrue(in_ci[0].startswith("build with --browser: SITE2MD_BROWSER"), in_ci[0])


class BrowserSmokeTests(BrowserTestCase):
    """Run the browser step against stand-ins for the executable when a browser is available."""

    def setUp(self) -> None:
        """Prepare an isolated workspace for the browser smoke checks."""
        self.root, self.providers, self.work = new_smoke_workspace(self)

    def smoke(self, executable: Sequence[str]) -> list[str]:
        """Run the full smoke checks, including the browser step.

        Returns:
            list[str]: Reported problems, or an empty list when all checks pass.
        """
        return run_smoke(
            PACKAGE, executable, providers=self.providers, work=self.work, with_browser=True
        )

    def test_an_executable_that_behaves_like_the_package_has_no_problems(self) -> None:
        self.assertEqual(self.smoke(UNFROZEN), [])

    def test_an_executable_that_does_not_run_the_pages_script_is_reported(self) -> None:
        wrapper = self.root / "without_browser.py"
        wrapper.write_text(
            textwrap.dedent(
                f"""                import subprocess
                import sys

                arguments = [argument for argument in sys.argv[1:] if argument != "--browser"]
                command = [sys.executable, {str(ENTRY_SCRIPT)!r}, *arguments]
                raise SystemExit(subprocess.run(command, check=False).returncode)
                """
            ),
            encoding="utf-8",
        )

        problems = self.smoke([sys.executable, str(wrapper)])

        self.assertEqual(
            problems, ["build with --browser: the executable's output differs from the package's"]
        )


if __name__ == "__main__":
    unittest.main()
