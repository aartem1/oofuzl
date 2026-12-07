import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import load_package

load_package()
from code_health import findings as F  # noqa: E402
from code_health import mobile as M  # noqa: E402


def decl(name, kind="type", scope="top", container=None, modifiers=(), annotations=(),
         inherits=None, computed=None, line=1):
    d = {"name": name, "kind": kind, "line": line, "scope": scope, "container": container,
         "modifiers": list(modifiers), "annotations": list(annotations)}
    if inherits is not None:
        d["inherits"] = inherits
    if computed is not None:
        d["computed"] = computed
    return d


def kt(file, package, decls=(), idents=(), imports=()):
    return {"file": file, "package": package, "declarations": list(decls),
            "identifiers": list(idents),
            "imports": [{"path": p, "wildcard": w, "alias": None} for p, w in imports]}


def sw(file, decls=(), idents=()):
    return {"file": file, "declarations": list(decls), "identifiers": list(idents),
            "imports": []}


class KotlinGraphTests(unittest.TestCase):
    def test_explicit_import_resolves_to_declaring_file(self):
        rows = [kt("a/A.kt", "p.a", [decl("A")], imports=[("p.b.B", False)]),
                kt("b/B.kt", "p.b", [decl("B")])]
        self.assertEqual(M.kotlin_graph(rows), {"a/A.kt": ["b/B.kt"], "b/B.kt": []})

    def test_import_of_nested_class_resolves_to_outer_declaration(self):
        rows = [kt("a/A.kt", "p.a", [decl("A")], imports=[("p.b.B.Inner", False)]),
                kt("b/B.kt", "p.b", [decl("B")])]
        self.assertEqual(M.kotlin_graph(rows)["a/A.kt"], ["b/B.kt"])

    def test_wildcard_import_needs_the_name_to_be_mentioned(self):
        rows = [kt("a/A.kt", "p.a", [decl("A")], idents=["B"], imports=[("p.b", True)]),
                kt("a/A2.kt", "p.a", [decl("A2")], idents=["x"], imports=[("p.b", True)]),
                kt("b/B.kt", "p.b", [decl("B")]),
                kt("b/C.kt", "p.b", [decl("C")])]
        graph = M.kotlin_graph(rows)
        self.assertEqual(graph["a/A.kt"], ["b/B.kt"])
        self.assertEqual(graph["a/A2.kt"], [])

    def test_same_package_needs_no_import(self):
        rows = [kt("a/A.kt", "p.a", [decl("A")], idents=["Helper"]),
                kt("a/Helper.kt", "p.a", [decl("Helper")])]
        self.assertEqual(M.kotlin_graph(rows)["a/A.kt"], ["a/Helper.kt"])

    def test_external_import_and_self_mention_give_no_edge(self):
        rows = [kt("a/A.kt", "p.a", [decl("A")], idents=["A"],
                   imports=[("com.google.Gson", False)])]
        self.assertEqual(M.kotlin_graph(rows), {"a/A.kt": []})

    def test_name_declared_in_several_files_of_a_package_is_skipped_and_counted(self):
        # Mapper files each declare their own `fun X.toUi()`: no edge between them.
        rows = [kt("a/M1.kt", "p.a", [decl("toUi", "function")], idents=["toUi"]),
                kt("a/M2.kt", "p.a", [decl("toUi", "function")], idents=["toUi"]),
                kt("b/U.kt", "p.b", [decl("U")], idents=["toUi"], imports=[("p.a", True)]),
                kt("c/E.kt", "p.c", [decl("E")], imports=[("p.a.toUi", False)])]
        stats = M.collections.Counter()
        graph = M.kotlin_graph(rows, stats)
        self.assertEqual(graph["a/M1.kt"], [])
        self.assertEqual(graph["a/M2.kt"], [])
        self.assertEqual(graph["b/U.kt"], [])
        self.assertEqual(graph["c/E.kt"], ["a/M1.kt", "a/M2.kt"])      # explicit import stays
        self.assertEqual(stats["kotlin_ambiguous"], 3)
        out = M.measure_graph({r["file"]: r for r in rows}, 10)
        self.assertEqual(out["stats"]["kotlin_ambiguous_names_skipped"], 3)

    def test_member_declarations_do_not_create_edges(self):
        rows = [kt("a/A.kt", "p.a", [decl("A")], idents=["run"]),
                kt("b/B.kt", "p.a", [decl("run", "function", "member", "B")])]
        self.assertEqual(M.kotlin_graph(rows)["a/A.kt"], [])


