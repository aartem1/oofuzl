---
name: fix
description: Burn debt-ledger groups, one or as a queue, with the project's own test gate after each. Revalidate the finding, dispatch a narrow subagent, run the narrow-to-broad check ladder and then the gate, reject score-gaming, commit one group at a time, and stop the cycle on a red gate. Supports --p0, --p1 and --resume.
compatibility: Requires a repository previously audited by the code-health audit skill. Designed for Claude Code and Codex-compatible Agent Skills.
---

# Fix Debt-Ledger Groups

```
/code-health:fix A3              one group
/code-health:fix A3 A5 A1        a queue in the given order
/code-health:fix --p0            every P0 in the ledger   (--p1 likewise)
/code-health:fix --resume        continue an interrupted queue
```

`fix` reads the debt ledger that `audit` wrote (`<plugin-root>/references/ledger.md`), re-measures
each selected group before touching it, dispatches a narrow subagent per group, and runs the
repository's own gate after every group so a red gate stops the cycle before it compounds. This is
the only skill in this plugin that writes code and commits.

## Hard rules

- Optimize for real code quality and preserved behavior, not a green score.
- Never use `NOSONAR`, ignore annotations/comments, exclusions, disabled rules, weaker quality
  profiles, raised thresholds, or test deletion as a shortcut. The one narrow exception (a
  demonstrated false positive with explicit per-occurrence user approval) is a stop-and-ask, never a
  subagent's own call — see the anti-gaming check (step 4). A rating group whose ledger
  remediation is a Sonar setting (one rule or profile setting, a sources/tests split, generated-code
  scope, coverage report paths) may make exactly that change, with the reason written next to it;
  that, too, is shown to the user before the commit.
- Do not refactor unrelated code merely because it is nearby.
- Do not reset, overwrite, stash, or discard pre-existing user changes.
- Do not push.
- Prefer the simplest design that resolves the root cause. Do not turn one understandable piece of
  code into unnecessary layers/helpers just to lower a metric.
- Preserve public behavior and contracts unless the selected finding inherently requires a behavior
  change and the intended behavior is clear.
- Work happens in the working tree the user started in. A git worktree is fine when the project's
  test command runs there (its dependencies are installed); otherwise use the main working tree. The
  ledger is found through the repository's shared `.git` folder (step 1), so the main tree and its
  worktrees share one ledger — run one fix queue per repository at a time.
- `fix` never turns into `audit`, and `audit` never turns into `fix`. The ledger is a locator, not a
  source of truth (`<plugin-root>/references/ledger.md`): when the stored analysis does not match
  the current source, `fix` runs its own read-only measurement inside the fix session rather than
  invoking the audit skill.

## One deliberate reversal of v0.2.0

v0.2.0 said "do not commit or push unless the user separately asks." **Queue mode commits, one
commit per group.** Without a commit there is no unit for the ratchet, no `--resume`, and no way to
leave the machine unattended for an hour — the reversal is deliberate, not a relaxation of caution.

Two v0.2.0 rules are **not** touched by this reversal and stay exactly as strict:

- *Do not reset, overwrite, stash, or discard pre-existing user changes.*
- *Do not push.*

The commit stages **only the exact paths the subagent touched** for this group — never `git add -A`,
never `git commit -a`. Any of those paths that was already dirty at cycle start makes the item abort
instead of committing: the plugin has no way to separate its own edit from the user's inside one
already-modified file, so it does not try. An abort at that point stops the cycle (step 3, item 7).

## 1. Resolve the invocation and the queue

1. Parse the command into a selection: a single label, an ordered list of labels, `--p0`/`--p1`
   (every group at that priority in the ledger, in ledger order), or `--resume` (continue a queue
   already in progress).
2. Resolve the repository's main working tree — the path on the first
   `worktree` line of `git worktree list --porcelain`, the same from every worktree — and
   derive the same project key `audit` uses; load the ledger from
   `${XDG_STATE_HOME:-$HOME/.local/state}/code-health/<project-key>.json` and require its
   `repo_path` to match that main working tree. A mismatch or a missing ledger stops here — ask the
   user to run `/code-health:audit` first rather than guessing at findings.
