# code-health — technical debt for AI-agent work

A repository that grows past what a model can hold in its own attention degrades in a specific,
measurable way: functions too long to read in one pass, files too big to fit in context, parameter
lists that hide an implicit object, nesting that forces the agent to hold a stack of conditions in
mind, copy-pasted logic that drifts, import cycles, dead code, comments that restate the code beside
them instead of explaining it, and files that keep changing anyway.
This plugin measures that, writes it down, fixes it, and then stops it from coming back. Three
verbs over one debt ledger and one ratchet:

```
audit  →  measures the repository, writes the debt ledger (groups A1…An)
fix    →  burns ledger entries, one or as a queue, with the project's own test gate after each
guard  →  freezes the current state as a baseline and refuses commits that make it worse
```

## Install

```text
/plugin marketplace add aartem1/oofuzl
/plugin install code-health@oofuzl
```

Codex reads the same repository through [`.agents/plugins/marketplace.json`](.agents/plugins/marketplace.json).

## Commands

| Purpose | Claude Code | Codex |
|---|---|---|
| Measure and write the ledger | `/code-health:audit` | `$audit` |
| Fix a ledger group | `/code-health:fix A1` | `$fix A1` |
| Freeze a baseline and guard it | `/code-health:guard install` | `$guard install` |

### `audit`

- Runs local metrics (size, tokens, complexity, parameters, nesting, near-duplicates, import
  cycles, dead code, churn, comment noise) plus SonarQube, without changing the repository.
- Requires a working Sonar: starts Docker (macOS), creates or upgrades the local SonarQube
  container, mints a token and fetches the scanner itself — and stops with the reason and one fix
  command if any of that fails. Docker itself is never installed.
- Brings lizard, jscpd, madge, vulture, the SonarQube image and the scanner to their latest stable
  release, records exact versions, and says when a change since the last audit comes from a tool
  upgrade rather than the code.
- Explains every Sonar rating: the issues that set the letter, whether they are real or
  misleading, and what moves it to the next letter; groups that raise a rating go first.
- Writes a debt ledger, grouped and prioritized (`A1`, `A2`, …), that a `fix` session can resolve.

### `fix`

- Takes one group (`A3`) or a priority tier (`--p0`, `--p1`) as a queue, and supports `--resume`
  after an interruption.
- Revalidates the finding, makes the smallest change that addresses it, and runs the project's own
  test gate after every group — a red gate stops the cycle rather than continuing past it.
- Commits one group at a time. It never opens a pull request, pushes, or merges.

### `guard`

- Installs a git pre-commit hook and vendors a self-contained `.code-health/guard.py` into the
  repository, so colleagues and CI run the same check without installing this plugin.
- Freezes the current measurements as `.code-health/baseline.json` — new commits may not make a
  file or function worse than its own baseline entry.
- Checks only the files a commit actually touches, so it stays fast enough to run on every commit.

## What gets measured, and by whom

| Layer | Tools | Produces | Used by |
|---|---|---|---|
| L1 Sonar | a dedicated quality profile forked from `Sonar way` | reliability, security, coverage, maintainability rating, cognitive complexity | `audit` (required) and `fix` for rating groups |
| L2 local | `lizard`, `jscpd`, `madge`, `vulture`, `tree-sitter` (Kotlin and Swift), `git`, a Python AST pass, `tokenize` and a brace-comment scanner, direct file reads | size, token cost, cyclomatic complexity, parameters, nesting, exact and near-duplicate clones, import cycles, dead code, comment noise, churn | all three — **the only layer `guard` uses** |
| L2 platform linters | SwiftLint, detekt — the version and config the repository pins | the repository's own linter issues, inline suppressions, baselines | `audit` only |
| L2 build linters (`--build`, opt-in) | Android Lint, Periphery — run in a temporary clone of `HEAD` | the repository's own Android Lint issues after its baseline, Periphery's unused declarations | `audit` only, minutes to an hour |
| L2 security | semgrep (`p/mobsfscan`, `r/swift`; `--metrics=off`, no login), gitleaks (`--redact`, working tree and history), an own Info.plist check | SAST issues for Swift, Objective-C, Kotlin and Java; secrets with masked values; App Transport Security turned off | `audit` only |
| L3 derived | this plugin's own code over L2 | churn × complexity hotspots, symbol-name collisions, edit fan-out | `audit` only |

