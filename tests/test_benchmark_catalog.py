"""Test how the benchmark catalog loads tool definitions and counts solution lines."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from benchmarks.catalog import count_solution, load_tool, tool_ids
from benchmarks.errors import HarnessError
from benchmarks.line_count import LineCount
from benchmarks.paths import TOOLS_DIRECTORY


class ToolDirectoryTestCase(unittest.TestCase):
    """Provide a temporary tool folder that tests fill with files."""

    def setUp(self) -> None:
        """Create a temporary folder for an example tool definition."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "example"
        self.directory.mkdir()

    def write(self, relative_path: str, contents: str) -> None:
        """Write one file of the tool folder."""
        path = self.directory / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")

    def write_definition(self, **overrides: object) -> None:
        """Write tool.json with a minimal valid definition plus overrides."""
        definition: dict[str, object] = {
            "name": "Example",
            "version": "1.0",
            "solution": "Fetch the page.",
            "requirements": ["example==1.0"],
            "page": {"steps": [{"run": "example {url}"}]},
        }
        definition.update(overrides)
        self.write("tool.json", json.dumps(definition))


class CountSolutionTests(ToolDirectoryTestCase):
    """Check that a solution's count covers its commands, step files and extra files."""

    def test_commands_count_one_line_each_and_files_count_their_own_lines(self) -> None:
        self.write("records.py", "import json\n\nprint(json.dumps([]))\n")
        self.write("extractor/manifest.json", '{"id": "x"}')
        self.write("extractor/pyproject.toml", '[project]\nname = "x"\n')
        self.write_definition(
            page={
                "steps": [
                    {"run": "example build {url}"},
                    {"run": "example extract"},
                    {"run": "python records.py", "file": "records.py"},
                ],
                "files": ["extractor/manifest.json", "extractor/pyproject.toml"],
            }
        )
        tool = load_tool(self.directory)
        # 2 commands + 2 Python lines + 3 JSON lines ({, "id", }) + 2 TOML lines
        self.assertEqual(count_solution(tool, "page", format_python=_unformatted), LineCount(9, ()))

    def test_local_server_lines_inside_a_file_are_named_not_counted(self) -> None:
        self.write("solution.py", 'fetch(url)\nallow("127.0.0.1")  # 127.0.0.1-only\n')
        self.write_definition(
            page={"steps": [{"run": "python solution.py {url}", "file": "solution.py"}]}
        )
        tool = load_tool(self.directory)
        self.assertEqual(
            count_solution(tool, "page", format_python=_unformatted),
            LineCount(1, ('allow("127.0.0.1")',)),
        )

    def test_the_crawl_solution_is_counted_apart_from_the_page_solution(self) -> None:
        self.write("records.py", "import json\n\nprint(json.dumps([]))\n")
        self.write_definition(
            crawl={
                "steps": [
                    {"run": "example crawl {url} --max-pages 20"},
                    {"run": "python records.py", "file": "records.py"},
                ]
            }
        )
        tool = load_tool(self.directory)
        self.assertEqual(count_solution(tool, "page", format_python=_unformatted), LineCount(1, ()))
        # 1 command + 2 Python lines
        self.assertEqual(
            count_solution(tool, "crawl", format_python=_unformatted), LineCount(3, ())
        )

    def test_a_json_file_that_does_not_parse_is_reported_with_its_name(self) -> None:
        self.write("extractor/manifest.json", '{"id": ')
        self.write_definition(
            page={"steps": [{"run": "example {url}"}], "files": ["extractor/manifest.json"]}
        )
        with self.assertRaisesRegex(HarnessError, "manifest.json: not valid JSON"):
            count_solution(load_tool(self.directory), "page", format_python=_unformatted)

    def test_a_python_file_that_the_formatter_rejects_is_reported_with_its_name(self) -> None:
        def reject(source: str) -> str:
            """Simulate a formatter rejecting invalid syntax.

            Returns:
                str: The formatter would return source on success. This stub always raises.

            Raises:
                ValueError: The fixture contains invalid Python.
            """
            raise ValueError("ruff could not format the source: invalid syntax")

        self.write("solution.py", "def (:\n")
        self.write_definition(
            page={"steps": [{"run": "python solution.py", "file": "solution.py"}]}
        )
        with self.assertRaisesRegex(HarnessError, "solution.py: ruff could not format"):
            count_solution(load_tool(self.directory), "page", format_python=reject)

    def test_a_file_type_without_counting_rules_is_rejected(self) -> None:
        self.write("notes.md", "text\n")
        self.write_definition(page={"steps": [{"run": "example {url}"}], "files": ["notes.md"]})
        with self.assertRaisesRegex(HarnessError, "notes.md"):
            count_solution(load_tool(self.directory), "page", format_python=_unformatted)


