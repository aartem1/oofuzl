"""sonar_memory.py: the scanner gets enough memory for the repository, never
more than the machine has left next to Docker, and a manual value wins.

The numbers come from hh-android (Kotlin 1.43M lines): the scan died with
`-Xmx8g` and passed with `-Xmx16g`.
"""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from helpers import SCRIPTS

_spec = importlib.util.spec_from_file_location("sonar_memory", SCRIPTS / "sonar_memory.py")
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

GB = 1 << 30
HH_ANDROID = {"kotlin": {"files": 24288, "loc": 1433477}, "python": {"files": 98, "loc": 26328},
              "javascript": {"files": 3, "loc": 936}, "java": {"files": 27, "loc": 3034},
              "ruby": {"files": 100, "loc": 10729}}
SMALL = {"python": {"files": 40, "loc": 6000}}


class FakeEnv:
    def __init__(self, *, host_gb=48, docker_gb=15.6, platform="darwin", env=None):
        self.platform, self.env = platform, dict(env or {})
        self.host = int(host_gb * GB)
        self.docker = None if docker_gb is None else int(docker_gb * GB)

    def host_memory(self):
        return self.host

    def run(self, argv, timeout=30):
        if argv[:2] == ["docker", "info"] and self.docker is not None:
            return 0, "%d\n" % self.docker, ""
        return 1, "", "Cannot connect to the Docker daemon"


def run(env, langs, *args):
    with tempfile.TemporaryDirectory() as tmp:
        measure = Path(tmp) / "measure.json"
        measure.write_text(json.dumps({"summary": {"by_language": langs}}))
        code, out, err = M.main_with(env, ["--measure", str(measure), *args])
    return code, json.loads(out), err


class Sizing(unittest.TestCase):
    def test_big_kotlin_repository_gets_the_heap_that_passed(self):
        code, doc, _ = run(FakeEnv(), HH_ANDROID)
        self.assertEqual(code, 0)
        self.assertGreaterEqual(doc["heap_gb"], 16)
        self.assertEqual(doc["env"]["SONAR_SCANNER_JAVA_OPTS"], "-Xmx%dg" % doc["heap_gb"])
        self.assertEqual(doc["properties"]["sonar.javascript.node.maxspace"],
                         str(doc["node_gb"] * 1024))

    def test_small_repository_gets_the_floor_and_no_node(self):
        code, doc, _ = run(FakeEnv(), SMALL)
        self.assertEqual((code, doc["heap_gb"], doc["node_gb"]), (0, 4, None))
        self.assertEqual(doc["properties"], {})


class Override(unittest.TestCase):
    def test_flag_wins_over_automatic_size(self):
        code, doc, _ = run(FakeEnv(), HH_ANDROID, "--heap-gb", "12", "--node-gb", "6")
        self.assertEqual((code, doc["heap_gb"], doc["node_gb"], doc["heap_source"],
                          doc["node_source"]), (0, 12, 6, "override", "override"))

    def test_scanner_java_opts_from_environment_wins(self):
        env = FakeEnv(env={"SONAR_SCANNER_JAVA_OPTS": "-XX:+UseG1GC -Xmx20480m"})
        code, doc, _ = run(env, SMALL)
        self.assertEqual((code, doc["heap_gb"], doc["heap_source"]), (0, 20, "override"))
        self.assertEqual(doc["env"]["SONAR_SCANNER_JAVA_OPTS"], "-XX:+UseG1GC -Xmx20480m")

    def test_other_scanner_options_survive(self):
        env = FakeEnv(env={"SONAR_SCANNER_JAVA_OPTS": "-Djavax.net.ssl.trustStore=/x.jks -Xmx8g"})
        _, doc, _ = run(env, SMALL, "--heap-gb", "12")
        self.assertEqual(doc["env"]["SONAR_SCANNER_JAVA_OPTS"],
                         "-Djavax.net.ssl.trustStore=/x.jks -Xmx12g")
        _, doc, _ = run(FakeEnv(env={"SONAR_SCANNER_JAVA_OPTS": "-Dhttp.proxyHost=p"}), SMALL)
        self.assertEqual(doc["env"]["SONAR_SCANNER_JAVA_OPTS"], "-Dhttp.proxyHost=p -Xmx4g")

    def test_xmx_in_bytes_is_read(self):
        env = FakeEnv(env={"SONAR_SCANNER_JAVA_OPTS": "-Xmx17179869184"})
        _, doc, _ = run(env, SMALL)
        self.assertEqual((doc["heap_gb"], doc["env"]["SONAR_SCANNER_JAVA_OPTS"]),
                         (16, "-Xmx17179869184"))

    def test_node_override_does_not_skip_the_heap_check(self):
        code, _, _ = run(FakeEnv(host_gb=32, docker_gb=16), HH_ANDROID, "--node-gb", "4")
        self.assertEqual(code, 1)

    def test_override_above_budget_warns_but_runs(self):
        code, doc, _ = run(FakeEnv(host_gb=16, docker_gb=8), SMALL, "--heap-gb", "12")
        self.assertEqual((code, doc["heap_gb"], doc["fits"]), (0, 12, False))
        self.assertTrue(doc["notes"])


