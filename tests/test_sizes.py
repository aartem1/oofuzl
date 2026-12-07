import tempfile
import unittest
from pathlib import Path

from helpers import load_package

load_package()
from code_health import config as C  # noqa: E402
from code_health import discovery as D  # noqa: E402
from code_health import sizes as S  # noqa: E402

# Verified real output of `lizard -ENS --csv`: 12 columns, no header,
# max_nested_structures last, long_name quoted because it contains commas.
SAMPLE_CSV = (
    '7,5,41,5,7,"outer@1-7@probe.py","probe.py","outer",'
    '"outer( a , b , c = 1 , * args , ** kw )",1,7,4\n'
    '2,1,7,1,2,"m@9-10@probe.py","probe.py","m","m( self )",9,10,0\n'
)



# A TSX file whose braces lizard's reader miscounts, and a flat TS function
# that follows it in the same lizard run (see the nesting tests below).
CONFUSING_TSX = (
    "type Props = Base & {\n"
    "};\n"
    "export const Card: FC<Props> = ({ link, children, 'data-qa': dataQa, onClick }) => {\n"
    "    if (!link) {\n"
    "        return (\n"
    "            <div className={styles.card} data-qa={dataQa} onClick={onClick}>\n"
    "                {children}\n"
    "            </div>\n"
    "        );\n"
    "    }\n"
    "    return (\n"
    "        <Link to={link} onClick={onClick} data-qa={dataQa} className={styles.card}>\n"
    "            {children}\n"
    "        </Link>\n"
    "    );\n"
    "};\n"
)
FLAT_TS = (
    "export function isEqualValues(a: number, b: number): boolean {\n"
    "    if (a > b) {\n        return false;\n    }\n"
    "    if (b > a) {\n        return false;\n    }\n"
    "    return true;\n}\n"
)

class CsvParseTests(unittest.TestCase):
    def test_parses_twelve_columns(self):
        rows = S.parse_lizard_csv(SAMPLE_CSV)
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["nloc"], 7)
        self.assertEqual(first["ccn"], 5)
        self.assertEqual(first["token"], 41)
        self.assertEqual(first["param"], 5)
        self.assertEqual(first["length"], 7)
        self.assertEqual(first["filename"], "probe.py")
        self.assertEqual(first["function_name"], "outer")
        self.assertEqual(first["start_line"], 1)
        self.assertEqual(first["end_line"], 7)
        self.assertEqual(first["nesting"], 4)

    def test_commas_inside_long_name_do_not_shift_columns(self):
        rows = S.parse_lizard_csv(SAMPLE_CSV)
        self.assertIn("* args", rows[0]["long_name"])
        self.assertEqual(rows[0]["nesting"], 4)

    def test_empty_output_is_not_an_error(self):
        # A function-free file produces no rows at all; this is why file-level
        # size must never come from lizard.
        self.assertEqual(S.parse_lizard_csv(""), [])

    def test_short_row_without_ens_is_rejected_loudly(self):
        short = '7,5,41,5,7,"outer@1-7@p.py","p.py","outer","outer( a )",1,7\n'
        with self.assertRaises(S.LizardOutputError):
            S.parse_lizard_csv(short)


class FileMeasureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.cfg = C.load_config(self.root)

    def test_counts_lines_code_lines_and_tokens(self):
        (self.root / "a.py").write_text("x = 1\n\n# c\ny = 2\n", encoding="utf-8")
        rows = S.measure_files(self.root, ["a.py"], self.cfg)
        self.assertEqual(rows[0]["lines"], 4)
        self.assertEqual(rows[0]["code_lines"], 3)
        self.assertEqual(rows[0]["chars"], len("x = 1\n\n# c\ny = 2\n"))
        self.assertEqual(rows[0]["tokens"], C.estimate_tokens("x = 1\n\n# c\ny = 2\n", 4))

    def test_function_free_file_is_still_measured(self):
        body = "\n".join("CONST_%d = %d" % (i, i) for i in range(900)) + "\n"
        (self.root / "consts.py").write_text(body, encoding="utf-8")
        rows = S.measure_files(self.root, ["consts.py"], self.cfg)
        self.assertEqual(rows[0]["lines"], 900)


class LayerStatusTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        self.cfg = C.load_config(self.root)
        self.inv = D.enumerate_files(self.root, self.cfg)

    def test_missing_lizard_yields_partial_not_a_crash(self):
        original = S.resolve_lizard
        S.resolve_lizard = lambda: None
        try:
            layer = S.measure_sizes(self.root, self.inv, self.cfg)
        finally:
            S.resolve_lizard = original
        self.assertEqual(layer["status"], "partial")
        self.assertIn("lizard", layer["reason"])
        # File-level measurement does not need lizard, so it must still be there.
        self.assertEqual(len(layer["files"]), 1)
        self.assertEqual(layer["functions"], [])

    @unittest.skipUnless(S.resolve_lizard(), "lizard not installed")
    def test_with_lizard_functions_are_measured(self):
        layer = S.measure_sizes(self.root, self.inv, self.cfg)
        self.assertEqual(layer["status"], "measured")
        self.assertEqual(layer["functions"][0]["function_name"], "f")


class _Inv:
    """Minimal stand-in for discovery's inventory -- just what measure_sizes
    reads (`.source`, `.tests`)."""
    def __init__(self, source):
        self.source = source
        self.tests = []


@unittest.skipUnless(S.resolve_lizard(), "lizard not installed")
class NestingSourceTests(unittest.TestCase):
    """The actual defect, exercised end-to-end through measure_sizes, which
    is what a real audit run calls. Reproduced directly with real lizard
    before any of this was written:

        lizard -ENS --csv nest_flat.py            -> nesting=5, should be 1
        lizard -ENS --csv nest_flat.py x3 in argv  -> nesting=5, 10, 15
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.cfg = C.load_config(self.root)

    def test_python_nesting_is_replaced_not_lizards_accumulating_value(self):
        (self.root / "flat.py").write_text(
            "def flat(x):\n" + "".join(
                "    if x == %d:\n        return %d\n" % (i, i) for i in range(5)),
            encoding="utf-8")
        # The same file three times in one call is exactly the shape that
        # exposes lizard's cross-function accumulation (5, 10, 15 in argv
        # order); the fix must give the same, correct answer every time.
        layer = S.measure_sizes(self.root, _Inv(["flat.py", "flat.py", "flat.py"]), self.cfg)
        self.assertEqual([row["nesting"] for row in layer["functions"]], [1, 1, 1])
        self.assertEqual(layer["nesting_source"]["python_matched"], 3)
        self.assertEqual(layer["nesting_source"]["python_unmatched"], 0)

    def test_genuinely_deep_python_function_is_five(self):
        (self.root / "deep.py").write_text(
            "def deep(x):\n"
            "    if x == 1:\n"
            "        if x == 2:\n"
            "            if x == 3:\n"
            "                if x == 4:\n"
            "                    if x == 5:\n"
            "                        return 5\n",
            encoding="utf-8")
        layer = S.measure_sizes(self.root, _Inv(["deep.py"]), self.cfg)
        self.assertEqual(layer["functions"][0]["nesting"], 5)

    def test_a_ts_file_measured_after_a_confusing_tsx_is_not_reported_deep(self):
        # lizard carries its nesting counter from one file to the next after
        # a file its reader gets wrong. Measured with lizard 1.23.0: a
        # function with two sequential `if`s (depth 1) reports 2 when this
        # ordinary React component precedes it in one run, and more after
        # several such files. A number that depends on the neighbouring file is
        # not a measurement, so non-Python nesting is not measured.
        (self.root / "a.tsx").write_text(CONFUSING_TSX, encoding="utf-8")
        (self.root / "lib.ts").write_text(FLAT_TS, encoding="utf-8")
        layer = S.measure_sizes(self.root, _Inv(["a.tsx", "lib.ts"]), self.cfg)
        row = [r for r in layer["functions"] if r["function_name"] == "isEqualValues"][0]
        self.assertIsNone(row["nesting"])

    def test_destructured_props_are_one_parameter(self):
        # lizard counts every field of a destructured object as a parameter:
        # a React component with five props read as five parameters and
        # failed `parameters` (warn 5). In resume-profile-front 192 of 239
        # parameter findings in TS files were in `.tsx`.
        (self.root / "card.tsx").write_text(
            "export const Card = ({ title, text, icon, onClick, disabled }: P) => {\n"
            "    return <div>{title}</div>;\n"
            "};\n"
            "export const Ref = ({ a, b, c, d, e }: P, ref: R) => <i ref={ref} />;\n"
            "export function plain(a, b, c, d, e) {\n"
            "    return a;\n"
            "}\n",
            encoding="utf-8")
        layer = S.measure_sizes(self.root, _Inv(["card.tsx"]), self.cfg)
        params = {r["function_name"]: r["param"] for r in layer["functions"]}
        self.assertEqual(params, {"Card": 1, "Ref": 2, "plain": 5})

    def test_unverified_language_reports_none_not_lizards_number(self):
        # Ruby's trailing-`if` modifier form was verified broken the same
        # way Python's is: `lizard -ENS --csv` reports 3 for a flat
        # 3-trailing-`if` function that is not nested at all.
        (self.root / "flat.rb").write_text(
            "def flat(x)\n"
            "  return 1 if x == 1\n"
            "  return 2 if x == 2\n"
            "  return 3 if x == 3\n"
            "  return 0\n"
            "end\n",
            encoding="utf-8")
        layer = S.measure_sizes(self.root, _Inv(["flat.rb"]), self.cfg)
        self.assertIsNone(layer["functions"][0]["nesting"])
        self.assertEqual(layer["nesting_source"]["not_measured"], 1)


def _scan_func(name, start, end, nesting, **extra):
    row = {"kind": "function_declaration", "name": name, "start_line": start,
           "body_line": start, "end_line": end, "nesting": nesting,
           "parse_error": False, "nloc": end - start + 1, "ccn": 2, "token": 30, "param": 1}
    row.update(extra)
    return row


KOTLIN_SOURCE = (
    "class Box {\n"
    "    fun render(items: List<Int>) {\n"
    "        items.forEach { if (it > 0) { println(it) } }\n"
    "    }\n"
    "    val size: Int get() = 1\n"
    "}\n"
)
SWIFT_SOURCE = (
    "func shown(x: Int) {\n"
    "    if x > 0 { print(x) }\n"
    "}\n"
    "\n"
    "func hidden() {\n"
    "    print(1)\n"
    "}\n"
)


@unittest.skipUnless(S.resolve_lizard(), "lizard not installed")
class ScanMergeTests(unittest.TestCase):
    """`measure_sizes(scan=...)`: Kotlin rows from the tree-sitter scan, Swift
    nesting joined to lizard's rows by (file, start line). The scan is
    written by hand; its real output is checked in test_ts_scan.py."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.cfg = C.load_config(self.root)
        (self.root / "Box.kt").write_text(KOTLIN_SOURCE, encoding="utf-8")
        (self.root / "Shown.swift").write_text(SWIFT_SOURCE, encoding="utf-8")

    def measure(self, scan, files=("Box.kt", "Shown.swift")):
        return S.measure_sizes(self.root, _Inv(list(files)), self.cfg, scan=scan)

    def test_without_a_scan_lizard_rows_stay_and_nesting_is_none(self):
        layer = self.measure(None)
        self.assertTrue(layer["functions"])
        self.assertTrue(all(r["nesting"] is None for r in layer["functions"]))
        self.assertNotIn("kotlin_rows", layer["nesting_source"])

    def test_kotlin_rows_are_built_from_the_scan_with_every_field(self):
        scan = {"Box.kt": {"file": "Box.kt", "functions": [
            _scan_func("render", 2, 4, 1, nloc=3, ccn=3, token=21, param=1),
            _scan_func(None, 5, 5, 0, kind="getter", nloc=1, ccn=1, token=7, param=0),
        ]}}
        rows = [r for r in self.measure(scan)["functions"] if r["filename"] == "Box.kt"]
        self.assertEqual([r["function_name"] for r in rows], ["render", "get"])
        render = rows[0]
        self.assertEqual(set(render), set(S.FUNC_FIELDS))
        self.assertEqual((render["nloc"], render["ccn"], render["token"], render["param"]),
                         (3, 3, 21, 1))
        self.assertEqual((render["start_line"], render["end_line"], render["length"]), (2, 4, 3))
        self.assertEqual(render["location"], "render@2-4@Box.kt")
        self.assertEqual(render["long_name"], "render")
        self.assertEqual(render["nesting"], 1)
        # lizard's own rows for the file (its "(anonymous)" lambda) are gone.
        self.assertNotIn("(anonymous)", [r["function_name"] for r in rows])

    def test_kotlin_function_with_a_parse_error_has_no_nesting(self):
        scan = {"Box.kt": {"file": "Box.kt", "functions": [
            _scan_func("render", 2, 4, 5, parse_error=True),
            _scan_func("ok", 5, 5, 3)]}}
        layer = self.measure(scan, files=["Box.kt"])
        self.assertEqual([r["nesting"] for r in layer["functions"]], [None, 3])
        self.assertEqual(layer["nesting_source"]["parse_error_functions"], 1)
        self.assertEqual(layer["nesting_source"]["kotlin_rows"], 2)

    def test_kotlin_file_the_scan_lacks_keeps_lizard_rows_without_nesting(self):
        for scan in ({}, {"Box.kt": {"file": "Box.kt", "error": "unreadable"}}):
            layer = self.measure(scan, files=["Box.kt"])
            self.assertTrue(layer["functions"])
            self.assertTrue(all(r["nesting"] is None for r in layer["functions"]))
            self.assertEqual(layer["nesting_source"]["kotlin_rows"], 0)
            self.assertEqual(layer["nesting_source"]["not_measured"], len(layer["functions"]))

    def test_swift_rows_stay_lizards_and_take_nesting_by_start_line(self):
        scan = {"Shown.swift": {"file": "Shown.swift", "functions": [
            _scan_func("shown", 1, 3, 4)]}}
        layer = self.measure(scan, files=["Shown.swift"])
        by_name = {r["function_name"]: r for r in layer["functions"]}
        self.assertEqual(by_name["shown"]["nesting"], 4)
        self.assertEqual(by_name["shown"]["location"], "shown@1-3@Shown.swift")
        self.assertIsNone(by_name["hidden"]["nesting"])
        self.assertEqual(layer["nesting_source"]["swift_matched"], 1)
        self.assertEqual(layer["nesting_source"]["swift_unmatched"], 1)

    def test_swift_function_with_a_parse_error_has_no_nesting(self):
        scan = {"Shown.swift": {"file": "Shown.swift", "functions": [
            _scan_func("shown", 1, 3, 5, parse_error=True)]}}
        layer = self.measure(scan, files=["Shown.swift"])
        row = [r for r in layer["functions"] if r["function_name"] == "shown"][0]
        self.assertIsNone(row["nesting"])
        self.assertEqual(layer["nesting_source"]["swift_matched"], 1)
        self.assertEqual(layer["nesting_source"]["parse_error_functions"], 1)

    def test_kotlin_parse_error_file_keeps_lizard_rows_no_scan_function_covers(self):
        # tree-sitter-kotlin 1.1.0 does not know `$$"..."` strings: the whole
        # file is an error node and the scan finds no function in it.
        (self.root / "M3.kt").write_text(
            'package p\nfun d(): String {\n    val s = $$"price $$amount"\n    return s\n}\n'
            "fun plain(a: Int): Int {\n    for (i in 0..a) { if (i > 2) { return 1 } }\n"
            "    return 0\n}\n", encoding="utf-8")
        scan = {"M3.kt": {"file": "M3.kt", "parse_error": True, "functions": []}}
        layer = self.measure(scan, files=["M3.kt"])
        rows = {r["function_name"]: r for r in layer["functions"]}
        self.assertEqual(sorted(rows), ["d", "plain"])
        self.assertTrue(all(r["nesting"] is None for r in rows.values()))
        self.assertEqual(layer["nesting_source"]["not_measured"], 2)
        self.assertEqual(layer["nesting_source"]["kotlin_rows"], 0)

        scan["M3.kt"]["functions"] = [_scan_func("plain", 6, 9, 2)]
        layer = self.measure(scan, files=["M3.kt"])
        self.assertEqual(sorted((r["function_name"], r["nesting"]) for r in layer["functions"]),
                         [("d", None), ("plain", 2)])
        self.assertEqual(layer["nesting_source"]["not_measured"], 1)

    def test_swift_function_with_an_attribute_line_takes_nesting(self):
        # tree-sitter starts the function at `@objc`, lizard at `func`.
        (self.root / "Tap.swift").write_text(
            "@objc\nfunc tapped() {\n    if true { print(1) }\n}\n", encoding="utf-8")
        scan = {"Tap.swift": {"file": "Tap.swift", "functions": [
            _scan_func("tapped", 1, 4, 1, body_line=2)]}}
        layer = self.measure(scan, files=["Tap.swift"])
        self.assertEqual([(r["function_name"], r["nesting"]) for r in layer["functions"]],
                         [("tapped", 1)])
        self.assertEqual(layer["nesting_source"]["swift_matched"], 1)

    def test_python_keys_of_nesting_source_survive_a_scan(self):
        (self.root / "flat.py").write_text("def flat(x):\n    return x\n", encoding="utf-8")
        scan = {"Box.kt": {"file": "Box.kt", "functions": [_scan_func("render", 2, 4, 1)]}}
        layer = self.measure(scan, files=["flat.py", "Box.kt"])
        source = layer["nesting_source"]
        self.assertEqual(source["python_matched"], 1)
        self.assertEqual(source["python_unmatched"], 0)
        self.assertEqual(source["not_measured"], 0)
        self.assertEqual(
            [r["nesting"] for r in layer["functions"] if r["filename"] == "flat.py"], [0])


if __name__ == "__main__":
    unittest.main()
