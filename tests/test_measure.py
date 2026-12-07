"""The cross-layer status contract.

Every module in this package passes its own tests. The defects that survived
sixteen clean per-task reviews all lived in the seams BETWEEN them: a layer
assembled from another layer's rows, reporting `measured` because *its own*
tool ran, while the layer it consumed had nothing to give it. That is the one
thing this design forbids everywhere else -- a confident zero.

The contract, asserted directly below:

    no layer may report `status: "measured"` with no results at all while a
    layer it consumes is not `measured`.

The end-to-end test runs the real `measure.py` over a real git repository with
lizard forced absent, which is the cheapest way to make `size` not-measured
while `churn` and `imports` still are.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import PLUGIN_ROOT, load_package

load_package()
from code_health import dup as DUP        # noqa: E402
from code_health import findings as F     # noqa: E402
from code_health import treesitter as TS  # noqa: E402

MEASURE = PLUGIN_ROOT / "scripts" / "measure.py"

# Every result slot in the document, and the layers it is derived FROM.
# Per-slot rather than per-layer on purpose: `derived` bundles three metrics
# with three different dependencies, and a populated `edit_fanout` (which
# needs only churn) would otherwise mask an empty `hotspots` (which needs
# size) inside the same layer.
RESULT_DEPS = {
    "size": {"files": (), "functions": ()},
    "dup": {"near.clusters": ("size",), "exact": ()},
    "imports": {"cycles": (), "degree": ()},
    "dead": {"symbols": ()},
    "churn": {"files": ()},
    "derived": {"hotspots": ("size", "churn"),
                "symbol_collisions": ("imports",),
                "edit_fanout": ("churn",)},
    "comments": {"files": ()},
}


def _dig(layer, dotted):
    value = layer
    for part in dotted.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _git(root, *args):
    subprocess.run(["git", "-C", str(root)] + list(args),
                   check=True, capture_output=True)


def make_repo():
    root = Path(tempfile.mkdtemp())
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "a.py").write_text(
        "from . import b\n\n\ndef alpha(x):\n    return b.beta(x)\n", encoding="utf-8")
    (root / "pkg" / "b.py").write_text(
        "def beta(x):\n    if x:\n        return 1\n    return 0\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t",
         "commit", "-qm", "init")
    return root


def make_js_repo():
    root = Path(tempfile.mkdtemp())
    (root / "a.js").write_text("const b = require('./b');\nmodule.exports = b;\n",
                               encoding="utf-8")
    (root / "b.js").write_text("module.exports = function beta(x) { return x; };\n",
                               encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t",
         "commit", "-qm", "init")
    return root


def run_measure(root, *extra, tree_sitter=None):
    """Lizard is always absent. tree-sitter is absent unless `tree_sitter`
    names its python: the plugin's own venv must not decide what a test sees."""
    env = dict(os.environ)
    env["CODE_HEALTH_LIZARD"] = "/nonexistent/lizard"
    env[TS.PYTHON_ENV_OVERRIDE] = tree_sitter or "/nonexistent/python"
    proc = subprocess.run(
        [sys.executable, str(MEASURE), "--repo", str(root)] + list(extra),
        capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise AssertionError("measure.py exited %d: %s" % (proc.returncode, proc.stderr))
    return json.loads(proc.stdout)


class BriefTests(unittest.TestCase):
    def test_brief_gives_totals_and_the_worst_findings_of_each_kind(self):
        # A full report ran to 34.6 MB and 9640 findings on one repository,
        # and the model grouped them with one-off commands every time.
        root = Path(tempfile.mkdtemp())
        for i, lines in enumerate((500, 1200, 900)):
            (root / ("f%d.py" % i)).write_text("x = 1\n" * lines, encoding="utf-8")
        out = Path(tempfile.mkdtemp()) / "full.json"
        brief = run_measure(root, "--layers", "size", "--out", str(out), "--brief", "2")
        full = json.loads(out.read_text())
        self.assertEqual(len([f for f in full["findings"] if f["kind"] == "file_too_long"]), 3)
        self.assertEqual(brief["counts"]["file_too_long"], {"hard": 2, "warn": 1})
        self.assertEqual([f["value"] for f in brief["findings"]["file_too_long"]], [1200, 900])
        self.assertEqual(brief["layers"]["size"]["status"], full["layers"]["size"]["status"])
        self.assertNotIn("functions", brief["layers"]["size"])


class HistoryTests(unittest.TestCase):
    def test_each_run_appends_one_line_that_answers_did_it_get_better(self):
        root = Path(tempfile.mkdtemp())
        (root / "a.py").write_text("x = 1\n" * 900, encoding="utf-8")
        history = Path(tempfile.mkdtemp()) / "history.jsonl"
        run_measure(root, "--layers", "size", "--history", str(history))
        (root / "a.py").write_text("x = 1\n" * 300, encoding="utf-8")
        run_measure(root, "--layers", "size", "--history", str(history))
        rows = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["counts"], {"file_too_long": {"hard": 1}})
        self.assertEqual(rows[1]["counts"], {})
        self.assertEqual([r["loc"] for r in rows], [900, 300])

    def test_line_is_recorded_only_after_the_audit_succeeded(self):
        # The audit compares with the previous run before Sonar is analysed,
        # but appends its own line only once the report exists: a run that
        # stopped on Sonar must not become the next audit's baseline.
        root = Path(tempfile.mkdtemp())
        (root / "a.py").write_text("x = 1\n", encoding="utf-8")
        tmp = Path(tempfile.mkdtemp())
        history, out = tmp / "history.jsonl", tmp / "measure.json"
        history.write_text(json.dumps({"tools": {"sonarqube": "26.8"}}) + "\n", encoding="utf-8")
        brief = run_measure(root, "--layers", "size", "--out", str(out), "--brief", "1",
                            "--compare-history", str(history),
                            "--tool", "sonarqube=26.11", "--tool", "sonar-scanner=8.5")
        self.assertEqual(brief["tool_changes"],
                         [{"tool": "sonarqube", "before": "26.8", "after": "26.11"}])
        self.assertEqual(len(history.read_text().splitlines()), 1)
        run_measure(root, "--record-history", str(history), "--from", str(out),
                    "--tool", "sonarqube=26.11", "--tool", "sonar-scanner=8.5")
        rows = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["tools"]["sonarqube"], "26.11")
        self.assertEqual(rows[1]["tools"]["sonar-scanner"], "8.5")
        self.assertEqual(rows[1]["loc"], 1)


