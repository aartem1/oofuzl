"""The build layer (`measure.py --build`): linters that need the project built.

Android Lint needs Gradle to compile every module; Periphery needs Xcode's
index store. Both run in a temporary clone of the committed state, so the
user's checkout is never built in, and the clone is removed afterwards.

What the clone lacks is what a developer's bootstrap made: dependencies and
generated code that git ignores. On ios-apps that is `Carthage/` (building it
with the installed Xcode fails on OKSDK's deployment target), `Tuist/.build`
(fetching the SPM packages hung for 15 minutes) and the Tuist dependency
helpers a repository plugin generates. They are copied from the checkout,
read only, with APFS clones where the file system allows -- every ignored
DIRECTORY except generated Xcode projects and build output, which the build
regenerates. A checkout that was never bootstrapped gives an honest "not run".

Nothing here prints or copies credentials: the build reads whatever the
repository and the machine already configure (gradle.properties, keychains).
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

from . import externals as _externals
from . import lint as _lint

GRADLE_TIMEOUT = 3 * 3600
XCODE_TIMEOUT = 3 * 3600
PREP_TIMEOUT = 1800
_HEAP_MAX_GB = 16

# Not copied from the checkout: what the build itself regenerates.
_NOT_COPIED = re.compile(r"\.(xcodeproj|xcworkspace)/$|(^|/)(Derived|DerivedData|build|\.gradle|\.kotlin"
                         r"|\.idea|node_modules)/$")
_SDK_PLACES = ("~/Library/Android/sdk", "/opt/homebrew/share/android-commandlinetools",
               "/usr/local/share/android-commandlinetools", "~/Android/Sdk")
_FAILED_TASK = re.compile(r"Execution failed for task '([^']+)'")


# ------------------------------------------------------------------------ clone

def _git(args, cwd, timeout=600):
    return _externals._run(["git"] + args, timeout=timeout, cwd=str(cwd))


def make_clone(repo_root):
    """`(work_dir, clone_dir, None)` or `(None, None, reason)`. The clone holds
    HEAD of `repo_root`; `work_dir` is what the caller removes."""
    head = _git(["rev-parse", "HEAD"], repo_root)
    if head is None or head.returncode != 0:
        return None, None, "not a git repository with a commit: nothing to clone"
    work = Path(tempfile.mkdtemp(prefix="code-health-build-"))
    clone = work / "repo"
    proc = _git(["clone", "--no-hardlinks", "--quiet", str(repo_root), str(clone)], work,
                timeout=PREP_TIMEOUT)
    if proc is None or proc.returncode != 0:
        shutil.rmtree(str(work), ignore_errors=True)
        return None, None, "git clone failed: %s" % _lint._head(proc.stderr if proc else "")
    proc = _git(["checkout", "--quiet", "--detach", head.stdout.strip()], clone)
    if proc is None or proc.returncode != 0:
        shutil.rmtree(str(work), ignore_errors=True)
        return None, None, "git checkout of HEAD failed in the clone"
    return work, clone, None


def prepared_dirs(repo_root):
    """Ignored directories of the checkout worth copying into the clone."""
    proc = _git(["ls-files", "--others", "--ignored", "--exclude-standard", "--directory"],
                repo_root)
    if proc is None or proc.returncode != 0:
        return []
    listed = [line for line in proc.stdout.splitlines()
              if line.endswith("/") and not _NOT_COPIED.search(line)]
    if not listed:
        return []
    # `--directory` also lists a folder whose every file is ignored for
    # another reason (`Apps/` holding only `Apps/Derived/`); copying it would
    # bring the excluded output along. Only folders a pattern ignores stay.
    checked = _externals._run(["git", "check-ignore"] + listed, timeout=120,
                              cwd=str(repo_root))
    ignored = set((checked.stdout or "").splitlines()) if checked is not None else set()
    return [line for line in listed if line in ignored]


def copy_prepared(repo_root, clone, dirs):
    """Copy `dirs` from the checkout into the clone; returns the ones copied."""
    copied = []
    for rel in dirs:
        rel = rel.rstrip("/")
        source, target = Path(repo_root) / rel, Path(clone) / rel
        if not source.is_dir():
            continue
        if target.exists():
            shutil.rmtree(str(target), ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        # `cp -c` makes APFS clones: 3.6 GB of SPM checkouts in seconds.
        argv = ["cp", "-cR" if sys.platform == "darwin" else "-R", str(source), str(target)]
        proc = _externals._run(argv, timeout=PREP_TIMEOUT)
        if proc is None or proc.returncode != 0:
            # A half-made `target` would turn the retry into `target/<name>`.
            shutil.rmtree(str(target), ignore_errors=True)
            proc = _externals._run(["cp", "-R", str(source), str(target)], timeout=PREP_TIMEOUT)
        if proc is not None and proc.returncode == 0:
            copied.append(rel)
    return copied


def _run_group(argv, cwd, env, timeout, stdout, stderr):
    """The exit code, or None on a timeout or a missing executable. The
    command gets a session of its own, so a timeout (or an interrupt of
    measure.py) kills everything it started -- Gradle's and xcodebuild's
    worker processes -- not only the direct child."""
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdout=stdout, stderr=stderr,
                                start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        return None
    # A SIGTERM to measure.py would otherwise end Python without the kill
    # below: in its own session the build no longer shares our group.
    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, _terminate_as_interrupt)
    try:
        return proc.wait(timeout=timeout)
    except BaseException as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            return None
        raise
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


class _Terminated(KeyboardInterrupt):
    """SIGTERM while a build runs: unwinds like Ctrl-C, so the group is
    killed and the temp clone removed."""


def _terminate_as_interrupt(signum, frame):
    raise _Terminated()


def _run_logged(argv, cwd, env, timeout, log_path):
    """Run with output into a file (Gradle prints megabytes); returns the exit
    code, or None on a timeout or a missing executable."""
    with open(log_path, "w", encoding="utf-8", errors="replace") as log:
        return _run_group(argv, cwd, env, timeout, log, subprocess.STDOUT)


def _tail(path, limit=400):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return _lint._head(text[-4000:], limit)


# ------------------------------------------------------------------ Android Lint

def find_java_home():
    """JDK 17 when installed (what Android CI images use; AGP 8 needs 17+),
    else `JAVA_HOME`, else None (the `java` on PATH)."""
    override = os.environ.get("CODE_HEALTH_JAVA_HOME")
    if override:
        return override
    if sys.platform == "darwin" and os.path.exists("/usr/libexec/java_home"):
        proc = _externals._run(["/usr/libexec/java_home", "-v", "17"], timeout=30)
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return os.environ.get("JAVA_HOME")


def find_android_sdk(repo_root):
    for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        value = os.environ.get(key)
        if value and os.path.isdir(os.path.join(value, "platforms")):
            return value
    local = Path(repo_root) / "local.properties"
    if local.is_file():
        found = re.search(r"^\s*sdk\.dir\s*=\s*(.+)$", _lint._read(repo_root, "local.properties"),
                          re.MULTILINE)
        if found and os.path.isdir(os.path.join(found.group(1).strip(), "platforms")):
            return found.group(1).strip()
    for place in _SDK_PLACES:
        path = os.path.expanduser(place)
        if os.path.isdir(os.path.join(path, "platforms")):
            return path
    return None


def _heap_gb():
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        return 8
    return max(4, min(_HEAP_MAX_GB, total // (3 << 30)))


def android_lint_argv(heap_gb):
    # --no-scan: hh-android publishes a build scan to gradle.com for every
    # local build. --continue: one module lint cannot analyse (an OOM in
    # `:applicant:core:user-actions` with the repository's 10G heap) must not
    # hide the reports of the others. The heap replaces the repository's
    # `org.gradle.jvmargs`; its CI passes -Xmx13g for the same task.
    return ["./gradlew", "--no-daemon", "--no-scan", "--continue", "--console=plain",
            "-Dorg.gradle.jvmargs=-Xmx%dg -XX:+UseParallelGC -Dfile.encoding=UTF-8" % heap_gb,
            "lint"]


# Lint's notes about its own run, not about the code: how many issues the
# baseline filtered, baseline entries no longer found, ids in lint.xml that no
# loaded check knows (917 of 1529 entries on hh-android).
LINT_META = {"LintBaseline", "LintBaselineFixed", "UnknownIssueId"}
_BASELINE_FILTERED = re.compile(r"^(\d+) (?:errors?|warnings?|errors/warnings) (?:was|were) filtered out")


def parse_android_lint(xml_text, module_dir, clone):
    """`(issues, meta, version)` from one `lint-results-*.xml`. File names
    in the report are relative to the module (`module_dir`)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError("Android Lint report is not XML: %s" % exc)
    if root.tag != "issues":
        raise ValueError("Android Lint report root is <%s>, not <issues>" % root.tag)
    issues, meta = [], {"baseline_filtered": 0, "unknown_issue_ids": 0}
    for issue in root.findall("issue"):
        rule = issue.get("id", "")
        if rule in LINT_META:
            if rule == "LintBaseline":
                found = _BASELINE_FILTERED.match(issue.get("message") or "")
                meta["baseline_filtered"] += int(found.group(1)) if found else 0
            elif rule == "UnknownIssueId":
                meta["unknown_issue_ids"] += 1
            continue
        location = issue.find("location")
        file_name = location.get("file", "") if location is not None else ""
        line = location.get("line") if location is not None else None
        if file_name and not os.path.isabs(file_name):
            file_name = os.path.normpath(os.path.join(str(module_dir), file_name))
        issues.append({
            "tool": "android_lint", "rule": rule,
            "severity": _lint_severity(issue.get("severity", "")),
            "file": _lint._relative(file_name, clone) if file_name else "",
            "line": int(line) if line and line.isdigit() else None,
            "message": issue.get("message"),
        })
    version = (root.get("by") or "").replace("lint", "").strip() or None
    return issues, meta, version


