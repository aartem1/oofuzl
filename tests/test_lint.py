"""The `lint` layer: the platforms' own linters and the suppressions inventory.

Parser fixtures are real tool output, trimmed: SwiftLint 0.63.2 JSON from a
real run over a temp file with a temp `.swiftlint.yml`, detekt-cli 1.23.8
checkstyle XML from a real run over hh-android. `%ROOT%` stands for the
repository root the tool printed.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path

from helpers import PLUGIN_ROOT, load_package

load_package()
from code_health import config as C  # noqa: E402
from code_health import discovery as D  # noqa: E402
from code_health import findings as F  # noqa: E402
from code_health import lint as L  # noqa: E402

MEASURE = PLUGIN_ROOT / "scripts" / "measure.py"
REAL_VERIFY_DETEKT = L._verify_detekt
REAL_PUBLISHED_DIGEST = L._published_digest
SWIFTLINT_TEMP = Path("/Users/a.altukhov/.claude/jobs/b851486d/tmp/tools/swiftlint/swiftlint")

# `swiftlint lint --reporter json` (0.63.2), a repository with `line_length: 40`
# and `function_body_length: {warning: 1, error: 3}`. Severity is capitalised,
# `file` is absolute, `character` is the column.
SWIFTLINT_JSON = """[
  {
    "character" : 11,
    "file" : "%ROOT%/Sources/A.swift",
    "line" : 2,
    "reason" : "There should be no space before and one after any comma",
    "rule_id" : "comma",
    "severity" : "Warning",
    "type" : "Comma Spacing"
  },
  {
    "character" : 1,
    "file" : "%ROOT%/Sources/A.swift",
    "line" : 3,
    "reason" : "Function body should span 3 lines or less excluding comments and whitespace: currently spans 5 lines",
    "rule_id" : "function_body_length",
    "severity" : "Error",
    "type" : "Function Body Length"
  },
  {
    "character" : 1,
    "file" : "%ROOT%/Tests/ATests.swift",
    "line" : 2,
    "reason" : "Line should be 40 characters or less; currently it has 70 characters",
    "rule_id" : "line_length",
    "severity" : "Warning",
    "type" : "Line Length"
  }
]
"""
SWIFTLINT_STDERR = ("Linting Swift files in current working directory\n"
                    "Linting 'A.swift' (1/2)\nLinting 'ATests.swift' (2/2)\n"
                    "Done linting! Found 3 violations, 1 serious in 2 files.\n")
SWIFTLINT_CLEAN_STDERR = "Done linting! Found 0 violations, 0 serious in 13772 files.\n"

# detekt-cli 1.23.8 `--report xml:`; real entries, one per rule, trimmed.
DETEKT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<checkstyle version="4.3">
<file name="%ROOT%/tools/magritte/KotlinSourceIndex.kt">
	<error line="29" column="16" severity="warning" message="Class &apos;KotlinSourceIndex&apos; with &apos;16&apos; functions detected. Defined threshold inside classes is set to &apos;11&apos;" source="detekt.TooManyFunctions" />
</file>
<file name="%ROOT%/tools/magritte/ConfigDslMethodReader.kt">
	<error line="168" column="51" severity="warning" message="The function buildMethodModel(ownerClassId: String, descriptions: Map&lt;String, String&gt;) has too many parameters. The current threshold is set to 6." source="detekt.LongParameterList" />
	<error line="341" column="9" severity="warning" message="This condition is too complex (4). Defined complexity threshold for conditions is set to &apos;4&apos;" source="detekt.ComplexCondition" />
</file>
</checkstyle>
"""

DETEKT_CONFIG = """build:
  maxIssues: 0
processors:
  active: true
complexity:
  LongMethod:
    active: true
style:
  MagicNumber:
    active: true
ktlint:
  active: true
Compose:
  ModifierMissing:
    active: true
hh_rules:
  active: true
"""


# What real detekt prints for a run that saw files.
DETEKT_STDOUT = "Processed:\n\t- number of kt files: 2\n"


def fake_proc(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class TempRepoCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self._xdg = os.environ.get("XDG_DATA_HOME")
        self.data = Path(tempfile.mkdtemp()).resolve()
        os.environ["XDG_DATA_HOME"] = str(self.data)
        self.addCleanup(shutil.rmtree, str(self.data), True)
        self.addCleanup(self._restore_xdg)

    def _restore_xdg(self):
        if self._xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self._xdg

    def write(self, rel, text=""):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def inventory(self):
        return D.enumerate_files(self.root, C.load_config(self.root))

    def snapshot(self):
        return sorted(p.relative_to(self.root).as_posix()
                      for p in self.root.rglob("*") if p.is_file())


class PatchCase(TempRepoCase):
    """Replaces attributes of `lint` for the length of one test."""

    def patch(self, module, name, value):
        original = getattr(module, name)
        setattr(module, name, value)
        self.addCleanup(setattr, module, name, original)


# ----------------------------------------------------------------- SwiftLint

class SwiftLintParserTests(TempRepoCase):
    def test_real_json_becomes_repo_relative_issues(self):
        issues = L.parse_swiftlint(SWIFTLINT_JSON.replace("%ROOT%", str(self.root)), self.root)
        self.assertEqual(issues[1], {
            "tool": "swiftlint", "rule": "function_body_length", "severity": "error",
            "file": "Sources/A.swift", "line": 3,
            "message": "Function body should span 3 lines or less excluding comments "
                       "and whitespace: currently spans 5 lines"})
        self.assertEqual([i["severity"] for i in issues], ["warning", "error", "warning"])
        self.assertEqual(issues[2]["file"], "Tests/ATests.swift")

    def test_a_root_spelled_through_a_symlink_still_gives_relative_paths(self):
        link = Path(tempfile.mkdtemp()) / "alias"
        os.symlink(str(self.root), str(link))
        self.addCleanup(shutil.rmtree, str(link.parent), True)
        issues = L.parse_swiftlint(SWIFTLINT_JSON.replace("%ROOT%", str(self.root)), link)
        self.assertEqual(issues[0]["file"], "Sources/A.swift")

    def test_empty_report_is_an_empty_list(self):
        self.assertEqual(L.parse_swiftlint("[\n\n]\n", self.root), [])

    def test_output_of_another_shape_is_refused(self):
        with self.assertRaises(ValueError):
            L.parse_swiftlint('{"violations": []}', self.root)
        with self.assertRaises(ValueError):
            L.parse_swiftlint("Linting...", self.root)


class RunSwiftLintTests(TempRepoCase):
    STATE = {"available": True, "version": "0.63.2", "source": "Mintfile", "bin": "/x/swiftlint"}

    def run_with(self, proc):
        calls = []

        def runner(argv, timeout=None, cwd=None):
            calls.append((argv, timeout, cwd))
            return proc

        doc, issues = L.run_swiftlint(self.root, self.STATE, ".swiftlint.yml", runner)
        return doc, issues, calls

    def test_exit_2_with_error_violations_is_a_valid_result(self):
        doc, issues, calls = self.run_with(fake_proc(
            2, SWIFTLINT_JSON.replace("%ROOT%", str(self.root)), SWIFTLINT_STDERR))
        self.assertTrue(doc["ran"])
        self.assertEqual((doc["violations"], doc["files_linted"]), (3, 2))
        self.assertEqual(doc["by_rule"], {"comma": 1, "function_body_length": 1, "line_length": 1})
        self.assertIsNone(doc["reason"])
        self.assertEqual(len(issues), 3)

    def test_runs_from_the_repository_root_with_json_and_without_quiet(self):
        _, _, calls = self.run_with(fake_proc(0, "[\n\n]\n", SWIFTLINT_CLEAN_STDERR))
        argv, timeout, cwd = calls[0]
        self.assertEqual(argv[1:4], ["lint", "--reporter", "json"])
        self.assertNotIn("--quiet", argv)
        self.assertEqual(cwd, str(self.root))
        self.assertEqual(timeout, 1800)

    def test_the_cache_does_not_go_into_the_repository(self):
        _, _, calls = self.run_with(fake_proc(0, "[]", SWIFTLINT_CLEAN_STDERR))
        argv = calls[0][0]
        cache = argv[argv.index("--cache-path") + 1]
        self.assertFalse(cache.startswith(str(self.root)))

    def test_a_clean_run_reports_zero_with_the_number_of_files_it_read(self):
        doc, issues, _ = self.run_with(fake_proc(0, "[\n\n]\n", SWIFTLINT_CLEAN_STDERR))
        self.assertTrue(doc["ran"])
        self.assertEqual((doc["violations"], doc["files_linted"]), (0, 13772))
        self.assertEqual(issues, [])

    def test_any_other_exit_code_is_not_measured_with_the_stderr_head(self):
        doc, issues, _ = self.run_with(fake_proc(1, "", "error: boom\n"))
        self.assertFalse(doc["ran"])
        self.assertIn("exit 1", doc["reason"])
        self.assertIn("boom", doc["reason"])
        self.assertNotIn("violations", doc)

    def test_a_config_swiftlint_could_not_read_is_not_measured(self):
        stderr = ("warning: Cannot parse YAML file: 2:1: error: parser\n"
                  " – Falling back to default configuration\n" + SWIFTLINT_CLEAN_STDERR)
        doc, _, _ = self.run_with(fake_proc(0, "[\n\n]\n", stderr))
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)
        self.assertIn("default", doc["reason"])

    def test_zero_files_linted_is_not_a_clean_result(self):
        doc, _, _ = self.run_with(fake_proc(
            0, "[]", "Done linting! Found 0 violations, 0 serious in 0 files.\n"))
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)

    def test_a_json_that_disagrees_with_the_summary_makes_the_run_partial(self):
        stderr = "Done linting! Found 5 violations, 0 serious in 2 files.\n"
        doc, _, _ = self.run_with(fake_proc(
            0, SWIFTLINT_JSON.replace("%ROOT%", str(self.root)), stderr))
        self.assertTrue(doc["ran"])
        self.assertIn("5 violations", doc["reason"])

    def test_unreadable_json_is_not_measured(self):
        doc, _, _ = self.run_with(fake_proc(0, "not json", SWIFTLINT_CLEAN_STDERR))
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)

    def test_a_timeout_is_not_measured(self):
        doc, _, _ = self.run_with(None)
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)

    def test_an_unavailable_tool_has_no_violation_count(self):
        state = {"available": False, "version": None, "source": "Mintfile",
                 "reason": "SwiftLint 0.63.2 is not installed"}
        doc, issues = L.run_swiftlint(self.root, state, ".swiftlint.yml")
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)
        self.assertNotIn("by_rule", doc)
        self.assertEqual(doc["reason"], "SwiftLint 0.63.2 is not installed")
        self.assertEqual(issues, [])