class SwiftGraphTests(unittest.TestCase):
    def test_unique_type_name_links_files(self):
        rows = [sw("M1/Sources/A.swift", [decl("A")], ["B"]),
                sw("M2/Sources/B.swift", [decl("B")])]
        self.assertEqual(M.swift_graph(rows)["M1/Sources/A.swift"], ["M2/Sources/B.swift"])

    def test_duplicate_name_is_taken_from_own_module(self):
        rows = [sw("M1/Sources/A.swift", [decl("A")], ["Item"]),
                sw("M1/Sources/Item.swift", [decl("Item")]),
                sw("M2/Sources/Item.swift", [decl("Item")])]
        self.assertEqual(M.swift_graph(rows)["M1/Sources/A.swift"], ["M1/Sources/Item.swift"])

    def test_ambiguous_name_is_skipped_and_counted(self):
        rows = [sw("M3/Sources/A.swift", [decl("A")], ["Item"]),
                sw("M1/Sources/Item.swift", [decl("Item")]),
                sw("M2/Sources/Item.swift", [decl("Item")])]
        stats = M.collections.Counter()
        graph = M.swift_graph(rows, stats)
        self.assertEqual(graph["M3/Sources/A.swift"], [])
        self.assertEqual(stats["ambiguous"], 1)

    def test_functions_do_not_link_swift_files(self):
        rows = [sw("M1/Sources/A.swift", [decl("A")], ["helper"]),
                sw("M1/Sources/H.swift", [decl("helper", "function")])]
        self.assertEqual(M.swift_graph(rows)["M1/Sources/A.swift"], [])


class StronglyConnectedTests(unittest.TestCase):
    def test_three_file_cycle_is_found_and_tail_is_not(self):
        graph = {"a": ["b"], "b": ["c"], "c": ["a", "d"], "d": []}
        self.assertEqual(M.strongly_connected(graph), [["a", "b", "c"]])

    def test_acyclic_graph_has_no_components(self):
        self.assertEqual(M.strongly_connected({"a": ["b"], "b": []}), [])

    def test_long_chain_with_back_edge_does_not_recurse(self):
        n = 50000
        graph = {str(i): [str(i + 1)] for i in range(n - 1)}
        graph[str(n - 1)] = ["0"]
        comps = M.strongly_connected(graph)
        self.assertEqual(len(comps), 1)
        self.assertEqual(len(comps[0]), n)


class MeasureGraphTests(unittest.TestCase):
    def test_result_shape_for_a_kotlin_cycle(self):
        rows = {"a/A.kt": kt("a/A.kt", "p", [decl("A")], ["B"]),
                "a/B.kt": kt("a/B.kt", "p", [decl("B")], ["A"]),
                "a/C.kt": kt("a/C.kt", "p", [decl("C")], ["A"])}
        out = M.measure_graph(rows, 10)
        self.assertEqual(out["languages_measured"], ["kotlin"])
        self.assertEqual(out["cycles"], [["a/A.kt", "a/B.kt"]])
        self.assertEqual(out["cycle_min_files"], {"kotlin": 10, "swift": 10})
        by = {r["module"]: r for r in out["degree"]}
        self.assertEqual(by["a/A.kt"], {"module": "a/A.kt", "fan_out": 1, "fan_in": 2})
        self.assertEqual(out["stats"]["edges"], 3)
        self.assertEqual(out["stats"]["files"], 3)

    def test_languages_only_for_files_that_exist(self):
        rows = {"M/Sources/A.swift": sw("M/Sources/A.swift", [decl("A")])}
        self.assertEqual(M.measure_graph(rows, 10)["languages_measured"], ["swift"])
        self.assertEqual(M.measure_graph({}, 10)["languages_measured"], [])

    def test_merge_lifts_not_measured_and_adds_to_python_result(self):
        graph = {"languages_measured": ["kotlin"], "cycles": [["a", "b"]],
                 "degree": [{"module": "a", "fan_out": 1, "fan_in": 1}],
                 "cycle_min_files": {"kotlin": 10, "swift": 10}, "stats": {}}
        empty = {"status": "not_measured", "languages_measured": [],
                 "reason": M._pyast.NO_PYTHON_REASON, "cycles": [], "degree": []}
        merged = M.merge_into_imports(empty, graph)
        self.assertEqual(merged["status"], "measured")
        self.assertIsNone(merged["reason"])
        self.assertEqual(merged["languages_measured"], ["kotlin"])
        self.assertEqual(merged["cycles"], [["a", "b"]])

        py = {"status": "partial", "languages_measured": ["python"], "reason": "1 failed",
              "cycles": [["x.py", "y.py"]], "degree": []}
        merged = M.merge_into_imports(py, graph)
        self.assertEqual(merged["status"], "partial")
        self.assertEqual(merged["languages_measured"], ["kotlin", "python"])
        self.assertEqual(len(merged["cycles"]), 2)

    def test_merge_keeps_a_madge_failure_as_partial(self):
        graph = {"languages_measured": ["kotlin"], "cycles": [], "degree": [],
                 "cycle_min_files": {"kotlin": 10, "swift": 10}, "stats": {}}
        reason = M._pyast.NO_PYTHON_REASON + "; madge unavailable: not installed"
        layer = {"status": "not_measured", "languages_measured": [], "reason": reason,
                 "cycles": [], "degree": []}
        merged = M.merge_into_imports(layer, graph)
        self.assertEqual(merged["status"], "partial")
        self.assertEqual(merged["reason"], reason)
        self.assertEqual(merged["languages_measured"], ["kotlin"])


