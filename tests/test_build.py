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
import sys
import time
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

    def test_fallback_copy_after_a_failed_clone_copy_does_not_nest(self):
        work, clone, _ = B.make_clone(self.repo)
        self.addCleanup(shutil.rmtree, str(work), True)
        real, calls = B._externals._run, []

        def run(argv, timeout=None, cwd=None):
            calls.append(argv)
            if len(calls) == 1:             # `cp -cR` stopped half way
                Path(argv[-1]).mkdir(parents=True)
                (Path(argv[-1]) / "partial").write_text("1")
                return subprocess.CompletedProcess(argv, 1, "", "cp: clonefile failed")
            return real(argv, timeout=timeout, cwd=cwd)
        with unittest.mock.patch.object(B._externals, "_run", run):
            self.assertEqual(B.copy_prepared(self.repo, clone, ["Carthage/"]), ["Carthage"])
        self.assertEqual(len(calls), 2)
        self.assertTrue((clone / "Carthage" / "Build" / "f").is_file())
        self.assertFalse((clone / "Carthage" / "Carthage").exists())
        self.assertFalse((clone / "Carthage" / "partial").exists())


class MeasureBuildTests(unittest.TestCase):
    """`measure_build` around the linters: the commit it built, errors."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.repo), True)
        _git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("committed\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "c")
        self.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.repo),
                                   capture_output=True, text=True).stdout.strip()

    def build(self, **kw):
        lint_doc = {"ran": True, "version": "8.10.1", "reason": None}
        with unittest.mock.patch.object(B, "run_android_lint",
                                        lambda *a: (dict(lint_doc), [])):
            return B.measure_build(self.repo, [], {"android_lint": True}, **kw)

    def test_uncommitted_changes_are_named_with_the_commit_built(self):
        (self.repo / "a.txt").write_text("dirty\n")
        doc = self.build()["android_lint"][0]
        self.assertIn("built from commit %s" % self.head[:12], doc["reason"])
        self.assertIn("uncommitted changes are not in the build", doc["reason"])

    def test_a_clean_checkout_has_no_note(self):
        (self.repo / "untracked.txt").write_text("not in git\n")
        self.assertIsNone(self.build()["android_lint"][0]["reason"])

    def test_an_os_error_is_a_reason_not_an_exception(self):
        with unittest.mock.patch.object(B.tempfile, "mkdtemp",
                                        side_effect=OSError(28, "No space left on device")):
            result = self.build()
        doc, issues = result["android_lint"]
        self.assertFalse(doc["ran"])
        self.assertIn("No space left on device", doc["reason"])
        self.assertEqual(issues, [])

    def test_install_missing_reaches_periphery(self):
        seen = {}

        def periphery(repo_root, clone, tracked, log_dir, runner=None, install_missing=False):
            seen["install_missing"] = install_missing
            return {"ran": False, "reason": "x"}, []
        with unittest.mock.patch.object(B, "run_periphery", periphery):
            B.measure_build(self.repo, [], {"periphery": True}, install_missing=True)
        self.assertEqual(seen, {"install_missing": True})


class ProcessGroupTests(unittest.TestCase):
    """A timeout kills what the build started, not only the direct child."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def assert_grandchild_dead(self):
        pid = int((self.tmp / "pid").read_text())
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, 9)
        self.fail("the grandchild outlived the timeout")

    def argv(self):
        return ["sh", "-c", "sleep 30 & echo $! > pid; wait"]

    def test_run_logged_kills_the_whole_group(self):
        code = B._run_logged(self.argv(), self.tmp, dict(os.environ), 1, self.tmp / "log")
        self.assertIsNone(code)
        self.assert_grandchild_dead()

    def test_run_to_kills_the_whole_group(self):
        code = B._run_to(self.argv(), self.tmp, dict(os.environ), 1, self.tmp / "out",
                         self.tmp / "log", B._run_logged)
        self.assertIsNone(code)
        self.assert_grandchild_dead()

    def test_sigterm_to_measure_kills_the_group_too(self):
        # The build runs in a session of its own, so a caller that stops
        # measure.py with SIGTERM no longer reaches Gradle by process group.
        script = self.tmp / "run.py"
        script.write_text(
            "import os, sys\nsys.path.insert(0, %r)\nfrom code_health import build as B\n"
            "B._run_logged(%r, %r, dict(os.environ), 60, %r)\n"
            % (str(Path(B.__file__).parents[1]), self.argv(), str(self.tmp),
               str(self.tmp / "log")))
        proc = subprocess.Popen([sys.executable, str(script)])
        for _ in range(100):
            if (self.tmp / "pid").is_file() and (self.tmp / "pid").read_text().strip():
                break
            time.sleep(0.05)
        proc.terminate()
        proc.wait(timeout=10)
        self.assert_grandchild_dead()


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
            builder=lambda repo, tracked, found, **kw: {"android_lint": (doc, [issue])})
        self.assertEqual(layer["not_run"], [])
        self.assertEqual(layer["status"], "measured")
        self.assertEqual(layer["linters"]["android_lint"]["violations"], 1)
        self.assertEqual(tools["android_lint"]["version"], "8.10.1")

    def test_failed_build_is_not_measured_with_its_reason(self):
        doc = {"ran": False, "reason": "build not run: git clone failed"}
        layer, _ = L.measure_lint(
            self.repo, self.inventory, tracked=self.tracked, build=True,
            builder=lambda *a, **kw: {"android_lint": (doc, [])})
        self.assertEqual(layer["status"], "not_measured")
        self.assertIn("git clone failed", layer["reason"])

    def test_install_missing_reaches_the_builder(self):
        seen = {}

        def builder(repo, tracked, found, install_missing=False):
            seen["install_missing"] = install_missing
            return {}
        L.measure_lint(self.repo, self.inventory, tracked=self.tracked, build=True,
                       install_missing=True, builder=builder)
        self.assertEqual(seen, {"install_missing": True})

    def test_with_build_periphery_alone_names_nothing_not_run(self):
        (self.repo / ".periphery.yml").write_text("x\n")
        doc = {"ran": True, "version": "3.2.0", "reason": None}
        layer, _ = L.measure_lint(
            self.repo, self.inventory, tracked=self.tracked + [".periphery.yml"], build=True,
            builder=lambda *a, **kw: {"periphery": (doc, [])})
        self.assertEqual(layer["not_run"], [])
        self.assertEqual(layer["status"], "measured")
        self.assertIn("xcodebuild", L.SWIFTLINT_ANALYZER_REASON)
        self.assertIn("xcodebuild", L.SWIFTLINT_ANALYZER_REASON)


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

    def mint(self, installed, install_missing):
        calls = []

        def run(argv, timeout=None, cwd=None):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0 if installed else 1,
                                               "/x/periphery\n" if installed else "", "")
        which = lambda name: "/opt/homebrew/bin/mint" if name == "mint" else None  # noqa: E731
        with unittest.mock.patch.object(B.shutil, "which", which), \
                unittest.mock.patch.object(B._externals, "_run", run):
            return B.periphery_argv("3.2.0", install_missing=install_missing), calls

    def test_mint_does_not_build_periphery_without_install_missing(self):
        (argv, reason), calls = self.mint(installed=False, install_missing=False)
        self.assertIsNone(argv)
        self.assertEqual(reason, "periphery 3.2.0 is not installed in mint; --install-missing "
                                 "lets mint build it")
        self.assertEqual(calls, [["mint", "which", "peripheryapp/periphery@3.2.0"]])

    def test_mint_runs_an_installed_or_allowed_periphery(self):
        run_argv = ["mint", "run", "peripheryapp/periphery@3.2.0", "periphery"]
        self.assertEqual(self.mint(installed=True, install_missing=False)[0], (run_argv, None))
        self.assertEqual(self.mint(installed=False, install_missing=True)[0], (run_argv, None))


class RunPeripheryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        patcher = unittest.mock.patch.object(B, "periphery_argv",
                                             lambda version, install_missing=False:
                                             (["periphery"], None))
        patcher.start()
        self.addCleanup(patcher.stop)

    def scan(self, stdout, code):
        def run(argv, cwd, env, timeout, out):
            Path(out).write_text(stdout)
            return code
        return B.run_periphery(self.tmp, self.tmp, [], self.tmp, runner=run)

    def test_strict_exit_with_json_results_is_a_result(self):
        # `strict: true` in .periphery.yml exits 1 when it finds unused code.
        out = '[{"kind": "function", "name": "f()", "hints": ["unused"], ' \
              '"location": "%s/A.swift:3:5"}]' % self.tmp
        doc, issues = self.scan(out, 1)
        self.assertTrue(doc["ran"])
        self.assertEqual(doc["violations"], 1)
        self.assertEqual(issues[0]["file"], "A.swift")
        self.assertEqual(issues[0]["line"], 3)

    def test_verbose_log_lines_before_the_json_are_skipped(self):
        out = ('[version] 3.2.0\n[xcode:workspace] Loading HH.xcworkspace\n[\n  {"kind": "class", '
               '"name": "Old", "hints": ["unused"], "location": "%s/B.swift:7:1"}\n]\n' % self.tmp)
        doc, issues = self.scan(out, 0)
        self.assertTrue(doc["ran"])
        self.assertEqual([(i["file"], i["line"]) for i in issues], [("B.swift", 7)])

    def test_failure_without_json_is_a_reason(self):
        doc, issues = self.scan("", 1)
        self.assertFalse(doc["ran"])
        self.assertIn("exit 1", doc["reason"])
        self.assertEqual(issues, [])


