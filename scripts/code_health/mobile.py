"""Import graph, cycles and dead-code candidates for Kotlin and Swift.

Works on rows from `ts_scan.py` (one dict per file), so it imports nothing
from the tree-sitter environment. Both analyses are name based: tree-sitter
gives declarations and the identifiers a file mentions, not resolved types.
The rules were checked on hh-android (Kotlin) and ios-apps (Swift).
"""

import collections
import os
import re

from . import discovery as _discovery
from . import pyast as _pyast

# File cycles inside one module are legal in Kotlin and Swift: the compiler
# builds the whole module at once. A cycle of tens of files is what an agent
# has to read as a whole. hh-android: 470 cycles, 39 of 10+ files; ios-apps:
# 337 cycles, 61 of 10+.
CYCLE_MIN_FILES = 10

KOTLIN_EXT = (".kt", ".kts")
SWIFT_EXT = (".swift",)

_TOP_KINDS = {"type", "typealias", "function", "property"}


def language_of(path):
    if path.endswith(KOTLIN_EXT):
        return "kotlin"
    if path.endswith(SWIFT_EXT):
        return "swift"
    return None


def _scanned(rows):
    """Rows that carry a scan result, not an error stub."""
    return [r for r in rows if "declarations" in r]


def _module_of(path):
    parts = path.split("/")
    for i in range(len(parts) - 1, 0, -1):
        if parts[i] in ("Sources", "src"):
            return "/".join(parts[:i])
    return "/".join(parts[:-1])


def kotlin_graph(rows, stats=None):
    """`{file: sorted files it depends on}` over Kotlin rows. Through the
    file's own package and wildcard imports, a name declared in several files
    of one package (mapper extensions `fun X.toUi()` in every feature file)
    is skipped (`stats` `kotlin_ambiguous` counts the skips); an explicit
    import of it still links every declaring file."""
    rows = _scanned(rows)

    def link(f, pkg, used):
        for name in used & set(pkg):
            if len(pkg[name]) == 1:
                graph[f] |= pkg[name]
            elif stats is not None:
                stats["kotlin_ambiguous"] += 1

    graph = {r["file"]: set() for r in rows}
    top = collections.defaultdict(set)          # (package, name) -> files
    by_pkg = collections.defaultdict(lambda: collections.defaultdict(set))
    for r in rows:
        for d in r["declarations"]:
            if d["scope"] == "top" and d["kind"] in _TOP_KINDS:
                top[(r.get("package"), d["name"])].add(r["file"])
                by_pkg[r.get("package")][d["name"]].add(r["file"])
    for r in rows:
        f, used = r["file"], set(r["identifiers"])
        for imp in r.get("imports") or []:
            path = imp["path"]
            if imp["wildcard"]:
                link(f, by_pkg.get(path, {}), used)
                continue
            parts = path.split(".")
            # Longest package prefix that has a top-level declaration of the
            # next segment: `a.b.C.Inner` resolves to the file declaring `C`.
            for i in range(len(parts) - 1, 0, -1):
                hit = top.get((".".join(parts[:i]), parts[i]))
                if hit:
                    graph[f] |= hit
                    break
        link(f, by_pkg.get(r.get("package"), {}), used)
        graph[f].discard(f)
    return {f: sorted(v) for f, v in graph.items()}


def swift_graph(rows, stats=None):
    """`{file: sorted files}` over Swift rows. Swift has no file imports, so
    an edge is a mentioned top-level type name. A name declared in several
    files is taken from the file's own module, else skipped (`stats`
    `ambiguous` counts the skips)."""
    rows = _scanned(rows)
    graph = {r["file"]: set() for r in rows}
    decl = collections.defaultdict(set)
    for r in rows:
        for d in r["declarations"]:
            if d["scope"] == "top" and d["kind"] in ("type", "typealias"):
                decl[d["name"]].add(r["file"])
    for r in rows:
        f = r["file"]
        mod = _module_of(f)
        for name in r["identifiers"]:
            files = decl.get(name)
            if not files:
                continue
            if len(files) == 1:
                graph[f] |= files
                continue
            same = {x for x in files if _module_of(x) == mod}
            if len(same) == 1:
                graph[f] |= same
            elif stats is not None:
                stats["ambiguous"] += 1
        graph[f].discard(f)
    return {f: sorted(v) for f, v in graph.items()}


def strongly_connected(graph):
    """Components of size >= 2 (Tarjan, no recursion), each sorted, the list
    ordered largest first."""
    index, low, on_stack, stack, comps = {}, {}, set(), [], []
    counter = 0
    for start in graph:
        if start in index:
            continue
        index[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        work = [(start, iter(sorted(graph[start])))]
        while work:
            node, it = work[-1]
            nxt = next(it, None)
            if nxt is not None:
                if nxt not in graph:
                    continue
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(sorted(graph[nxt]))))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                comp = []
                while True:
                    x = stack.pop()
                    on_stack.discard(x)
                    comp.append(x)
                    if x == node:
                        break
                if len(comp) > 1:
                    comps.append(sorted(comp))
    comps.sort(key=lambda c: (-len(c), c))
    return comps


