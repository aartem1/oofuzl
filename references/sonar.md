# Sonar operations playbook

Use the installed SonarQube Web API documentation at `/web_api` as the source of truth when endpoints differ from these examples. Sonar is migrating endpoints toward Web API v2.

## Bring the server up: `scripts/sonar_ready.py`

Sonar is a precondition of the audit. `scripts/sonar_ready.py` does everything below and either
prints a ready JSON document or stops the audit with a reason and one fix command. Run it before any
measuring; do not repeat its steps by hand.

1. **Docker.** `docker info` must succeed. On macOS a stopped Docker Desktop is started with
   `open -a Docker` and awaited (180 s). Docker Desktop, Colima, OrbStack or any other runtime is
   never installed: a missing `docker` CLI stops the audit.
2. **The plugin's server runs on PostgreSQL.** SonarQube's embedded H2 database cannot be
   upgraded: on a newer image the server stays in `DB_MIGRATION_NEEDED` and
   `POST /api/system/migrate_db` answers `NOT_SUPPORTED — Upgrade is not supported on embedded
   database` (seen on 26.11). Keeping the server at the latest release therefore needs a real
   database. The script runs, on the Docker network `code-health-sonar`:
   - `code-health-sonar-db` — `postgres:17-alpine` (major pinned: a major PostgreSQL upgrade needs
     a dump and restore), volume `code-health-sonar-pgdata`;
   - `code-health-sonarqube` — `sonarqube:community`, port 9000, volumes
     `code-health-sonarqube-data|extensions|logs`.
   The database password is generated once into `~/.config/code-health/db_password` and reaches
   the containers through `--env-file` files there (mode 600), never a command line.
3. **Discovery.** The pair above is reused, started when stopped, created when missing. A user's
   own SonarQube on an external database (`SONAR_JDBC_URL` set) is used as is and never upgraded.
   Any other SonarQube container is an embedded-database one: it is stopped to free port 9000,
   never removed — its volumes keep the old history.
4. **Latest version.** `docker pull sonarqube:community` every audit. When the plugin's server runs
   an older image: `pg_dump` into the database volume, recreate the server on the new image, call
   `POST /api/system/migrate_db` when it reports `DB_MIGRATION_NEEDED`; a migration that ends
   `DOWN` or is refused gets the dump restored and the previous image back, and the report says
   the upgrade failed. A failed pull keeps the installed image. The upgrade state is written to
   `~/.config/code-health/upgrade.json` before the old server is removed: a run that died midway is
   rolled back by the next one; a failed restore stops every later run with the manual restore
   command and starts no server over the unrestored database. The previous image is tagged
   `sonarqube:code-health-rollback` before the upgrade, so `docker image prune` without `-a`
   cannot take the rollback target away; the tag is dropped after a successful upgrade, and while it
   exists a missing server is recreated on it. The dump before it is kept as `….dump.prev`. An image that started but
   did not come up is not tried again (`upgrade-failed-image`; remove the file to retry); after a
   manual restore the server starts on the previous image. An interrupted run marks nothing failed.
   A damaged `upgrade.json` stops the run instead of being guessed at. A lock file serialises
   parallel preparations; it does not cover the scan that follows.
5. **Readiness.** `/api/system/status` must reach `UP` (300 s), otherwise stop with
   `docker logs --tail 200 <container>`.
6. **Token** — below.
7. **Scanner.** The newest native SonarScanner CLI (version from the GitHub releases API, archive
   from `binaries.sonarsource.com`) for this platform, unpacked into
   `~/.cache/code-health/sonar-scanner/<version>/`. When the newest cannot be fetched, the newest
   cached one is used; with nothing cached the audit stops. The bundled language analyzers ship with
   the server image, so upgrading the image upgrades them; no separate plugin installs.

   Community Build has no Swift, Objective-C, C or C++ analyzer (`/api/languages/list`). On
   ios-apps a scan read json and yaml only and answered A on every rating. `sonar_ratings.py
   --measure <measure.json>` lists such languages in `unanalyzed` with their share of the code, and
   the report names them in every Sonar row; the audit continues, since the local layers and the
   platform linters measured that code.

## Authentication

- Default URL: `http://localhost:9000`, unless an existing local instance uses another explicit URL.
- Prefer `SONAR_HOST_URL` and `SONAR_TOKEN` environment variables.
- Never put tokens in command history when a safer environment mechanism is available, and never write tokens into the audited repository.
- A server that is not on localhost is only checked: its token comes from `SONAR_TOKEN` alone, and
  the local token files and admin password are never sent to it.
