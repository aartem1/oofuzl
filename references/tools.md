# Tool layer: install, invoke, parse, and the traps

Every fact below was a real bug during implementation, not a hypothetical. This file exists so a
future maintainer does not "simplify" one of these back into the bug it already was. Which metric
each tool feeds is catalogued in `<plugin-root>/references/metrics.md`; this file is about the tool
invocation itself — how to call it, how to parse its output, and what breaks when the call is
"simplified."

## `lizard` — size, complexity, parameters, nesting

Invocation: `lizard -ENS --csv <paths>`, with **no thresholds** — collect every row, apply this
plugin's own thresholds in Python afterward.

**`-ENS` is not optional.** It is what adds the 12th CSV column, `max_nested_structures`. Without
`-ENS` there is no nesting data in the output at all — the column simply does not exist, it is not
merely empty. The threshold field lizard itself understands for this metric is named
`max_nested_structures`; the intuitive short form `-Tnd=<n>` is **rejected outright** by the CLI.

**Column order** (no header row is emitted; parse positionally):

```
nloc, ccn, token, param, length, location, filename, function_name,
long_name, start_line, end_line, max_nested_structures
```

`long_name` contains commas and is quoted by lizard's own CSV writer — parse with `csv.reader`,
never `str.split(",")`, or a function whose signature contains a comma silently shifts every column
after it.

**`--csv` emits FUNCTION rows only.** A file with zero functions — a 5000-line constants file, a
generated data module, a barrel `__init__.py` — produces empty stdout and exit code 0. Nothing in
the output says the file was even considered. **File-level size therefore never comes from
lizard**; it comes from a direct read of the file (line count, char count, then the token estimate
in `<plugin-root>/references/metrics.md`). Without this, a 5000-line function-free file is
completely invisible to the measurer.