class LayerStatusContractTests(unittest.TestCase):
    """One assertion, three defects. Before the honest-degradation fixes this
    failed on `derived`, which reported `measured` with `hotspots: []`
    because it received zero function rows from a `size` layer that had
    already declared itself `partial`."""

    @classmethod
    def setUpClass(cls):
        cls.doc = run_measure(make_repo())

    def assert_no_confident_zero(self, doc):
        layers = doc["layers"]
        for name, slots in RESULT_DEPS.items():
            layer = layers[name]
            for slot, deps in slots.items():
                broken = [d for d in deps if layers[d]["status"] != "measured"]
                if not broken or _dig(layer, slot):
                    continue
                where = "%s.%s" % (name, slot)
                because = ", ".join("%s is %s" % (d, layers[d]["status"]) for d in broken)
                self.assertIsNone(
                    _dig(layer, slot),
                    "%s is empty while %s -- 'not measured' must not look like zero"
                    % (where, because))
                self.assertNotEqual(
                    layer["status"], "measured",
                    "layer %r reports measured with nothing in %s while %s"
                    % (name, slot, because))

    def test_no_layer_claims_measured_on_an_unmeasured_dependency(self):
        self.assertEqual(self.doc["layers"]["size"]["status"], "partial",
                         "fixture is wrong: lizard was supposed to be absent")
        self.assert_no_confident_zero(self.doc)

    def test_every_layer_that_is_not_measured_says_why(self):
        for name, layer in self.doc["layers"].items():
            if layer["status"] != "measured":
                self.assertTrue(layer.get("reason"), name)

    def test_derived_declares_imports_as_a_dependency(self):
        """`measure_derived` reads `imports_layer["symbols"]`, so
        `--layers derived` without it silently produced no collisions --
        and `fix` step 3.1 runs exactly that, then skips any group whose
        findings are gone."""
        self.assertIn("imports", F.LAYER_DEPS["derived"])
        self.assertEqual(F.resolve_layers(["derived"]),
                         {"derived", "size", "churn", "imports"})