- For the local server `sonar_ready.py` looks for `SONAR_TOKEN`, then `~/.config/code-health/sonar-token`, then the
  older `~/.config/sonar-code-health/token`, and validates each with `/api/authentication/validate`.
  When none is valid it mints one itself: on a fresh server it rotates `admin:admin` to a random
  password and generates a token; with a stored admin password it generates a token. Both files get
  mode 600. Only when neither works it stops and asks the user to create a token in
  `<host>/account/security` and save it to the file. Never ask the user to paste it into the chat.
- Authenticate API requests with `Authorization: Bearer $SONAR_TOKEN`.

A workable pattern for a personal local server, when the user prefers not to run the setup by
hand: rotate the default credentials and mint the token through the API, store both in a
user-level config directory outside the audited repository (`~/.config/<tool>/`, `chmod 600`), and
reference them in later commands through `$(cat <file>)` so the secret never appears literally in
a command line or shell history. Tell the user where the files are.

Note that a SonarQube instance enforces a password policy on the rotation: a generated password
without at least one special character is rejected with
`400 Password must contain at least one special character`.

## Project identity

Prefer a stable key so repeated audits accumulate history:

1. Normalize the Git remote `owner/repo` into a Sonar-safe key, for example `github:aartem1:project`.
2. If there is no remote, use `local:<repo-name>:<stable-short-path-hash>`.
3. Reuse an existing project with that key.
4. Create it through the supported Web API only if needed and the scanner cannot create it automatically under the current permissions.

Never use branch names, timestamps, or random IDs as the project key.

## Host architecture before anything else

Check the host architecture against the architecture of every container image you are about to
run, and do it before the first analysis rather than while debugging one.

```bash
uname -m                                  # host: arm64 / aarch64 / x86_64
docker manifest inspect <image> | head -40 # look for a manifests[] list with your arch
```

A single-arch manifest (no `manifests[]` array) means the image exists for one architecture only.
Running it on a different host silently goes through emulation (QEMU/Rosetta), which the scanner
reports in its own log as `Detected os: ... arch: amd64` and `Platform: LINUX_X64`.

This matters concretely: **`sonarsource/sonar-scanner-cli` is published for amd64 only.** On an
arm64 host the JVM sensors merely run slow, but the plugin's embedded Node.js runtime becomes
unusable for type-aware JS/TS analysis — the run stalls indefinitely after
`Found N tsconfig.json file(s)` and eventually reports a bare `EXECUTION FAILURE` with no error
line. Adding memory or moving files to faster storage does not help, because neither is the cause.

On a host whose architecture the scanner image does not match, **run the scanner natively and keep
only the server in a container.** The server tolerates emulation; the scanner does not.

- Verify the native prerequisites first — a JRE and, for JS/TS, Node.js, both built for the host
  architecture: `java -XshowSettings:properties -version 2>&1 | grep os.arch` and
  `node -p "process.platform + '/' + process.arch"`.
- Official CLI builds are published per platform at
  `https://binaries.sonarsource.com/Distribution/sonar-scanner-cli/sonar-scanner-cli-<version>-<platform>.zip`
  (for example `macosx-aarch64`, `linux-x64`, `linux-aarch64`), plus a JRE-less generic `.zip`.
  Probe the URL with `curl -I` before downloading; unpack into a temporary directory outside the
  audited repository instead of installing a package manager formula.
- Point the plugin at the native runtime explicitly with `sonar.nodejs.executable` when several
  Node installations exist.
- A native scanner also reads the working copy directly, which removes the container filesystem
  overhead described under *Analysis parameters*.

## Scanner selection

Inspect the repository and use the official scanner path that best fits it:

- Maven project: SonarScanner for Maven when appropriate.
- Gradle project: SonarScanner for Gradle when appropriate.
- .NET: SonarScanner for .NET.
- NPM/JS/TS where the existing build naturally supports it: SonarScanner for NPM can be considered.
- Otherwise: generic SonarScanner CLI, installed locally or run from an official scanner container.
- On a host architecture the scanner image is not built for, always prefer the native CLI over the
  container — see *Host architecture before anything else*.

Do not add scanner dependencies to the target project's package/build files solely for the audit.