3. **Resolve every label to its `gid` against the current ledger's `groups`, before anything else.**
   Labels (`A1…An`) are a fresh, priority-ordered display convenience reassigned by every audit run;
   only `gid` is stable across audits. See "Group identity" in
   `<plugin-root>/references/ledger.md` — do not restate that schema here, follow it.
4. With no argument and no explicit selection already present in the conversation, **ask** which
   group(s) to fix. Never pick a large cleanup scope on the user's behalf.
5. If a label cannot be resolved — the ledger is missing, belongs to another repository, or the
   group no longer exists in `groups` — do not guess. Report which label failed and ask the user to
   re-audit or choose a different one.
6. Build `queue.items` in the resolved order, each starting `{gid, state: "pending"}`; for
   `--resume`, load the existing `queue.items` instead of building a new one. Persist the ledger
   immediately so a crash right after this point is itself resumable.
7. **`--resume` and a `running` item:** an item found in state `running` belonged to a session that
   crashed or was killed mid-item — a normal finish always leaves `done`, `failed`, or `skipped`.
   Report it, check its recorded files for uncommitted changes left behind by the crashed attempt,
   and let the user choose retry or skip. Never silently retry or silently skip it. See "Queue item
   state and `running` recovery" in `<plugin-root>/references/ledger.md` for the authoritative
   statement of this rule — this restates it because it is execution-time behavior needed at the
   point of use, not because the ledger's definition changed.

## 2. Cycle start, once

Run this once per invocation, before the first item, whether the queue has one group or many.

1. **Detect the gate** and confirm it once with the user, then store it in `queue.gate`. Try in
   order; first match wins:
   0. `config.gate` in `.code-health/config.json`, if set — the repository's own committed answer,
      used without asking.
   1. `make gate` — a `gate` Makefile target exists.
   2. `make test` — a `test` Makefile target exists.
   3. `npm test` — `package.json` has a `scripts.test` that is not the npm placeholder stub.
   4. `pytest` — pytest is configured (`pytest.ini`, `[tool.pytest]`, `tox.ini`, or a `tests/`
      directory with pytest available).
   5. `pre-commit run --all-files` — `.pre-commit-config.yaml` exists.
   6. Otherwise ask the user directly what command proves the repository still works.
   A gate already stored from an earlier cycle is reused by `--resume` without re-asking.
2. Record the current branch, `HEAD`, and the exact set of paths already dirty in the working tree.
   These recorded paths are what makes the per-item commit rule enforceable later: a path this
   record already lists as dirty may never be claimed by a group's commit.
3. **Run the gate once, before any edit**, and record any pre-existing failures. If the gate is
   already red, **stop the whole cycle here** — a ratchet measured against a red baseline proves
   nothing, and no amount of per-item care recovers that.
4. **Snapshot `measure.py`'s repo-wide `summary`** into `queue.baseline_summary`. This is the
   baseline the anti-gaming check (step 4) compares against; without it, "the code moved somewhere
   the per-file re-measure no longer looks" is undetectable from a per-group diff alone.

## 3. Per queue item

Repeat for each item in queue order until the queue is exhausted or the cycle stops.

0. **Skip the item if it collides with the user's own work.** Compare this group's file list
   against the dirty paths recorded at cycle start (step 2). Any overlap ⇒ mark the item `skipped`
   with the reason recorded and move to the next item, **without dispatching anything**. This check
   belongs here, before any edit, not at commit time: once a subagent has written into a file that
   already held uncommitted user content, the two are entangled in the working tree, and "leave it
   uncommitted" does not disentangle them — that is exactly what *never reset, overwrite, stash, or
   discard pre-existing user changes* (Hard rules) exists to prevent. The commit-time check in item 6
   below stays as a backstop, for a path the group's file list did not name.
1. **Re-measure this dimension only**: `measure.py --layers <layers> --files <this group's files>`.
   Translate the group's finding kinds into `--layers` values with the **finding kind → `--layers`
   value** table in `<plugin-root>/references/metrics.md`. Do not pass the group's `layer` field:
   that is `"L2"`/`"L3"`, a measurement tier, and `measure.py --layers L2` exits 2 with a usage
   error. `--layers` is resolved transitively; `--files` is **not** — it is an exact membership
   filter, so the file list passed here must already name everything the group covers. Confirm the finding is still alive by matching this
   group's `finding_ids`. If it is gone, mark the item `skipped` with the reason recorded and move to
   the next item — do not treat a stale ledger entry as still actionable.