class RealSwiftLintTests(TempRepoCase):
    def binary(self):
        found = shutil.which("swiftlint")
        if found:
            return found
        return str(SWIFTLINT_TEMP) if SWIFTLINT_TEMP.is_file() else None

    def test_real_binary_on_a_temp_repository(self):
        binary = self.binary()
        if not binary:
            self.skipTest("swiftlint not installed")
        self.write(".swiftlint.yml", "disabled_rules:\n  - trailing_whitespace\n"
                   "line_length: 40\nfunction_body_length:\n  warning: 1\n  error: 3\n")
        self.write("A.swift", "import Foundation\n"
                   "func f() {\n  let a = 1\n  let b = 2\n  let c = 3\n  let d = 4\n"
                   "  print(a, b, c, d)\n}\n"
                   "let value = [1,2,3].map { $0 }  // a long long long long long comment line\n")
        before = self.snapshot()
        version = subprocess.run([binary, "version"], capture_output=True, text=True).stdout.strip()
        state = {"available": True, "version": version, "source": "PATH", "bin": binary}
        doc, issues = L.run_swiftlint(self.root, state, ".swiftlint.yml")
        self.assertTrue(doc["ran"], doc.get("reason"))
        self.assertEqual(doc["files_linted"], 1)
        self.assertEqual(doc["violations"], len(issues))
        self.assertIn("function_body_length", doc["by_rule"])
        self.assertEqual({i["file"] for i in issues}, {"A.swift"})
        self.assertIn("error", {i["severity"] for i in issues})
        self.assertEqual(self.snapshot(), before)


# -------------------------------------------------------------------- detekt

class DetektParserTests(TempRepoCase):
    def test_real_checkstyle_xml_becomes_repo_relative_issues(self):
        issues = L.parse_detekt(DETEKT_XML.replace("%ROOT%", str(self.root)), self.root)
        self.assertEqual(len(issues), 3)
        self.assertEqual(issues[0], {
            "tool": "detekt", "rule": "TooManyFunctions", "severity": "warning",
            "file": "tools/magritte/KotlinSourceIndex.kt", "line": 29,
            "message": "Class 'KotlinSourceIndex' with '16' functions detected. "
                       "Defined threshold inside classes is set to '11'"})
        self.assertEqual([i["rule"] for i in issues[1:]], ["LongParameterList", "ComplexCondition"])
        self.assertIn("Map<String, String>", issues[1]["message"])

    def test_a_source_without_the_detekt_prefix_keeps_its_whole_name(self):
        # Hand-built: the real report has only `detekt.*` sources.
        xml = ('<checkstyle version="4.3"><file name="%s/A.kt"><error line="1" column="1" '
               'severity="error" message="m" source="ktlint:standard:indent" /></file></checkstyle>'
               % self.root)
        issue = L.parse_detekt(xml, self.root)[0]
        self.assertEqual(issue["rule"], "ktlint:standard:indent")
        self.assertEqual(issue["severity"], "error")

    def test_a_file_without_errors_gives_nothing(self):
        xml = '<checkstyle version="4.3"><file name="%s/A.kt"></file></checkstyle>' % self.root
        self.assertEqual(L.parse_detekt(xml, self.root), [])

    def test_something_that_is_not_a_checkstyle_report_is_refused(self):
        with self.assertRaises(ValueError):
            L.parse_detekt("<sarif/>", self.root)
        with self.assertRaises(ValueError):
            L.parse_detekt("not xml", self.root)


class DetektPluginSectionTests(unittest.TestCase):
    def test_sections_outside_the_core_set_are_listed_in_file_order(self):
        self.assertEqual(L.detekt_plugin_sections(DETEKT_CONFIG),
                         ["ktlint", "Compose", "hh_rules"])

    def test_a_core_only_config_has_none(self):
        self.assertEqual(L.detekt_plugin_sections(
            "build:\n  maxIssues: 0\nstyle:\n  MagicNumber:\n    active: true\n"), [])

    def test_nested_keys_and_comments_are_not_sections(self):
        self.assertEqual(L.detekt_plugin_sections(
            "# formatting:\ncomplexity:\n  formatting:\n    active: true\n"), [])