If a scanner itself runs in Docker on macOS, remember that `localhost:9000` inside that scanner container is not the host SonarQube port. Use the Docker host address appropriate to the runtime (commonly `http://host.docker.internal:9000`) while keeping the user-facing Sonar URL at `http://localhost:9000`.

## Analysis parameters

Pass parameters through scanner CLI/environment or a temporary file outside the repository.

Always set/derive:

- `sonar.projectKey`
- `sonar.projectName`
- `sonar.host.url` or `SONAR_HOST_URL`
- current Git revision through `sonar.scm.revision=<HEAD>` when the working tree is clean

For a dirty working tree, do not falsely label the analysis as the pristine `HEAD`; use a descriptive build string and treat the result as working-tree-specific.

Where the scanner supports it, set `sonar.working.directory` to a unique temporary directory outside the repository. The scanner deletes this directory before analysis, so never point it at an existing/user-owned directory. SonarScanner for .NET is an exception; follow its native workflow.

Infer source/test roots only when the project layout makes them reliable. Prefer scanner defaults over guessed paths that would omit code.

When the scanner runs in a container on macOS or Windows, a bind mount of the working copy is
orders of magnitude slower than the container's own filesystem for the many small reads a
type-aware analyzer performs — measurably so: reading a dependency tree's type declarations can
take tens of seconds through a bind mount against well under a second from a named volume. If a
container scanner is genuinely the only option, copy the sources into a named volume first
(include the dependency directory, since type-aware analysis needs it) and keep the scanner cache
and working directory on volumes too. Fresh named volumes are root-owned while the official
scanner image runs as a non-root user, so ownership must be set for the scanner's uid or the run
fails immediately with `AccessDeniedException` on its cache directory. None of this is a substitute
for running natively when the architecture does not match.

## Quality profile

Creating the profile is what turns L1 from misleading into useful. `S138` (function length),
`S104` (file length), and `S134` (nesting) exist in every edition and are `status=READY` with sane
defaults (Python: 100 / 1000 / 4), but they are **not active** in any built-in profile — neither
`Sonar way` nor the newer `Sonar agentic AI` — and built-in profiles are `isBuiltIn=true`, read-only,
applied to every language by default. `Sonar agentic AI` is not a substitute: it activates none of
`S138`/`S104`/`S134` either — it is a different axis, about code an agent is likely to generate
badly, not about code an agent is likely to fail to read. Verified on a real repository: of 114
functions with ≥8 parameters, `Sonar way` reported 7; of 22 files ≥1000 lines it reported none.

**Permission.** `create`, `change_parent`, `activate_rule`, and `add_project` all require
**Administer Quality Profiles**. The admin token `sonar_ready.py` mints has it. A user-supplied token
can 403: stop the audit and name the permission. A built-in-profile fallback would silently drop
S138/S104/S134/S107 and is not done.

**Extend, do not copy.** `POST /api/qualityprofiles/copy` produces a detached snapshot that never
picks up rules added by later SonarQube upgrades, and its `toName` parameter is documented as the
name for a *new* profile — the call is not idempotent. Use instead:

1. `GET /api/qualityprofiles/search?language=<lang>&qualityProfile=<name>` — existence check.
2. If absent: `POST /api/qualityprofiles/create`, then `POST /api/qualityprofiles/change_parent`
   with the built-in `Sonar way` profile as parent. Inheritance means later upstream rule additions
   arrive on their own, which a `copy` snapshot would never see.
3. `POST /api/qualityprofiles/activate_rule` for the four rules below.
4. `POST /api/qualityprofiles/add_project` binds this project only. Global/server defaults never
   change, and no other project is affected.

**One profile per project**, named `Code Health — <project-key>`. A single shared
`Code Health (agent)` profile would be server-global while thresholds are per-repository
(`.code-health/config.json`): reconciling one repository's config would silently change what
another repository's audit measures. The tradeoff, accepted: one profile accumulates per audited
repository on the server.

**Rules activated, at `hard - 1`.** `references/metrics.md` defines the plugin's own comparison
semantics as `value >= threshold`; Sonar's rule parameters fire at `value > max`. Configuring Sonar
with `hard - 1` reconciles the off-by-one in exactly one place, so a value that is a hard violation
in this plugin is also a violation in Sonar.

