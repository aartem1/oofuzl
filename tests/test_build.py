"""The build layer (`measure.py --build`): temp clone, Android Lint, Periphery.

The Android Lint fixture is real lint 8.10.1 output from hh-android (511
module reports, `./gradlew --continue lint` in a temp clone), trimmed: the
`LintBaseline` and `UnknownIssueId` notes of `legacy/legacy-views` and the
`HardcodedText` error of `headhunter-demo`. File names in a report are
relative to the module.
"""

import os
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path

from helpers import load_package

load_package()
from code_health import build as B  # noqa: E402
from code_health import lint as L  # noqa: E402

REPORT = """<?xml version="1.0" encoding="UTF-8"?>
<issues format="6" by="lint 8.10.1">
    <issue
        id="LintBaseline"
        severity="Hint"
        message="34 errors were filtered out because they are listed in the baseline file, ../../build-logic/static-analysis-convention/rules/lint/lint-baseline.xml"
        category="Lint" priority="10" summary="Baseline Applied" explanation="x">
        <location file="../../build-logic/static-analysis-convention/rules/lint/lint-baseline.xml"/>
    </issue>
    <issue
        id="LintBaselineFixed"
        severity="Hint"
        message="551 errors/warnings were listed in the baseline file but not found in the project"
        category="Lint" priority="10" summary="Baselined Issues Fixed" explanation="x">
        <location file="../../build-logic/static-analysis-convention/rules/lint/lint-baseline.xml"/>
    </issue>
    <issue
        id="UnknownIssueId"
        severity="Hint"
        message="Unknown issue id &quot;AppMetricaSdkVersion&quot;"
        category="Lint" priority="1" summary="Unknown Lint Issue Id" explanation="x">
        <location file="../../build-logic/static-analysis-convention/rules/lint/lint-config.xml"/>
    </issue>
    <issue
        id="HardcodedText"
        severity="Error"
        message="Hardcoded string &quot;temp fragment&quot;, should use `@string` resource"
        category="Internationalization" priority="5" summary="Hardcoded text" explanation="x"
        errorLine1="    android:text=&quot;temp fragment&quot; />"
        errorLine2="    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~">
        <location
            file="src/main/res/layout/fragment_temp.xml"
            line="6"
            column="5"/>
    </issue>
</issues>
"""


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                    "commit.gpgsign=false"] + list(args), cwd=str(cwd), check=True,
                   capture_output=True)


class ParseAndroidLintTests(unittest.TestCase):
    def test_notes_are_counted_apart_and_paths_are_repo_relative(self):
        clone = Path("/r")
        issues, meta, version = B.parse_android_lint(
            REPORT, clone / "legacy" / "legacy-views", clone)
        self.assertEqual(version, "8.10.1")
        self.assertEqual(meta, {"baseline_filtered": 34, "unknown_issue_ids": 1})
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["rule"], "HardcodedText")
        self.assertEqual(issues[0]["severity"], "error")
        self.assertEqual(issues[0]["file"],
                         "legacy/legacy-views/src/main/res/layout/fragment_temp.xml")
        self.assertEqual(issues[0]["line"], 6)

    def test_not_a_lint_report_raises(self):
        with self.assertRaises(ValueError):
            B.parse_android_lint("<checkstyle/>", Path("/r/m"), Path("/r"))


class RunAndroidLintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.clone = self.tmp / "clone"
        self.clone.mkdir()
        (self.clone / "gradlew").write_text("#!/bin/sh\n")
        self.logs = self.tmp / "logs"
        self.logs.mkdir()
        sdk = self.tmp / "sdk"
        (sdk / "platforms").mkdir(parents=True)
        self.env = {"ANDROID_HOME": str(sdk)}

    def _runner(self, reports, log_text, code):
        calls = []

        def run(argv, cwd, env, timeout, log):
            calls.append((argv, env))
            for module, text in reports.items():
                folder = Path(cwd) / module / "build" / "reports"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "lint-results-debug.xml").write_text(text)
            Path(log).write_text(log_text)
            return code
        return run, calls

    def test_reports_of_every_module_and_failed_tasks(self):
        run, calls = self._runner(
            {"a": REPORT, "b/c": REPORT},
            "> Task :d:lintAnalyzeDebug FAILED\nExecution failed for task ':d:lintAnalyzeDebug'.\n",
            1)
        with unittest.mock.patch.dict(os.environ, self.env):
            doc, issues = B.run_android_lint(self.tmp, self.clone, self.logs, runner=run)
        self.assertTrue(doc["ran"])
        self.assertEqual(doc["reports"], 2)
        self.assertEqual(sorted(i["file"] for i in issues),
                         ["a/src/main/res/layout/fragment_temp.xml",
                          "b/c/src/main/res/layout/fragment_temp.xml"])
        self.assertEqual(doc["baseline_filtered"], 68)
        self.assertEqual(doc["tasks_failed"], [":d:lintAnalyzeDebug"])
        self.assertIn(":d:lintAnalyzeDebug", doc["reason"])
        argv, env = calls[0]
        self.assertIn("--no-scan", argv)
        self.assertIn("--continue", argv)
        self.assertEqual(env["ANDROID_HOME"], self.env["ANDROID_HOME"])

    def test_no_report_is_not_a_clean_result(self):
        run, _ = self._runner({}, "BUILD FAILED: SDK location not found", 1)
        with unittest.mock.patch.dict(os.environ, self.env):
            doc, issues = B.run_android_lint(self.tmp, self.clone, self.logs, runner=run)
        self.assertFalse(doc["ran"])
        self.assertNotIn("violations", doc)
        self.assertIn("SDK location not found", doc["reason"])
        self.assertEqual(issues, [])

    def test_no_wrapper_no_run(self):
        (self.clone / "gradlew").unlink()
        doc, _ = B.run_android_lint(self.tmp, self.clone, self.logs,
                                    runner=lambda *a: self.fail("ran without gradlew"))
        self.assertFalse(doc["ran"])
        self.assertIn("gradlew", doc["reason"])


class CloneTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.repo), True)
        _git(self.repo, "init", "-q")
        (self.repo / ".gitignore").write_text("Carthage/\nbuild/\n*.xcodeproj/\nDerived/\n")
        (self.repo / "a.txt").write_text("committed\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "c")
        (self.repo / "a.txt").write_text("dirty\n")
        for folder in ("Carthage/Build", "build/x", "App.xcodeproj", "Apps/Derived"):
            (self.repo / folder).mkdir(parents=True)
            (self.repo / folder / "f").write_text("1")

    def test_clone_holds_the_commit_not_the_working_copy(self):
        work, clone, reason = B.make_clone(self.repo)
        self.addCleanup(shutil.rmtree, str(work or self.repo / "none"), True)
        self.assertIsNone(reason)
        self.assertEqual((clone / "a.txt").read_text(), "committed\n")

    def test_only_prepared_dependency_folders_are_copied(self):
        self.assertEqual(B.prepared_dirs(self.repo), ["Carthage/"])
        work, clone, _ = B.make_clone(self.repo)
        self.addCleanup(shutil.rmtree, str(work), True)
        self.assertEqual(B.copy_prepared(self.repo, clone, ["Carthage/"]), ["Carthage"])
        self.assertTrue((clone / "Carthage" / "Build" / "f").is_file())
        self.assertTrue((self.repo / "Carthage" / "Build" / "f").is_file())


class MeasureLintBuildTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.repo), True)
        (self.repo / "app/src/main").mkdir(parents=True)
        (self.repo / "app/src/main/AndroidManifest.xml").write_text("<manifest/>")
        (self.repo / "app/src/main/A.kt").write_text("class A\n")
        self.tracked = ["app/src/main/AndroidManifest.xml", "app/src/main/A.kt"]
        self.inventory = types.SimpleNamespace(source=["app/src/main/A.kt"], tests=[])

    def test_without_build_android_lint_is_named_not_run(self):
        layer, _ = L.measure_lint(self.repo, self.inventory, tracked=self.tracked,
                                  builder=lambda *a: self.fail("built without --build"))
        self.assertIn(L.ANDROID_LINT_REASON, layer["not_run"])
        self.assertEqual(layer["status"], "not_measured")

    def test_with_build_its_issues_are_in_the_layer(self):
        issue = {"tool": "android_lint", "rule": "UseKtx", "severity": "warning",
                 "file": "app/src/main/A.kt", "line": 1, "message": "m"}
        doc = {"ran": True, "version": "8.10.1", "source": "gradlew lint (temp clone)",
               "reason": None}
        layer, tools = L.measure_lint(
            self.repo, self.inventory, tracked=self.tracked, build=True,
            builder=lambda repo, tracked, found: {"android_lint": (doc, [issue])})
        self.assertEqual(layer["not_run"], [])
        self.assertEqual(layer["status"], "measured")
        self.assertEqual(layer["linters"]["android_lint"]["violations"], 1)
        self.assertEqual(tools["android_lint"]["version"], "8.10.1")

    def test_failed_build_is_not_measured_with_its_reason(self):
        doc = {"ran": False, "reason": "build not run: git clone failed"}
        layer, _ = L.measure_lint(
            self.repo, self.inventory, tracked=self.tracked, build=True,
            builder=lambda *a: {"android_lint": (doc, [])})
        self.assertEqual(layer["status"], "not_measured")
        self.assertIn("git clone failed", layer["reason"])


class PeripheryTests(unittest.TestCase):
    def test_version_comes_from_the_mintfile(self):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(repo), True)
        (repo / "Mintfile").write_text("realm/SwiftLint@0.63.2\nperipheryapp/periphery@3.2.0\n")
        self.assertEqual(B.periphery_version(repo, ["Mintfile"]), "3.2.0")

    def test_no_runner_is_an_honest_reason(self):
        with unittest.mock.patch.object(B.shutil, "which", return_value=None):
            argv, reason = B.periphery_argv("3.2.0")
        self.assertIsNone(argv)
        self.assertIn("3.2.0", reason)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