class RunDetektTests(TempRepoCase):
    def setUp(self):
        super().setUp()
        self.write("build-logic/config/detekt.yml", DETEKT_CONFIG)
        self.write("build-logic/config/detekt-baseline.xml", "<SmellBaseline/>")
        self.state = {"available": True, "version": "1.23.8", "source": "gradle/libs.versions.toml",
                      "bin": "/x/detekt-cli-1.23.8-all.jar"}
        self.found = {"config": "build-logic/config/detekt.yml",
                      "baseline": "build-logic/config/detekt-baseline.xml",
                      "config_note": None}

    def run_with(self, returncode=2, xml=None, found=None):
        calls = []

        def runner(argv, timeout=None, cwd=None):
            calls.append({"argv": argv, "timeout": timeout, "cwd": cwd})
            report = argv[argv.index("--report") + 1]
            calls[-1]["report"] = report.split(":", 1)[1]
            calls[-1]["relaxed"] = re.split("[,:]", argv[argv.index("--config") + 1])[1]
            calls[-1]["relaxed_text"] = Path(calls[-1]["relaxed"]).read_text(encoding="utf-8")
            if xml is not None:
                Path(calls[-1]["report"]).write_text(
                    xml.replace("%ROOT%", str(self.root)), encoding="utf-8")
            return fake_proc(returncode, DETEKT_STDOUT, "stderr text")

        doc, issues = L.run_detekt(self.root, self.state, found or self.found, runner)
        return doc, issues, calls[0]

    def test_command_line_has_the_repository_config_baseline_and_a_report_outside_it(self):
        _, _, call = self.run_with(2, DETEKT_XML)
        argv = call["argv"]
        self.assertEqual(argv[:3], ["java", "-jar", "/x/detekt-cli-1.23.8-all.jar"])
        self.assertEqual(argv[argv.index("--input") + 1], str(self.root))
        # detekt 1 matches excludes against the absolute path: `**/build/**`
        # dropped every file of a repository that lives under a `build` folder.
        # `<root>/**/build/**` misses `<root>/build/x.kt` (checked on 1.23.8).
        self.assertEqual(argv[argv.index("--excludes") + 1],
                         "{0}/**/build/**,{0}/build/**,{0}/**/.gradle/**,{0}/.gradle/**"
                         .format(self.root))
        config = argv[argv.index("--config") + 1].split(",")
        self.assertEqual(config[0], str(self.root / "build-logic/config/detekt.yml"))
        # The file count line comes from processors and console reports; a
        # repository config that turns them off would hide a 0-file run.
        self.assertEqual(call["relaxed_text"],
                         "config:\n  validation: false\nprocessors:\n  active: true\n"
                         "console-reports:\n  active: true\n  exclude: []\n")
        self.assertEqual(argv[argv.index("--baseline") + 1],
                         str(self.root / "build-logic/config/detekt-baseline.xml"))
        for outside in (call["report"], call["relaxed"], call["cwd"]):
            self.assertFalse(outside.startswith(str(self.root)), outside)
        self.assertEqual(call["timeout"], 1800)

    def test_detekt_2_takes_colon_separated_configs_and_a_checkstyle_report(self):
        # Real 2.0.0-alpha.6: `--config a:b`, `--report checkstyle:path`, and
        # file names relative to the working directory.
        self.state = dict(self.state, version="2.0.0-alpha.6", bin="/x/detekt-cli-2.0.0-alpha.6-all.jar")
        relative = DETEKT_XML.replace('name="%ROOT%/', 'name="%REL%/')
        calls = []

        def runner(argv, timeout=None, cwd=None):
            calls.append(argv)
            # detekt 2 matches excludes against the path relative to its
            # working directory, so it runs from the repository root.
            self.assertEqual(cwd, str(self.root))
            report = argv[argv.index("--report") + 1]
            self.assertFalse(report.startswith("checkstyle:" + str(self.root)), report)
            self.assertTrue(report.startswith("checkstyle:"), report)
            rel = os.path.relpath(str(self.root), cwd)
            Path(report[len("checkstyle:"):]).write_text(relative.replace("%REL%", rel),
                                                         encoding="utf-8")
            return fake_proc(2, DETEKT_STDOUT, "")

        doc, issues = L.run_detekt(self.root, self.state, self.found, runner)
        self.assertEqual(calls[0][calls[0].index("--excludes") + 1],
                         "**/build/**,build/**,**/.gradle/**,.gradle/**")
        config = calls[0][calls[0].index("--config") + 1].split(":")
        self.assertEqual(config[0], str(self.root / "build-logic/config/detekt.yml"))
        self.assertTrue(doc["ran"], doc.get("reason"))
        self.assertEqual(sorted({i["file"] for i in issues}),
                         ["tools/magritte/ConfigDslMethodReader.kt",
                          "tools/magritte/KotlinSourceIndex.kt"])

    def test_baselines_not_applied_are_in_the_reason(self):
        found = dict(self.found, unused_baselines=["app/detekt-baseline.xml",
                                                   "feature/a/detekt-baseline.xml"])
        doc, _, _ = self.run_with(2, DETEKT_XML, found)
        self.assertIn("2 detekt baselines were not applied (app/detekt-baseline.xml, "
                      "feature/a/detekt-baseline.xml)", doc["reason"])

    def test_zero_analysed_files_is_not_a_clean_result(self):
        calls = []

        def runner(argv, timeout=None, cwd=None):
            report = argv[argv.index("--report") + 1].split(":", 1)[1]
            Path(report).write_text('<?xml version="1.0"?><checkstyle version="4.3"></checkstyle>',
                                    encoding="utf-8")
            calls.append(argv)
            return fake_proc(0, "Processed:\n\t- number of kt files: 0\n", "")

        doc, issues = L.run_detekt(self.root, self.state, self.found, runner)
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)
        self.assertIn("0 Kotlin files", doc["reason"])

    def test_a_run_without_the_file_count_is_not_a_clean_result(self):
        def runner(argv, timeout=None, cwd=None):
            report = argv[argv.index("--report") + 1].split(":", 1)[1]
            Path(report).write_text('<?xml version="1.0"?><checkstyle version="4.3"></checkstyle>',
                                    encoding="utf-8")
            return fake_proc(0, "", "")

        doc, _ = L.run_detekt(self.root, self.state, self.found, runner)
        self.assertFalse(doc["ran"])
        self.assertIn("number of kt files", doc["reason"])

    def test_no_baseline_means_no_baseline_flag(self):
        found = dict(self.found, baseline=None)
        _, _, call = self.run_with(0, DETEKT_XML, found)
        self.assertNotIn("--baseline", call["argv"])

    def test_temp_files_are_removed_and_the_repository_is_untouched(self):
        before = self.snapshot()
        _, _, call = self.run_with(2, DETEKT_XML)
        self.assertFalse(os.path.exists(call["report"]))
        self.assertFalse(os.path.exists(call["relaxed"]))
        self.assertEqual(self.snapshot(), before)

    def test_exit_0_and_2_with_a_report_are_results(self):
        for code in (0, 2):
            doc, issues, _ = self.run_with(code, DETEKT_XML)
            self.assertTrue(doc["ran"], code)
            self.assertEqual(len(issues), 3)
            self.assertEqual(doc["violations"], 3)
            self.assertEqual(doc["by_rule"], {"ComplexCondition": 1, "LongParameterList": 1,
                                              "TooManyFunctions": 1})

    def test_plugin_rule_sets_and_missing_type_resolution_go_into_the_reason(self):
        doc, _, _ = self.run_with(2, DETEKT_XML)
        self.assertIn("rule sets from detekt plugins were not run: ktlint, Compose, hh_rules",
                      doc["reason"])
        self.assertIn("no type resolution: rules that need it did not run", doc["reason"])
        self.assertEqual(doc["plugin_sections_not_run"], ["ktlint", "Compose", "hh_rules"])

    def test_a_core_only_config_still_says_there_is_no_type_resolution(self):
        self.write("build-logic/config/detekt.yml", "style:\n  MagicNumber:\n    active: true\n")
        doc, _, _ = self.run_with(2, DETEKT_XML)
        self.assertNotIn("plugins", doc["reason"])
        self.assertIn("no type resolution", doc["reason"])

    def test_other_exit_codes_are_not_measured(self):
        for code in (1, 3):
            doc, issues, _ = self.run_with(code, None)
            self.assertFalse(doc["ran"], code)
            self.assertIn("exit %d" % code, doc["reason"])
            self.assertNotIn("violations", doc)
            self.assertEqual(issues, [])

    def test_exit_2_without_a_report_is_not_measured(self):
        doc, _, _ = self.run_with(2, None)
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)

    def test_an_unreadable_report_is_not_measured(self):
        doc, _, _ = self.run_with(2, "<html/>")
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)

    def test_the_config_choice_is_kept_in_the_linter_document(self):
        found = dict(self.found, config_note="2 detekt configs found, using a: a, b")
        doc, _, _ = self.run_with(2, DETEKT_XML, found)
        self.assertEqual(doc["config_note"], "2 detekt configs found, using a: a, b")
        self.assertEqual(doc["config"], "build-logic/config/detekt.yml")
        self.assertEqual(doc["baseline"], "build-logic/config/detekt-baseline.xml")

    def test_an_unavailable_tool_has_no_violation_count(self):
        state = {"available": False, "version": "2.0.0-alpha.6", "source": "x", "reason": "no"}
        doc, issues = L.run_detekt(self.root, state, self.found)
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)
        self.assertEqual(doc["baseline"], "build-logic/config/detekt-baseline.xml")
        self.assertEqual(issues, [])


# ------------------------------------------------------------ detection, versions