| Rule | Purpose | Value from | Value |
|---|---|---|---|
| `S138` | function length | `function_lines.hard - 1` | 99 |
| `S104` | file length | `file_lines.hard - 1` | 799 |
| `S134` | nesting | `nesting.hard - 1` | 3 |
| `S107` | parameters | `parameters.hard - 1` | 7 |

`S3776` (cognitive complexity) is **not** in this table: it is already active at `threshold=15` in
every built-in profile, so writing that value back would be a no-op. It is left at the built-in
default and only read, never set. `python:S1541` (cyclomatic complexity) does **not exist** as a
rule at all in SonarQube — do not attempt to activate it; cyclomatic complexity for Python is a
local (`lizard`) metric only.

**Parameter names are resolved at runtime, never hard-coded.** Verified against a live SonarQube
26.8: `python:S104` takes the parameter `maximum` — **not** the obvious guess
`maximumFileLocThreshold`. `python:S134` takes `max` — **not** `maximumNestingLevel`. `java:S104`
takes `Max`, with a capital `M`; case matters and a lowercase `max` is silently ignored by that
rule. Rule keys are language-prefixed (`python:S138`, `javascript:S138`, …), and their parameter
names are not guaranteed identical across languages even for the same rule number. Resolve both the
key and the parameter name per language via `GET /api/rules/search` and `GET /api/rules/show`
immediately before every `activate_rule` call. A rule absent for a given language is skipped and
reported, never treated as a failure.

**One `hard` value across all languages is deliberate**, not an oversight. Sonar's own built-in
defaults differ substantially by language (`javascript:S138` defaults to 200 vs `python:S138` at
100; `java:S134` defaults to 3), so activating `S138 max=99` is roughly a 2× tightening relative to
JavaScript's own convention. The profile is named `agent` for this reason: what a model can hold in
context does not vary by language the way community style guides do, so the plugin does not vary
the threshold by language either.

**Reconciliation** runs on every audit but stays silent while it is a no-op. Any actual write to the
profile — a parameter drifted back to the target value, a newly activated rule that was missing —
is announced in the audit report, so no server mutation happens silently after the one-time
per-server confirmation.

### Safe exclusions

Exclude only directories that are clearly not maintained source, such as dependencies, generated artifacts, caches, build output, minified bundles, vendor copies, coverage output, and generated client/schema code when evidence supports that classification.

Typical examples may include `node_modules`, `.next`, `dist`, `build`, `coverage`, `.venv`, `vendor`, generated code directories, and cache directories, but never apply an exclusion merely because its name appears in this list. Inspect the project first.

Do not exclude difficult legacy modules, tests, or source files to improve metrics.

Two mistakes are easy to make and both silently corrupt the result:

- **Anchor patterns with `**/`, not at the repository root.** `dist/**` or `.ruff_cache/**` match
  only a top-level directory; the same directories nested one level down (a monorepo package, a
  language subproject) are still indexed. Prefer `**/dist/**`, `**/__pycache__/**`,
  `**/.ruff_cache/**`.
- **Exclude agent and tooling working directories that contain whole copies of the repository.**
  Coding agents create git worktrees, backups, and sandboxes under paths such as `.claude/`,
  `.agents/`, or `.worktrees/`. A forgotten worktree doubles the entire codebase in the index and
  every metric with it. Confirm with `git worktree list` and check what the scanner log lists
  under `Indexing files...`; the indexed file count is the cheapest sanity check that the scope is
  right.

## Coverage

Coverage is useful only when it is trustworthy.

1. Detect existing coverage configuration/report paths first.
2. If a documented/local-safe repository command already generates coverage, it may be run without changing project files.
3. Feed the resulting language-appropriate report into Sonar when supported.
4. When the repository has a runnable test command with coverage, run it with the report written
   outside the repository and feed it in — the Coverage row is then measured. Only when it has none,
   or it needs services this machine lacks, the row says exactly that, never `0%`.

Two things routinely go wrong:

- **Paths in the report must resolve against the analysis base directory.** A report generated
  inside a container or from a subdirectory records paths relative to that working directory
  (`filename="main.py"`, `<source>/app/app</source>`), which match nothing when the scanner runs
  from the repository root. Rewrite the file paths to be repository-relative and set the report's
  source root to the analysis base directory before importing. Confirm the import in the scanner
  log — a silently unmatched report leaves coverage at zero without any warning.
