"""Rules of scripts/code_health/ts_scan.py, run through a real tree-sitter venv.

The scanner is a separate process under the plugin's own environment, so the
tests run it the same way. Set CODE_HEALTH_TREESITTER_PYTHON to a python that
has tree-sitter, tree-sitter-kotlin and tree-sitter-swift; otherwise the
plugin's venv is used when it is installed. Without either the tests skip.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import load_package

load_package()
from code_health import treesitter as T  # noqa: E402


def _python():
    override = os.environ.get(T.PYTHON_ENV_OVERRIDE)
    if override:
        return override
    candidate = T.venv_python()
    return str(candidate) if candidate.is_file() else None


PYTHON = _python()


@unittest.skipUnless(PYTHON, "no tree-sitter python (set %s)" % T.PYTHON_ENV_OVERRIDE)
class ScannerCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(self.root), ignore_errors=True))

    def scan(self, name, source):
        (self.root / name).write_text(source, encoding="utf-8")
        proc = subprocess.run(
            [PYTHON, "-I", str(T.SCANNER), str(self.root)], input=name + "\n",
            capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        return json.loads(lines[0])

    def nesting(self, name, source):
        """`{function name: nesting}` of one file."""
        row = self.scan(name, source)
        return {f["name"]: f["nesting"] for f in row["functions"]}


class KotlinNestingTests(ScannerCase):
    def kotlin(self, body, header="fun f(x: Int, items: List<Int>)"):
        return self.nesting("a.kt", "%s {\n%s\n}\n" % (header, body))["f"]

    def test_flat_function_is_zero(self):
        self.assertEqual(self.kotlin("val y = x + 1\nprintln(y)"), 0)

    def test_single_if_is_one(self):
        self.assertEqual(self.kotlin("if (x == 1) { println(x) }"), 1)

    def test_else_if_chain_is_one_level(self):
        body = ("if (x == 1) { println(1) } else if (x == 2) { println(2) } "
                "else if (x == 3) { println(3) } else { println(4) }")
        self.assertEqual(self.kotlin(body), 1)

    def test_if_inside_else_block_is_a_second_level(self):
        # `else { if ... }` is real nesting; only `else if` continues the chain.
        body = "if (x == 1) { println(1) } else { if (x == 2) { println(2) } }"
        self.assertEqual(self.kotlin(body), 2)

    def test_when_is_one_level_and_its_branches_add_nothing(self):
        body = ("when (x) {\n 1 -> println(1)\n 2 -> println(2)\n 3 -> println(3)\n"
                " else -> println(4)\n}")
        self.assertEqual(self.kotlin(body), 1)

    def test_control_flow_inside_a_when_branch_counts_on_top_of_the_when(self):
        body = "when (x) {\n 1 -> { if (x > 0) { println(1) } }\n else -> println(2)\n}"
        self.assertEqual(self.kotlin(body), 2)

    def test_for_while_do_while_try_each_add_a_level(self):
        body = ("for (i in items) {\n while (x > 0) {\n  do {\n   try {\n    println(i)\n"
                "   } catch (e: Exception) {\n    println(e)\n   }\n  } while (x > 1)\n }\n}")
        self.assertEqual(self.kotlin(body), 4)

    def test_catch_and_finally_stay_on_the_level_of_try(self):
        body = ("try { println(1) } catch (e: Exception) { println(2) } "
                "finally { println(3) }")
        self.assertEqual(self.kotlin(body), 1)

    def test_lambda_is_transparent(self):
        body = "items.forEach { item ->\n items.forEach { other ->\n  if (item > other) { println(1) }\n }\n}"
        self.assertEqual(self.kotlin(body), 1)

    def test_control_flow_around_a_lambda_still_counts(self):
        body = "if (x > 0) {\n items.forEach { if (it > 1) { println(it) } }\n}"
        self.assertEqual(self.kotlin(body), 2)

    def test_nested_function_is_measured_on_its_own_from_zero(self):
        source = (
            "fun outer(x: Int) {\n"
            "    if (x > 0) {\n"
            "        fun inner(y: Int) {\n"
            "            if (y > 0) {\n"
            "                if (y > 1) { println(y) }\n"
            "            }\n"
            "        }\n"
            "        inner(x)\n"
            "    }\n"
            "}\n")
        self.assertEqual(self.nesting("a.kt", source), {"outer": 1, "inner": 2})

    def test_method_of_a_class_inside_a_function_is_separate(self):
        source = (
            "fun outer(x: Int) {\n"
            "    if (x > 0) {\n"
            "        val o = object : Runnable {\n"
            "            override fun run() {\n"
            "                for (i in 1..x) { while (i > 0) { println(i) } }\n"
            "            }\n"
            "        }\n"
            "    }\n"
            "}\n")
        self.assertEqual(self.nesting("a.kt", source), {"outer": 1, "run": 2})

    def test_function_without_a_body_is_not_a_row(self):
        source = (
            "interface Callback {\n"
            "    fun onDone()\n"
            "    fun onError(e: Throwable)\n"
            "    fun describe(): String { return \"x\" }\n"
            "}\n"
            "abstract class Base {\n"
            "    abstract fun create(): Int\n"
            "}\n")
        row = self.scan("a.kt", source)
        self.assertEqual([f["name"] for f in row["functions"]], ["describe"])

    def test_expression_body_function_is_a_row(self):
        row = self.scan("a.kt", "fun twice(x: Int) = x * 2\n")
        self.assertEqual([(f["name"], f["nesting"]) for f in row["functions"]],
                         [("twice", 0)])

    def test_kotlin_rows_carry_lizard_style_measures(self):
        row = self.scan("a.kt", "fun f(a: Int, b: Int): Int {\n"
                               "    if (a > 0 && b > 0) { return a }\n"
                               "    return b\n}\n")
        func = row["functions"][0]
        self.assertEqual((func["start_line"], func["end_line"], func["param"]), (1, 4, 2))
        self.assertEqual(func["ccn"], 3)  # 1 + if + &&
        self.assertGreater(func["token"], 10)
        self.assertEqual(func["nloc"], 4)


class SwiftNestingTests(ScannerCase):
    def swift(self, body, header="func f(_ x: Int, items: [Int])"):
        return self.nesting("a.swift", "%s {\n%s\n}\n" % (header, body))["f"]

    def test_flat_function_is_zero(self):
        self.assertEqual(self.swift("let y = x + 1\nprint(y)"), 0)

    def test_guard_is_one_level(self):
        self.assertEqual(self.swift("guard x > 0 else { return }\nprint(x)"), 1)

    def test_if_let_is_a_level_and_nests_in_a_guard(self):
        body = ("guard x > 0 else { return }\n"
                "if let first = items.first {\n    print(first)\n}")
        # The two statements are siblings: one level, not two.
        self.assertEqual(self.swift(body), 1)
        nested = "guard x > 0 else { return }\nif let a = items.first {\n if let b = Optional(a) { print(b) }\n}"
        self.assertEqual(self.swift(nested), 2)

    def test_else_if_chain_is_one_level(self):
        body = ("if x == 1 { print(1) } else if x == 2 { print(2) } "
                "else if x == 3 { print(3) } else { print(4) }")
        self.assertEqual(self.swift(body), 1)

    def test_switch_is_one_level_and_its_cases_add_nothing(self):
        body = ("switch x {\ncase 1: print(1)\ncase 2: print(2)\ncase 3: print(3)\n"
                "default: print(4)\n}")
        self.assertEqual(self.swift(body), 1)

    def test_control_flow_inside_a_case_counts_on_top_of_the_switch(self):
        body = "switch x {\ncase 1:\n if x > 0 { print(1) }\ndefault: break\n}"
        self.assertEqual(self.swift(body), 2)

    def test_for_while_repeat_do_each_add_a_level(self):
        body = ("for i in items {\n while x > 0 {\n  repeat {\n   do {\n    print(i)\n"
                "   } catch {\n    print(error)\n   }\n  } while x > 1\n }\n}")
        self.assertEqual(self.swift(body), 4)

    def test_closure_is_transparent(self):
        body = "items.forEach { item in\n items.forEach { other in\n  if item > other { print(1) }\n }\n}"
        self.assertEqual(self.swift(body), 1)

    def test_nested_function_is_measured_on_its_own_from_zero(self):
        source = (
            "func outer(_ x: Int) {\n"
            "    if x > 0 {\n"
            "        func inner(_ y: Int) {\n"
            "            if y > 0 {\n"
            "                if y > 1 { print(y) }\n"
            "            }\n"
            "        }\n"
            "        inner(x)\n"
            "    }\n"
            "}\n")
        self.assertEqual(self.nesting("a.swift", source), {"outer": 1, "inner": 2})


class IdentifierTests(ScannerCase):
    def test_short_string_template_names_the_constant(self):
        row = self.scan("a.kt", 'fun f() = "a$NAME"\n')
        self.assertIn("NAME", row["identifiers"])

    def test_braced_string_template_names_the_receiver(self):
        row = self.scan("a.kt", 'fun f() = "${X.y}"\n')
        self.assertIn("X", row["identifiers"])

    def test_a_name_in_a_plain_string_is_a_use(self):
        # hh-android: analytics-gen writes `interfaceName = "FormFieldTouchAnalyticsEvent"`
        # and generates the code that implements it; the type looked unused.
        for name, source in (("a.kt", 'val n = "FormFieldTouchAnalyticsEvent"\n'),
                             ("a.swift", 'let n = "FormFieldTouchAnalyticsEvent"\n')):
            row = self.scan(name, source)
            self.assertIn("FormFieldTouchAnalyticsEvent", row["identifiers"], name)

    def test_a_declared_name_is_not_a_use(self):
        row = self.scan("a.kt", "val LONELY = 1\nfun f() = 2\n")
        self.assertNotIn("LONELY", row["identifiers"])

    def test_file_with_a_syntax_error_uses_every_word_of_its_text(self):
        # The error swallows the subtree: without this rule `Hidden` would
        # look unused and be reported as dead code.
        source = "fun broken( {{ Hidden.call(Another) ]]\nval LONELY = 1\n"
        row = self.scan("a.kt", source)
        self.assertTrue(row["parse_error"])
        for word in ("Hidden", "call", "Another", "LONELY", "broken"):
            self.assertIn(word, row["identifiers"])

    def test_function_with_a_syntax_error_has_no_nesting(self):
        row = self.scan("a.kt", "fun ok() { if (true) { } }\n"
                               "fun broken(x: Int) {\n"
                               "    if (x > 0) { if (x > 1) { println(1 +) } }\n"
                               "}\n")
        by_name = {f["name"]: f for f in row["functions"]}
        self.assertEqual(by_name["ok"]["nesting"], 1)
        self.assertFalse(by_name["ok"]["parse_error"])
        self.assertTrue(by_name["broken"]["parse_error"])
        self.assertIsNone(by_name["broken"]["nesting"])


if __name__ == "__main__":
    unittest.main()