class Budget(unittest.TestCase):
    def test_docker_vm_is_taken_out_of_host_memory_on_macos(self):
        # 32 GB laptop with a 16 GB Docker VM: 32 - 16 - 4.8 leaves 11 GB,
        # hh-android needs 16 + 1 + node. Stop before a 20-minute scan dies.
        code, doc, err = run(FakeEnv(host_gb=32, docker_gb=16), HH_ANDROID)
        self.assertEqual((code, doc["status"], doc["fits"]), (1, "failed", False))
        self.assertIn("Памяти не хватит", err)
        self.assertIn("Docker", doc["fix"])

    def test_small_repository_on_small_machine_still_runs(self):
        code, doc, _ = run(FakeEnv(host_gb=16, docker_gb=8), SMALL)
        self.assertEqual(code, 0)
        self.assertLessEqual(doc["heap_gb"], 4)
        self.assertGreaterEqual(doc["heap_gb"], 2)

    def test_medium_repository_on_tiny_budget_shrinks_instead_of_stopping(self):
        langs = {"kotlin": {"files": 2000, "loc": 250000}}
        for host, vm, plat in ((16, 10, "darwin"), (8, 0, "linux"), (16, 8, "darwin")):
            code, doc, _ = run(FakeEnv(host_gb=host, docker_gb=vm, platform=plat), langs)
            self.assertEqual((code, doc["heap_gb"]), (0, 2) if host != 16 or vm != 8 else (0, 3))

    def test_same_laptop_without_docker_vm_on_linux_fits(self):
        code, doc, _ = run(FakeEnv(host_gb=32, docker_gb=31, platform="linux"), HH_ANDROID)
        self.assertEqual((code, doc["fits"]), (0, True))

    def test_scanner_in_docker_counts_only_the_vm(self):
        code, doc, _ = run(FakeEnv(host_gb=64, docker_gb=8), HH_ANDROID, "--scanner", "docker")
        self.assertEqual((code, doc["fits"]), (1, False))


class ExplainLog(unittest.TestCase):
    def explain(self, text, *args, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "scan.log"
            log.write_text(text)
            measure = Path(tmp) / "measure.json"
            measure.write_text(json.dumps({"summary": {"by_language": HH_ANDROID}}))
            return M.main_with(env or FakeEnv(), ["--measure", str(measure),
                                                  "--explain-log", str(log), *args])

    def test_jvm_heap_oom_names_the_setting_and_next_value(self):
        log = ("INFO  SONAR_SCANNER_JAVA_OPTS=-Xmx8g\nINFO  Sensor Kotlin Sensor [kotlin]\n"
               "java.lang.OutOfMemoryError: Java heap space\nINFO  EXECUTION FAILURE\n")
        code, out, _ = self.explain(log)
        doc = json.loads(out)
        self.assertEqual((doc["cause"], doc["next"]), ("jvm_heap", {"SONAR_SCANNER_JAVA_OPTS": "-Xmx12g"}))
        self.assertIn("SONAR_SCANNER_JAVA_OPTS=-Xmx12g", doc["message"])

    def test_node_oom_names_maxspace(self):
        log = ("INFO  Sensor JavaScript/TypeScript/CSS analysis [javascript]\n"
               "ERROR The analysis will stop due to the Node.js process running out of memory "
               "(heap size limit 4144 MB)\nINFO  EXECUTION FAILURE\n")
        doc = json.loads(self.explain(log)[1])
        self.assertEqual(doc["cause"], "node_heap")
        self.assertEqual(doc["next"], {"sonar.javascript.node.maxspace": "6144"})

    def test_next_value_above_budget_says_so(self):
        log = "INFO  SONAR_SCANNER_JAVA_OPTS=-Xmx16g\njava.lang.OutOfMemoryError: Java heap space\n"
        doc = json.loads(self.explain(log, env=FakeEnv(host_gb=32, docker_gb=4))[1])
        self.assertFalse(doc["fits"])
        self.assertIn("не помещается", doc["message"])

    def test_heap_at_the_cap_does_not_suggest_the_same_value(self):
        log = "INFO  SONAR_SCANNER_JAVA_OPTS=-Xmx30g\njava.lang.OutOfMemoryError: Java heap space\n"
        doc = json.loads(self.explain(log, env=FakeEnv(host_gb=128, docker_gb=8))[1])
        self.assertIsNone(doc["next"])
        self.assertIn("потолок", doc["message"])


if __name__ == "__main__":
    unittest.main()