class LoadToolTests(ToolDirectoryTestCase):
    """Check that a tool definition is validated when it is loaded."""

    def test_a_minimal_definition_loads_with_its_defaults(self) -> None:
        self.write_definition()
        tool = load_tool(self.directory)
        self.assertEqual((tool.id, tool.name, tool.version), ("example", "Example", "1.0"))
        self.assertEqual(tool.solution, "Fetch the page.")
        self.assertEqual(tool.requirements, ("example==1.0",))
        self.assertEqual(tool.footnotes, ())

    def test_a_tool_may_define_a_crawl_solution_next_to_its_page_solution(self) -> None:
        self.write_definition(crawl={"steps": [{"run": "example crawl {url}"}]})
        tool = load_tool(self.directory)
        self.assertEqual(sorted(tool.tasks), ["crawl", "page"])
        self.assertEqual(tool.tasks["crawl"].steps[0].run, "example crawl {url}")

    def test_a_tool_without_a_crawl_solution_has_only_the_page_task(self) -> None:
        self.write_definition()
        self.assertEqual(list(load_tool(self.directory).tasks), ["page"])

    def test_a_crawl_solution_needs_its_steps_and_files_like_a_page_solution(self) -> None:
        self.write_definition(crawl={"steps": [{"run": "python gone.py", "file": "gone.py"}]})
        with self.assertRaisesRegex(HarnessError, "crawl.*gone.py"):
            load_tool(self.directory)

    def test_a_tool_is_in_the_chart_unless_its_definition_leaves_it_out(self) -> None:
        self.write_definition()
        self.assertTrue(load_tool(self.directory).in_chart)
        self.write_definition(in_chart=False)
        self.assertFalse(load_tool(self.directory).in_chart)

    def test_the_chart_setting_must_be_true_or_false(self) -> None:
        self.write_definition(in_chart="no")
        with self.assertRaisesRegex(HarnessError, "example/tool.json.in_chart must be a boolean"):
            load_tool(self.directory)

    def test_a_value_of_the_wrong_type_is_named(self) -> None:
        self.write_definition(requirements="example==1.0")
        with self.assertRaisesRegex(HarnessError, "example/tool.json.requirements must be a list"):
            load_tool(self.directory)

    def test_a_definition_that_is_not_json_is_named(self) -> None:
        self.write("tool.json", "{")
        with self.assertRaisesRegex(HarnessError, "example/tool.json cannot be read"):
            load_tool(self.directory)

    def test_a_missing_key_is_named(self) -> None:
        self.write("tool.json", json.dumps({"name": "Example"}))
        with self.assertRaisesRegex(HarnessError, "version"):
            load_tool(self.directory)

    def test_an_unknown_key_is_named(self) -> None:
        self.write_definition(requirments=["typo"])
        with self.assertRaisesRegex(HarnessError, "requirments"):
            load_tool(self.directory)

    def test_a_listed_file_that_does_not_exist_is_named(self) -> None:
        self.write_definition(page={"steps": [{"run": "python gone.py", "file": "gone.py"}]})
        with self.assertRaisesRegex(HarnessError, "gone.py"):
            load_tool(self.directory)

    def test_footnotes_name_the_column_they_explain(self) -> None:
        self.write_definition(footnotes=[{"column": "lines", "text": "One line is local."}])
        tool = load_tool(self.directory)
        self.assertEqual(
            (tool.footnotes[0].column, tool.footnotes[0].text), ("lines", "One line is local.")
        )

    def test_a_footnote_for_an_unknown_column_is_rejected(self) -> None:
        self.write_definition(footnotes=[{"column": "colour", "text": "?"}])
        with self.assertRaisesRegex(HarnessError, "colour"):
            load_tool(self.directory)


class CommittedToolsTests(unittest.TestCase):
    """Check every tool folder in the repository, including those later tickets add."""

    def test_every_committed_tool_definition_is_valid(self) -> None:
        ids = tool_ids()
        self.assertIn("site2md", ids)
        for tool_id in ids:
            with self.subTest(tool=tool_id):
                tool = load_tool(TOOLS_DIRECTORY / tool_id)
                self.assertEqual(tool.id, tool_id)
                for task in tool.tasks:
                    count_solution(tool, task, format_python=_unformatted)


def _unformatted(source: str) -> str:
    """Skip formatting while checking line counts.

    Returns:
        str: The input source unchanged.
    """
    return source


if __name__ == "__main__":
    unittest.main()