- **Distinguish "not measured" from "0%" per language.** When only some languages produce a
  coverage report, the project-level percentage mixes measured code with unmeasured code counted
  as uncovered, and the aggregate becomes misleading. Report the measured figure per language or
  per module and label the rest `not measured`, never `0%`.

## Analysis completion

Scanner success does not prove Sonar finished processing.

1. Read the generated scanner metadata (`report-task.txt`) from its temporary scanner workspace when available.
2. Poll the Compute Engine task URL/id until it reaches `SUCCESS` or a terminal failure.
3. On failure, report the actual server task error/log context.

Capture the scanner's own output to a file (`> scan.log 2>&1`) rather than piping it into `tail`,
`head`, or a filter. A failing run's diagnosis is usually in the middle of the log — the warnings
naming unexpected indexed files, the sensor timings, the last sensor to start — and a truncated
capture destroys exactly that. Note also that the scanner can terminate with `EXECUTION FAILURE`
and a non-zero exit code while emitting no `ERROR` line at all, so never treat "no error in the
tail" as "no diagnosis available".

Keep scanner work/cache outside the target repository when possible; otherwise remove only audit-created untracked scanner artifacts after verifying they did not pre-exist.

## Ratings: explain the letter, then make it true

`scripts/sonar_ratings.py --project <key>` (token from `SONAR_TOKEN` or `--token-file`) reads the
project's measures and open issues and explains each rating. The letter rules are SonarQube's own
(MQR mode):

| Rating | Set by | A | B | C | D | E |
|---|---|---|---|---|---|---|
| Reliability, Security | worst severity of an open issue of that quality | none | LOW | MEDIUM | HIGH | BLOCKER |
| Maintainability | technical-debt ratio (debt / development cost) | ≤5 % | ≤10 % | ≤20 % | ≤50 % | >50 % |
| Security review | share of reviewed hotspots | ≥80 % | ≥70 % | ≥50 % | ≥30 % | <30 % |

Coverage and duplication have no letter: the script gives the percent and the files that move it.

So an E in reliability is decided by the BLOCKER issues alone, however many lower issues exist;
removing them moves the letter to the next-worst severity present. `driven_by` lists exactly those
issues, `next` the letter after them. Each one is read at its locator and classified as a real
problem, a misleading rule hit, or a scanner-setup artefact; the cure for the last two is
architectural (change the pattern the rule trips on, a rule/profile setting with a written reason
in the repository's Sonar configuration, a correct sources/tests/generated split, correct coverage
paths), never `NOSONAR` in bulk, deleted tests, disabled rules without a reason, excluded real code
or a false-positive mark in the UI.

`/code-health:fix` re-checks a rating group's letter on the same project key, with the server held
at its version (`sonar_ready.py --no-update`): `sonar_ratings.py` before the edit gives the letter
of the last analysis, an analysis of the working tree after the gate gives the new one. Same key,
same profile, same rules — a letter that moves says something about the code. Community Build has
no branch analysis; the next audit re-analyses `HEAD` and overwrites the working-tree result.

## Freshness

For a clean repository, an existing result is reusable only if:

- latest analysis revision equals `git rev-parse HEAD`;
- analysis completed successfully;
- it is recent enough for the request (default 60 minutes);
- analysis configuration/scope has not materially changed.

Useful evidence may come from project-analysis Web API records plus `sonar.scm.revision`/analysis revision. If exact source-state equivalence cannot be proven, rerun.

For any dirty working tree, always rerun because the current files differ from the stored commit revision.

## Data to retrieve

Use the Web API and paginate instead of scraping HTML. Audit **overall code**, not only new-code conditions: a quality gate can be green while the repository still contains substantial existing debt.

Retrieve at minimum:

- quality gate/project status, clearly labeled as a gate rather than an overall-quality verdict;
- unresolved issues across the full analyzed codebase with software-quality/type, severity, rule, component/file, line/range, message, effort, tags, and issue key when available;
- security hotspots/review state when available;
- metrics available on the installed version for:
  - lines of code/code size;
  - cognitive complexity;
  - cyclomatic complexity;
  - duplication;
  - coverage;
  - reliability/security/maintainability ratings or equivalent issue metrics;
  - technical-debt/maintainability effort;
- component/file-level measures sufficient to identify real hotspots, especially files with unusually high complexity or duplication rather than only aggregate project totals;
- latest analysis timestamp/revision.