def _lint_severity(value):
    value = value.lower()
    return "error" if value in ("fatal", "error") else value


def _dedup(issues):
    seen, out = set(), []
    for issue in issues:
        key = (issue["rule"], issue["file"], issue["line"], issue["message"])
        if key not in seen:
            seen.add(key)
            out.append(issue)
    return out


def run_android_lint(repo_root, clone, log_dir, runner=None):
    """`(linter_doc, issues)`."""
    doc = {"ran": False, "version": None, "source": "gradlew lint (temp clone)"}
    if not (Path(clone) / "gradlew").is_file():
        doc["reason"] = "no ./gradlew in the repository: Android Lint needs the Gradle wrapper"
        return doc, []
    sdk = find_android_sdk(repo_root)
    if sdk is None:
        doc["reason"] = ("Android SDK not found (ANDROID_HOME, ANDROID_SDK_ROOT, local.properties, "
                         "%s)" % ", ".join(_SDK_PLACES))
        return doc, []
    env = dict(os.environ, ANDROID_HOME=sdk, ANDROID_SDK_ROOT=sdk)
    java_home = find_java_home()
    if java_home:
        env["JAVA_HOME"] = java_home
    heap = _heap_gb()
    log = Path(log_dir) / "android-lint.log"
    code = (runner or _run_logged)(android_lint_argv(heap), clone, env, GRADLE_TIMEOUT, log)
    doc.update({"java_home": java_home, "android_sdk": sdk, "heap_gb": heap})
    reports = sorted(p for p in Path(clone).rglob("lint-results*.xml")
                     if "/build/reports/" in p.as_posix() and "/intermediates/" not in p.as_posix())
    try:
        log_text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""
    failed = sorted(set(_FAILED_TASK.findall(log_text)))
    if not reports:
        doc["reason"] = ("Android Lint produced no report (gradlew exit %s): %s"
                         % (code, _tail(log)))
        return doc, []
    issues, version, unreadable = [], None, []
    meta = {"baseline_filtered": 0, "unknown_issue_ids": 0}
    for report in reports:
        try:
            # <module>/build/reports/lint-results-debug.xml
            more, notes, found = parse_android_lint(report.read_text(encoding="utf-8"),
                                                    report.parents[2], clone)
        except (ValueError, OSError) as exc:
            unreadable.append("%s: %s" % (_lint._relative(str(report), clone), exc))
            continue
        issues.extend(more)
        for key, count in notes.items():
            meta[key] += count
        version = version or found
    issues = _dedup(issues)
    notes = []
    if failed:
        notes.append("%d Gradle task%s failed, their modules are not in the result: %s"
                     % (len(failed), "" if len(failed) == 1 else "s", ", ".join(failed[:20])))
    elif code not in (0, None):
        notes.append("gradlew exited %s" % code)
    if code is None:
        notes.append("the Gradle run timed out after %d s" % GRADLE_TIMEOUT)
    if unreadable:
        notes.append("unreadable reports: %s" % "; ".join(unreadable[:5]))
    doc.update(meta)
    doc.update({"ran": True, "version": version, "reports": len(reports),
                "tasks_failed": failed, "violations": len(issues),
                "by_rule": _lint._by_rule(issues), "reason": "; ".join(notes) or None})
    return doc, issues