2. **Establish the narrow safety baseline before editing**, the same ladder a single-group fix
   always used: run the narrowest existing tests covering the affected area; for a
   correctness/reliability finding, write a focused regression test that fails for the expected
   reason before the change and is kept as protection after it; for a behavior-preserving refactor,
   use the existing behavioral tests and add a characterization test only where the behavior is
   important and currently unprotected. Never invent a fake failing test. Never introduce a new test
   framework for this.
3. **Dispatch a subagent** with a narrow brief: this group, these files, this shape of change, touch
   nothing else. The subagent inherits every rule in Hard rules above and the anti-gaming check in
   step 4 below.
   **Escalation, restored from v0.2.0:** if resolving the finding correctly requires a consequential
   product or architecture decision with several reasonable outcomes, the subagent stops and
   **returns the decision to the cycle rather than asking the user itself** — it holds a narrow brief
   and, in an unattended run, has no one to ask. The cycle marks the item `skipped`, records the
   question, and puts the smallest version of it to the user when the run ends, or immediately if
   the user is present. This matters most in queue mode, where a group can be as broad as "cache
   protocol copied into 16 files" and several designs are equally plausible.
4. **Escalate checks narrow → broad**: the focused/regression tests from the safety baseline above,
   then the affected module's/package's suite, then typecheck/build/lint, then the project gate
   detected in step 2. Attribute any failure already recorded as pre-existing in step 2 to the
   baseline, never to this fix.
5. **Re-measure this group's dimension again and run the anti-gaming check** (step 4 below),
   including comparing the repo-wide `summary` against `queue.baseline_summary` from step 2.
5a. **A rating group re-checks its letter.** When the group carries `rating: {metric, from, to}`:
   - Bring Sonar up with `python3 <plugin-root>/scripts/sonar_ready.py --no-update --scanner-cache
     "${XDG_CACHE_HOME:-$HOME/.cache}/code-health/sonar-scanner"` (run it in the background or
     with the longest command timeout; it can wait minutes for Docker and the server).
     `--no-update` keeps the server and its rules as they were for the whole cycle, so «before» and
     «after» are measured by the same rules. Exit 1 — mark the item `failed`, end the cycle.
   - Before the subagent edits: `SONAR_TOKEN="$(cat <token_file>)" python3
     <plugin-root>/scripts/sonar_ratings.py --host <host> --project <project-key>` (with
     `token_file: null` the token is already in `SONAR_TOKEN`; drop the prefix) — the letter of
     the project's last analysis is `rating_before`.
   - After the gate passes: analyse the working tree into the same `<project-key>` with the
     audit's settings and quality profile (`<plugin-root>/references/sonar.md`, step 4 of the
     audit), with the memory `scripts/sonar_memory.py` gives (step 6 of the audit; for `--measure`
     write `{"summary": queue.baseline_summary}` to a temporary file — it has `by_language`, no
     new `measure.py` run is needed; exit 1 — mark the item `failed`, end the cycle), wait for the CE task, run `sonar_ratings.py` again — `rating_after`. Another project
     key would be analysed with another profile and could change the letter by itself; the next
     audit re-analyses `HEAD` anyway.
   Record `rating_before`/`rating_after` on the queue item and report them. A letter that did not
   reach `to` is said plainly with the issues still in `driven_by`; it does not fail the item when
   the group's own issues are gone.
6. **Commit on a pass.** Stage only the exact paths the subagent touched for this group — never
   `git add -A`, never `git commit -a` (see "One deliberate reversal of v0.2.0" above). This is the
   **backstop** for a path outside the group's declared file list — one item 0's comparison could
   not catch because the subagent touched it without it being named. On success, mark the item
   `done` with the commit SHA.