_TOO_LOW = (
    "Pods.xcodeproj: error: The iOS Simulator deployment target 'IPHONEOS_DEPLOYMENT_TARGET' is "
    "set to 13.0, but the range of supported deployment target versions is 15.0 to 27.2.x. "
    "(in target 'AppMetrica' from project 'AppMetrica')\n"
    "swift-syntax.xcodeproj: error: The macOS deployment target 'MACOSX_DEPLOYMENT_TARGET' is set "
    "to 10.15, but the range of supported deployment target versions is 12.0 to 27.2.x. "
    "(in target 'SwiftCompilerPlugin' from project 'swift-syntax')\n"
    "** TEST BUILD FAILED **\n")


class DeploymentTargetTests(unittest.TestCase):
    def setUp(self):
        self.clone = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.clone), True)
        project = self.clone / "Apps" / "App.xcodeproj"
        project.mkdir(parents=True)
        (project / "project.pbxproj").write_text(
            "IPHONEOS_DEPLOYMENT_TARGET = 16.0;\nIPHONEOS_DEPLOYMENT_TARGET = 13.0;\n")

    def test_raises_to_the_highest_target_the_projects_use(self):
        # A build setting on the command line applies to every target: the
        # floor of the installed Xcode alone (15.0) would lower the app's 16.0.
        self.assertEqual(B.deployment_overrides(_TOO_LOW, self.clone),
                         {"IPHONEOS_DEPLOYMENT_TARGET": "16.0",
                          "MACOSX_DEPLOYMENT_TARGET": "12.0"})

    def test_a_warning_raises_nothing(self):
        # Xcode 16 and older print the same words as a warning; the scan
        # failed for another reason, and a 3-hour rerun would fail the same.
        log = ("Pods.xcodeproj: warning: The iOS Simulator deployment target "
               "'IPHONEOS_DEPLOYMENT_TARGET' is set to 11.0, but the range of supported "
               "deployment target versions is 12.0 to 18.2.99. (in target 'Pod')\n"
               "A.swift:1:1: error: cannot find 'foo' in scope\n")
        self.assertEqual(B.deployment_overrides(log, self.clone), {})

    def test_third_party_checkouts_do_not_set_the_value(self):
        example = self.clone / "Carthage" / "Checkouts" / "Lib" / "Example.xcodeproj"
        example.mkdir(parents=True)
        (example / "project.pbxproj").write_text("IPHONEOS_DEPLOYMENT_TARGET = 18.0;\n")
        spm = self.clone / "Tuist" / ".build" / "checkouts" / "Pkg" / "Demo.xcodeproj"
        spm.mkdir(parents=True)
        (spm / "project.pbxproj").write_text("IPHONEOS_DEPLOYMENT_TARGET = 18.0;\n")
        self.assertEqual(B.deployment_overrides(_TOO_LOW, self.clone)
                         ["IPHONEOS_DEPLOYMENT_TARGET"], "16.0")

    def test_other_failures_raise_nothing(self):
        self.assertEqual(B.deployment_overrides("error: no such module 'Foo'\n", self.clone), {})

    def test_scan_retries_once_with_raised_targets(self):
        calls = []

        def run(argv, cwd, env, timeout, out):
            calls.append(argv)
            if len(calls) == 1:
                Path(out).with_name("periphery.log").write_text(_TOO_LOW)
                # `verbose: true` (ios-apps) logs to stdout before any JSON.
                Path(out).write_text("[version] 3.2.0\n[shell] xcodebuild -version\n")
                return 1
            Path(out).write_text("[]")
            return 0
        with unittest.mock.patch.object(B, "periphery_argv",
                                        lambda version, install_missing=False:
                                        (["periphery"], None)):
            doc, issues = B.run_periphery(self.clone, self.clone, [], self.clone, runner=run)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][-2:], ["IPHONEOS_DEPLOYMENT_TARGET=16.0",
                                         "MACOSX_DEPLOYMENT_TARGET=12.0"])
        self.assertTrue(doc["ran"])
        self.assertEqual(doc["build_settings"], {"IPHONEOS_DEPLOYMENT_TARGET": "16.0",
                                                 "MACOSX_DEPLOYMENT_TARGET": "12.0"})
        self.assertIn("deployment target", doc["note"])