# --------------------------------------------------------------------- Periphery

def periphery_version(repo_root, tracked):
    if "Mintfile" not in set(tracked):
        return None
    found = re.search(r"^\s*peripheryapp/periphery@(\S+)", _lint._read(repo_root, "Mintfile"),
                      re.MULTILINE)
    return found.group(1) if found else None


def periphery_argv(version, install_missing=False):
    """argv prefix that runs Periphery `version`, or `(None, reason)`.
    `mint run` builds a missing package from source (minutes of swift build),
    so it runs only an installed one unless `install_missing`."""
    if version and shutil.which("mint"):
        package = "peripheryapp/periphery@%s" % version
        if not install_missing:
            proc = _externals._run(["mint", "which", package], timeout=60)
            if proc is None or proc.returncode != 0:
                return None, ("periphery %s is not installed in mint; --install-missing lets "
                              "mint build it" % version)
        return ["mint", "run", package, "periphery"], None
    binary = shutil.which("periphery")
    if binary:
        proc = _externals._run([binary, "version"], timeout=60)
        found = (proc.stdout or "").strip() if proc is not None else ""
        if version is None or found == version:
            return [binary], None
        return None, ("periphery on PATH is %s, the Mintfile pins %s, and mint is not "
                      "installed" % (found or "unknown", version))
    if version:
        return None, "Periphery %s (Mintfile) needs `mint` or `periphery` on PATH" % version
    return None, "Periphery is not installed and the repository pins no version (Mintfile)"


