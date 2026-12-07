"""Platform linters run with the repository's own configuration, plus an
inventory of what the repository suppresses.

SwiftLint and detekt run only where the repository configured them
(`.swiftlint.yml`, a `detekt*.yml`), on the version the repository pins. Android
Lint and Periphery need a build, so they are named in the layer and not run.

The anti-goal is "0 violations" for code the linter did not look at: a linter
that did not run has no `violations` key at all, a linter that ran without part
of its rules says so in `reason`, and the layer is `partial`. Suppressions are
counted separately, because "0 violations" next to 165 `function_body_length`
disables is a statement about the disables, not about the code.

Nothing here writes into the target repository: reports, temp configs and the
SwiftLint cache live in a temp directory that is removed afterwards.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import discovery as _discovery
from . import externals as _externals

REGISTRY_TIMEOUT = _externals.REGISTRY_TIMEOUT
DOWNLOAD_TIMEOUT = 600
RUN_TIMEOUT = 1800

NO_LINTER_REASON = "no platform linter configured (.swiftlint.yml, detekt config)"
ANDROID_LINT_REASON = "Android Lint needs a Gradle build and was not run (./gradlew lint)"
PERIPHERY_REASON = "Periphery (Swift dead code) needs an Xcode build and was not run"
SWIFTLINT_ANALYZER_REASON = ("SwiftLint analyzer rules need a full xcodebuild compile log and "
                             "were not run (not implemented)")

# Top-level sections of a detekt config that the CLI itself knows. Anything
# else is a rule set from a detekt plugin (ktlint wrapper, Compose rules, the
# repository's own rules) that the CLI jar does not contain.
DETEKT_CORE_SECTIONS = frozenset({
    "build", "config", "processors", "console-reports", "output-reports",
    "comments", "complexity", "coroutines", "empty-blocks", "exceptions",
    "naming", "performance", "potential-bugs", "style",
})
DETEKT_NO_TYPES = "no type resolution: rules that need it did not run"

_RELEASE_VERSION = re.compile(r"^\d+(?:\.\d+){1,3}$")
_BUILD_DIRS = {"build", ".gradle"}


def tools_dir():
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "code-health" / "tools"


# --------------------------------------------------------------------- detection

def _tracked(repo_root):
    return _discovery.tracked_files(repo_root)


def _under_build(path):
    return any(part in _BUILD_DIRS for part in path.split("/")[:-1])


def _read(repo_root, rel):
    try:
        return (Path(repo_root) / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def detect(repo_root, tracked=None):
    """Which linters the repository configured, from repository files only."""
    tracked = list(_tracked(repo_root) if tracked is None else tracked)
    names = set(tracked)
    found = {"swiftlint": None, "detekt": None, "android_lint": False,
             "periphery": ".periphery.yml" in names}
    if ".swiftlint.yml" in names:
        found["swiftlint"] = {"config": ".swiftlint.yml"}

    candidates = sorted(p for p in tracked
                        if re.match(r"^detekt.*\.ya?ml$", p.rsplit("/", 1)[-1])
                        and not _under_build(p))
    if candidates:
        config = _pick_detekt_config(candidates)
        baseline = _pick_baseline(config, tracked)
        found["detekt"] = {
            "config": config, "baseline": baseline,
            "unused_baselines": sorted(
                p for p in tracked
                if p != baseline and not _under_build(p)
                and re.match(r"^(?:detekt-baseline.*|baseline)\.xml$", p.rsplit("/", 1)[-1])
                and (p.rsplit("/", 1)[-1] != "baseline.xml"
                     or p.rpartition("/")[0] == config.rpartition("/")[0])),
            "candidates": candidates,
            "config_note": None if len(candidates) == 1 else
            "%d detekt configs found, using %s: %s" % (len(candidates), config,
                                                       ", ".join(candidates)),
        }
    found["android_lint"] = any(p.rsplit("/", 1)[-1] == "AndroidManifest.xml"
                                and not _under_build(p) for p in tracked)
    return found


def _pick_detekt_config(candidates):
    """The config whose path says it is the shared one (`config`/`rules`),
    else the shortest path; ties go to the alphabetically first."""
    named = [p for p in candidates if re.search(r"config|rules", p, re.IGNORECASE)]
    return sorted(named or candidates, key=lambda p: (len(p), p))[0]


def _pick_baseline(config, tracked):
    folder = config.rpartition("/")[0]
    found = []
    for path in tracked:
        head, _, name = path.rpartition("/")
        if head == folder and not _under_build(path) \
                and (name == "baseline.xml"
                     or re.match(r"^detekt-baseline.*\.xml$", name)):
            found.append(path)
    if not found:
        return None
    return sorted(found, key=lambda p: (p.rsplit("/", 1)[-1] != "detekt-baseline.xml", p))[0]


def swiftlint_version(repo_root, tracked=None):
    """`(version, "Mintfile")` from `realm/SwiftLint@X.Y.Z`, else `(None, None)`."""
    tracked = set(_tracked(repo_root) if tracked is None else tracked)
    if "Mintfile" not in tracked:
        return None, None
    found = re.search(r"^\s*realm/SwiftLint@(\S+)", _read(repo_root, "Mintfile"), re.MULTILINE)
    if found and _RELEASE_VERSION.match(found.group(1)):
        return found.group(1), "Mintfile"
    return None, None


_PLAIN_VERSION = re.compile(r"^\d+(?:\.\d+){1,3}(?:[-.][A-Za-z0-9.]+)?$")
_DETEKT_PLUGIN = re.compile(
    r"""id\s*\(?\s*["'](?:io\.gitlab\.arturbosch\.detekt|dev\.detekt)["']\s*\)?"""
    r"""\s*version\s*["']([^"']+)["']""")


_CATALOG_PLUGIN = re.compile(
    r"""id\s*=\s*["'](?:io\.gitlab\.arturbosch\.detekt|dev\.detekt)["']"""
    r""".*?version(?:\.ref\s*=\s*["']([^"']+)["']|\s*=\s*["']([^"']+)["'])""")


def _catalog_detekt_version(text):
    """detekt's version in a Gradle version catalog: the version of the
    detekt plugin entry, else the `[versions]` key named exactly `detekt`,
    else the one key containing `detekt` -- several such keys
    (`compose-rules-detekt` next to the tool's own) are ambiguous."""
    versions, table, plugin = {}, None, None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            table = stripped
            continue
        if table == "[versions]":
            entry = re.match(r'^([\w.-]+)\s*=\s*"([^"]+)"', stripped)
            if entry and _PLAIN_VERSION.match(entry.group(2)):
                versions[entry.group(1)] = entry.group(2)
        elif table == "[plugins]" and plugin is None:
            found = _CATALOG_PLUGIN.search(stripped)
            if found:
                plugin = (found.group(1), found.group(2))
    if plugin:
        ref, literal = plugin
        version = versions.get(ref) if ref else literal
        if version and _PLAIN_VERSION.match(version):
            return version
    exact = [v for k, v in versions.items() if k.lower() == "detekt"]
    if exact:
        return exact[0]
    named = [v for k, v in versions.items() if "detekt" in k.lower()]
    return named[0] if len(named) == 1 else None


def detekt_version(repo_root, tracked=None):
    """`(version, source)`: the `[versions]` entry of `gradle/libs.versions.toml`
    whose key contains `detekt`, else the `id("...detekt") version "X"` line of
    a Gradle script, else `(None, None)`."""
    tracked = list(_tracked(repo_root) if tracked is None else tracked)
    if "gradle/libs.versions.toml" in tracked:
        found = _catalog_detekt_version(_read(repo_root, "gradle/libs.versions.toml"))
        if found:
            return found, "gradle/libs.versions.toml"
    for path in sorted(p for p in tracked if p.endswith((".gradle.kts", ".gradle"))):
        text = _read(repo_root, path)
        if "detekt" not in text:
            continue
        found = _DETEKT_PLUGIN.search(text)
        if found and _PLAIN_VERSION.match(found.group(1)):
            return found.group(1), path
    return None, None


def latest_release(repo):
    """`(version, None)` for the newest stable release of a GitHub repository,
    or `(None, one-line reason)`."""
    url = "https://api.github.com/repos/%s/releases/latest" % repo
    try:
        tag = _externals._http_json(url, timeout=REGISTRY_TIMEOUT)["tag_name"]
    except Exception as exc:  # network, JSON, rate limit: all mean "unknown"
        return None, ("latest release of %s unreadable (%s)"
                      % (repo, " ".join(str(exc).split())[:120]))
    version = tag[1:] if isinstance(tag, str) and tag[:1] == "v" else tag
    if not isinstance(version, str) or not _RELEASE_VERSION.match(version):
        return None, "latest release of %s is %r, not a stable version" % (repo, tag)
    return version, None


# ------------------------------------------------------------------- provisioning

def _state(available, version, reason, source, **extra):
    state = {"available": available, "version": version, "reason": reason,
             "installed_by_us": False, "latest": None, "previous_version": None,
             "updated": False, "update_error": None, "source": source}
    state.update(extra)
    return state


def _download(url, destination, timeout=DOWNLOAD_TIMEOUT):
    """Fetch `url` into `destination` (a path inside the tools directory).
    Callers write to a part file and rename, so a half-finished download is
    never mistaken for the tool."""
    import urllib.request
    request = urllib.request.Request(url, headers={"User-Agent": "code-health"})
    with urllib.request.urlopen(request, timeout=timeout) as response, \
            open(destination, "wb") as out:
        shutil.copyfileobj(response, out, 1 << 20)


def _fetch_text(url, timeout=REGISTRY_TIMEOUT):
    import urllib.request
    request = urllib.request.Request(url, headers={"User-Agent": "code-health"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(4096).decode("ascii", "replace")


_GITHUB_ASSET = re.compile(
    r"^https://github\.com/([^/]+/[^/]+)/releases/download/([^/]+)/([^/]+)$")


def _published_digest(url):
    """`(algorithm, hex)` the publisher gives for the file at `url`, or
    `(None, None)` when it gives none: Maven Central puts a `.sha1` next to
    every artifact; GitHub computes a sha256 for release assets uploaded
    since mid-2025 (SwiftLint 0.63.2 has one, detekt 1.23.8 does not).
    Network and parse errors raise: an unreadable digest is not a missing one."""
    if url.startswith("https://repo1.maven.org/"):
        words = _fetch_text(url + ".sha1").split()
        if not words or not re.match(r"^[0-9a-f]{40}$", words[0].lower()):
            raise ValueError("unreadable %s.sha1" % url)
        return "sha1", words[0].lower()
    found = _GITHUB_ASSET.match(url)
    if not found:
        return None, None
    repo, tag, name = found.groups()
    release = _externals._http_json(
        "https://api.github.com/repos/%s/releases/tags/%s" % (repo, tag),
        timeout=REGISTRY_TIMEOUT)
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            digest = asset.get("digest") or ""
            algorithm, _, value = digest.partition(":")
            return (algorithm, value.lower()) if value else (None, None)
    raise ValueError("release %s of %s has no asset %s" % (tag, repo, name))


def _download_checked(url, destination):
    """`_download` plus the publisher's checksum, when there is one; raises
    on a mismatch, so nothing that fails it is ever unpacked or run. Returns
    the algorithm checked, or "not published" (detekt 1.23.8 on GitHub)."""
    algorithm, expected = _published_digest(url)
    _download(url, destination)
    if expected:
        digest = hashlib.new(algorithm)
        with open(destination, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError("checksum mismatch: %s %s, published %s"
                             % (algorithm, digest.hexdigest()[:12], expected[:12]))
        return algorithm
    return "not published"


def _swiftlint_version_of(binary):
    proc = _externals._run([binary, "version"], timeout=60)
    if proc is None or proc.returncode != 0:
        return None
    lines = (proc.stdout or "").strip().splitlines()
    return lines[-1].strip() if lines else None


def _install_swiftlint(version):
    """`(bin, checksum)` or `(None, reason)`. The portable zip holds one binary."""
    root = tools_dir()
    target = root / ("swiftlint-%s" % version)
    url = ("https://github.com/realm/SwiftLint/releases/download/%s/portable_swiftlint.zip"
           % version)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=str(root), prefix=".swiftlint-part-"))
    try:
        archive = work / "portable_swiftlint.zip"
        checksum = _download_checked(url, str(archive))
        with zipfile.ZipFile(str(archive)) as bundle:
            data = bundle.read("swiftlint")
        stage = work / "stage"
        stage.mkdir()
        binary = stage / "swiftlint"
        binary.write_bytes(data)
        binary.chmod(0o755)
        if _swiftlint_version_of(str(binary)) != version:
            return None, "downloaded SwiftLint does not report version %s" % version
        if target.exists():
            shutil.rmtree(str(target), ignore_errors=True)
        os.replace(str(stage), str(target))
        return str(target / "swiftlint"), checksum
    except Exception as exc:
        return None, "could not download SwiftLint %s: %s" % (
            version, " ".join(str(exc).split())[:160])
    finally:
        shutil.rmtree(str(work), ignore_errors=True)


def resolve_swiftlint(repo_root, tracked, install_missing=False):
    """The `swiftlint` tool state: a binary of the repository's version."""
    wanted, source = swiftlint_version(repo_root, tracked)
    latest, lookup_error = None, None
    if wanted is None and install_missing:
        latest, lookup_error = latest_release("realm/SwiftLint")
        if latest:
            wanted, source = latest, "latest"
    label = "%s (%s)" % (wanted, source) if wanted else "the repository's version"

    installed = tools_dir() / ("swiftlint-%s" % wanted) / "swiftlint" if wanted else None
    path_bin = shutil.which("swiftlint")
    path_version = _swiftlint_version_of(path_bin) if path_bin else None
    found = None
    if installed is not None and installed.is_file() \
            and _swiftlint_version_of(str(installed)) == wanted:
        found = (str(installed), wanted, False)
    elif path_bin and path_version and (wanted is None or path_version == wanted):
        found = (path_bin, path_version, False)
    elif wanted and install_missing:
        if sys.platform != "darwin":
            reason = ("SwiftLint %s has no portable build for this OS; put a "
                      "`swiftlint` of that version on PATH (mint, brew)" % wanted)
            return _state(False, None, reason, source, latest=latest,
                          update_error=lookup_error)
        binary, error = _install_swiftlint(wanted)
        if binary:
            found = (binary, wanted, True)
            checksum = error
        else:
            return _state(False, None, error, source, latest=latest, update_error=error)
    if found:
        binary, version, ours = found
        state = _state(True, version, None, source or "PATH", bin=binary, latest=latest,
                       update_error=lookup_error)
        state["installed_by_us"] = ours
        if ours:
            state["checksum"] = checksum
        return state
    if wanted is None:
        reason = ("swiftlint is not on PATH and the repository pins no version "
                  "(no `realm/SwiftLint@X` in Mintfile); --install-missing fetches the latest")
    elif path_version:
        reason = ("swiftlint on PATH is %s, the repository pins %s; "
                  "--install-missing downloads %s" % (path_version, wanted, wanted))
    else:
        reason = "SwiftLint %s is not installed; --install-missing downloads it" % label
    return _state(False, None, reason, source, latest=latest, update_error=lookup_error)


def _detekt_jar(version):
    return tools_dir() / ("detekt-cli-%s-all.jar" % version)


def _verify_detekt(jar, version):
    if not zipfile.is_zipfile(str(jar)):
        raise ValueError("not a jar archive")
    proc = _externals._run(["java", "-jar", str(jar), "--version"], timeout=120)
    if proc is None or proc.returncode != 0 or version not in (proc.stdout or ""):
        raise ValueError("`java -jar --version` did not report %s" % version)


def _major(version):
    return version.split(".")[0]


# The CLI differences between the two majors this plugin was run against
# (1.23.8 and 2.0.0-alpha.6): where the jar is published, how several config
# files are joined, and what the checkstyle report is called.
DETEKT_CLI = {
    "1": {"url": "https://github.com/detekt/detekt/releases/download/v{v}/detekt-cli-{v}-all.jar",
          "config_separator": ",", "report": "xml", "excludes_relative_to_cwd": False},
    "2": {"url": "https://repo1.maven.org/maven2/dev/detekt/detekt-cli/{v}/detekt-cli-{v}-all.jar",
          "config_separator": ":", "report": "checkstyle", "excludes_relative_to_cwd": True},
}
# Build output and Gradle caches. Verified with real jars on a repository
# that itself lives under a `build` folder: detekt 1 matches `--excludes`
# against the absolute path, so a bare `**/build/**` dropped every file; detekt
# 2 matches against the path relative to its working directory.
_DETEKT_SKIP = ("build", ".gradle")
_DETEKT_FILES = re.compile(r"number of kt files:\s*(\d+)")


def _install_detekt(version):
    root = tools_dir()
    target = _detekt_jar(version)
    url = DETEKT_CLI[_major(version)]["url"].format(v=version)
    root.mkdir(parents=True, exist_ok=True)
    handle, part = tempfile.mkstemp(dir=str(root), prefix=".detekt-part-", suffix=".jar")
    os.close(handle)
    try:
        checksum = _download_checked(url, part)
        _verify_detekt(part, version)
        os.replace(part, str(target))
        return str(target), checksum
    except Exception as exc:
        return None, "could not download detekt-cli %s: %s" % (
            version, " ".join(str(exc).split())[:160])
    finally:
        if os.path.exists(part):
            os.unlink(part)


def resolve_detekt(repo_root, tracked, install_missing=False):
    """The `detekt` tool state: the CLI jar of the repository's version."""
    wanted, source = detekt_version(repo_root, tracked)
    latest, lookup_error = None, None
    if wanted is None and install_missing:
        latest, lookup_error = latest_release("detekt/detekt")
        if latest:
            wanted, source = latest, "latest"
    if wanted is None:
        return _state(False, None,
                      "the repository pins no detekt version (gradle/libs.versions.toml, "
                      "Gradle plugin line); --install-missing fetches the latest",
                      None, latest=latest, update_error=lookup_error)
    if _major(wanted) not in DETEKT_CLI:
        return _state(False, wanted,
                      "detekt %s (%s) is not supported: the CLI was verified on detekt 1.x "
                      "and 2.x only" % (wanted, source),
                      source, latest=latest, update_error=lookup_error)
    jar = _detekt_jar(wanted)
    if jar.is_file():
        return _state(True, wanted, None, source, bin=str(jar), latest=latest,
                      update_error=lookup_error)
    if not install_missing:
        return _state(False, None,
                      "detekt-cli %s is not installed; --install-missing downloads it" % wanted,
                      source, latest=latest)
    if not shutil.which("java"):
        return _state(False, None,
                      "detekt needs `java` on PATH to run (detekt-cli %s)" % wanted,
                      source, latest=latest, update_error=lookup_error)
    binary, error = _install_detekt(wanted)
    if binary:
        state = _state(True, wanted, None, source, bin=binary, latest=latest,
                       update_error=lookup_error, checksum=error)
        state["installed_by_us"] = True
        return state
    return _state(False, None, error, source, latest=latest, update_error=error)


# ------------------------------------------------------------------------ helpers

def _relative(path, repo_root):
    """Repo-relative POSIX path of a path a tool printed. macOS temp folders
    live under symlinks (`/var` -> `/private/var`), so both spellings of the
    root are tried."""
    root = Path(repo_root)
    for base in (root, Path(os.path.realpath(str(root)))):
        for candidate in (path, os.path.realpath(path)):
            try:
                return Path(candidate).relative_to(base).as_posix()
            except ValueError:
                continue
    return Path(path).as_posix()


def _by_rule(issues):
    counts = {}
    for issue in issues:
        counts[issue["rule"]] = counts.get(issue["rule"], 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _head(text, limit=300):
    return " ".join((text or "").split())[:limit]


def _not_run(state, linter_doc_extra):
    doc = {"ran": False, "version": state.get("version"), "source": state.get("source"),
           "reason": state.get("reason")}
    doc.update(linter_doc_extra)
    return doc


# --------------------------------------------------------------------- SwiftLint

_SWIFT_SUMMARY = re.compile(
    r"Done linting! Found (\d+) violations?, (\d+) serious in (\d+) files?\.")
_SWIFT_FALLBACK = re.compile(r"Falling back to default configuration|Cannot parse YAML")


def parse_swiftlint(stdout, repo_root):
    """Issues from `swiftlint lint --reporter json`; `ValueError` when the
    text is not the JSON array this parser was verified against."""
    data = json.loads(stdout)
    if not isinstance(data, list):
        raise ValueError("SwiftLint JSON is not an array")
    issues = []
    for item in data:
        issues.append({
            "tool": "swiftlint", "rule": item["rule_id"],
            "severity": str(item.get("severity", "")).lower(),
            "file": _relative(item["file"], repo_root),
            "line": item.get("line"), "message": item.get("reason"),
        })
    return issues


def run_swiftlint(repo_root, state, config, runner=None):
    """`(linter_doc, issues)` for one SwiftLint run from the repository root."""
    base = {"config": config}
    if not state.get("available"):
        return _not_run(state, base), []
    run = runner or _externals._run
    cache = tempfile.mkdtemp(prefix="code-health-swiftlint-")
    try:
        proc = run([state["bin"], "lint", "--reporter", "json", "--cache-path", cache],
                   timeout=RUN_TIMEOUT, cwd=str(repo_root))
    finally:
        shutil.rmtree(cache, ignore_errors=True)
    doc = {"ran": False, "version": state.get("version"), "source": state.get("source"),
           "config": config}
    if proc is None:
        doc["reason"] = "SwiftLint did not run (timeout or not executable)"
        return doc, []
    stderr = proc.stderr or ""
    if proc.returncode not in (0, 2):
        doc["reason"] = "SwiftLint failed (exit %d): %s" % (proc.returncode, _head(stderr))
        return doc, []
    if _SWIFT_FALLBACK.search(stderr):
        doc["reason"] = ("SwiftLint could not read the repository's config and fell "
                         "back to defaults: %s" % _head(stderr))
        return doc, []
    try:
        issues = parse_swiftlint(proc.stdout, repo_root)
    except (ValueError, KeyError, TypeError) as exc:
        doc["reason"] = "SwiftLint output unreadable: %s" % _head(str(exc), 120)
        return doc, []
    summary = _SWIFT_SUMMARY.search(stderr)
    problems = []
    files = None
    if summary:
        files = int(summary.group(3))
        if int(summary.group(1)) != len(issues):
            problems.append("SwiftLint reported %s violations, %d were read from its JSON"
                            % (summary.group(1), len(issues)))
    else:
        problems.append("the number of linted files could not be read from SwiftLint's summary")
    if files == 0:
        doc["reason"] = "SwiftLint linted 0 files with %s" % config
        return doc, []
    doc.update({"ran": True, "files_linted": files, "violations": len(issues),
                "by_rule": _by_rule(issues),
                "reason": "; ".join(problems) or None})
    return doc, issues


# ------------------------------------------------------------------------ detekt

def parse_detekt(xml_text, repo_root, cwd=None):
    """Issues from detekt's checkstyle XML report; `ValueError` when it is not.
    detekt 2 writes file names relative to its working directory, `cwd`."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError("detekt report is not XML: %s" % exc)
    if root.tag != "checkstyle":
        raise ValueError("detekt report root is <%s>, not <checkstyle>" % root.tag)
    issues = []
    for entry in root.findall("file"):
        name = entry.get("name", "")
        if cwd and not os.path.isabs(name):
            name = os.path.normpath(os.path.join(cwd, name))
        name = _relative(name, repo_root)
        for error in entry.findall("error"):
            source = error.get("source", "")
            line = error.get("line")
            issues.append({
                "tool": "detekt",
                "rule": source[len("detekt."):] if source.startswith("detekt.") else source,
                "severity": (error.get("severity") or "").lower(),
                "file": name,
                "line": int(line) if line and line.isdigit() else None,
                "message": error.get("message"),
            })
    return issues


def detekt_plugin_sections(config_text):
    """Top-level sections of a detekt config that are not detekt-core sections,
    in file order."""
    sections = []
    for line in config_text.splitlines():
        found = re.match(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*:", line)
        if found and found.group(1) not in DETEKT_CORE_SECTIONS \
                and found.group(1) not in sections:
            sections.append(found.group(1))
    return sections


def run_detekt(repo_root, state, found, runner=None):
    """`(linter_doc, issues)` for one detekt-cli run over the repository."""
    config, baseline = found["config"], found.get("baseline")
    base = {"config": config, "baseline": baseline}
    if found.get("config_note"):
        base["config_note"] = found["config_note"]
    if not state.get("available"):
        return _not_run(state, base), []
    run = runner or _externals._run
    work = tempfile.mkdtemp(prefix="code-health-detekt-")
    doc = dict(base, ran=False, version=state.get("version"), source=state.get("source"))
    try:
        # Validation off: the config names rule sets from detekt plugins the
        # CLI jar does not contain, and validation would reject the whole file.
        relaxed = Path(work) / "no-validation.yml"
        # Processors and console reports print `number of kt files`, the only
        # proof the run saw any file; a repository config may turn them off.
        relaxed.write_text("config:\n  validation: false\nprocessors:\n  active: true\n"
                           "console-reports:\n  active: true\n  exclude: []\n",
                           encoding="utf-8")
        report = Path(work) / "report.xml"
        root = Path(repo_root)
        cli = DETEKT_CLI.get(_major(state.get("version") or "1"), DETEKT_CLI["1"])
        if cli["excludes_relative_to_cwd"]:
            # Run from the repository root; detekt 2 writes nothing there
            # (checked), and the report still goes to the temp folder.
            cwd = str(root)
            excludes = ",".join("**/%s/**,%s/**" % (d, d) for d in _DETEKT_SKIP)
        else:
            cwd = work
            # `<root>/**/build/**` misses `<root>/build/x.kt`: Java's `**/`
            # wants at least one folder.
            excludes = ",".join("{0}/**/{1}/**,{0}/{1}/**".format(root, d)
                                for d in _DETEKT_SKIP)
        argv = ["java", "-jar", state["bin"], "--input", str(root),
                "--excludes", excludes,
                "--config", "%s%s%s" % (root / config, cli["config_separator"], relaxed)]
        if baseline:
            argv += ["--baseline", str(root / baseline)]
        argv += ["--report", "%s:%s" % (cli["report"], report)]
        proc = run(argv, timeout=RUN_TIMEOUT, cwd=cwd)
        if proc is None:
            doc["reason"] = "detekt did not run (timeout, or java is not available)"
            return doc, []
        if proc.returncode not in (0, 2) or not report.is_file():
            doc["reason"] = "detekt failed (exit %d): %s" % (
                proc.returncode, _head((proc.stderr or "") + " " + (proc.stdout or "")[-300:]))
            return doc, []
        try:
            issues = parse_detekt(report.read_text(encoding="utf-8"), repo_root, cwd)
        except (ValueError, OSError) as exc:
            doc["reason"] = "detekt report unreadable: %s" % _head(str(exc), 120)
            return doc, []
        counted = _DETEKT_FILES.search(proc.stdout or "")
        if counted is None:
            doc["reason"] = ("detekt printed no `number of kt files`; a run that cannot "
                             "show it saw any file is not a clean result")
            return doc, []
        if int(counted.group(1)) == 0:
            doc["reason"] = "detekt analysed 0 Kotlin files under %s" % root
            return doc, []
    finally:
        shutil.rmtree(work, ignore_errors=True)
    notes = []
    sections = detekt_plugin_sections(_read(repo_root, config))
    if sections:
        notes.append("rule sets from detekt plugins were not run: %s" % ", ".join(sections))
        doc["plugin_sections_not_run"] = sections
    unused = found.get("unused_baselines") or []
    if unused:
        notes.append("%d detekt baselines were not applied (%s): their accepted issues "
                     "count as violations" % (len(unused), ", ".join(unused)))
    notes.append(DETEKT_NO_TYPES)
    doc.update({"ran": True, "files_linted": int(counted.group(1)),
                "violations": len(issues), "by_rule": _by_rule(issues),
                "reason": "; ".join(notes)})
    return doc, issues


# ------------------------------------------------------------------- suppressions

_SWIFT_DISABLE = re.compile(r"swiftlint:disable(?::(?:next|this|previous))?(?=[\s*]|$)([^\n]*)")
_SWIFT_RULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KT_SUPPRESS = re.compile(r"@(?:\w+:)?Suppress(?:Warnings|Lint)?\s*\(")
_ARGS_LIMIT = 4000


def swift_suppressions(text):
    """`{rule: count}` for every `swiftlint:disable[:next|:this|:previous]`."""
    counts = {}
    for match in _SWIFT_DISABLE.finditer(text):
        for token in match.group(1).split():
            if not _SWIFT_RULE.match(token):
                break
            counts[token] = counts.get(token, 0) + 1
    return counts


def kotlin_suppressions(text):
    """`{id: count}` for the string ids of `@Suppress`, `@file:Suppress`,
    `@SuppressWarnings` and `@SuppressLint`."""
    counts = {}
    for match in _KT_SUPPRESS.finditer(text):
        depth, index, end = 1, match.end(), min(len(text), match.end() + _ARGS_LIMIT)
        literal, current = False, []
        while index < end and depth:
            ch = text[index]
            if literal:
                if ch == "\\":
                    current.append(text[index + 1:index + 2])
                    index += 1
                elif ch == '"':
                    literal = False
                    # `detekt.LongMethod`, `detekt:LongMethod` and
                    # `LongMethod` suppress the same rule.
                    name = re.sub(r"^detekt[.:]", "", "".join(current))
                    if name:
                        counts[name] = counts.get(name, 0) + 1
                else:
                    current.append(ch)
            elif ch == '"':
                literal, current = True, []
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            index += 1
    return counts


def baseline_entries(path_text, kind):
    """`(entries, {rule: count})` for a baseline: `detekt` (`<ID>Rule:...</ID>`)
    or `android-lint` (`<issue id="Rule"`)."""
    if kind == "detekt":
        rules = [m.split(":", 1)[0].strip()
                 for m in re.findall(r"<ID>(.*?)</ID>", path_text, re.DOTALL)]
    else:
        rules = re.findall(r'<issue\b[^>]*?\bid="([^"]*)"', path_text)
    return len(rules), _by_rule({"rule": r} for r in rules)


def find_baselines(repo_root, tracked):
    out = []
    for path in sorted(tracked):
        name = path.rsplit("/", 1)[-1]
        if _under_build(path) or not name.endswith(".xml"):
            continue
        if name == "lint-baseline.xml":
            kind = "android-lint"
        elif name == "baseline.xml" or name.startswith("detekt-baseline"):
            kind = "detekt"
        else:
            continue
        text = _read(repo_root, path)
        if kind == "detekt" and "<SmellBaseline" not in text:
            continue
        entries, by_rule = baseline_entries(text, kind)
        out.append({"path": path, "tool": kind, "entries": entries, "by_rule": by_rule})
    return out


def _merge(total, part):
    for key, count in part.items():
        total[key] = total.get(key, 0) + count


def measure_suppressions(repo_root, inventory, tracked):
    swift, kotlin, files = {}, {}, 0
    for rel in list(inventory.source) + list(inventory.tests):
        ext = os.path.splitext(rel)[1]
        if ext == ".swift":
            scan, bucket, marker = swift_suppressions, swift, "swiftlint:disable"
        elif ext in (".kt", ".java"):
            scan, bucket, marker = kotlin_suppressions, kotlin, "Suppress"
        else:
            continue
        text = _read(repo_root, rel)
        if marker not in text:
            continue
        found = scan(text)
        if found:
            files += 1
            _merge(bucket, found)
    order = lambda counts: dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))  # noqa: E731
    return {"inline": {"swiftlint": order(swift), "kotlin": order(kotlin)},
            "files_with_inline": files,
            "baselines": find_baselines(repo_root, tracked)}


# ------------------------------------------------------------------------- layer

_ANALYZER_RULES = re.compile(r"^analyzer_rules\s*:", re.MULTILINE)


def _has_analyzer_rules(repo_root, config):
    """True when the SwiftLint config lists analyzer rules -- the ones this
    plugin cannot run (they need an xcodebuild log)."""
    try:
        with open(os.path.join(str(repo_root), config), encoding="utf-8",
                  errors="replace") as fh:
            return bool(_ANALYZER_RULES.search(fh.read()))
    except OSError:
        return False


def measure_lint(repo_root, inventory, install_missing=False, tracked=None, build=False,
                 builder=None):
    """`(layer, tools)`: the `lint` layer document and the tool states of the
    linters the repository configured (merged into the document's `tools`).
    With `build`, Android Lint and Periphery run in a temporary clone
    (`code_health/build.py`); without it they are named in `not_run`."""
    tracked = list(_tracked(repo_root) if tracked is None else tracked)
    found = detect(repo_root, tracked)
    not_run = []
    if not build:
        if found["android_lint"]:
            not_run.append(ANDROID_LINT_REASON)
        if found["periphery"]:
            not_run.append(PERIPHERY_REASON)
    if found["swiftlint"] and _has_analyzer_rules(repo_root, found["swiftlint"]["config"]):
        not_run.append(SWIFTLINT_ANALYZER_REASON)
    built = {}
    if build and (found["android_lint"] or found["periphery"]):
        from . import build as _build
        built = (builder or _build.measure_build)(repo_root, tracked, found,
                                                  install_missing=install_missing)
    if not (found["swiftlint"] or found["detekt"] or built):
        if not not_run:
            return {"status": "not_measured", "reason": NO_LINTER_REASON,
                    "linters": {}, "not_run": [], "issues": []}, {}
        layer = {"status": "not_measured",
                 "reason": "%s; %s" % (NO_LINTER_REASON, "; ".join(not_run)),
                 "linters": {}, "not_run": not_run, "issues": [],
                 "suppressions": measure_suppressions(repo_root, inventory, tracked)}
        return layer, {}

    tools, linters, issues = {}, {}, []
    if found["swiftlint"]:
        state = resolve_swiftlint(repo_root, tracked, install_missing)
        tools["swiftlint"] = state
        linters["swiftlint"], more = run_swiftlint(
            repo_root, state, found["swiftlint"]["config"])
        issues.extend(more)
    if found["detekt"]:
        state = resolve_detekt(repo_root, tracked, install_missing)
        tools["detekt"] = state
        linters["detekt"], more = run_detekt(repo_root, state, found["detekt"])
        issues.extend(more)
    for name, (doc, more) in sorted(built.items()):
        linters[name] = doc
        issues.extend(more)
        if doc.get("ran") and doc.get("version"):
            tools[name] = _state(True, doc["version"], None, doc.get("source"))

    source = set(inventory.source)
    for issue in issues:
        issue["in_source"] = issue["file"] in source
    # `violations` is what the audit reports, so it counts the files the
    # audit calls source; tests, generated code and fixtures are counted
    # apart (the team's Gradle task often excludes them, detekt-cli cannot).
    for name, doc in linters.items():
        if not doc.get("ran"):
            continue
        mine = [i for i in issues if i["tool"] == name]
        inside = [i for i in mine if i["in_source"]]
        outside = [i for i in mine if not i["in_source"]]
        doc.update({"violations": len(inside), "by_rule": _by_rule(inside),
                    "outside_source": len(outside), "outside_source_by_rule": _by_rule(outside)})
    issues.sort(key=lambda i: (i["tool"], i["rule"], i["file"], i["line"] or 0))

    ran = [name for name, doc in linters.items() if doc["ran"]]
    reasons = ["%s: %s" % (name, doc["reason"]) for name, doc in linters.items()
               if doc.get("reason")] + not_run
    if not ran:
        status = "not_measured"
    else:
        status = "partial" if reasons else "measured"
    layer = {"status": status, "reason": "; ".join(reasons) or None,
             "linters": linters, "not_run": not_run, "issues": issues,
             "suppressions": measure_suppressions(repo_root, inventory, tracked)}
    return layer, tools