class ScanFailureReasonTests(unittest.TestCase):
    def test_reason_names_the_compile_error_and_the_pinned_xcode(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(tmp), True)
        (tmp / ".xcode-version").write_text("26.2\n")
        error = ("%s/Tuist/.build/checkouts/Levitan/Sources/Hosting.swift:26:57: error: "
                 "Expected type (in target 'Levitan' from project 'Levitan')" % tmp)

        def run(argv, cwd, env, timeout, out):
            Path(out).with_name("periphery.log").write_text(
                error + "\n" + error + "\n" + "x" * 5000 + "\n** TEST BUILD FAILED **\n")
            Path(out).write_text("[version] 3.2.0\n")
            return 1

        def xcode(argv, timeout=None, cwd=None):
            return subprocess.CompletedProcess(argv, 0, "Xcode 27.2\nBuild version 27B52\n", "")
        with unittest.mock.patch.object(B, "periphery_argv",
                                        lambda version, install_missing=False:
                                        (["periphery"], None)), \
                unittest.mock.patch.object(B._externals, "_run", xcode):
            doc, _ = B.run_periphery(tmp, tmp, [], tmp, runner=run)
        self.assertFalse(doc["ran"])
        self.assertIn("Tuist/.build/checkouts/Levitan/Sources/Hosting.swift:26:57: error: "
                      "Expected type", doc["reason"])
        self.assertIn("Xcode 27.2, the repository pins 26.2 (.xcode-version)", doc["reason"])
        self.assertEqual(doc["reason"].count("Expected type"), 1)


