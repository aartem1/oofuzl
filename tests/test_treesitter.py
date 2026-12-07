import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import load_package

load_package()
from code_health import treesitter as T  # noqa: E402


def _fake_python(directory, script):
    """An executable that stands in for the venv python: runs `script`
    (shell) and ignores its arguments."""
    path = Path(directory) / "fakepython"
    path.write_text("#!/bin/sh\n%s\n" % script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        env = {"XDG_DATA_HOME": self.home}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(T.PYTHON_ENV_OVERRIDE, None)

    def test_missing_venv_names_install_missing(self):
        state = T.resolve()
        self.assertFalse(state["available"])
        self.assertIn("--install-missing", state["reason"])
        self.assertIn("0.25.2", state["reason"])

    def test_old_python_is_a_reason_not_an_install_attempt(self):
        with mock.patch.object(T.sys, "version_info", (3, 9, 0)), \
                mock.patch.object(T, "_install") as install:
            state = T.resolve(install_missing=True)
        install.assert_not_called()
        self.assertFalse(state["available"])
        self.assertIn("3.10", state["reason"])

    def test_failed_install_is_a_reason_and_never_raises(self):
        with mock.patch.object(T, "_install", return_value="pip could not install it"):
            state = T.resolve(install_missing=True)
        self.assertFalse(state["available"])
        self.assertEqual(state["reason"], "pip could not install it")
        self.assertFalse(T.venv_dir().exists())

    def test_installed_venv_is_available_and_not_ours(self):
        python = T.venv_python()
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        python.chmod(0o755)
        state = T.resolve()
        self.assertTrue(state["available"])
        self.assertEqual(state["bin"], str(python))
        self.assertEqual(state["version"], "tree-sitter 0.25.2, kotlin 1.1.0, swift 0.7.4")
        self.assertFalse(state["installed_by_us"])

    def test_venv_path_carries_the_pinned_versions(self):
        self.assertEqual(T.venv_dir().name, "tree-sitter-0.25.2-kt1.1.0-sw0.7.4")

    def test_override_python_is_used_when_it_imports_the_packages(self):
        good = _fake_python(self.home, "exit 0")
        with mock.patch.dict(os.environ, {T.PYTHON_ENV_OVERRIDE: good}):
            state = T.resolve()
        self.assertTrue(state["available"])
        self.assertEqual(state["bin"], good)

    def test_override_python_that_cannot_import_is_a_reason(self):
        bad = _fake_python(self.home, "exit 1")
        with mock.patch.dict(os.environ, {T.PYTHON_ENV_OVERRIDE: bad}):
            state = T.resolve(install_missing=True)
        self.assertFalse(state["available"])
        self.assertIn(T.PYTHON_ENV_OVERRIDE, state["reason"])


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def state(self, script):
        return {"available": True, "bin": _fake_python(self.dir, script)}

    def test_unavailable_state_returns_its_reason(self):
        rows, reason = T.scan(self.dir, ["a.kt"], {"available": False, "reason": "no venv"})
        self.assertIsNone(rows)
        self.assertEqual(reason, "no venv")

    def test_only_kotlin_and_swift_paths_are_sent(self):
        # The fake scanner echoes the paths it receives on stdin as rows.
        script = ("while read p; do printf '{\"file\": \"%s\", \"functions\": []}\\n' \"$p\"; done")
        rows, reason = T.scan(self.dir, ["a.kt", "b.py", "c.kts", "d.swift", "e.java"],
                              self.state(script))
        self.assertIsNone(reason)
        self.assertEqual(sorted(rows), ["a.kt", "c.kts", "d.swift"])

    def test_no_kotlin_or_swift_paths_runs_nothing(self):
        rows, reason = T.scan(self.dir, ["a.py"], {"available": True, "bin": "/nonexistent"})
        self.assertEqual((rows, reason), ({}, None))

    def test_row_with_an_error_key_is_kept(self):
        script = "cat >/dev/null; echo '{\"file\": \"a.kt\", \"error\": \"gone\"}'"
        rows, reason = T.scan(self.dir, ["a.kt"], self.state(script))
        self.assertIsNone(reason)
        self.assertEqual(rows["a.kt"]["error"], "gone")

    def test_non_zero_exit_is_a_reason(self):
        rows, reason = T.scan(self.dir, ["a.kt"], self.state("cat >/dev/null; echo boom >&2; exit 3"))
        self.assertIsNone(rows)
        self.assertIn("exit 3", reason)
        self.assertIn("boom", reason)

    def test_unparseable_output_is_a_reason(self):
        rows, reason = T.scan(self.dir, ["a.kt"], self.state("cat >/dev/null; echo not-json"))
        self.assertIsNone(rows)
        self.assertIn("line 1", reason)

    def test_json_that_is_not_a_scan_row_is_a_reason(self):
        rows, reason = T.scan(self.dir, ["a.kt"], self.state("cat >/dev/null; echo '[1]'"))
        self.assertIsNone(rows)
        self.assertIn("not a scan row", reason)

    def test_missing_interpreter_is_a_reason(self):
        rows, reason = T.scan(self.dir, ["a.kt"], {"available": True, "bin": "/nonexistent/python"})
        self.assertIsNone(rows)
        self.assertTrue(reason)


_python = os.environ.get(T.PYTHON_ENV_OVERRIDE) or (
    str(T.venv_python()) if T.venv_python().is_file() else None)


@unittest.skipUnless(_python, "no tree-sitter python (set %s)" % T.PYTHON_ENV_OVERRIDE)
class RealScanTests(unittest.TestCase):
    def test_scans_kotlin_and_swift_files_through_the_real_scanner(self):
        root = Path(tempfile.mkdtemp())
        (root / "A.kt").write_text("fun f(x: Int) { if (x > 0) { println(x) } }\n", encoding="utf-8")
        (root / "B.swift").write_text("func g(_ x: Int) {\n    guard x > 0 else { return }\n}\n",
                                      encoding="utf-8")
        rows, reason = T.scan(root, ["A.kt", "B.swift"], {"available": True, "bin": _python})
        self.assertIsNone(reason)
        self.assertEqual([f["nesting"] for f in rows["A.kt"]["functions"]], [1])
        self.assertEqual([f["nesting"] for f in rows["B.swift"]["functions"]], [1])
        json.dumps(rows)  # plain data


if __name__ == "__main__":
    unittest.main()