class JavaScriptOnlyRepoTests(LayerStatusContractTests):
    """The same contract where the *symbol table* is the missing dependency.

    A repository with no Python has no symbol table at all, so
    `symbol_collisions` must come back as "not measured" rather than as an
    empty list next to `derived.status: measured` -- and that holds whether or
    not madge is installed. With madge present the *import graph* is measured
    for JavaScript while the symbol table is still absent, which is exactly the
    case where an empty collision list would look like a clean result.
    """

    @classmethod
    def setUpClass(cls):
        cls.doc = run_measure(make_js_repo())

    def test_no_layer_claims_measured_on_an_unmeasured_dependency(self):
        layers = self.doc["layers"]
        self.assertIsNone(layers["derived"]["symbol_collisions"])
        self.assertFalse(layers["imports"].get("symbols"))
        self.assertNotIn("python", layers["imports"].get("languages_measured") or [])
        if layers["imports"]["status"] != "measured":
            self.assertTrue(layers["imports"].get("reason"))
        self.assert_no_confident_zero(self.doc)


def make_kotlin_repo_with_scripts():
    """hh-android in miniature: Kotlin code plus a couple of Python helper
    scripts. The Python pass ran, so `imports` and `dead` said `measured`
    over 32 scripts while 20267 Kotlin files went unmentioned."""
    root = Path(tempfile.mkdtemp())
    src = root / "app" / "src" / "main" / "java" / "ru" / "hh"
    src.mkdir(parents=True)
    (src / "Main.kt").write_text("package ru.hh\n\nfun main() {\n    println(1)\n}\n",
                                 encoding="utf-8")
    (src / "Util.kt").write_text("package ru.hh\n\nfun util(x: Int) = x + 1\n",
                                 encoding="utf-8")
    (src / "Legacy.java").write_text("class Legacy {}\n", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "tool.py").write_text("import os\n\n\ndef run():\n    return os.sep\n",
                                              encoding="utf-8")
    (root / "scripts" / "run.sh").write_text("echo hi\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t",
         "commit", "-qm", "init")
    return root


class UncoveredLanguageTests(unittest.TestCase):
    """A layer that measured one language must not read as measuring the
    repository when most of its code is in a language it cannot see."""

    @classmethod
    def setUpClass(cls):
        cls.doc = run_measure(make_kotlin_repo_with_scripts(),
                              "--layers", "imports,dead,derived")

    def test_import_layer_names_the_languages_it_did_not_measure(self):
        layer = self.doc["layers"]["imports"]
        self.assertEqual(layer["status"], "partial")
        self.assertEqual(layer["languages_not_measured"], {"java": 1, "kotlin": 2})
        self.assertIn("kotlin (2 files)", layer["reason"])

    def test_dead_code_layer_names_the_languages_it_did_not_measure(self):
        layer = self.doc["layers"]["dead"]
        self.assertNotEqual(layer["status"], "measured")
        self.assertEqual(layer["languages_not_measured"], {"java": 1, "kotlin": 2})
        self.assertIn("kotlin (2 files)", layer["reason"])

    def test_symbol_collisions_say_they_cover_python_only(self):
        layer = self.doc["layers"]["derived"]
        self.assertNotEqual(layer["status"], "measured")
        self.assertIn("kotlin", layer["reason"])

    def test_a_repository_with_no_measured_language_names_its_own(self):
        root = make_kotlin_repo_with_scripts()
        (root / "scripts" / "tool.py").unlink()
        _git(root, "add", "-A")
        _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t",
             "commit", "-qm", "no python")
        doc = run_measure(root, "--layers", "imports,dead")
        for name in ("imports", "dead"):
            self.assertEqual(doc["layers"][name]["status"], "not_measured")
            self.assertIn("kotlin (2 files)", doc["layers"][name]["reason"])