class XcodeMismatchTests(unittest.TestCase):
    def mismatch(self, pinned, reported):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(tmp), True)
        (tmp / ".xcode-version").write_text(pinned + "\n")
        run = lambda argv, timeout=None, cwd=None: subprocess.CompletedProcess(  # noqa: E731
            argv, 0, "Xcode %s\nBuild version 1\n" % reported, "")
        with unittest.mock.patch.object(B._externals, "_run", run):
            return B._xcode_mismatch(tmp)

    def test_trailing_zero_is_the_same_version(self):
        self.assertIsNone(self.mismatch("26.2.0", "26.2"))
        self.assertIsNone(self.mismatch("26.2", "26.2.0"))
        self.assertIn("pins 26.2", self.mismatch("26.2", "27.2"))


def _fake_tuist(folder, version):
    """A `tuist` script that reports `version`, like `tuist version` does."""
    folder.mkdir(parents=True, exist_ok=True)
    binary = folder / "tuist"
    binary.write_text("#!/bin/sh\necho %s\n" % version)
    binary.chmod(0o755)
    return binary


class TuistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        patcher = unittest.mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tools = self.tmp / "data" / "code-health" / "tools"
        self.path_tuist = _fake_tuist(self.tmp / "bin", "4.212.0")
        which = lambda name: str(self.path_tuist) if name == "tuist" else None  # noqa: E731
        patcher = unittest.mock.patch.object(B.shutil, "which", which)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pinned_tuist_in_the_tools_folder_wins_over_path(self):
        pinned = _fake_tuist(self.tools / "tuist-4.49.1", "4.49.1")
        binary, installed, note = B.resolve_tuist("4.49.1")
        self.assertEqual((binary, installed, note), (str(pinned), "4.49.1", None))

    def test_a_pinned_value_that_is_not_a_version_never_becomes_a_path(self):
        _fake_tuist(self.tools / "tuist-4.49.1", "4.49.1")
        outside = _fake_tuist(self.tmp / "repo", "4.49.1/../../../../repo")
        binary, _, _ = B.resolve_tuist("4.49.1/../../../../repo")
        self.assertNotEqual(binary, str(outside))
        self.assertEqual(binary, str(self.path_tuist))

    def test_mismatch_without_install_missing_names_the_flag(self):
        binary, installed, note = B.resolve_tuist("4.49.1")
        self.assertEqual((binary, installed), (str(self.path_tuist), "4.212.0"))
        self.assertIn("--install-missing", note)

    def release(self, published):
        """Patch the network: tuist.zip holds a script reporting 4.49.1, and
        SHASUMS256.txt lists `published` in the release's `./tuist.zip` format."""
        stage = self.tmp / "zip"
        _fake_tuist(stage, "4.49.1")
        archive = self.tmp / "tuist.zip"
        subprocess.run(["zip", "-q", "-r", str(archive), "tuist"], cwd=str(stage), check=True)
        digest = __import__("hashlib").sha256(archive.read_bytes()).hexdigest()
        sums = "%s ./tuist.zip\n" % (published or digest)
        fetched = []

        def download(url, destination, timeout=None):
            fetched.append(url)
            if url.endswith("/SHASUMS256.txt"):
                Path(destination).write_text(sums)
            else:
                shutil.copyfile(str(archive), destination)
        return unittest.mock.patch.object(B._lint, "_download", download), fetched

    def test_install_missing_downloads_the_pinned_tuist_checked_by_shasums(self):
        patch, fetched = self.release(None)
        with patch:
            binary, installed, note = B.resolve_tuist("4.49.1", install_missing=True)
        self.assertEqual(binary, str(self.tools / "tuist-4.49.1" / "tuist"))
        self.assertEqual(installed, "4.49.1")
        self.assertIsNone(note)
        self.assertEqual(fetched[0], "https://github.com/tuist/tuist/releases/download/"
                                     "4.49.1/SHASUMS256.txt")

    def test_checksum_mismatch_installs_nothing(self):
        patch, _ = self.release("0" * 64)
        with patch:
            binary, installed, note = B.resolve_tuist("4.49.1", install_missing=True)
        self.assertEqual(binary, str(self.path_tuist))
        self.assertIn("checksum mismatch", note)
        self.assertFalse((self.tools / "tuist-4.49.1").exists())


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