Metrics and issue fields vary between SonarQube modes and versions. Query `/api/metrics` or the installed API docs rather than assuming one hard-coded metric set.

## Scan memory

`scripts/sonar_memory.py` sizes it before the scan; `--explain-log` reads a failed log.

- Scanner heap (`SONAR_SCANNER_JAVA_OPTS=-Xmx…`): 2 GB + 9.5 GB per million lines of Kotlin and
  Java + 2 GB per million lines of other languages, rounded up, 4–30 GB. The Kotlin sensor builds a
  whole-project analysis session and is the hungriest: hh-android (1.43M lines of Kotlin, 34 811
  indexed files) died in it with `OutOfMemoryError: Java heap space` at 8 GB and passed at 16 GB
  in 20 minutes. Above ~31 GB the JVM loses compressed pointers, so the cap is 30.
- Node (`sonar.javascript.node.maxspace`, MB), only with JS/TS: 1 GB + 8 GB per million lines for the
  budget; the limit set is at least 4 GB (Node's usual default), at most 16.
- Budget: the native scanner shares the host with the Docker VM. It may use RAM − Docker VM
  (macOS, Windows; on Linux 4 GB for SonarQube and PostgreSQL instead) − max(4 GB, 15 % of RAM).
  A scanner in Docker gets the VM − 4 GB. Need = heap + 1 GB outside the heap + Node.
- The scan is not started only when an automatic heap above 8 GB plus 1 GB does not fit: 8 GB is
  where hh-android died, so a larger need is measured. The fix is a smaller Docker VM or fewer
  running apps. An automatic heap up to 8 GB that does not fit is shrunk to what is left (not
  below 2 GB); a Node estimate or a manual value
  that does not fit gives a note and the scan runs.
- A manual value wins: `--heap-gb`, `--node-gb`, or `-Xmx` already in `SONAR_SCANNER_JAVA_OPTS`.
  The user's other flags in that variable are kept; only `-Xmx` is set.
- `SONAR_SCANNER_JAVA_OPTS` sets the analysis engine's JVM on SonarQube 10.6 and newer (the
  plugin's own server always is). On an older remote server the engine runs in the bootstrapper JVM,
  which reads `SONAR_SCANNER_OPTS` instead.
- After an out-of-memory failure the next value is ×1.5 of what ran out. If it does not fit, or
  the cap is already reached, the message says so instead of suggesting a run that would fail
  again. Metaspace and «unable to create native thread» are not heap and are named as such. No
  `OutOfMemoryError` in the log while the process was killed (137) means the whole machine ran out:
  less memory, not more.

## Triage for a stalled or silently failing run

Diagnose from the process's own behaviour before changing anything. Sample it:

```bash
docker stats --no-stream --format '{{.Name}} {{.MemUsage}} {{.CPUPerc}}'
```

| Observation | Reading | Action |
|---|---|---|
| Memory flat well under the limit, CPU below one core, no new log lines | Blocked or emulated, **not** resource-starved | Check image vs host architecture; check the filesystem the hot path actually uses |
| Memory pinned at the limit, CPU near 100%, GC-style churn | Genuinely out of memory | Raise the limit, or lower the JVM/Node budgets so their sum fits |
| Dies sooner when given *more* memory | Sum of JVM heap + Node heap + other containers exceeds the host allocation, kernel kills a child | Budget the total, do not maximise one part |
| Non-zero exit, `EXECUTION FAILURE`, no `ERROR` line | Child process killed, or an emulated runtime that never returned | Re-check architecture first; capture the full log |

Two rules that save the most time:

- **Measure the hypothesis before acting on it.** A filesystem test that only lists filenames does
  not measure what a compiler does; read the file contents. A memory theory is testable in one
  `docker stats` sample.
- **Change one variable per run.** These runs cost tens of minutes; two simultaneous changes waste
  a whole cycle by making the result uninterpretable.

Prefer a cheap control experiment over another full run: if the project's own toolchain does the
same work quickly (a type-check, a build, a test run) while the scanner does not, the problem is in
how the scanner is being run, not in the code under analysis.

## Repository integrity check

Before and after analysis compare at least:

- `git status --porcelain=v1`
- staged diff name/status
- tracked diff name/status

The audit is acceptable only if it leaves the target repository's tracked/staged state unchanged. If a scanner/build command creates untracked artifacts, remove only files proven to have been created by this run and only when they are disposable generated output; otherwise disclose them instead of guessing.