**L1 is required for `audit`.** Reliability, security, coverage, maintainability rating and
cognitive complexity come only from Sonar, and P0 is defined by that evidence, so an audit without
it is not worth reading. `scripts/sonar_ready.py` brings Sonar up before anything is measured; if it
cannot, the audit stops with the reason and one fix command. `guard` stays Sonar-free.

**Nesting depth is measured for Python, Kotlin and Swift.** The plugin computes it from its own
parsers: the Python AST pass that measures imports and symbols, and a tree-sitter pass for Kotlin
and Swift (a `when` or `switch` is one level, lambdas are transparent). For every other language
nesting is reported as not measured: lizard's nesting counter carries over from one file to the next
within a run, so a TypeScript function's depth would depend on which file was measured before it.

**Kotlin and Swift also get an import graph and dead-code candidates** from the same tree-sitter
pass, by names and without a build. A Kotlin or Swift import cycle becomes a finding from 10 files:
a module compiles as a whole, so smaller cycles inside one are normal and stay in the data only.
`audit` can also run Android Lint and Periphery with `--build`, in a temporary clone of the
committed `HEAD` that never touches your checkout; it is off by default.

## Default thresholds — profile `agent`

Calibrated for a model reading the code, not for a human. A threshold fires at `value >= threshold`.

| Metric | warn | hard |
|---|---|---|
| Lines in a file | 400 | 800 |
| Tokens in a file (estimate, `chars / 4`) | 8,000 | 15,000 |
| Lines in a function | 60 | 100 |
| Cyclomatic complexity | 15 | 25 |
| Cognitive complexity (Sonar only) | 15 | 25 |
| Parameters | 5 | 8 |
| Nesting depth | 3 | 4 |

Overridable per repository in `.code-health/config.json` — a deliberate, committed act, not a
per-run flag.

## Prerequisites

| Tool | Needed for | If missing |
|---|---|---|
| `lizard` | size, complexity, parameters — the one hard requirement | installed automatically (`uv tool install` → `pipx` → a plugin-owned venv) |
| `git` | churn, and every churn-derived metric | already present on essentially every target repository |
| Docker | SonarQube, which `audit` requires | `audit` stops with an install hint; on macOS a stopped Docker Desktop is started automatically |
| `semgrep`, `gitleaks` | the `security` layer | never installed by the plugin: the layer reports `not_measured` with `brew install semgrep` / `brew install gitleaks` |
| `pre-commit` | activating the `guard` hook | `guard install` reports and stops before writing anything |

`tree-sitter` (with the Kotlin and Swift grammars) gives nesting, import graphs and dead-code
candidates for those two languages. It is installed with `--install-missing` (which the `audit`'s
`--update-tools` implies), into a venv of its own, from sha256-pinned wheels; without it Kotlin and Swift are reported as not measured for
those three. `jscpd`, `madge`, and `vulture` sharpen individual `audit` findings (exact clones, JS/TS import
graphs, Python dead code) and are installed the same way as `lizard` when missing; every audit
brings all of them to the latest stable release first (a failed update keeps the installed one); their absence
narrows one finding, not the whole audit. Each run probes only the tools its requested layers can
use. JS/TS dead code is reported as **not measured**: `knip` would be the tool for it, but this
plugin has no verified parser for its output and says so rather than reporting a clean result it
never read.

## Where state lives

- The **debt ledger** lives outside the repository, under
  `${XDG_STATE_HOME:-$HOME/.local/state}/code-health/<project-key>.json` — machine-specific, and
  it can hold Sonar keys.
- The **guard baseline** lives inside the repository, at `.code-health/baseline.json`, alongside
  the vendored `.code-health/guard.py` and an optional `.code-health/config.json`. The baseline
  **must be committed** — it is what every future commit is checked against, including in CI and
  for colleagues who never installed this plugin.

## What it deliberately does not do

- No CI configuration is generated. `guard` produces a pre-commit hook; wiring it into CI is the
  repository's own decision.
- No automatic threshold tuning per repository. The `agent` profile is a stated opinion; overriding
  it is a deliberate, committed act, not something the plugin infers.
- No cross-repository dashboard, trend history, or reporting service.
- `fix` never opens a pull request, never pushes, never merges.
- Languages beyond what `lizard` supports are not measured for size or complexity, and this is
  stated rather than approximated.