def measure_graph(rows_by_file, cycle_min_files=CYCLE_MIN_FILES):
    """Kotlin and Swift import graphs: cycles, degree, stats.

    `rows_by_file` is `{file: ts_scan row}`. All cycles are returned;
    `cycle_min_files` is recorded in the result so findings can cut them.
    """
    by_lang = {"kotlin": [], "swift": []}
    for path, row in rows_by_file.items():
        lang = language_of(path)
        if lang and "declarations" in row:
            by_lang[lang].append(row)
    stats = collections.Counter()
    graph = {}
    languages = []
    if by_lang["kotlin"]:
        languages.append("kotlin")
        graph.update(kotlin_graph(by_lang["kotlin"], stats))
    if by_lang["swift"]:
        languages.append("swift")
        graph.update(swift_graph(by_lang["swift"], stats))
    fan_in = {f: 0 for f in graph}
    for targets in graph.values():
        for t in targets:
            fan_in[t] = fan_in.get(t, 0) + 1
    return {
        "languages_measured": languages,
        "cycles": strongly_connected(graph),
        "degree": [{"module": f, "fan_out": len(graph[f]), "fan_in": fan_in[f]}
                   for f in sorted(graph)],
        "cycle_min_files": {"kotlin": cycle_min_files, "swift": cycle_min_files},
        "stats": {"edges": sum(len(v) for v in graph.values()),
                  "files": len(graph),
                  "swift_ambiguous_names_skipped": stats["ambiguous"],
                  "kotlin_ambiguous_names_skipped": stats["kotlin_ambiguous"]},
    }


def merge_into_imports(imports_layer, graph_result):
    """Fold the Kotlin/Swift graph into the imports layer, the way
    `measure._merge_js_imports` folds madge's result in."""
    if not graph_result["languages_measured"]:
        return imports_layer
    imports_layer["languages_measured"] = sorted(
        set(imports_layer.get("languages_measured", [])) | set(graph_result["languages_measured"]))
    imports_layer["cycles"] = list(imports_layer.get("cycles", [])) + graph_result["cycles"]
    imports_layer["degree"] = list(imports_layer.get("degree", [])) + graph_result["degree"]
    thresholds = dict(imports_layer.get("cycle_min_files") or {})
    thresholds.update(graph_result["cycle_min_files"])
    imports_layer["cycle_min_files"] = thresholds
    imports_layer["graph_stats"] = graph_result["stats"]
    if imports_layer.get("status") == "not_measured":
        # The Python pass says it had nothing to read; any other reason (madge
        # failed) stays, now as a partial result.
        if imports_layer.get("reason") in (None, _pyast.NO_PYTHON_REASON):
            imports_layer["status"] = "measured"
            imports_layer["reason"] = None
        else:
            imports_layer["status"] = "partial"
    return imports_layer


# ---------------------------------------------------------------- dead code

# Files that can refer to a Kotlin or Swift name without being Kotlin/Swift.
_RESOURCE_EXT = {
    "kotlin": (".java", ".xml", ".pro", ".gradle", ".txt"),
    "swift": (".storyboard", ".xib", ".plist", ".m", ".h", ".mm", ".strings",
              ".yml", ".yaml", ".json", ".stencil"),
}
_SKIP_DIRS = {".git", "build", ".gradle", "DerivedData", "Carthage", "Pods"}
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_KOTLIN_ENTRY = {
    "Provides", "Binds", "BindsInstance", "IntoSet", "IntoMap", "JvmStatic",
    "JavascriptInterface", "Test", "Before", "After", "BeforeClass", "AfterClass",
    "Subscribe", "OnLifecycleEvent", "BindingAdapter", "Keep", "EntryPoint",
    "AndroidEntryPoint", "HiltAndroidApp", "Module", "SerializedName", "Json",
    "SerialName", "Inject", "ProvidedBy", "InjectConstructor", "OnClick",
    "VisibleForTesting"}
_SWIFT_ENTRY = {
    "objc", "IBAction", "IBOutlet", "IBInspectable", "IBSegueAction", "NSManaged",
    "main", "UIApplicationMain", "NSApplicationMain", "Test", "objcMembers",
    "_cdecl", "_silgen_name"}
# Names the system calls: SwiftUI, Codable, Hashable, CustomStringConvertible.
_SWIFT_NAMES = {"body", "previews", "makeBody", "makeUIView", "updateUIView",
                "makeUIViewController", "updateUIViewController", "makeCoordinator",
                "hash", "encode", "description", "CodingKeys"}


def _usage_words(repo_root, languages, scanned, max_bytes=None):
    """Words of the tracked files that can use a Kotlin or Swift name but
    have no scan row: resources up to `max_bytes`, and every Kotlin/Swift
    file the scan does not hold (generated, too large, excluded) whatever its
    size -- it is compiled with the module. Only tracked files: ignored
    folders (`.build`, `node_modules`) depend on the machine."""
    words = {lang: set() for lang in languages}
    for rel in _discovery.tracked_files(repo_root):
        if any(part in _SKIP_DIRS for part in rel.split("/")[:-1]) or rel in scanned:
            continue
        own = language_of(rel)
        if own is not None:
            targets, cap = ([own] if own in words else []), None
        else:
            targets, cap = [lang for lang in languages if rel.endswith(_RESOURCE_EXT[lang])
                            or (lang == "kotlin" and "/META-INF/services/" in "/" + rel)], \
                max_bytes
        path = os.path.join(str(repo_root), rel)
        if not targets or os.path.islink(path):
            continue
        try:
            if cap is not None and os.path.getsize(path) > cap:
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                found = _WORD.findall(fh.read())
        except OSError:
            continue
        for lang in targets:
            words[lang].update(found)
    return words