**Never `import lizard`.** On the calibration machine lizard was installed via `uv tool install`,
which is an *isolated* install: the `lizard` console script lands on `$PATH`, but the package is not
importable from the system Python interpreter — `import lizard` raises `ModuleNotFoundError` even
though `lizard --version` works fine in the same shell. Binary resolution therefore goes through
subprocess only, in this order: `$CODE_HEALTH_LIZARD` env override → `shutil.which("lizard")` →
`[sys.executable, "-m", "lizard"]` as a last resort (works when lizard was installed into the
current interpreter's own environment rather than an isolated tool install).

**The nesting column is not trustworthy for every language.** `lizard`'s nesting counter
(`lizard_ext/lizardnd.py`) resets on a closing brace: it increments on every `if`/`for`/`while`/...
token and decrements back to zero when it sees the reader's `bracket` token, `}` by default. That
works for a brace/semicolon language, where a function's own closing brace guarantees the reset. It
does **not** work for an indentation-based or `end`-keyword reader, which never emits that token —
the counter climbs across every control-flow keyword in the function and then keeps climbing into
every function that follows in the **same lizard invocation**, because nothing ever brings it back
to zero. Verified directly, with a flat-vs-deep probe run against real `lizard -ENS --csv`:

```
python  5 sequential `if`s (function depth 1)  -> nesting=5   (should be 1)
python  5 nested `if`s     (function depth 5)  -> nesting=5   (correct only by coincidence)
ruby    3 trailing-`if`s   (function depth 1)  -> nesting=3   (should be 1)
lua     5 sequential `if`/`then`/`end`         -> nesting=5   (should be 1)
js      flat / 5-deep                          -> 1 / 5       (correct when measured alone)
c, c++, c#, java, go, rust,
scala, php, objective-c    flat / 5-deep       -> 1 / 5       (correct when measured alone)
swift   `switch` with 4 cases, depth 1         -> nesting=6   (wrong even alone)
kotlin  `when` with 3 branches, depth 1        -> nesting=5   (wrong even alone)
```

Kotlin and Swift were on the "correct" line until the mobile probe (lizard 1.26.1, December 2026):
each `case` and each `when` branch counts as one more level, in a file measured alone and in a batch
alike (556 Kotlin and 1094 Swift functions agreed between the two runs). So lizard's nesting is not
used for them either. With tree-sitter available their nesting comes from the own pass described in
"tree-sitter — Kotlin and Swift nesting, import graph, dead code" below.

"Measured alone" is the catch. Brace readers reset on `}`, but the counter is still carried from one
file to the next, and after a file the reader gets wrong it starts too high. An ordinary typed React
component is enough (`CONFUSING_TSX` in `tests/test_sizes.py`):

```
lizard -ENS --csv lib.ts                -> isEqualValues nesting=1
lizard -ENS --csv card.tsx lib.ts       -> isEqualValues nesting=2
three such components, then lib.ts      -> isEqualValues nesting=4
```

And it does not reset between files or functions in one invocation, because `measure.py` chunks its
argv (`_ARG_CHUNK = 400`) and any real repository has more than one Python function in a chunk:

```
lizard -ENS --csv nest_flat.py nest_deep.py                -> 5, 10   (order-dependent)
lizard -ENS --csv nest_deep.py nest_flat.py                -> 5, 10
lizard -ENS --csv nest_flat.py nest_flat.py nest_flat.py    -> 5, 10, 15
```

For Python this is not a metric with an off-by-something error — it is a monotonically increasing
counter whose final value depends on `argv` order. `code_health/sizes.py` (`_apply_nesting_source`)
replaces it, for every `.py` function, with an exact value computed independently from the same AST
`code_health/pyast.py` already parses (`pyast.measure_nesting`), joined to lizard's row by
`(file, start_line)` — not by function name, because a nested or method function's name does not
reliably agree between the two (lizard qualifies it, e.g. `outer.inner`; `ast` reports the bare
`inner`), while `start_line` was verified to agree in every case tested, decorators and multi-line
decorators included. `scripts/guard.py` carries an independent copy of the same AST pass, for the
same reason it already carries its own CSV parser: it cannot import `code_health`.

For every language other than Python, Kotlin and Swift nesting is reported as `None` — "not
measured" — rather than lizard's number, which depends on the files measured before it. Running
lizard once per file would make the brace languages correct again, at a large cost in time on a big
repository. Kotlin and Swift are `None` as well when tree-sitter is not available. `None` never
reaches the `>=` threshold comparison and never produces a `too_deep_nesting` finding; it is not
silently treated as zero.

## `git log --numstat` — churn

Invocation:

```
git -C <repo> log --since="<window> days ago" --no-merges --numstat -z -M \
    --format="%H%x09%aI%x09%aE"
```

Every flag earns its place; the obvious simplification of any one of them reintroduces a bug:

- **`git -C <repo>`, no `-- .` pathspec.** `-- .` is resolved relative to the *current working
  directory*, not the repo. `measure.py --repo PATH` invoked from anywhere other than `PATH` itself
  would silently scope the log to a subtree, or to nothing.
- **`-z` is required, not cosmetic, when `-M` (rename detection) is on.** Without `-z`, `-M` emits
  the brace-compressed rename form `src/{old => new}/mod.py` for a same-directory rename (or the
  fully bracketed form for a cross-directory one). A `split(" => ")` fold on that string produces
  `src/{old` and `new}/mod.py` — two garbage paths, neither of which exists. With `-z`, a rename
  instead arrives as a numstat line with an **empty path field**, immediately followed by two
  separate NUL-terminated records: the old path, then the new path. The brace-compressed form never
  appears once `-z` is present.
- **`%aE` (author email) must be requested explicitly alongside `%aI`.** `%aI` is the author
  *date*, not an identity. Without `%aE` in the format string there is no author identity in the
  output at all — grouping churn by author silently degrades to "one unnamed author per commit".
- **Binary files emit `-` for both the added and removed count**, not integers. The parser needs an
  explicit branch (`"-" if field == "-" else int(field)`); feeding `"-"` to `int()` unguarded is a
  crash on the first binary file in the window, not a slow degradation.

**Record layout changes shape with `-z`.** `--format` composes with `--numstat`: **without** `-z`
the commit header line is followed by a *blank line*, then the numstat block. **With** `-z` there is
no blank line at all — every record, header and numstat alike, is NUL-terminated instead. Verified
output (NUL shown as `|`):

```
<sha>\t<date>\t<email>|1\t0\t|src/old/mod.py|src/new/mod.py|<sha>\t<date>\t<email>|-\t-\tblob.bin|3\t0\tsrc/old/mod.py|
```

Read left to right: a header record, then a numstat row `added\tremoved\t` with an **empty** path
field (a rename), followed by the two path records that belong to it; then the next header; then a
plain numstat row; then a binary row (`-\t-\t<path>`).

**Header detection uses a 40-hex-SHA regex (`^[0-9a-f]{40}\t`), not a heuristic.** Two heuristics
that look reasonable both break on real data:

- "first field is not numeric" fails because a SHA can happen to consist entirely of decimal
  digits, which is numeric.
- "the record has exactly N fields" fails on an ordinary numstat row whose path contains `@` — a
  three-field numstat row is shaped exactly like a three-field header for some inputs, so field
  count alone cannot distinguish them.

The regex anchors on the one structural fact that is always true of a header and never true of a
numstat row: a 40-character lowercase-hex SHA followed by a tab.

## gitwildmatch versus `fnmatch` / `PurePath.match`

`measure.py` is stdlib-only, so exclusion and test-classification patterns (`.code-health/config.json`
`exclude` / `tests`) are matched with a small purpose-built gitwildmatch-semantics matcher, not
`fnmatch` or `pathlib.PurePath.match`. This is not a style preference — the stdlib matchers give
**wrong answers**, verified:

```python
import fnmatch
fnmatch.fnmatch("dist/a.js", "**/dist/**")             # False -- should match
fnmatch.fnmatch("packages/web/dist/a.js", "**/dist/**") # True
fnmatch.fnmatch("node_modules/x.js", "**/node_modules/**")  # False -- should match
```

The rule gitwildmatch actually implements: **`**/` means zero or more directories**, not "one or
more". `**/dist/**` must match a top-level `dist/a.js` exactly as it matches a nested
`packages/web/dist/a.js`; neither `fnmatch.fnmatch` nor `PurePath.match` implements that — both
require at least one directory component to satisfy a leading `**/`. A config that excludes
`**/node_modules/**` intending to skip every `node_modules` directory anywhere in the tree, matched
with plain `fnmatch`, silently fails to exclude one sitting at the repository root — exactly the
common case.

**`guard.py` carries a verbatim copy of the same matcher**, for the same reason it carries its own
CSV parser and its own nesting pass: it never imports `code_health`. It used `fnmatch` until it was
measured against the real matcher over thirteen plausible patterns and disagreed on six of them, in
both directions. `tests/test_parser_agreement.py` now runs both implementations over a
pattern × path corpus so the copies cannot drift again.

**A pattern that matches a directory excludes everything under it**, and a trailing slash means
"directory". Both are gitignore rules, and both were missing: `vendor` and `build/` — the shapes a
user copies straight out of `.gitignore` — matched the bare directory name only, which never equals
a file path, so the audit excluded nothing and the ratchet (under `fnmatch`) excluded everything.
The regex therefore ends with `(?:/.*)?$`, and a trailing slash is stripped before translation.

## `npx -y` and Python installs

`npx -y <pkg>` downloads into the npx cache on first use and needs network access; offline, the
layer that depends on it (`dup.exact` via `jscpd`, JS/TS `imports` via `madge`) reports
`not_measured` with `reason: network unavailable`, and the rest of the audit still completes — a missing optional tool is never fatal to the run.

`pip install --user` is **refused** under PEP 668 on a Homebrew Python — verified,
`error: externally-managed-environment` / `EXTERNALLY-MANAGED` is present on the calibration
machine. Python tool provisioning (`lizard`, `vulture`, `pre-commit`) therefore tries, in order:
`uv tool install` → `pipx install` → a **plugin-owned venv** under
`${XDG_DATA_HOME:-$HOME/.local/share}/code-health/venv` as the fallback that always works regardless
of how the system Python is managed.

## Tool versions: latest stable per audit

`measure.py --update-tools` (implies `--install-missing`) moves each tool the requested layers need
to the latest stable release before measuring:

- The version comes from the tool's registry, with a 15-second timeout: PyPI
  `https://pypi.org/pypi/<pkg>/json` (`info.version`) for `lizard`, `vulture`, `pre-commit`; the npm
  registry `https://registry.npmjs.org/<pkg>/latest` for `jscpd`, `madge`, `knip`. Both give the
  stable release; a version that is not a plain release number is refused.
- Python tools: `uv tool install --force <pkg>==<v>` → `pipx install --force <pkg>==<v>` → the
  plugin venv with `pip install <pkg>==<v>`. npx tools run as `npx -y <pkg>@<v>`: the spec is kept in
  the tool's state (`spec`) and used for the probe, the install and every run of the audit.
- The constants in `code_health/externals.py` (`LIZARD_VERSION`, `VULTURE_VERSION`, the `pin` of each
  npx tool) are the **fallback**: they are what gets installed when the registry cannot be reached
  and the tool is missing. A tool that is already installed is never made worse: a failed lookup or
  install keeps it, and the reason goes to `update_error`.
- The `tools` block records, per tool, `version` (what actually ran), `latest` (registry answer or
  `null`), `previous_version` (before this run), `updated` (the version changed in this run; a fresh
  install is `installed_by_us`, not `updated`) and `update_error` (one line or `null`). A PATH binary
  that shadows the one just installed shows up as `update_error`, not as a silent success.
- History lines carry `tools: {name: version}`, including the SonarQube server and scanner passed
  with `--tool NAME=VERSION`. The audit compares with `--compare-history` and appends its line with
  `--record-history FILE --from <measure.json>` only after Sonar succeeded. The next audit compares them with its own tools
  and `--brief` adds `tool_changes` and a one-line `tool_changes_note` ("Инструменты обновились с
  прошлого аудита: lizard 1.23.0 → …") when something moved, so a metric jump after an upgrade is
  not read as a change in the code.
- What an unpinned tool can break is the reason the pins exist at all (see the `vulture` exit codes
  below). The parsers therefore refuse to guess: an exit code outside the known set is
  `not_measured`, vulture output the parser cannot read makes the layer `partial`, and a lizard CSV
  of another width is an error.
- `scripts/guard.py` and the pre-commit hook keep `lizard==1.23.0` pinned on purpose: the baseline
  and its enforcement must run one lizard. `--update-tools` changes the audit's lizard, not the
  guard's.

## Platform linters — SwiftLint, detekt (`scripts/code_health/lint.py`)

The `lint` layer runs a linter only where the repository configured it (`.swiftlint.yml`, a
`detekt*.yml`) and on the version the repository pins: `realm/SwiftLint@X` in `Mintfile`; in
`gradle/libs.versions.toml` the version of the detekt plugin entry, else the `detekt` key, else the
only key containing `detekt` (`compose-rules-detekt` next to the tool's own key is ambiguous);
else the Gradle plugin line. The repository's own config
and baseline are used. This is close to the team's CI, not the same: detekt runs without a
classpath, and only the baseline next to the chosen config is applied (other modules' baselines are
listed in a reason note). `--install-missing`/`--update-tools` download the pinned version into
`~/.local/share/code-health/tools/` (SwiftLint `portable_swiftlint.zip` on macOS; detekt-cli
`-all.jar`, 1.x from GitHub releases, 2.x from Maven Central `dev.detekt:detekt-cli`). The download
is checked against the publisher's checksum when there is one — Maven Central's `.sha1`, the
sha256 `digest` GitHub gives release assets (SwiftLint 0.63.2 has one; detekt 1.23.8 predates
them, so only the version check applies; the tool state says which in `checksum`: `sha1`,
`sha256` or `not published`) — and used only after the binary reports that version.
Nothing is written into the repository: reports, a relaxed config and the SwiftLint cache live in a
temp directory.

Verified runs, December 2026:

```
ios-apps     SwiftLint 0.63.2 (Mintfile)   13772 files, 0 violations, ~2 min
hh-android   detekt 2.0.0-alpha.6          30837 files; 0 issues in source after the baseline,
                                           76 outside it (test resources, .idea), ~2 min
hh-android   detekt 1.23.8 (older HEAD)    592 issues after the baseline, ~150 s
```

What the run cannot see is said in the layer, never folded into a zero:

- **detekt is always `partial`.** The CLI runs without the classpath, so rules that need type
  resolution do not run, and rule sets from detekt plugins (ktlint wrapper, Compose rules, the
  repository's own rules) are not in the jar — `config.validation` is turned off in a second config
  so the CLI does not reject the file, and the skipped sections are listed in
  `plugin_sections_not_run`. The CLI differs by major version: configs are joined with `,` in 1.x
  and `:` in 2.x, the checkstyle report is `xml:` in 1.x and `checkstyle:` in 2.x, and 2.x writes
  file names relative to its working directory. Other majors are refused with the version in the
  reason.
- **`--excludes` is matched differently by the two majors** (checked with both jars on a
  repository that itself lives under a `build` folder): 1.x against the absolute path, so a bare
  `**/build/**` dropped every file; 2.x against the path relative to its working directory. So 1.x
  gets excludes anchored at the repository root, and 2.x runs with the repository root as its
  working directory (it writes nothing there). A run that reports `number of kt files: 0` is
  `not_measured`, not clean.
- **SwiftLint that cannot read the config is `not_measured`.** With a broken `.swiftlint.yml`
  SwiftLint exits 0 and lints with its defaults (`Falling back to default configuration` on
  stderr); that result is not the repository's, so it is not reported. A violation count that
  disagrees with the `Done linting!` summary, or 0 linted files, is not a clean result either.
- **Android Lint and Periphery need a Gradle or Xcode build.** Without `--build` they are named in
  `not_run`. With `--build` they run in a temporary clone; see "Build layer (`--build`)" below.
- **Suppressions are counted next to the violations**: inline `swiftlint:disable…` and Kotlin
  `@Suppress`/`@file:Suppress` per rule, and the entries of `detekt-baseline.xml` and
  `lint-baseline.xml`. On ios-apps 0 violations sit next to 608 inline disables in 473 files,
  166 of them `function_body_length`.

Each issue in source code becomes a `lint_issue` finding (one per tool, rule and file, `hard` when
the linter called any of them an error). `violations` and `by_rule` count source issues only;
issues in tests, generated and excluded files are `outside_source` and `outside_source_by_rule`
and are not findings.

## tree-sitter — Kotlin and Swift nesting, import graph, dead code

One tree-sitter pass over every `.kt`, `.kts` and `.swift` file (source and tests) feeds three
layers: nesting and Kotlin function rows in `size`, the file graph in `imports`, name-based
candidates in `dead`. It needs no build. The pass runs when one of those layers is requested and the
repository has such files. Without it the layers behave as in 0.8.0: lizard rows, `nesting: None`,
and Kotlin and Swift named in `languages_not_measured` with the tree-sitter reason.

**Install.** tree-sitter 0.25.2, tree-sitter-kotlin 1.1.0, tree-sitter-swift 0.7.4. They are compiled
wheels, so `--install-missing` builds a venv of its own, never the interpreter that runs
`measure.py`: `~/.local/share/code-health/tools/tree-sitter-0.25.2-kt1.1.0-sw0.7.4/`. The install is
`pip install --require-hashes --only-binary :all:` against `scripts/code_health/ts_requirements.txt`,
which pins the sha256 of every wheel PyPI publishes for those versions. A platform without a wheel
is a reason in the tool state, not a compiler run; the same for a Python older than 3.10. The venv
is built in a temp folder next to the target and moved into place after an import check, so a
half-finished install is never taken for the tool. `CODE_HEALTH_TREESITTER_PYTHON` points at an
interpreter that already imports the three packages and replaces the venv. Without
`--install-missing` a missing venv is reported as `not installed; --install-missing installs it`.

`ts_scan.py` runs as one separate process (`python -I ts_scan.py <repo>`, paths on stdin, one JSON
row per file) under that interpreter. Measured December 2026 on macOS arm64: hh-android 22,433 `.kt`
files in 4.3 s with parse errors in 124 of them; ios-apps 15,693 `.swift` files in 2.6 s with errors
in 121.

**Nesting rules** (`ts_scan.nesting`, the same shape as the Python rule in `pyast.py`):

| Language | Each of these adds one level |
|---|---|
| Kotlin | `if`, `when`, `for`, `while`, `do`-`while`, `try` (`catch` and `finally` are the same level) |
| Swift | `if` (including `if let`), `guard`, `switch`, `for`, `while`, `repeat`-`while`, `do` (`catch` is the same level) |

- An `else if` continues the chain of its `if`: one level, not one per link.
- The branches of a `when` or `switch` are not levels; the statement itself is one. lizard counts
  every branch, which is why its number is wrong for these languages even in a file alone.
- Lambdas and closures are transparent. `items.forEach { if (it) ... }` is one `if` deep, and a
  Compose `Column { Row { ... } }` is layout, not control flow.
- Nested functions, anonymous functions, accessors, classes and objects are measured on their own,
  from 0, and do not count in the function around them.
- A function whose own subtree has a parse error gets `nesting: None`, never a number read from a
  tree the grammar could not parse.

**How the rows join lizard's.**

- **Kotlin rows are rebuilt from tree-sitter** for every file the scan holds. lizard's Kotlin rows
  were wrong in two ways (1500 files of each repository compared): 636 of 2925 rows were
  "(anonymous)", lambdas reported as functions, and for 737 of 2289 matched rows the end line was
  shifted, because an expression-bodied function swallowed the class's closing brace. The rebuilt
  row takes length, nloc, CCN (lizard's decision points: `if`, `for`, `while`, `catch`, `&&`, `||`,
  `?:`, one per `when` branch, lambdas of the function included), token count, parameters and
  nesting from the tree. A Kotlin file the scan does not hold keeps lizard's rows with
  `nesting: None`.
- **Swift rows stay lizard's** (5,882 of 5,897 matched tree-sitter on start and end; the 15 without
  a pair were `lazy var x = { }()`). `nesting` is taken from the tree-sitter function that starts on
  the same line, joined by file + start line like Python's; no pair means `None`.
- `layers.size.nesting_source` records `kotlin_rows`, `swift_matched`, `swift_unmatched`,
  `parse_error_functions` and `not_measured`.

**Import graph** (`mobile.measure_graph`, layer `imports`). File to file, by names, not by
resolved types.

- *Kotlin:* an explicit `import a.b.C.Inner` resolves to the file with the top-level declaration
  `C` in the longest matching package prefix. `import a.b.*` and the file's own package add an edge
  for each name the file mentions that a file of that package declares at top level.
- *Swift:* files do not import files, so an edge is a mentioned top-level type or typealias name.
  A name declared in several files is taken from the mentioning file's own module (the path up to
  the last `Sources` or `src` folder, else its folder); if that still does not name one file the
  name is skipped. `imports.graph_stats.swift_ambiguous_names_skipped` counts the skips.
- Cycles are strongly connected components (Tarjan, no recursion). All of them go into
  `imports.cycles`. A finding needs 10 or more files (`mobile.CYCLE_MIN_FILES`, recorded as
  `imports.cycle_min_files`): a Gradle module or a Swift module compiles as a whole, so cycles
  between a few files of one module are normal. hh-android: 470 cycles, 39 of 10+ files; ios-apps:
  337 and 61. `degree` (fan-in, fan-out) is given for every Kotlin and Swift file.
- Symbol collisions in `derived` stay Python-only; the `derived` reason says so when a Kotlin or
  Swift graph was measured.

**Dead-code candidates** (`mobile.dead_symbols`, layer `dead`, `tool: tree-sitter`). A candidate is
a top-level or type-member declaration in a source file (not a test, not generated code) whose name
appears nowhere else: not in any scanned file, tests included, and not in a resource file. Resource
files are read as plain words: Kotlin `.java .xml .pro .kts .gradle .txt` and `META-INF/services/*`; Swift `.storyboard .xib
.plist .m .h .mm .strings .yml .yaml .json .stencil`. The folders `.git`, `build`, `.gradle`,
`DerivedData`, `Carthage` and `Pods` are skipped.

- Confidence 100: nothing else names the declaration. Confidence 60: the declaration is a member of
  a type that inherits a name not declared in the repository, so it may implement an external
  protocol or interface.
- Never a candidate: local declarations, extensions, members with `override`, `operator` or
  `dynamic`, entry-point annotations (Kotlin `Provides`, `Binds`, `Inject`, `Test`, `Subscribe`,
  `Keep`, `SerializedName`, `BindingAdapter` and others; Swift `objc`, `IBAction`, `IBOutlet`,
  `main`, `Test` and others; any annotation with `Preview` in its name), `main`, Swift names the
  system calls (`body`, `previews`, `makeUIView`, `hash`, `encode`, `description` and others), Swift
  stored properties, Kotlin properties with an annotation, types conforming to `PreviewProvider`,
  names in backticks. The count per rule is `dead.skipped_by_rule`.
- Every word inside a string literal counts as a use: code generators and reflection name types
  in strings (hh-android's analytics-gen writes `interfaceName = "FormFieldTouchAnalyticsEvent"` and
  generates the implementation). This also covers Kotlin's short template `"$NAME"`, which the
  grammar gives as plain string text.
- A file with a parse error loses subtrees into error nodes, so every word of its text counts as a
  use. A missed reference would turn a used symbol into dead code; the cost is a missed candidate.
- Name-based means a call through an interface, an overload or a same-named symbol elsewhere counts
  as a use. The result is a list to inspect, which is why `dead_symbol` stays capped at `P2`.
  Periphery under `--build` is the type-aware check for Swift; Kotlin has none without a build.

## Build layer (`--build`) — Android Lint, Periphery

`measure.py --build` runs the linters that need the project built. It is off by default: a build
takes minutes to an hour. Without the flag the `lint` layer names them in `not_run`. Code:
`scripts/code_health/build.py`, called from `lint.measure_lint`.

**Clone.** The build runs in a temporary `git clone --no-hardlinks` of the committed `HEAD`, never
in the user's checkout, and the clone is removed afterwards. Uncommitted changes are not built.
A checkout without a commit gives `build not run: ...`.

**What is copied from the checkout.** A fresh clone lacks what a developer's bootstrap made and git
ignores. Every ignored directory is copied into the clone (read only; APFS clones through `cp -c`
where possible) except `*.xcodeproj/`, `*.xcworkspace/`, `Derived/`, `DerivedData/`, `build/`,
`.gradle/`, `.kotlin/`, `.idea/` and `node_modules/` (`build._NOT_COPIED`), which the build
regenerates, and except a folder that is ignored only because everything inside it is. On ios-apps
this is `Carthage/`, `Tuist/.build` and the Tuist helper plugins: Carthage built with the installed
Xcode fails on OKSDK's deployment target, and fetching the SPM packages hung for 15 minutes. A
checkout that was never bootstrapped gives an honest "not run" with the reason from the failed step.
Credentials are neither printed nor copied; the build reads what the repository and the machine
configure.

**Android Lint** (an `AndroidManifest.xml` is tracked and `./gradlew` exists):

- Runs `./gradlew --no-daemon --no-scan --continue --console=plain lint` with the Gradle version
  of the repository's own wrapper. `--no-scan` because hh-android publishes a build scan to
  gradle.com for every local build; `--continue` so one module Lint cannot analyse does not hide the
  reports of the others.
- JDK 17 when installed (`CODE_HEALTH_JAVA_HOME` overrides; on macOS `java_home -v 17`), else
  `JAVA_HOME`. SDK: `ANDROID_HOME`, `ANDROID_SDK_ROOT`, `sdk.dir` in `local.properties`, then
  `~/Library/Android/sdk` and the usual Homebrew and Linux places; none found is a reason.
- Heap: `-Xmx` is RAM / 3 in GB, capped at 16 GB (floor 4), and replaces the repository's
  `org.gradle.jvmargs`. The repository's own 10 GB heap ran out of memory in one module on hh-android.
- Every module's `build/reports/lint-results-*.xml` is read. The repository's Lint config and
  baseline apply, since Lint reads them itself. Lint's notes about its own run are not issues: the
  baseline's "N filtered out" count goes to `baseline_filtered` and every `UnknownIssueId` to
  `unknown_issue_ids`, both on the linter's entry `lint.linters.android_lint`. Duplicate issues
  across reports are merged. Gradle tasks that failed are named in the reason and the layer is
  `partial`; the modules of a failed task are not in the result.
- Verified December 2026, hh-android, Android Lint 8.10.1: 511 module reports, about 14 minutes on a
  warm Gradle cache, 23 issues after the baseline. The baseline filtered 397; the Lint config holds
  919 unknown issue ids.

**Periphery** (`.periphery.yml` exists):

- The version comes from `Mintfile` (`peripheryapp/periphery@X`) and runs as `mint run`. `mint run`
  builds a package it does not have, so without `--install-missing` a version `mint which` does not
  find is a reason. Without `mint`, a `periphery` on PATH is used only when its version equals the
  pin; any other case is a reason.
- `strict: true` in `.periphery.yml` makes the scan exit 1 when it finds unused code; the JSON on
  stdout is still the result. Only a run without a JSON array is a failure.
- A Tuist project (`Tuist.swift`, `Workspace.swift`, `Project.swift` or `Tuist/Config.swift` tracked)
  first runs `tuist install` and `tuist generate --no-open` in the clone, with the tuist version
  `.tuist-version` pins. It looks in `~/.local/share/code-health/tools/tuist-<version>/`, then on
  PATH; with `--install-missing` it downloads `tuist.zip` of that release from
  github.com/tuist/tuist, checks it against the release's `SHASUMS256.txt` and unpacks it there
  (`unzip`, which keeps the framework's symlinks). Without the pinned version the tuist on PATH runs
  and the reason names `--install-missing`; no tuist at all is a reason.
- The scan is `periphery scan --format json --quiet -- -destination generic/platform=iOS Simulator`.
  The repository's `build_arguments` name a simulator model and OS the machine may not have; the
  generic destination builds the same code. The result becomes `lint` issues with `tool: periphery`.
- An Xcode newer than the repository's `.xcode-version` can reject deployment targets an older one
  allowed (Xcode 27.2 needs iOS 15.0 and macOS 12.0; ios-apps pins Xcode 26.2, and its packages
  declare iOS 13 and macOS 10.15). When the failed scan's log holds that kind of
  `*_DEPLOYMENT_TARGET … is set to X, but the range … is Y to …` error, the scan reruns once with
  those settings on the xcodebuild command line. Such a setting applies to every target, so its
  value is the highest the generated projects already use (third-party checkouts skipped), at least the floor: the app's own 16.0
  stays 16.0. Only errors count: older Xcode prints the same words as a warning. The linter's `build_settings` and `note` say so, and the audit report quotes the note.
- Verified on ios-apps: Periphery 3.2.0 fails to read a project generated by tuist 4.212 (`Cannot
  initialize PBXProductType from invalid String value com.apple.product-type.tool.host-build`). The
  repository pins tuist 4.49.1 in `.tuist-version`; with it the project loads (0.9.1). The build
  then needs the pinned Xcode 26.2: with Xcode 27.2, after the deployment-target rerun, Swift 6.4
  rejects `@MainActor()` in the Levitan package (`error: Expected type`). The plugin does not patch
  third-party code; the reason names the first compile errors and the installed and pinned Xcode.
- A failed scan's reason quotes its first compiler errors (deduplicated, paths relative to the
  clone) rather than the log's tail, and adds `installed Xcode X, the repository pins Y
  (.xcode-version)` when they differ.
- `verbose: true` in `.periphery.yml` puts log lines (`[version] 3.2.0`) on stdout before the JSON;
  the result is the JSON array that runs to the end of stdout.

**SwiftLint analyzer** rules are not run: they need a full `xcodebuild` compile log. When `.swiftlint.yml` lists `analyzer_rules`, the layer names them in `not_run`.

Every outcome is a result or a reason. No tool, no SDK, a failed build, a timeout (3 hours per
Gradle or Xcode step) is `ran: false` with the reason on that linter's entry. The `lint` layer is
`partial`, or `not_measured` when no linter ran.

## `madge --circular`

`madge --circular <path>` **replaces** the dependency map in its output rather than adding cycle
information to it — one invocation cannot give both the graph and the cycle list. The measurer
therefore always asks for `madge --json <path>` (the full dependency map) and derives cycles from
that graph itself, using the same cycle-detection routine as the Python `ast`-pass import graph.
This is also why `dependency-cruiser` earns no place here: the two outputs this plugin needs from a
JS/TS import graph, `cycles` and `degree` (fan-in/fan-out), both come from one `madge --json` call,
and a second tool would only be justified by a query madge cannot express.

## `vulture` exit codes

Verified at `vulture==2.16` (the pinned fallback; `--update-tools` may run a newer one). Verified exit codes of that version: `0` — clean; `3` — dead code found;
`1` — a file could not be parsed and nothing else was found; `2` — bad arguments. A file that cannot
be parsed is named on stderr whatever the exit code, so a run with stderr is `partial`. Older
versions exited `1` for dead code; the plugin used to accept only `0` and `1`, so with 2.16 every
repository that had dead code came back `not_measured` and `dead_symbol` was never emitted.
`tests/test_externals.py` runs the real tool.

`--min-confidence 80` drops unused functions and classes, which vulture rates at 60%; what remains
is mostly unused imports and variables. Lowering it brings in many false positives on framework
handlers.

## MinHash / LSH — the near-duplicate pass

Own implementation, no external dependency (`<plugin-root>/references/metrics.md` covers what
`near_duplicate` means and why it exists; this section covers the mechanics and their calibration).

- **128 permutations**, hashed via **XOR-salt** (`min(h ^ salt for h in hashes)` per permutation)
  rather than the classical `(a*h + b) mod prime` family. Measured: 0.90 ms per function at 100
  shingles with XOR-salt, versus 3.33 ms with the modular family — a ~3.7× difference that matters
  because every function in the repository gets a signature. Only candidate generation depends on
  the signature's speed; every candidate pair reported still gets an exact Jaccard computation, so
  the faster hash does not trade away accuracy.
- **32 bands × 4 rows** over each 128-permutation signature — the banding that turns "signatures
  are similar" into "these two are LSH *candidates*" cheaply, before the exact-Jaccard check.
- **Two separate LSH indexes are required, not one.** One index tuned so that a *lexical* Jaccard of
  0.60 becomes a candidate reaches ≈99% recall at `J=0.60`, but only ≈56% at `J=0.40` — the S-curve
  that banding produces falls off sharply below its tuned point. That 56% is exactly the floor the
  *structural* branch (renamed-identifier clones) needs to operate at: renamed-identifier clones
  routinely land in the 0.25–0.40 lexical range even when structurally near-identical, so a single
  lexical-tuned index would silently drop roughly half of exactly the clones that branch exists to
  catch. Hence two independent LSH indexes — one over the lexical signature, one over the
  structural signature — unioned into one candidate set before the exact-Jaccard filter.
- **Report threshold**: a pair is reported when `lexical >= 0.60` **or**
  (`structural >= 0.90` **and** `lexical >= 0.25`). The `0.25` floor, not the more obvious `0.40`,
  is itself a measured calibration: a real 7-line cache wrapper with three identifiers renamed
  scored `structural = 1.00`, `lexical = 0.32` — a `0.40` floor would have rejected exactly the case
  the structural branch exists to catch. Raising the structural bar to `0.90` (from a more
  permissive value) is the tradeoff that makes a `0.25` lexical floor safe: unrelated functions
  measured `structural = 0.07`, nowhere near either branch, and the `min_tokens = 40` cut plus a 2×
  size prefilter keep trivially-shaped small functions from ever becoming false-positive candidates.

The number surfaced to the user is always the **lexical** similarity — the figure comparable to a
manually-measured "64–75% pairwise similarity" baseline — even for pairs that were only found
through the structural index.

## `knip` and JS/TS dead code

JS/TS dead code is **not measured**, and the `dead` layer says so in its `reason`. `knip` used to be
invoked with `--reporter json` and its stdout thrown away: the layer appended `javascript` to
`languages_measured` on the return code alone. That is a confident "no dead code in JS/TS" produced
by parsing nothing — the same failure already corrected for `vulture`, whose exit codes say
nothing about which files it could not parse; stderr does.

There is no verified parser here for knip's JSON reporter, so the honest report is `not_measured`
with the reason naming exactly that, and knip is not invoked at all rather than paying a
900-second `npx` subprocess for output nobody reads. Adding a parser written against a guessed
schema would restore the same claim one level down. `vulture` output, by contrast, is parsed and
verified against real output:

```
d.py:1: unused import 'os' (90% confidence)
d.py:4: unused class 'Report' (60% confidence)
d.py:5: unused method 'helper' (60% confidence)
```

Both the symbol name and the confidence are extracted; the name is what makes a `dead_symbol`
finding id stable when lines move above it.

## Own comment reader — `scripts/code_health/comments.py`

No external tool: `tokenize` + `ast` for Python, an own `//` + `/* */` scanner for brace languages.
Which extensions the brace side is allowed to claim is decided by a probe, for the same reason
lizard's nesting column above is: a reader that half-works reports a number nobody checked.

**The declaration probe.** `trivial_doc` needs two things from a file — the comment, and the name of
the declaration the comment sits on. `extract_brace` supplies the first for anything using `//` and
`/* */`; `declarations_brace` supplies the second, and it is a line-shape matcher, not a parser. A
language whose declaration syntax it does not recognise still yields comments, so **every file of
that language reports `trivial_doc: count 0` and the layer reports `status: measured`** — "checked,
found nothing" for a language whose declarations are invisible. That is the same defect as lizard's
nesting counter one level down, so admission to `BRACE_EXT` is decided by feeding one realistic
declaration per extension and recording what comes back:

```
.c      static int read_block(int fd) {              -> read_block        pass
.h      static inline int cache_size(void) {         -> cache_size        pass
.cpp    int Cache::load_all(int fd) {                -> load_all          pass (after the :: fix)
.cc     std::string Cache::name() const {            -> name              pass (after the :: fix)
.hpp    class Cache {                                -> Cache             pass
.cs     public async Task<int> LoadAll(int fd) {     -> LoadAll           pass
.java   public double returnTotalPrice() {           -> returnTotalPrice  pass
.js     function returnTotalPrice() {                -> returnTotalPrice  pass
.jsx    export function UserRow(props) {             -> UserRow           pass
.mjs    export async function loadAll() {            -> loadAll           pass
.cjs    const load = function(x) {                   -> load              pass
.ts     export interface FiltersState {              -> FiltersState      pass
.tsx    export const UserRow = (props: Props) => {   -> UserRow           pass
.go     func (c *Cache) LoadAll() []Entry {          -> LoadAll           pass
.kt     fun loadAll(fd: Int): Int {                  -> loadAll           pass
.rs     pub fn parse_all(x: u8) -> u8 {              -> parse_all         pass
.swift  func loadAll(fd: Int) -> Int {               -> loadAll           pass
.scala  def loadAll(fd: Int): Int = {                -> loadAll           pass

.m      - (void)loadAllMarkers:(int)x {              -> {}                FAIL — removed
.mm     - (void)loadAllMarkers:(int)x {              -> {}                FAIL — removed
```

The probe is the shipped test `BraceLanguageProbeTests` in `tests/test_comments.py`, and
`test_the_probe_covers_every_extension_in_brace_ext` asserts the two lists are the same set — an
extension cannot be added to `BRACE_EXT` without a probe row that passes.

**What the probe changed.**

- **Kotlin and Swift had their own grammar, and the generic one read most of it wrong.** The probe
  above passed on `fun loadAll(...)` and `func loadAll(...)`, but a run on real code (the line after
  every doc comment in hh-android and ios-apps) found the common shapes invisible: extension
  functions `internal fun Long.moneyFormat(...) =`, `enum class Kind` (the name came out as `class`),
  `val`/`let` properties, `object`, `protocol`, `extension`, Swift enum `case`, `init`. Now `.kt`
  and `.swift` are tried first with `_mobile_declaration` (modifiers, then one keyword, then a rest
  read per keyword); a Swift `switch` case ends in `:` and is not a declaration, a Kotlin `when`
  branch has no keyword. Hit rate after a doc comment: Kotlin 4698 → 5952 of 6549 lines, Swift
  1219 → 13265 of 14849. What is still missed is mostly not a declaration (a `when` branch, a
  `// swiftlint:disable:next` line between the comment and the code) or a backticked name. Rows:
  `MOBILE_SHAPES` and `MOBILE_NOT_DECLARATIONS` in `tests/test_comments.py`.

- **C++ out-of-line member definitions were invisible.** `int Cache::load_all(int fd) {` — the
  ordinary shape of a definition whose declaration lives in the header — resolved to `{}`, so
  `.cpp`, `.cc`, `.hpp` and `.h` all reported measured zeros for their most common declaration.
  Fixed rather than dropped: `_TYPED_DECL` now accepts `::` in the return type (`std::string …`)
  and before the captured name, which reports the bare method name (`load_all`), the same way the
  Go receiver form reports `LoadAll` rather than `(c *Cache) LoadAll`. Only the **doubled** colon is
  accepted; a single one would make the JS object literal `handler: makeHandler(x),` read as a
  declaration of `makeHandler`, a call-site false positive `_is_statement` cannot catch because the
  line ends in a comma rather than a `;`.

- **`.m` and `.mm` are removed — Objective-C and Objective-C++ are `not_measured`.** Objective-C's
  method syntax, `- (void)loadAllMarkers:(int)x {`, matches none of the three declaration shapes:
  it is not a keyword form, not an arrow form, and the typed form requires the name to be preceded
  by whitespace-separated type tokens, not by a parenthesised return type. Supporting it needs a
  fourth declaration grammar with its own selector-splitting rules, which no other extension in the
  set exercises; until one exists with the same verification these three have, the honest report is
  "no reader", not a zero. `.m` carries a second, independent defect that would disqualify it even
  with an Objective-C declaration reader: **`.m` is MATLAB at least as often as it is Objective-C**,
  MATLAB comments are `%` and invisible to this scanner, and MATLAB's transpose operator `'` makes
  `_skip_literal` open a string literal that is never closed and swallows the rest of the file.
  Verified on a real MATLAB source: `extract(src, ".m")` returned `[]`, i.e. a measured zero on a
  file that is nothing but comments and code the reader cannot see. `discovery.SOURCE_EXT` still
  lists `.m` — that is a different list, for file inventory rather than comment reading, and it is
  unaffected.

- **`.lua`, `.rb` and `.php` were never in the set** and stay out one step earlier, at the comment
  scanner rather than at the declaration probe: `--`, `#` plus `=begin`, and three syntaxes one of
  which is `#`, none of which `extract_brace` reads at all. `extract` returns `None` for them,
  `classify_file` returns `None`, and `measure_comments` counts them in `not_measured_files`.

**Known recall gaps inside a passing language.** These are missed declarations, not invisible
languages — the extension resolves its ordinary declaration and these particular shapes do not:

```
.h/.hpp   int cache_load(int fd);                        prototype, no body
.cpp      template <typename T> T Cache<T>::get(int i) {  templated member definition
.rs       impl Cache { / trait Loader {                   impl and trait blocks
```

The prototype miss is deliberate and already pinned by
`test_prototype_without_a_body_is_a_deliberate_miss`: `int f(void);` ends in `;` and is
indistinguishable on that evidence from `throw makeError(x);`, so rejecting both is the accepted
cost of rejecting the call-site false positives. The other two are unimplemented shapes; a
comment above one of them reaches `zero_coherence` or no bucket at all, never a wrong attribution.

## Security layer — semgrep and gitleaks

Verified on ios-apps (develop `1e3740d12b4`, 19 415 files), semgrep 1.188.0, gitleaks 8.30.1,
December 2026.

**`p/swift` is nearly empty without login.** `semgrep --config p/swift` ran 2 rules
(`swift-user-defaults`, `swift-webview-config-allows-js-open-windows`) and found 0; the output says
«need more rules? `semgrep login`». Logging in sends the project to Semgrep App, so it is never
done. `r/swift` has 4 rules, `p/mobsfscan` 185 (24 apply to Swift). Together: 211 hits, of which 192
are `insecure-random` (UI and analytics randomness, not crypto), 14 `ios_hardcoded_secret` (storage
key names), 3 `ios_log`, 2 `ios_load_html_string`. 335 files were only partly parsed (`PartialParsing`):
semgrep's Swift parser does not cover the whole language, so the layer says so in its reason.

**`mobsfscan` CLI** 1.2.0 installs into its own venv in minutes (it pins its own semgrep); its iOS
rules are the `p/mobsfscan` pack, so the layer runs that pack through the semgrep already installed.

**`gitleaks dir` reads ignored directories.** On ios-apps 45 of 72 hits were in `Tuist/.build`
(checked-out SDKs, KSCrash sample reports, sqlite sources); the run took 108 s, mostly there. The
layer keeps tracked files only and counts the rest as `untracked`.

**`--redact` blanks `Secret` and the value inside `Match`** (`KEY="REDACTED"`). The mask is cut from
the file: the text of `Match` before and after `REDACTED` locates the value in the line.

**Default rules miss nested keys.** `appmetrica_api_key: { AdHoc: '…', Release: '…' }` in a Ruby hash
(ios-apps `fastlane/Helpers/project.rb`) is not matched: the generic rule needs the key name and the
value on one assignment. Such keys stay a manual check.

**History** (`gitleaks git`, 58 s on ios-apps): 644 hits, 566 of them `generic-api-key`
(`Podfile.lock` checksums and similar). The strong rules are what matters there: 38 Slack webhooks,
23 GCP API keys, 6 private keys, 3 `curl -u` credentials.