class DetectionTests(TempRepoCase):
    def detect(self, *paths):
        return L.detect(self.root, list(paths))

    def test_nothing_configured(self):
        found = self.detect("src/main.py", "README.md")
        self.assertEqual(found, {"swiftlint": None, "detekt": None,
                                 "android_lint": False, "periphery": False})

    def test_swiftlint_needs_the_config_at_the_repository_root(self):
        self.assertEqual(self.detect(".swiftlint.yml")["swiftlint"], {"config": ".swiftlint.yml"})
        self.assertIsNone(self.detect("App/UITests/.swiftlint.yml")["swiftlint"])

    def test_detekt_config_names_and_build_folders(self):
        found = self.detect("config/detekt.yaml", "build/detekt-gen.yml", "x/detekt.txt")
        self.assertEqual(found["detekt"]["config"], "config/detekt.yaml")
        self.assertIsNone(self.detect("app/build/detekt.yml")["detekt"])

    def test_several_configs_prefer_a_config_or_rules_path_and_say_which(self):
        found = self.detect("detekt.yml", "tools/rules/detekt-extra.yml", "a/b/detekt-ui.yml")
        self.assertEqual(found["detekt"]["config"], "tools/rules/detekt-extra.yml")
        self.assertIn("3 detekt configs found", found["detekt"]["config_note"])
        self.assertIn("using tools/rules/detekt-extra.yml", found["detekt"]["config_note"])

    def test_several_configs_without_a_hint_take_the_shortest_path(self):
        found = self.detect("deep/er/path/detekt.yml", "mod/detekt-x.yml")
        self.assertEqual(found["detekt"]["config"], "mod/detekt-x.yml")

    def test_one_config_has_no_note(self):
        self.assertIsNone(self.detect("detekt.yml")["detekt"]["config_note"])

    def test_baseline_is_the_one_next_to_the_config(self):
        found = self.detect("cfg/detekt.yml", "cfg/detekt-baseline.xml", "other/detekt-baseline.xml")
        self.assertEqual(found["detekt"]["baseline"], "cfg/detekt-baseline.xml")
        found = self.detect("cfg/detekt.yml", "cfg/baseline.xml")
        self.assertEqual(found["detekt"]["baseline"], "cfg/baseline.xml")
        self.assertIsNone(self.detect("cfg/detekt.yml", "other/detekt-baseline.xml")
                          ["detekt"]["baseline"])

    def test_baselines_elsewhere_are_named_as_not_applied(self):
        # A baseline per Gradle module: the CLI takes one, the rest would turn
        # into findings the team had already accepted.
        found = self.detect("config/detekt/detekt.yml", "app/detekt-baseline.xml",
                            "feature/a/detekt-baseline.xml", "app/build/detekt-baseline.xml")
        self.assertIsNone(found["detekt"]["baseline"])
        self.assertEqual(found["detekt"]["unused_baselines"],
                         ["app/detekt-baseline.xml", "feature/a/detekt-baseline.xml"])

    def test_android_lint_and_periphery_are_found_from_their_files(self):
        found = self.detect("app/src/main/AndroidManifest.xml", ".periphery.yml")
        self.assertTrue(found["android_lint"])
        self.assertTrue(found["periphery"])
        self.assertFalse(self.detect("app/build/AndroidManifest.xml")["android_lint"])

    def test_without_git_the_files_come_from_a_walk(self):
        self.write(".swiftlint.yml", "line_length: 120\n")
        self.assertEqual(L.detect(self.root)["swiftlint"], {"config": ".swiftlint.yml"})


class VersionTests(TempRepoCase):
    def test_swiftlint_version_comes_from_the_mintfile(self):
        self.write("Mintfile", "Carthage/Carthage@0.40.0\n\nrealm/SwiftLint@0.63.2\n"
                   "peripheryapp/periphery@3.2.0\n")
        self.assertEqual(L.swiftlint_version(self.root, ["Mintfile"]), ("0.63.2", "Mintfile"))

    def test_a_mintfile_without_swiftlint_or_with_a_branch_gives_none(self):
        self.write("Mintfile", "SwiftGen/SwiftGen@6.6.2\n")
        self.assertEqual(L.swiftlint_version(self.root, ["Mintfile"]), (None, None))
        self.write("Mintfile", "realm/SwiftLint@master\n")
        self.assertEqual(L.swiftlint_version(self.root, ["Mintfile"]), (None, None))
        self.assertEqual(L.swiftlint_version(self.root, []), (None, None))

    def test_detekt_version_from_libs_versions_toml(self):
        self.write("gradle/libs.versions.toml",
                   '[versions]\nkotlin = "2.0.0"\nstaticAnalysis-detekt = "1.23.8"\n'
                   '[libraries]\ndetekt-cli = { module = "x:y", version.ref = "staticAnalysis-detekt" }\n')
        self.assertEqual(L.detekt_version(self.root, ["gradle/libs.versions.toml"]),
                         ("1.23.8", "gradle/libs.versions.toml"))

    def test_key_match_is_case_insensitive_and_skips_entries_that_are_not_plain(self):
        self.write("gradle/libs.versions.toml",
                   '[versions]\nDetektRules = { strictly = "1.0" }\nDETEKT = "1.22.0"\n')
        self.assertEqual(L.detekt_version(self.root, ["gradle/libs.versions.toml"]),
                         ("1.22.0", "gradle/libs.versions.toml"))

    def test_the_detekt_plugin_reference_wins_over_other_detekt_keys(self):
        self.write("gradle/libs.versions.toml",
                   '[versions]\ncompose-rules-detekt = "0.4.22"\nstaticAnalysis-detekt = "2.0.0-alpha.6"\n'
                   '[plugins]\ndetekt = { id = "dev.detekt", version.ref = "staticAnalysis-detekt" }\n')
        self.assertEqual(L.detekt_version(self.root, ["gradle/libs.versions.toml"]),
                         ("2.0.0-alpha.6", "gradle/libs.versions.toml"))

    def test_without_a_plugin_entry_the_exact_detekt_key_wins(self):
        self.write("gradle/libs.versions.toml",
                   '[versions]\ncompose-rules-detekt = "0.4.22"\ndetekt = "1.23.8"\n')
        self.assertEqual(L.detekt_version(self.root, ["gradle/libs.versions.toml"]),
                         ("1.23.8", "gradle/libs.versions.toml"))

    def test_a_detekt_entry_outside_the_versions_table_is_not_a_version(self):
        self.write("gradle/libs.versions.toml", '[libraries]\ndetekt = "io.x:y:1.0"\n[plugins]\n'
                   'detekt = "1.5.0"\n')
        self.assertEqual(L.detekt_version(self.root, ["gradle/libs.versions.toml"]), (None, None))

    def test_detekt_version_from_the_gradle_plugin_line(self):
        self.write("build.gradle.kts",
                   'plugins {\n    id("io.gitlab.arturbosch.detekt") version "1.23.6"\n}\n')
        self.assertEqual(L.detekt_version(self.root, ["build.gradle.kts"]),
                         ("1.23.6", "build.gradle.kts"))
        self.write("app/build.gradle",
                   "plugins {\n    id 'io.gitlab.arturbosch.detekt' version '1.21.0'\n}\n")
        self.assertEqual(L.detekt_version(self.root, ["app/build.gradle"]),
                         ("1.21.0", "app/build.gradle"))

    def test_detekt_version_is_none_when_the_repository_does_not_say(self):
        self.write("build.gradle.kts", "plugins { kotlin(\"jvm\") }\n")
        self.assertEqual(L.detekt_version(self.root, ["build.gradle.kts"]), (None, None))

    def test_latest_release_reads_tag_name_and_refuses_unstable_tags(self):
        original = L._externals._http_json
        self.addCleanup(setattr, L._externals, "_http_json", original)
        urls = []

        def fake(url, timeout=None):
            urls.append((url, timeout))
            return {"tag_name": "v1.23.8"}

        L._externals._http_json = fake
        self.assertEqual(L.latest_release("detekt/detekt"), ("1.23.8", None))
        self.assertEqual(urls, [("https://api.github.com/repos/detekt/detekt/releases/latest", 15)])
        L._externals._http_json = lambda url, timeout=None: {"tag_name": "2.0.0-alpha.6"}
        version, reason = L.latest_release("detekt/detekt")
        self.assertIsNone(version)
        self.assertIn("not a stable version", reason)

        def down(url, timeout=None):
            raise OSError("offline")

        L._externals._http_json = down
        version, reason = L.latest_release("realm/SwiftLint")
        self.assertIsNone(version)
        self.assertIn("offline", reason)


# --------------------------------------------------------------- provisioning

def script(version, exit_code=0):
    return "#!/bin/sh\necho %s\nexit %d\n" % (version, exit_code)


def zip_with_swiftlint(path, version):
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("swiftlint", script(version))
        bundle.writestr("LICENSE", "MIT\n")


