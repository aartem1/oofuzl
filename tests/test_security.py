"""The `security` layer: what must never break.

Two real failure modes, nothing else: a secret's value reaching the document
(the audit's report and ledger are built from it, and both get pasted into
chats and tickets), and a missing scanner taking the whole run down with it.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import PLUGIN_ROOT, load_package

MEASURE = PLUGIN_ROOT / "scripts" / "measure.py"

# Shaped like the InfluxDB token found in ios-apps' Tools/BuildMetrics/install.sh:
# a quoted high-entropy value under a key gitleaks' generic rule knows.
SECRET = "u82PqLx7Vt3Nw9KdZr4Hs6Yb2Mf8Jc5Ga1Te0Wq"


def _run(root, env=None):
    proc = subprocess.run([sys.executable, str(MEASURE), "--repo", str(root),
                           "--layers", "comments,security"],
                          capture_output=True, text=True, env=env)
    return proc


class SecurityLayerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "install.sh").write_text(
            '#!/bin/sh\nexport INFLUXDB_TOKEN="%s"\n' % SECRET, encoding="utf-8")
        (self.root / "main.py").write_text("def f(a):\n    return a\n", encoding="utf-8")

    @unittest.skipUnless(shutil.which("gitleaks"), "gitleaks is not installed")
    def test_a_found_secret_is_reported_masked_and_its_value_appears_nowhere(self):
        proc = _run(self.root)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(SECRET[4:], proc.stdout)
        self.assertNotIn(SECRET[4:], proc.stderr)
        doc = json.loads(proc.stdout)
        secrets = [f for f in doc["findings"] if f["kind"] == "secret"]
        self.assertEqual([f["subject"]["file"] for f in secrets], ["install.sh"])
        self.assertEqual(secrets[0]["evidence"]["masked"], [SECRET[:4] + "***"])
        self.assertEqual(secrets[0]["evidence"]["lines"], [2])
        self.assertEqual(secrets[0]["evidence"]["context"],
                         ['INFLUXDB_TOKEN="%s***"' % SECRET[:4]])

    def test_a_match_without_boundaries_is_masked_whole(self):
        """gitleaks prints `Match: "REDACTED"` when the whole match is the
        secret; the value's edges in the line are then unknown, and taking the
        whole line showed a short secret in full (Codex review, 0.11.0)."""
        load_package()
        from code_health import security as S
        line = "abcdefgh  # a trailing comment makes the line long"
        self.assertIsNone(S._secret_in_line(line, "REDACTED"))
        self.assertEqual(S.masked_hit(line, "REDACTED"), ("***", None))

    def test_context_shows_no_other_value_of_the_line(self):
        """The context once was the whole line with only this hit masked: a
        second secret on the line, or the real value after a repeated key,
        went into the report in full (review of 0.11.0)."""
        load_package()
        from code_health import security as S
        other = "ghp_" + "B" * 32
        line = 'a="AKIA%s", b="%s"' % ("A" * 16, other)
        masked, context = S.masked_hit(line, 'a="REDACTED"')
        self.assertEqual(masked, "AKIA***")
        self.assertNotIn(other, context)
        line = 'password = "x" ; password = "hunter2hunter2abc"'
        self.assertNotIn("hunter2hunter2abc",
                         str(S.masked_hit(line, 'password = "REDACTED"')))

    def test_missing_scanners_leave_the_run_valid_and_say_how_to_install_them(self):
        env = dict(os.environ, PATH="/nonexistent",
                   XDG_DATA_HOME=tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, env["XDG_DATA_HOME"], True)
        proc = _run(self.root, env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertIn(doc["layers"]["comments"]["status"], ("measured", "partial"))
        layer = doc["layers"]["security"]
        self.assertEqual(layer["status"], "not_measured")
        self.assertIn("brew install gitleaks", layer["reason"])
        self.assertFalse(doc["tools"]["gitleaks"]["available"])


if __name__ == "__main__":
    unittest.main()