class CycleFindingsTests(unittest.TestCase):
    @staticmethod
    def files(n, ext=".kt"):
        return ["f%02d%s" % (i, ext) for i in range(n)]

    def test_kotlin_cycle_below_threshold_is_not_a_finding(self):
        layer = {"cycles": [self.files(9)], "cycle_min_files": {"kotlin": 10}}
        self.assertEqual(F.cycle_findings(layer), [])

    def test_kotlin_cycle_at_threshold_is_a_finding_with_threshold(self):
        layer = {"cycles": [self.files(10)], "cycle_min_files": {"kotlin": 10}}
        out = F.cycle_findings(layer)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["threshold"], 10)
        self.assertEqual(out[0]["value"], 10)

    def test_threshold_defaults_when_layer_has_none(self):
        self.assertEqual(F.cycle_findings({"cycles": [self.files(9, ".swift")]}), [])
        self.assertEqual(len(F.cycle_findings({"cycles": [self.files(10, ".swift")]})), 1)

    def test_layer_threshold_wins_over_default(self):
        layer = {"cycles": [self.files(5, ".swift")], "cycle_min_files": {"swift": 5}}
        self.assertEqual(len(F.cycle_findings(layer)), 1)

    def test_python_and_js_cycles_keep_two_file_threshold(self):
        layer = {"cycles": [["a.py", "b.py"], ["a.ts", "b.ts"]],
                 "cycle_min_files": {"kotlin": 10, "swift": 10}}
        out = F.cycle_findings(layer)
        self.assertEqual(len(out), 2)
        self.assertEqual({f["threshold"] for f in out}, {2})


def _git_add_all(root):
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=str(root), check=True, capture_output=True)