class ProvisionSwiftLintTests(PatchCase):
    def setUp(self):
        super().setUp()
        self.write("Mintfile", "realm/SwiftLint@0.63.2\n")
        self.patch(L.shutil, "which", lambda name: None)
        self.patch(L, "_published_digest", lambda url: (None, None))

    def resolve(self, install):
        return L.resolve_swiftlint(self.root, ["Mintfile"], install)

    def test_a_download_that_does_not_match_the_published_digest_is_not_installed(self):
        self.patch(L, "_published_digest", lambda url: ("sha256", "0" * 64))
        self.patch(L, "_download", lambda url, dest, timeout=600: zip_with_swiftlint(dest, "0.63.2"))
        self.patch(L.sys, "platform", "darwin")
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertIn("checksum", state["reason"])
        self.assertEqual(list((self.data / "code-health" / "tools").iterdir()), [])

    def test_a_download_that_matches_the_published_digest_is_installed(self):
        made = self.root / "made.zip"
        zip_with_swiftlint(str(made), "0.63.2")
        digest = hashlib.sha256(made.read_bytes()).hexdigest()
        self.patch(L, "_published_digest", lambda url: ("sha256", digest))
        self.patch(L, "_download", lambda url, dest, timeout=600: shutil.copy(str(made), dest))
        self.patch(L.sys, "platform", "darwin")
        state = self.resolve(True)
        self.assertTrue(state["available"])
        self.assertEqual(state["checksum"], "sha256")

    def test_an_install_without_a_published_digest_says_so(self):
        self.patch(L, "_download", lambda url, dest, timeout=600: zip_with_swiftlint(dest, "0.63.2"))
        self.patch(L.sys, "platform", "darwin")
        state = self.resolve(True)
        self.assertTrue(state["available"])
        self.assertEqual(state["checksum"], "not published")

    def test_an_unreadable_digest_stops_the_install(self):
        def offline(url):
            raise OSError("offline")

        self.patch(L, "_published_digest", offline)
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded"))
        self.patch(L.sys, "platform", "darwin")
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertIn("offline", state["reason"])

    def test_missing_without_the_flag_is_unavailable_with_a_reason_and_no_download(self):
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded without the flag"))
        state = self.resolve(False)
        self.assertFalse(state["available"])
        self.assertIn("0.63.2", state["reason"])
        self.assertIn("--install-missing", state["reason"])
        self.assertEqual(state["source"], "Mintfile")
        self.assertFalse((self.data / "code-health").exists())

    def test_a_matching_swiftlint_on_path_is_used_without_installing(self):
        binary = self.write("bin/swiftlint", script("0.63.2"))
        binary.chmod(0o755)
        self.patch(L.shutil, "which", lambda name: str(binary) if name == "swiftlint" else None)
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded"))
        state = self.resolve(True)
        self.assertTrue(state["available"])
        self.assertEqual((state["version"], state["bin"], state["installed_by_us"]),
                         ("0.63.2", str(binary), False))

    def test_a_swiftlint_of_another_version_on_path_is_not_the_repositorys(self):
        binary = self.write("bin/swiftlint", script("0.50.0"))
        binary.chmod(0o755)
        self.patch(L.shutil, "which", lambda name: str(binary) if name == "swiftlint" else None)
        state = self.resolve(False)
        self.assertFalse(state["available"])
        self.assertIn("0.50.0", state["reason"])
        self.assertIn("0.63.2", state["reason"])

    def test_download_unpacks_verifies_and_renames_into_the_data_directory(self):
        urls = []

        def fake_download(url, destination, timeout=600):
            urls.append((url, timeout))
            zip_with_swiftlint(destination, "0.63.2")

        self.patch(L, "_download", fake_download)
        self.patch(L.sys, "platform", "darwin")
        state = self.resolve(True)
        expected = self.data / "code-health" / "tools" / "swiftlint-0.63.2" / "swiftlint"
        self.assertTrue(state["available"], state["reason"])
        self.assertEqual(state["bin"], str(expected))
        self.assertTrue(state["installed_by_us"])
        self.assertTrue(os.access(str(expected), os.X_OK))
        self.assertEqual(urls[0][0], "https://github.com/realm/SwiftLint/releases/download/"
                                     "0.63.2/portable_swiftlint.zip")
        self.assertEqual(urls[0][1], 600)
        leftovers = [p.name for p in expected.parent.parent.iterdir()]
        self.assertEqual(leftovers, ["swiftlint-0.63.2"])
        # the second call finds it and does not download again
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded twice"))
        again = self.resolve(False)
        self.assertTrue(again["available"])
        self.assertFalse(again["installed_by_us"])

    def test_a_download_that_fails_leaves_nothing_behind(self):
        def broken(url, destination, timeout=600):
            Path(destination).write_bytes(b"half")
            raise OSError("connection reset")

        self.patch(L, "_download", broken)
        self.patch(L.sys, "platform", "darwin")
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertIn("connection reset", state["reason"])
        tools = self.data / "code-health" / "tools"
        self.assertEqual(list(tools.iterdir()), [])

    def test_a_binary_that_reports_another_version_is_not_installed(self):
        self.patch(L, "_download", lambda url, dest, timeout=600: zip_with_swiftlint(dest, "0.1.0"))
        self.patch(L.sys, "platform", "darwin")
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertEqual(list((self.data / "code-health" / "tools").iterdir()), [])

    def test_a_file_that_is_not_a_zip_is_not_installed(self):
        def junk(url, destination, timeout=600):
            Path(destination).write_bytes(b"<html>rate limited</html>")

        self.patch(L, "_download", junk)
        self.patch(L.sys, "platform", "darwin")
        self.assertFalse(self.resolve(True)["available"])
        self.assertEqual(list((self.data / "code-health" / "tools").iterdir()), [])

    def test_on_another_os_there_is_no_portable_build(self):
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded"))
        self.patch(L.sys, "platform", "linux")
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertIn("no portable build", state["reason"])

    def test_without_a_mintfile_the_latest_release_is_the_wanted_version(self):
        (self.root / "Mintfile").unlink()
        self.patch(L, "latest_release", lambda repo: ("0.64.0", None))
        self.patch(L, "_download", lambda url, dest, timeout=600: zip_with_swiftlint(dest, "0.64.0"))
        self.patch(L.sys, "platform", "darwin")
        state = L.resolve_swiftlint(self.root, [], True)
        self.assertTrue(state["available"], state["reason"])
        self.assertEqual((state["version"], state["source"], state["latest"]),
                         ("0.64.0", "latest", "0.64.0"))

    def test_without_a_mintfile_and_without_the_flag_the_network_is_not_asked(self):
        (self.root / "Mintfile").unlink()
        self.patch(L, "latest_release", lambda repo: self.fail("asked the network"))
        state = L.resolve_swiftlint(self.root, [], False)
        self.assertFalse(state["available"])
        self.assertIn("pins no version", state["reason"])

    def test_tool_state_has_the_shape_of_the_other_tools(self):
        state = self.resolve(False)
        for key in ("available", "version", "reason", "installed_by_us", "latest",
                    "previous_version", "updated", "update_error", "source"):
            self.assertIn(key, state)