def _tuist_project(tracked):
    names = set(tracked)
    return bool(names & {"Tuist.swift", "Workspace.swift", "Project.swift",
                         "Tuist/Config.swift"})


def parse_periphery(text, clone):
    """Issues from `periphery scan --format json`."""
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("Periphery JSON is not an array")
    issues = []
    for item in data:
        location = item.get("location") or ""
        path, line = location, None
        found = re.match(r"^(.*?):(\d+)(?::\d+)?$", location)
        if found:
            path, line = found.group(1), int(found.group(2))
        hints = item.get("hints") or ["unused"]
        issues.append({
            "tool": "periphery", "rule": hints[0], "severity": "warning",
            "file": _lint._relative(path, clone) if path else "",
            "line": line,
            "message": "%s %s" % (item.get("kind") or "declaration", item.get("name") or ""),
        })
    return issues


def run_periphery(repo_root, clone, tracked, log_dir, runner=None, install_missing=False):
    """`(linter_doc, issues)`: prepare the Xcode project, then scan."""
    version = periphery_version(repo_root, tracked)
    doc = {"ran": False, "version": version, "source": "Mintfile" if version else None,
           "config": ".periphery.yml"}
    prefix, reason = periphery_argv(version, install_missing)
    if prefix is None:
        doc["reason"] = reason
        return doc, []
    run = runner or _run_logged
    env = dict(os.environ)
    if _tuist_project(tracked):
        if not shutil.which("tuist"):
            doc["reason"] = "the project is generated by Tuist and `tuist` is not on PATH"
            return doc, []
        pinned = _lint._read(repo_root, ".tuist-version").strip() or None
        proc = _externals._run(["tuist", "version"], timeout=120)
        installed = (proc.stdout or "").strip().splitlines()[-1:] if proc is not None else []
        installed = installed[0] if installed else None
        doc["tuist"] = {"installed": installed, "pinned": pinned}
        for name, argv in (("tuist install", ["tuist", "install"]),
                           ("tuist generate", ["tuist", "generate", "--no-open"])):
            log = Path(log_dir) / ("%s.log" % name.replace(" ", "-"))
            code = run(argv, clone, env, PREP_TIMEOUT, log)
            if code != 0:
                doc["reason"] = "%s failed (exit %s): %s" % (name, code, _tail(log))
                return doc, []
    out = Path(log_dir) / "periphery.json"
    log = Path(log_dir) / "periphery.log"
    # The repository's `build_arguments` name a simulator model and OS version
    # the machine may not have; a generic destination builds the same code.
    argv = prefix + ["scan", "--format", "json", "--quiet", "--",
                     "-destination", "generic/platform=iOS Simulator"]
    code = _run_to(argv, clone, env, XCODE_TIMEOUT, out, log, run)
    issues, unreadable = None, None
    if code is not None:
        # `strict: true` in .periphery.yml exits 1 when it finds unused code,
        # with the full results on stdout: a JSON array is the result whatever
        # the exit code.
        try:
            issues = parse_periphery(out.read_text(encoding="utf-8"), clone)
        except (ValueError, OSError) as exc:
            unreadable = exc
    if issues is None and code != 0:
        doc["reason"] = "periphery scan failed (exit %s): %s" % (code, _tail(log))
        tuist = doc.get("tuist") or {}
        if tuist.get("pinned") and tuist.get("installed") != tuist.get("pinned"):
            # ios-apps: tuist 4.212.0 writes a `tool.host-build` product type
            # that Periphery 3.2.0's project reader rejects; the repository
            # pins tuist 4.49.1.
            doc["reason"] += ("; the project was generated by tuist %s, the repository pins %s "
                              "(.tuist-version)" % (tuist.get("installed"), tuist["pinned"]))
        return doc, []
    if issues is None:
        doc["reason"] = "Periphery output unreadable: %s" % _lint._head(str(unreadable), 160)
        return doc, []
    doc.update({"ran": True, "violations": len(issues), "by_rule": _lint._by_rule(issues),
                "exit_code": code, "reason": None})
    return doc, issues