def dead_symbols(rows_by_file, repo_root, inventory_source, max_bytes=None):
    """Name-based dead-code candidates in Kotlin and Swift.

    Returns `(symbols, languages_measured, skipped_counts)`. A symbol is a
    declaration whose name appears nowhere else: not in any scanned file
    (tests count as use), not in a tracked Kotlin/Swift file the scan does not
    hold and not in a tracked resource file up to `max_bytes`. Only files in
    `inventory_source` are candidates; the rest of `rows_by_file` only
    supplies usage. Confidence is 100, or 60 for a member of a type that
    inherits a name missing from the repository (an external protocol or
    interface may require it).
    """
    scanned = {p: r for p, r in rows_by_file.items()
               if "declarations" in r and language_of(p)}
    languages = sorted({language_of(p) for p in scanned})
    if not languages:
        return [], [], {}
    resources = _usage_words(repo_root, languages, scanned, max_bytes)
    used = {lang: set(resources[lang]) for lang in languages}
    for path, row in scanned.items():
        used[language_of(path)].update(row["identifiers"])

    declared_types = {lang: set() for lang in languages}
    for path, row in scanned.items():
        for d in row["declarations"]:
            if d["kind"] in ("type", "typealias"):
                declared_types[language_of(path)].add(d["name"])
    external = set()                       # (file, container) inheriting an unknown name
    for path, row in scanned.items():
        known = declared_types[language_of(path)]
        for d in row["declarations"]:
            if d["kind"] in ("type", "extension") and any(
                    n not in known for n in d.get("inherits") or []):
                external.add((path, d["name"]))

    symbols, skipped = [], collections.Counter()
    for path in sorted(inventory_source):
        row = scanned.get(path)
        if row is None:
            continue
        lang = language_of(path)
        entry = _KOTLIN_ENTRY if lang == "kotlin" else _SWIFT_ENTRY
        for d in row["declarations"]:
            if d["scope"] == "local" or d["kind"] == "extension":
                continue
            name = d["name"]
            mods, anns = set(d["modifiers"]), set(d["annotations"])
            if name in used[lang] or name.startswith("`"):
                continue
            if lang == "kotlin" and d["kind"] == "property" and name[:1].isalpha():
                # Java reads a Kotlin property `count` as getCount()/setCount()/isCount(),
                # and writes `isOpen` through setOpen().
                cap = name[0].upper() + name[1:]
                accessors = {prefix + cap for prefix in ("get", "set", "is")}
                if re.match(r"is[A-Z]", name):
                    accessors.add("set" + name[2:])
                if accessors & used[lang]:
                    continue
            if mods & {"override", "operator", "dynamic"}:
                skipped["override/operator"] += 1
            elif anns & entry or any("Preview" in a for a in anns):
                skipped["entry annotation"] += 1
            elif name == "main" or (lang == "swift" and name in _SWIFT_NAMES):
                skipped["convention name"] += 1
            elif lang == "swift" and d["kind"] == "property" and not d.get("computed"):
                skipped["swift stored property"] += 1
            elif lang == "kotlin" and d["kind"] == "property" and anns:
                skipped["annotated property"] += 1
            elif lang == "swift" and d["kind"] == "type" and \
                    "PreviewProvider" in (d.get("inherits") or []):
                skipped["preview provider"] += 1
            else:
                confidence = 60 if (d["scope"] == "member"
                                    and (path, d["container"]) in external) else 100
                symbols.append({
                    "file": path, "line": d["line"], "name": name,
                    "message": "unused %s '%s'" % (d["kind"], name),
                    "tool": "tree-sitter", "confidence": confidence, "kind": d["kind"],
                })
    return symbols, languages, dict(skipped)


def merge_into_dead(dead_layer, symbols, languages, skipped=None):
    """Fold Kotlin/Swift candidates into the layer `externals.run_dead` returns."""
    if not languages:
        return dead_layer
    dead_layer["languages_measured"] = sorted(
        set(dead_layer.get("languages_measured", [])) | set(languages))
    dead_layer["symbols"] = list(dead_layer.get("symbols") or []) + symbols
    if skipped:
        dead_layer["skipped_by_rule"] = dict(skipped)
    if dead_layer.get("status") == "not_measured":
        # run_dead says "no supported sources" when it had nothing to run; any
        # other reason (a tool that failed) stays, now as a partial result.
        if dead_layer.get("reason") in (None, "no supported sources"):
            dead_layer["status"] = "measured"
            dead_layer["reason"] = None
        else:
            dead_layer["status"] = "partial"
    return dead_layer