class ProvisionDetektTests(PatchCase):
    def setUp(self):
        super().setUp()
        self.write("gradle/libs.versions.toml", '[versions]\ndetekt = "1.23.8"\n')
        self.tracked = ["gradle/libs.versions.toml"]
        self.patch(L.shutil, "which", lambda name: "/usr/bin/java" if name == "java" else None)
        self.verified = []
        self.patch(L, "_verify_detekt", lambda jar, version: self.verified.append((str(jar), version)))
        self.patch(L, "_published_digest", lambda url: (None, None))

    def resolve(self, install):
        return L.resolve_detekt(self.root, self.tracked, install)

    def test_a_jar_that_does_not_match_the_maven_sha1_is_not_run(self):
        self.write("gradle/libs.versions.toml", '[versions]\ndetekt = "2.0.0-alpha.6"\n')
        self.patch(L, "_published_digest", lambda url: ("sha1", "0" * 40))
        self.patch(L, "_download", lambda url, dest, timeout=600: Path(dest).write_bytes(b"PK"))
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertIn("checksum", state["reason"])
        self.assertEqual(self.verified, [], "ran java on an unchecked jar")
        self.assertEqual(list((self.data / "code-health" / "tools").iterdir()), [])


    def test_a_jar_that_fails_verification_is_not_installed(self):
        def reject(jar, version):
            raise ValueError("not a jar archive")

        self.patch(L, "_verify_detekt", reject)
        self.patch(L, "_download", lambda url, dest, timeout=600: Path(dest).write_bytes(b"x"))
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertIn("not a jar archive", state["reason"])
        self.assertEqual(list((self.data / "code-health" / "tools").iterdir()), [])

    def test_no_java_means_no_download(self):
        self.patch(L.shutil, "which", lambda name: None)
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded"))
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertIn("java", state["reason"])

    def test_an_installed_jar_is_used_without_the_flag(self):
        jar = self.data / "code-health" / "tools" / "detekt-cli-1.23.8-all.jar"
        jar.parent.mkdir(parents=True)
        jar.write_bytes(b"PK")
        state = self.resolve(False)
        self.assertTrue(state["available"])
        self.assertFalse(state["installed_by_us"])

    def test_the_real_verifier_wants_a_jar_that_reports_its_version(self):
        junk = self.write("junk.jar", "not a zip")
        with self.assertRaises(ValueError):
            REAL_VERIFY_DETEKT(junk, "1.23.8")
        jar = self.root / "good.jar"
        with zipfile.ZipFile(str(jar), "w") as bundle:
            bundle.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        self.patch(L._externals, "_run", lambda argv, timeout=None, cwd=None: fake_proc(0, "1.23.8\n"))
        REAL_VERIFY_DETEKT(jar, "1.23.8")
        self.patch(L._externals, "_run", lambda argv, timeout=None, cwd=None: fake_proc(0, "1.0.0\n"))
        with self.assertRaises(ValueError):
            REAL_VERIFY_DETEKT(jar, "1.23.8")
        self.patch(L._externals, "_run", lambda argv, timeout=None, cwd=None: None)
        with self.assertRaises(ValueError):
            REAL_VERIFY_DETEKT(jar, "1.23.8")


    def test_detekt_2_comes_from_maven_central(self):
        # hh-android moved to 2.0.0-alpha.6 (group dev.detekt); its CLI jar is
        # published to Maven Central.
        self.write("gradle/libs.versions.toml", '[versions]\nstaticAnalysis-detekt = "2.0.0-alpha.6"\n')
        seen = []
        self.patch(L, "_download", lambda url, dest, timeout=600: (
            seen.append(url), Path(dest).write_bytes(b"PK")))
        state = self.resolve(True)
        self.assertTrue(state["available"], state["reason"])
        self.assertEqual(state["version"], "2.0.0-alpha.6")
        self.assertEqual(seen, ["https://repo1.maven.org/maven2/dev/detekt/detekt-cli/"
                                "2.0.0-alpha.6/detekt-cli-2.0.0-alpha.6-all.jar"])

    def test_an_unknown_major_version_is_refused_with_the_version_in_the_reason(self):
        self.write("gradle/libs.versions.toml", '[versions]\nstaticAnalysis-detekt = "3.0.0"\n')
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded"))
        state = self.resolve(True)
        self.assertFalse(state["available"])
        self.assertEqual(state["version"], "3.0.0")
        self.assertIn("3.0.0", state["reason"])
        self.assertIn("not supported", state["reason"])

    def test_missing_jar_without_the_flag_is_unavailable(self):
        self.patch(L, "_download", lambda *a, **k: self.fail("downloaded"))
        state = self.resolve(False)
        self.assertFalse(state["available"])
        self.assertIn("1.23.8", state["reason"])
        self.assertEqual(state["source"], "gradle/libs.versions.toml")

    def test_download_goes_to_a_part_file_and_is_renamed_when_verified(self):
        seen = []

        def fake_download(url, destination, timeout=600):
            seen.append((url, destination, timeout))
            Path(destination).write_bytes(b"PK jar")

        self.patch(L, "_download", fake_download)
        state = self.resolve(True)
        jar = self.data / "code-health" / "tools" / "detekt-cli-1.23.8-all.jar"
        self.assertTrue(state["available"], state["reason"])
        self.assertEqual((state["bin"], state["installed_by_us"]), (str(jar), True))
        self.assertEqual(seen[0][0], "https://github.com/detekt/detekt/releases/download/"
                                     "v1.23.8/detekt-cli-1.23.8-all.jar")
        self.assertNotEqual(seen[0][1], str(jar))
        self.assertEqual(seen[0][2], 600)
        self.assertEqual(self.verified[0][1], "1.23.8")
        self.assertEqual(self.verified[0][0], seen[0][1], "verified the part file, not the final one")
        self.assertEqual([p.name for p in jar.parent.iterdir()], [jar.name])


class PublishedDigestTests(PatchCase):
    def test_maven_central_publishes_a_sha1_next_to_the_jar(self):
        seen = []
        sha1 = "543c524afee8f40330b4bf66e760cb141accb87a"
        self.patch(L, "_fetch_text", lambda url: (seen.append(url), sha1 + "  x.jar\n")[1])
        url = "https://repo1.maven.org/maven2/dev/detekt/detekt-cli/2.0.0/detekt-cli-2.0.0-all.jar"
        self.assertEqual(REAL_PUBLISHED_DIGEST(url), ("sha1", sha1))
        self.assertEqual(seen, [url + ".sha1"])
        # A 404 page in place of the checksum is an error, not "no checksum".
        self.patch(L, "_fetch_text", lambda url: "<html>Not Found</html>")
        with self.assertRaises(ValueError):
            REAL_PUBLISHED_DIGEST(url)

    def test_a_github_release_asset_gives_its_sha256_digest(self):
        seen = []

        def api(url, timeout=None):
            seen.append(url)
            return {"assets": [{"name": "other.zip", "digest": "sha256:aa"},
                               {"name": "portable_swiftlint.zip", "digest": "sha256:c59a"}]}

        self.patch(L._externals, "_http_json", api)
        url = "https://github.com/realm/SwiftLint/releases/download/0.63.2/portable_swiftlint.zip"
        self.assertEqual(REAL_PUBLISHED_DIGEST(url), ("sha256", "c59a"))
        self.assertEqual(seen, ["https://api.github.com/repos/realm/SwiftLint/releases/tags/0.63.2"])

    def test_an_asset_without_a_digest_is_unpublished(self):
        # detekt 1.23.8 was released before GitHub computed asset digests.
        self.patch(L._externals, "_http_json", lambda url, timeout=None: {
            "assets": [{"name": "detekt-cli-1.23.8-all.jar", "digest": None}]})
        url = "https://github.com/detekt/detekt/releases/download/v1.23.8/detekt-cli-1.23.8-all.jar"
        self.assertEqual(REAL_PUBLISHED_DIGEST(url), (None, None))


# --------------------------------------------------------------- suppressions

class SuppressionScanTests(unittest.TestCase):
    def test_swift_disable_forms_count_per_rule(self):
        text = (
            "// swiftlint:disable function_body_length\n"
            "// swiftlint:disable:next force_cast identifier_name\n"
            "let a = b as! C // swiftlint:disable:this force_cast\n"
            "// swiftlint:disable:previous line_length\n"
            "/* swiftlint:disable type_body_length */\n"
            "// swiftlint:disable all\n"
            "// swiftlint:enable function_body_length\n"
            "// swiftlint:disable:next cyclomatic_complexity - the switch is flat\n")
        self.assertEqual(L.swift_suppressions(text), {
            "function_body_length": 1, "force_cast": 2, "identifier_name": 1,
            "line_length": 1, "type_body_length": 1, "all": 1, "cyclomatic_complexity": 1})

    def test_swift_text_that_only_mentions_swiftlint_is_not_a_suppression(self):
        self.assertEqual(L.swift_suppressions("// run swiftlint to check\n// swiftlint:enable all\n"), {})

    def test_kotlin_file_suppress_with_several_ids(self):
        text = '@file:Suppress("MaxLineLength", "LargeClass")\n\npackage a\n'
        self.assertEqual(L.kotlin_suppressions(text), {"MaxLineLength": 1, "LargeClass": 1})

    def test_kotlin_and_java_annotation_forms(self):
        text = (
            '@Suppress("UNCHECKED_CAST")\nfun a() {}\n'
            '@Suppress(names = ["LongMethod", "ComplexMethod"])\nfun b() {}\n'
            '@Suppress(\n    "NestedBlockDepth",\n    "ReturnCount"\n)\nfun c() {}\n'
            '@SuppressLint("NewApi")\nclass D\n'
            '@SuppressWarnings({"unchecked", "rawtypes"})\nclass E {}\n'
            '@field:Suppress("DEPRECATION")\nval f = 1\n'
            '@Suppress("detekt:LongParameterList")\nfun g() {}\n')
        self.assertEqual(L.kotlin_suppressions(text), {
            "UNCHECKED_CAST": 1, "LongMethod": 1, "ComplexMethod": 1, "NestedBlockDepth": 1,
            "ReturnCount": 1, "NewApi": 1, "unchecked": 1, "rawtypes": 1, "DEPRECATION": 1,
            "LongParameterList": 1})

    def test_the_detekt_rule_set_prefix_names_the_same_rule(self):
        # hh-android writes both `detekt.LongMethod` (313) and `LongMethod` (69).
        text = ('@Suppress("detekt.LongMethod")\nfun a() {}\n'
                '@Suppress("LongMethod", "detekt:LongMethod")\nfun b() {}\n')
        self.assertEqual(L.kotlin_suppressions(text), {"LongMethod": 3})

    def test_an_annotation_with_a_constant_and_an_unrelated_string_gives_nothing(self):
        text = '@Suppress(SOME_CONSTANT)\nfun a() { println("x(") }\n'
        self.assertEqual(L.kotlin_suppressions(text), {})

    def test_a_paren_inside_a_string_does_not_end_the_argument_list(self):
        self.assertEqual(L.kotlin_suppressions('@Suppress("a)b", "C")\nfun f() {}\n'),
                         {"a)b": 1, "C": 1})

    def test_detekt_baseline_counts_entries_per_rule(self):
        text = ('<?xml version="1.0"?><SmellBaseline><ManuallySuppressedIssues/><CurrentIssues>'
                '<ID>LongMethod:A.kt:A$fun a()</ID><ID>LongMethod:B.kt:B$fun b()</ID>'
                '<ID>MagicNumber:A.kt:A$1</ID></CurrentIssues></SmellBaseline>')
        self.assertEqual(L.baseline_entries(text, "detekt"),
                         (3, {"LongMethod": 2, "MagicNumber": 1}))

    def test_android_lint_baseline_counts_issues_per_id(self):
        text = ('<?xml version="1.0" encoding="utf-8"?>\n<issues format="6" by="lint 8.1.0">\n'
                '    <issue\n        id="HardcodedText"\n        message="m">\n        <location file="a.xml"/>\n    </issue>\n'
                '    <issue id="HardcodedText" message="m"/>\n    <issue id="ContentDescription" message="m"/>\n'
                '</issues>')
        self.assertEqual(L.baseline_entries(text, "android-lint"),
                         (3, {"HardcodedText": 2, "ContentDescription": 1}))