class DeadSymbolsTests(unittest.TestCase):
    def run_dead(self, rows, source=None, resources=None, untracked=None, max_bytes=None):
        by = {r["file"]: r for r in rows}
        with tempfile.TemporaryDirectory() as tmp:
            for files in (resources, untracked):
                for name, text in (files or {}).items():
                    (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
                    (Path(tmp) / name).write_text(text)
                if files is resources:
                    _git_add_all(tmp)
            return M.dead_symbols(by, tmp, source if source is not None else list(by),
                                  max_bytes=max_bytes)

    def names(self, symbols):
        return sorted(s["name"] for s in symbols)

    def test_unused_top_level_function_is_a_candidate_with_vulture_shape(self):
        rows = [kt("a/A.kt", "p", [decl("unusedFn", "function", line=7)])]
        symbols, langs, _ = self.run_dead(rows)
        self.assertEqual(langs, ["kotlin"])
        self.assertEqual(symbols, [{
            "file": "a/A.kt", "line": 7, "name": "unusedFn",
            "message": "unused function 'unusedFn'", "tool": "tree-sitter",
            "confidence": 100, "kind": "function"}])

    def test_name_used_in_another_file_or_resource_is_not_a_candidate(self):
        rows = [kt("a/A.kt", "p", [decl("A"), decl("B"), decl("C")]),
                kt("a/U.kt", "p", idents=["A"])]
        symbols, _, _ = self.run_dead(rows, ["a/A.kt"], {"layout.xml": "<View class='C'/>"})
        self.assertEqual(self.names(symbols), ["B"])

    def test_files_outside_inventory_are_not_candidates_but_count_as_use(self):
        rows = [kt("a/A.kt", "p", [decl("Alone")]),
                kt("test/T.kt", "p", [decl("OnlyInTest")], idents=["Alone"])]
        symbols, _, _ = self.run_dead(rows, ["a/A.kt"])
        self.assertEqual(symbols, [])

    def test_override_operator_and_entry_annotations_are_not_candidates(self):
        decls = [decl("o", "function", "member", "A", modifiers=["override"]),
                 decl("plus", "function", "member", "A", modifiers=["operator"]),
                 decl("provide", "function", "member", "A", annotations=["Provides"]),
                 decl("pv", "function", annotations=["Preview"]),
                 decl("flag", "property", annotations=["SerializedName"]),
                 decl("main", "function"),
                 decl("plain", "function")]
        symbols, _, skipped = self.run_dead([kt("a/A.kt", "p", decls)])
        self.assertEqual(self.names(symbols), ["plain"])
        self.assertEqual(skipped["override/operator"], 2)
        self.assertEqual(skipped["entry annotation"], 3)

    def test_backtick_names_local_and_extension_declarations_are_skipped(self):
        decls = [decl("`should work`", "function", "member", "A"),
                 decl("tmp", "function", "local"),
                 decl("Ext", "extension")]
        symbols, _, _ = self.run_dead([kt("a/A.kt", "p", decls)])
        self.assertEqual(symbols, [])

    def test_string_template_use_through_identifiers_counts_as_used(self):
        rows = [kt("a/A.kt", "p", [decl("NAME", "property")]),
                kt("a/U.kt", "p", idents=["NAME"])]     # `"$NAME"` reaches ts_scan as an identifier
        symbols, _, _ = self.run_dead(rows, ["a/A.kt"])
        self.assertEqual(symbols, [])

    def test_swift_stored_property_is_not_a_candidate_computed_is(self):
        decls = [decl("stored", "property", "member", "S", computed=False),
                 decl("derived", "property", "member", "S", computed=True),
                 decl("body", "property", "member", "S", computed=True)]
        symbols, langs, _ = self.run_dead([sw("S.swift", decls)])
        self.assertEqual(langs, ["swift"])
        self.assertEqual(self.names(symbols), ["derived"])

    def test_kotlin_property_read_from_java_through_its_accessors_is_used(self):
        rows = [kt("a/A.kt", "p", [decl("count", "property", "member", "A"),
                                   decl("label", "property", "member", "A"),
                                   decl("enabled", "property", "member", "A"),
                                   decl("unread", "property", "member", "A"),
                                   decl("isOpen", "property", "member", "A"),
                                   decl("getOther", "function", "member", "A")],
                   idents=["A"])]
        java = "a.getCount(); a.setLabel(x); a.isEnabled(); a.getGetOther(); a.setOpen(true);"
        symbols, _, _ = self.run_dead(rows, resources={"U.java": java})
        self.assertEqual(self.names(symbols), ["getOther", "unread"])

    def test_swift_coding_keys_is_a_convention_name(self):
        # Codable reads `enum CodingKeys` by name; nothing in the code mentions it.
        decls = [decl("Dto", "type"), decl("CodingKeys", "type", "member", "Dto",
                                           inherits=["String", "CodingKey"])]
        symbols, _, skipped = self.run_dead([sw("Dto.swift", decls, ["Dto"])])
        self.assertEqual(symbols, [])
        self.assertEqual(skipped["convention name"], 1)

    def test_swift_preview_provider_is_skipped(self):
        d = decl("Foo_Previews", "type", inherits=["PreviewProvider"])
        symbols, _, _ = self.run_dead([sw("P.swift", [d])])
        self.assertEqual(symbols, [])

    def test_member_of_type_inheriting_unknown_name_gets_60(self):
        decls = [decl("Impl", "type", inherits=["ExternalListener"]),
                 decl("onEvent", "function", "member", "Impl"),
                 decl("Own", "type", inherits=["Impl"]),
                 decl("ownFn", "function", "member", "Own")]
        symbols, _, _ = self.run_dead([kt("a/A.kt", "p", decls, idents=["Impl", "Own"])])
        by = {s["name"]: s["confidence"] for s in symbols}
        self.assertEqual(by, {"onEvent": 60, "ownFn": 100})

    def test_swift_resource_words_count_only_for_swift(self):
        rows = [sw("S.swift", [decl("Cell")])]
        symbols, _, _ = self.run_dead(rows, resources={"Main.storyboard": "customClass='Cell'"})
        self.assertEqual(symbols, [])
        rows = [kt("A.kt", "p", [decl("Cell")])]
        symbols, _, _ = self.run_dead(rows, resources={"Main.storyboard": "customClass='Cell'"})
        self.assertEqual(self.names(symbols), ["Cell"])

    def test_tracked_code_files_outside_the_scan_count_as_use(self):
        # A generated (or too large, or excluded) file is not in the scan, yet
        # it is compiled with the module and uses the names it mentions.
        rows = [kt("a/A.kt", "p", [decl("Used"), decl("Gone")]),
                sw("s/S.swift", [decl("SwiftUsed")])]
        resources = {"gen/Generated.kt": "// Generated by X\nval x = Used()\n",
                     "build.gradle.kts": "plugins { id(\"x\") }\n",
                     "gen/Gen.swift": "let y = SwiftUsed()\n",
                     # Scanned files are read through their scan rows only.
                     "a/A.kt": "class Used\nclass Gone\n"}
        symbols, _, _ = self.run_dead(rows, resources=resources)
        self.assertEqual(self.names(symbols), ["Gone"])

    def test_untracked_and_oversized_resources_are_not_read(self):
        # .build/ (SPM checkouts) and ignored folders depend on the machine;
        # a resource over the size cap is a vendored blob, not the project.
        rows = [sw("S.swift", [decl("Hidden"), decl("Big"), decl("Seen")])]
        symbols, _, _ = self.run_dead(
            rows, resources={"Seen.plist": "Seen", "big.json": "Big " + "x" * 100},
            untracked={".build/checkouts/Lib/x.h": "Hidden"}, max_bytes=50)
        self.assertEqual(self.names(symbols), ["Big", "Hidden"])

    def test_a_service_loader_file_is_a_resource(self):
        # hh-android: a KSP processor is named only in
        # META-INF/services/com.google.devtools.ksp.processing.SymbolProcessorProvider.
        rows = [kt("P.kt", "p", [decl("Provider")])]
        symbols, _, _ = self.run_dead(
            rows, resources={"src/main/resources/META-INF/services/a.b.SymbolProcessorProvider":
                             "p.Provider\n"})
        self.assertEqual(self.names(symbols), [])

    def test_build_directories_are_not_read_as_resources(self):
        rows = [kt("A.kt", "p", [decl("Gen")])]
        by = {r["file"]: r for r in rows}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "build").mkdir()
            (Path(tmp) / "build" / "x.xml").write_text("Gen")
            symbols, _, _ = M.dead_symbols(by, tmp, ["A.kt"])
        self.assertEqual(self.names(symbols), ["Gen"])

    def test_merge_into_dead_layer(self):
        sym = [{"file": "A.kt", "name": "x"}]
        layer = {"status": "not_measured", "reason": "no supported sources", "symbols": []}
        out = M.merge_into_dead(layer, sym, ["kotlin"], {"override/operator": 1})
        self.assertEqual((out["status"], out["reason"], out["languages_measured"]),
                         ("measured", None, ["kotlin"]))
        layer = {"status": "not_measured", "reason": "vulture unavailable: x", "symbols": []}
        self.assertEqual(M.merge_into_dead(layer, sym, ["kotlin"])["status"], "partial")
        layer = {"status": "measured", "reason": None, "languages_measured": ["python"],
                 "symbols": [{"file": "a.py"}]}
        out = M.merge_into_dead(layer, sym, ["swift"])
        self.assertEqual(out["languages_measured"], ["python", "swift"])
        self.assertEqual(len(out["symbols"]), 2)


if __name__ == "__main__":
    unittest.main()