def _run_to(argv, cwd, env, timeout, out_path, log_path, runner):
    """stdout to `out_path`, stderr to `log_path` (Periphery prints JSON on
    stdout and build progress on stderr)."""
    if runner is not _run_logged:
        return runner(argv, cwd, env, timeout, out_path)
    with open(out_path, "w", encoding="utf-8") as out, \
            open(log_path, "w", encoding="utf-8", errors="replace") as log:
        return _run_group(argv, cwd, env, timeout, out, log)


# ------------------------------------------------------------------------ layer

def uncommitted_note(repo_root):
    """What the build misses when tracked files differ from HEAD, else None:
    the clone holds the commit, the other layers read the working copy."""
    head = _git(["rev-parse", "HEAD"], repo_root)
    status = _git(["status", "--porcelain", "--untracked-files=no"], repo_root)
    if head is None or status is None or head.returncode or status.returncode \
            or not status.stdout.strip():
        return None
    return ("built from commit %s; uncommitted changes are not in the build"
            % head.stdout.strip()[:12])


def measure_build(repo_root, tracked, found, keep_logs=None, install_missing=False):
    """`{android_lint: (doc, issues), periphery: (doc, issues)}` for the
    linters `found` (lint.detect) names. Never raises: a file system error
    (no space for the clone, an unreadable folder) is the reason."""
    wanted = [name for name in ("android_lint", "periphery") if found.get(name)]
    result = {}
    if not wanted:
        return result
    work = None
    try:
        work, clone, reason = make_clone(repo_root)
        if clone is None:
            for name in wanted:
                result[name] = ({"ran": False, "reason": "build not run: %s" % reason}, [])
            return result
        logs = Path(keep_logs) if keep_logs else Path(work) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        copied = copy_prepared(repo_root, clone, prepared_dirs(repo_root))
        if "android_lint" in wanted:
            result["android_lint"] = run_android_lint(repo_root, clone, logs)
        if "periphery" in wanted:
            result["periphery"] = run_periphery(repo_root, clone, tracked, logs,
                                                install_missing=install_missing)
        note = uncommitted_note(repo_root)
        for name in wanted:
            doc = result[name][0]
            doc["copied_from_checkout"] = copied
            if note:
                doc["reason"] = "; ".join(x for x in (doc.get("reason"), note) if x)
    except OSError as exc:
        for name in wanted:
            if name not in result:
                result[name] = ({"ran": False, "reason": "build not run: %s" % exc}, [])
    finally:
        if work is not None:
            shutil.rmtree(str(work), ignore_errors=True)
    return result