class MeasureSuppressionsTests(TempRepoCase):
    def test_inventory_files_tests_and_baselines_are_scanned(self):
        self.write("ios/A.swift", "// swiftlint:disable function_body_length\nstruct A {}\n")
        self.write("ios/B.swift", "struct B {}\n")
        self.write("ios/Tests/ATests.swift", "// swiftlint:disable:next force_cast\nlet x = 1\n")
        self.write("ios/Gen.swift", "// Generated using Tool\n// swiftlint:disable all\nstruct G {}\n")
        self.write("droid/src/Main.kt", '@file:Suppress("A", "B")\npackage x\n@Suppress("A")\nfun f() {}\n')
        self.write("droid/src/Jv.java", '@SuppressWarnings("unchecked")\nclass Jv {}\n')
        self.write("rules/detekt-baseline.xml",
                   "<SmellBaseline><CurrentIssues><ID>LongMethod:A.kt:x</ID></CurrentIssues></SmellBaseline>")
        self.write("other/baseline.xml", "<root><ID>NotDetekt:1</ID></root>")
        self.write("droid/lint-baseline.xml", '<issues><issue id="NewApi" message="m"/></issues>')
        self.write("build/lint-baseline.xml", '<issues><issue id="Gen" message="m"/></issues>')
        tracked = D._walk(self.root)
        out = L.measure_suppressions(self.root, self.inventory(), tracked)
        self.assertEqual(out["inline"]["swiftlint"], {"force_cast": 1, "function_body_length": 1})
        self.assertEqual(out["inline"]["kotlin"], {"A": 2, "B": 1, "unchecked": 1})
        self.assertEqual(out["files_with_inline"], 4)
        self.assertEqual(out["baselines"], [
            {"path": "droid/lint-baseline.xml", "tool": "android-lint", "entries": 1,
             "by_rule": {"NewApi": 1}},
            {"path": "rules/detekt-baseline.xml", "tool": "detekt", "entries": 1,
             "by_rule": {"LongMethod": 1}}])


# ---------------------------------------------------------------- layer status

class LayerTests(PatchCase):
    """`measure_lint` with the tools replaced by fakes: the status logic."""

    AVAILABLE = {"available": True, "version": "1", "reason": None, "source": "x", "bin": "/x"}

    def setUp(self):
        super().setUp()
        self.swift_doc = {"ran": True, "version": "0.63.2", "source": "Mintfile",
                          "config": ".swiftlint.yml", "files_linted": 3, "violations": 1,
                          "by_rule": {"comma": 1}, "reason": None}
        self.swift_issue = {"tool": "swiftlint", "rule": "comma", "severity": "warning",
                            "file": "A.swift", "line": 2, "message": "m"}
        self.detekt_doc = {"ran": True, "version": "1.23.8", "source": "x", "config": "detekt.yml",
                           "baseline": None, "violations": 0, "by_rule": {},
                           "reason": "no type resolution: rules that need it did not run"}
        self.patch(L, "resolve_swiftlint", lambda root, tracked, install: dict(self.AVAILABLE))
        self.patch(L, "resolve_detekt", lambda root, tracked, install: dict(self.AVAILABLE))
        self.patch(L, "run_swiftlint",
                   lambda root, state, config: (dict(self.swift_doc), [dict(self.swift_issue)]))
        self.patch(L, "run_detekt", lambda root, state, found: (dict(self.detekt_doc), []))

    def layer(self, *files):
        for name in files:
            self.write(name, "x\n")
        self.write("A.swift", "struct A {}\n")
        return L.measure_lint(self.root, self.inventory())

    def test_nothing_configured_is_not_measured_and_touches_no_tool(self):
        self.patch(L, "resolve_swiftlint", lambda *a: self.fail("probed"))
        self.write("main.py", "x = 1\n")
        layer, tools = L.measure_lint(self.root, self.inventory())
        self.assertEqual(layer["status"], "not_measured")
        self.assertEqual(layer["reason"], "no platform linter configured (.swiftlint.yml, detekt config)")
        self.assertEqual(layer["issues"], [])
        self.assertEqual(tools, {})

    def test_swiftlint_alone_that_ran_is_measured(self):
        layer, tools = self.layer(".swiftlint.yml")
        self.assertEqual((layer["status"], layer["reason"]), ("measured", None))
        self.assertEqual(sorted(layer["linters"]), ["swiftlint"])
        self.assertEqual(sorted(tools), ["swiftlint"])
        self.assertEqual(layer["not_run"], [])

    def test_periphery_configured_makes_the_layer_partial_and_says_so(self):
        layer, _ = self.layer(".swiftlint.yml", ".periphery.yml")
        self.assertEqual(layer["status"], "partial")
        self.assertIn("Periphery (Swift dead code) needs an Xcode build and was not run",
                      layer["reason"])
        self.assertEqual(layer["not_run"],
                         ["Periphery (Swift dead code) needs an Xcode build and was not run"])

    def test_swiftlint_analyzer_rules_are_named_not_run_only_when_configured(self):
        # ios-apps' .swiftlint.yml has `analyzer_rules:`; a repository without
        # them must not read "analyzer rules were not run".
        layer, _ = self.layer()
        self.assertNotIn(L.SWIFTLINT_ANALYZER_REASON, layer["not_run"])
        self.write(".swiftlint.yml", "analyzer_rules:\n  - unused_import\n")
        layer, _ = L.measure_lint(self.root, self.inventory())
        self.assertIn(L.SWIFTLINT_ANALYZER_REASON, layer["not_run"])

    def test_android_lint_is_named_with_the_command(self):
        layer, _ = self.layer(".swiftlint.yml", "app/src/main/AndroidManifest.xml")
        self.assertEqual(layer["status"], "partial")
        self.assertIn("Android Lint needs a Gradle build and was not run (./gradlew lint)",
                      layer["reason"])

    def test_detekt_that_ran_without_plugin_rule_sets_is_partial(self):
        self.detekt_doc["reason"] = ("rule sets from detekt plugins were not run: ktlint; "
                                     "no type resolution: rules that need it did not run")
        layer, tools = self.layer("detekt.yml")
        self.assertEqual(layer["status"], "partial")
        self.assertIn("rule sets from detekt plugins were not run: ktlint", layer["reason"])
        self.assertEqual(sorted(tools), ["detekt"])

    def test_one_linter_not_run_makes_the_layer_partial_and_has_no_zero(self):
        self.detekt_doc = {"ran": False, "version": "2.0.0", "source": "x",
                           "config": "detekt.yml", "reason": "detekt 2.0.0 is not supported"}
        layer, _ = self.layer(".swiftlint.yml", "detekt.yml")
        self.assertEqual(layer["status"], "partial")
        self.assertIn("detekt: detekt 2.0.0 is not supported", layer["reason"])
        self.assertNotIn("violations", layer["linters"]["detekt"])
        self.assertEqual(layer["linters"]["swiftlint"]["violations"], 1)

    def test_every_configured_linter_not_run_is_not_measured(self):
        self.swift_doc = {"ran": False, "version": None, "source": "Mintfile",
                          "config": ".swiftlint.yml", "reason": "SwiftLint 0.63.2 is not installed"}
        self.patch(L, "run_swiftlint", lambda root, state, config: (dict(self.swift_doc), []))
        layer, _ = self.layer(".swiftlint.yml")
        self.assertEqual(layer["status"], "not_measured")
        self.assertIn("SwiftLint 0.63.2 is not installed", layer["reason"])
        self.assertNotIn("violations", layer["linters"]["swiftlint"])

    def test_android_manifest_only_is_not_measured_and_says_why(self):
        layer, tools = self.layer("app/src/main/AndroidManifest.xml")
        self.assertEqual(layer["status"], "not_measured")
        self.assertIn("Android Lint needs a Gradle build", layer["reason"])
        self.assertEqual(layer["linters"], {})
        self.assertEqual(tools, {})

    def test_issues_know_whether_their_file_is_source(self):
        self.write("Tests/ATests.swift", "struct T {}\n")
        self.swift_issue["file"] = "Tests/ATests.swift"
        layer, _ = self.layer(".swiftlint.yml")
        self.assertFalse(layer["issues"][0]["in_source"])
        self.swift_issue["file"] = "A.swift"
        layer, _ = self.layer(".swiftlint.yml")
        self.assertTrue(layer["issues"][0]["in_source"])

    def test_violations_count_source_and_the_rest_is_counted_apart(self):
        # hh-android: 71 of detekt's 76 issues sit in test resources that the
        # team's Gradle task excludes; "76 violations" is not what CI says.
        self.write("Tests/ATests.swift", "struct T {}\n")
        self.swift_doc.update(violations=2, by_rule={"comma": 1, "colon": 1})
        test_issue = dict(self.swift_issue, rule="colon", file="Tests/ATests.swift")
        self.patch(L, "run_swiftlint", lambda root, state, config: (
            dict(self.swift_doc), [dict(self.swift_issue), dict(test_issue)]))
        layer, _ = self.layer(".swiftlint.yml")
        doc = layer["linters"]["swiftlint"]
        self.assertEqual((doc["violations"], doc["by_rule"]), (1, {"comma": 1}))
        self.assertEqual((doc["outside_source"], doc["outside_source_by_rule"]), (1, {"colon": 1}))

    def test_the_layer_carries_the_suppressions(self):
        self.write("B.swift", "// swiftlint:disable file_length\n")
        layer, _ = self.layer(".swiftlint.yml")
        self.assertEqual(layer["suppressions"]["inline"]["swiftlint"], {"file_length": 1})
        self.assertEqual(layer["suppressions"]["files_with_inline"], 1)

    def test_the_provisioning_flag_reaches_the_resolvers(self):
        seen = []
        self.patch(L, "resolve_swiftlint",
                   lambda root, tracked, install: seen.append(install) or dict(self.AVAILABLE))
        self.write(".swiftlint.yml", "x: 1\n")
        self.write("A.swift", "struct A {}\n")
        L.measure_lint(self.root, self.inventory(), install_missing=True)
        L.measure_lint(self.root, self.inventory())
        self.assertEqual(seen, [True, False])