def _tree_sitter_python():
    override = os.environ.get(TS.PYTHON_ENV_OVERRIDE)
    if override:
        return override
    candidate = TS.venv_python()
    return str(candidate) if candidate.is_file() else None


@unittest.skipUnless(_tree_sitter_python(), "no tree-sitter python (set %s)"
                     % TS.PYTHON_ENV_OVERRIDE)
class KotlinScanTests(unittest.TestCase):
    """The same miniature with tree-sitter: Kotlin leaves the "not measured"
    list of imports and dead, and `util`, called by nobody, is a candidate."""

    @classmethod
    def setUpClass(cls):
        cls.doc = run_measure(make_kotlin_repo_with_scripts(),
                              "--layers", "imports,dead,derived",
                              tree_sitter=_tree_sitter_python())

    def test_kotlin_is_measured_and_java_still_is_not(self):
        for name in ("imports", "dead"):
            layer = self.doc["layers"][name]
            self.assertIn("kotlin", layer["languages_measured"], name)
            self.assertEqual(layer["languages_not_measured"], {"java": 1}, name)

    def test_an_uncalled_kotlin_function_is_a_dead_code_candidate(self):
        names = [(s["file"], s["name"]) for s in self.doc["layers"]["dead"]["symbols"]
                 if s["file"].endswith(".kt")]
        self.assertEqual(names, [("app/src/main/java/ru/hh/Util.kt", "util")])

    def test_symbol_collisions_still_name_kotlin(self):
        self.assertIn("kotlin", self.doc["layers"]["derived"]["reason"])

    def test_a_broken_tree_sitter_names_itself_in_the_reason(self):
        doc = run_measure(make_kotlin_repo_with_scripts(), "--layers", "imports")
        self.assertIn("tree-sitter", doc["layers"]["imports"]["reason"])


class LanguageBreakdownTests(unittest.TestCase):
    def test_summary_counts_source_files_and_lines_per_language(self):
        doc = run_measure(make_kotlin_repo_with_scripts(), "--layers", "size")
        by_language = doc["summary"]["by_language"]
        self.assertEqual(by_language["kotlin"], {"files": 2, "loc": 8})
        self.assertEqual(by_language["java"]["files"], 1)
        self.assertNotIn("shell", by_language)


class DupAssemblyTests(unittest.TestCase):
    """`dup` is assembled from two independent sources, so its status has to
    come from both. jscpd is usually absent on this machine, which would hide
    the interesting case behind a skip -- so the assembly is exercised
    directly with a jscpd result that DID run."""

    JSCPD_OK = {"status": "measured", "clones": []}

    def test_a_measured_jscpd_does_not_make_an_unmeasured_size_look_clean(self):
        layer = DUP.assemble({"status": "partial", "reason": "lizard failed"},
                             {"clusters": [], "compared": 0}, self.JSCPD_OK)
        self.assertNotEqual(layer["status"], "measured")
        self.assertIsNone(layer["near"])
        self.assertIn("size", layer["reason"])

    def test_both_sources_measured_reports_measured(self):
        layer = DUP.assemble({"status": "measured"},
                             {"clusters": [], "compared": 41}, self.JSCPD_OK)
        self.assertEqual(layer["status"], "measured")
        self.assertIsNone(layer["reason"])

    def test_an_absent_jscpd_never_reports_zero_exact_clones(self):
        layer = DUP.assemble({"status": "measured"},
                             {"clusters": [], "compared": 41},
                             {"status": "not_measured", "reason": "jscpd unavailable",
                              "clones": []})
        self.assertEqual(layer["status"], "partial")
        self.assertIsNone(layer["exact"])
        self.assertIn("jscpd", layer["reason"])


if __name__ == "__main__":
    unittest.main()