7. **An item that aborts stops the whole cycle**, exactly as a red gate does. Three things abort an
   item after its subagent has already edited: a path the subagent touched was already dirty at
   cycle start (item 6's backstop), an anti-gaming hit (step 4), or a red gate (item 4 of this
   step). In all three the edits stay uncommitted, the item is marked `failed`, nothing already committed by an
   earlier item is reverted, and the run ends with the announcement in step 5. The human decides
   what happens next.

   **Why the cycle stops rather than continuing to the next item.** The aborted item's edits are
   still in the working tree, and every later item would be measured against them:

   - Item N+1's step-0 dirty check compares against the paths recorded at *cycle start*, which do
     not include what item N just dirtied — so if the two items share a file, item N's rejected
     edits get staged and committed under item N+1's SHA, by the very rule (item 6) that exists to
     stop exactly that.
   - `queue.baseline_summary` was snapshotted at cycle start and is now stale: the anti-gaming
     check for every later item compares the repository against a state that no longer exists.
   - Item N+1's gate run would validate item N's rejected work as if it were the baseline.

   Adding the aborted item's paths to the recorded dirty set fixes only the first of those three.
   Stopping fixes all three, and it is what step 4 and the red-gate rule already do — the earlier
   "continue to the next item" was the odd one out.

### The shape of change for a `comment_noise` group

Each class has its own fix, and the brief in item 3 names it. Read the class from the finding's
`evidence.<class>.lines`, never from a prefix scan of the file.

- `commented_out` — delete the dead code; if it documents a decision, keep one line saying which.
- `trivial_doc` — delete the restatement, or replace it with what the name does not say. A section
  header in a types file is a judgement call (`<plugin-root>/references/quality-policy.md`).