# -------------------------------------------------------------------- findings

def issue(tool="swiftlint", rule="comma", file="A.swift", line=1, severity="warning",
          message="m", in_source=True):
    return {"tool": tool, "rule": rule, "file": file, "line": line, "severity": severity,
            "message": message, "in_source": in_source}


class LintFindingTests(unittest.TestCase):
    def test_one_finding_per_tool_rule_and_file(self):
        layer = {"issues": [issue(line=9, message="second"), issue(line=2, message="first"),
                            issue(rule="line_length", line=3),
                            issue(tool="detekt", rule="comma", file="B.kt", line=4)]}
        out = F.lint_findings(layer)
        self.assertEqual([f["id"] for f in out], [
            "lint_issue:detekt:comma:B.kt", "lint_issue:swiftlint:comma:A.swift",
            "lint_issue:swiftlint:line_length:A.swift"])
        comma = out[1]
        self.assertEqual(comma, {
            "id": "lint_issue:swiftlint:comma:A.swift", "kind": "lint_issue", "layer": "L2",
            "level": "warn", "subject": {"file": "A.swift", "tool": "swiftlint", "rule": "comma"},
            "metric": "lint_issue", "value": 2, "threshold": None,
            "evidence": {"lines": [2, 9], "message": "first", "tool": "swiftlint", "rule": "comma"}})

    def test_the_id_does_not_carry_a_line_number(self):
        before = F.lint_findings({"issues": [issue(line=3)]})[0]["id"]
        after = F.lint_findings({"issues": [issue(line=300)]})[0]["id"]
        self.assertEqual(before, after)

    def test_tests_generated_and_excluded_files_are_not_findings(self):
        self.assertEqual(F.lint_findings({"issues": [issue(file="T.swift", in_source=False)]}), [])

    def test_any_error_makes_the_finding_hard(self):
        out = F.lint_findings({"issues": [issue(severity="warning"), issue(severity="error", line=5)]})
        self.assertEqual(out[0]["level"], "hard")
        self.assertEqual(out[0]["value"], 2)

    def test_evidence_keeps_the_first_ten_lines_only(self):
        out = F.lint_findings({"issues": [issue(line=n) for n in range(30, 0, -1)]})
        self.assertEqual(out[0]["evidence"]["lines"], list(range(1, 11)))
        self.assertEqual(out[0]["value"], 30)

    def test_a_layer_that_was_not_measured_gives_no_findings(self):
        self.assertEqual(F.lint_findings({"status": "not_measured", "reason": "x"}), [])

    def test_lint_is_a_layer_that_needs_no_survey_tool(self):
        self.assertIn("lint", F.LAYER_NAMES)
        self.assertEqual(F.tools_for({"lint"}), [])


# ------------------------------------------------------------ the whole script

def run_measure(root, *extra):
    proc = subprocess.run([sys.executable, str(MEASURE), "--repo", str(root)] + list(extra),
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError("measure.py exited %d: %s" % (proc.returncode, proc.stderr))
    return json.loads(proc.stdout)


class MeasureScriptTests(TempRepoCase):
    def test_a_repository_without_a_mobile_linter_stays_valid_and_has_no_lint_tools(self):
        self.write("main.py", "x = 1\n")
        doc = run_measure(self.root, "--layers", "lint")
        self.assertEqual(doc["layers"]["lint"]["status"], "not_measured")
        self.assertEqual(doc["layers"]["lint"]["reason"],
                         "no platform linter configured (.swiftlint.yml, detekt config)")
        self.assertNotIn("swiftlint", doc["tools"])
        self.assertNotIn("detekt", doc["tools"])
        self.assertEqual(doc["findings"], [])

    def test_a_configured_linter_that_is_missing_is_reported_not_zeroed(self):
        self.write(".swiftlint.yml", "line_length: 120\n")
        self.write("A.swift", "struct A {}\n")
        self.write("Mintfile", "realm/SwiftLint@9.99.9\n")
        env_data = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, env_data, True)
        env = dict(os.environ, XDG_DATA_HOME=env_data, PATH="/nonexistent")
        proc = subprocess.run([sys.executable, str(MEASURE), "--repo", str(self.root),
                               "--layers", "lint"], capture_output=True, text=True, env=env)
        doc = json.loads(proc.stdout)
        lint = doc["layers"]["lint"]
        self.assertEqual(lint["status"], "not_measured")
        self.assertNotIn("violations", lint["linters"]["swiftlint"])
        self.assertFalse(doc["tools"]["swiftlint"]["available"])
        self.assertIn("9.99.9", doc["tools"]["swiftlint"]["reason"])
        self.assertEqual(doc["findings"], [])


if __name__ == "__main__":
    unittest.main()