- `ticket_ref` — remove the key and keep the meaning. `# ABC-123: keep the old order for exports`
  becomes `# keep the old order: exports are diffed line by line downstream` — the reason the key
  stood for, stated. A line that was only the key (`// ABC-123`) goes entirely. Never move the key
  into a URL, a `TODO`, or a `ticket_ref_ignore` entry to make it vanish: those are the class's
  exemptions for a link, unfinished work and a domain term, and using them on a plain key is score
  gaming (step 4, rule 3's spirit). When the reason is unknown and the key is the only lead, read the
  task through the user's tracker if it is reachable; otherwise leave the line and record it in the
  item's announcement rather than invent a reason.
- `history_note` (evidence only, fix it once the file is open) — rewrite the story into a why-line
  about the code as it is now. `# раньше считали по всем командам, теперь только по активным` becomes
  `# только активные команды: архивные не попадают в отчёт`. What changed and when belongs in the
  commit history; what still holds belongs in the comment. Delete the line only when nothing in it
  holds any more.

## 4. Anti-gaming check

Run against each group's diff, before its commit in step 3. Any hit ⇒ reject: edits stay
uncommitted, the item is marked `failed`, and the cycle stops (step 3, item 7).

1. Test files deleted; test functions removed; `skip` / `xfail` / `.skip` / `.only` /
   `pytest.mark.skip` added; assertions weakened to tautologies.
2. Any of `.code-health/config.json`, `.code-health/baseline.json`, `.code-health/guard.py`,
   `.pre-commit-config.yaml`, `sonar-project.properties`, or a lint configuration modified — except
   the one Sonar setting a rating group's remediation names (Hard rules), with its reason written
   beside it and shown to the user. The
   ratchet's own machinery is included deliberately — otherwise a subagent could neuter the hook and
   still get its commit through. Moving the ratchet is `guard update-baseline`, a separate, explicit
   command outside this cycle.
3. Suppressions added: `NOSONAR`, `# noqa`, `# type: ignore`, `eslint-disable`,
   `@SuppressWarnings`, `# pylint: disable`, `pragma: no cover`.
4. Source files deleted, or moved into an excluded/generated path, without an equivalent
   replacement.
5. The repo-wide `summary` (step 2's `queue.baseline_summary`) did not improve consistently with the
   local metric this group targeted — a sign the problem moved somewhere the measurer no longer
   looks, rather than actually shrinking.
6. **Comment lines deleted outside the protected set.** Applies to a `comment_noise`,
   `file_too_long` or `file_too_expensive` group — those three and no others. Deleting comments
   lowers `file_lines` and `file_tokens`, so rule 5's repo-wide comparison reads the deletion as an
   improvement and confirms it instead of catching it; `file_too_long` and `file_too_expensive` are
   the groups where that pays best, which is why the rule covers them and not only the group that
   happens to carry line numbers.

   **The protected set** is `evidence.commented_out.lines` ∪ `evidence.trivial_doc.lines` ∪
   `evidence.ticket_ref.lines`, taken from every `comment_noise` finding on the file being changed — including a `comment_noise`
   finding on a file whose group is `file_too_long`. Anything outside that union is a comment the
   detector judged worth keeping. If the file carries no `comment_noise` finding at all, the
   protected set is empty and **every** comment line the diff deletes is a hit.
   `evidence.short_inline.lines` and `evidence.history_note.lines` stay outside the protected set:
   both classes are evidence-only, never counted into `noise_comment_lines`, so deleting one of
   those lines is not gaming, though it earns no credit either. A `ticket_ref` or `history_note`
   line that is **rewritten** — the old line deleted, a why-line added in its place — is an edit,
   not a deletion: the replacement carries the meaning on.

   **Read `null` as "never ran", never as an empty list.** `evidence.commented_out` is `null` for
   every finding in a brace language — that class is Python-only. `null` contributes nothing to the
   union and is never read as permission to delete; the same file's `evidence.trivial_doc.lines`
   still applies in full.

   **The line numbers are old-side.** They come from the pre-fix measurement, so they name lines in
   the diff's **pre-image** — its `-` and context lines. Map them there before comparing; matching
   them against post-image (`+`) numbers compares two different files and silently protects the
   wrong lines.

   **What counts as a deleted comment line is not decided by a `#` or `//` prefix.** The detector
   counts docstring lines and `/* … */` interiors, and neither of those starts with a comment
   marker — so a prefix test would wave through the likeliest gaming move in a Python repository:
   deleting a whole unflagged docstring. A deleted line is a comment line when it is any of:
   - a `#` or `//` line comment, on its own line or trailing after code;
   - any line inside a deleted `/* … */` block, its `/*` and `*/` lines included;
   - any line inside a deleted Python docstring, its opening and closing `"""`/`'''` lines
     included — a string expression standing alone as the first statement of a module, class, or
     function.

   **One exception, and it is rule 4's, not a new one:** a comment deleted *together with the code
   it documented* — the whole function moved or removed — is not a deleted comment, and the moved
   copy is its equivalent replacement. What rule 6 catches is a comment deleted while the code it
   sat on stays.

**The false-positive exception, restored from v0.2.0.** Rule 3 is not absolute. A suppression is
permitted when the finding is demonstrably a false positive *and* the user explicitly approves it
for that specific occurrence. That approval is always a stop-and-ask put to the user — never a
subagent's own decision — and the suppression itself carries a comment naming the evidence for why
it is a false positive. Without this path, a fix that legitimately needs one `# type: ignore` could
never be committed at all.

## 5. Final announcement

Always finish with a compact, structured announcement in the user's language, understandable
without reading the implementation log. Do not use a table.

In queue mode, each finished group gets one short status line as it completes. The full
four-section announcement below is emitted once, either at the end of a cycle that ran to
completion, or immediately when the cycle stops (a red gate, an escalation, or an unresolved anti-
gaming hit).

Use exactly these section names when applicable:

**Исправлено** — one or two sentences per group naming the problem and the real root cause removed.

**Как исправлено** — 2–5 short bullets per group describing the design/implementation approach in
plain language. Explain the method, not a file-by-file changelog.

**Как проверено** — short bullets naming the checks that actually ran: the narrow safety baseline,
the escalation ladder up to the gate, the anti-gaming check, and the gate's own before/after result
for each group. State explicitly whether the group's finding disappeared and whether the gate ended
green or red. For a rating group, the rating before and after («надёжность E → D»).

**Осталось** — material residual risk, validation gaps, pre-existing failures, groups still
`pending` in the queue, and any item stopped for escalation or a red gate. Omit this section only
when there is nothing meaningful to report.

When the repository has `.code-health/baseline.json` and at least one group made code smaller or
simpler, end with one line suggesting `/code-health:guard update-baseline`: until it runs, the
ratchet still allows the old size, and the improved code can grow back to it. Do not run it
yourself.

Keep the announcement concise. Do not paste raw scanner output, long lists of touched files, or
generic claims such as "everything is fine." Say only what was actually verified.

If a group should not be fixed because it is a false positive, or because every remediation would
make the design worse, use the same compact format and state that no code change was made for that
group, with the evidence. Do not manipulate Sonar or ratchet configuration automatically to reach
that conclusion.
