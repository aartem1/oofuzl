"""The `security` layer: SAST over mobile sources and secrets with gitleaks.

Sonar Community does not analyze Swift, and its secret rules know only
well-known key formats: on ios-apps it reported nothing, while a manual pass
found a VK ID client secret and an InfluxDB token in tracked files. This layer
adds what runs locally and finds something on such a repository.

- SAST: semgrep with the public registry packs `p/mobsfscan` (MobSF's mobile
  rules: Swift, Objective-C, Kotlin, Java) and, when Swift is present,
  `r/swift`. Not `p/swift`: without `semgrep login` it holds 2 rules and found
  nothing on ios-apps. Always `--metrics=off`, never logged in: only the rule
  packs are downloaded, the code stays on the machine.
- `ats_disabled`: Info.plist files that turn App Transport Security off. No
  scanner here reads plists, and on ios-apps this was the most consequential
  configuration finding.
- Secrets: `gitleaks dir` over the working tree and `gitleaks git` over the
  history, both with `--redact`.

A secret's value never reaches the document: gitleaks redacts it, the report
file lives in a temp directory, and the mask (first 4 characters and `***`, or
only `***` for a value under 12 characters) is cut from the file by the layer
itself. Code lines that SAST tools echo (`extra.lines`) are not kept either.

A missing tool, a failed or timed-out run is a reason in Russian with the
install command, never zero findings and never an exception.
"""

import json
import os
import plistlib
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import discovery as _discovery

RUN_TIMEOUT = 1800
SEMGREP_PACKS = ("p/mobsfscan",)
SEMGREP_SWIFT_PACKS = ("r/swift",)
SAST_LANGUAGES = ("swift", "kotlin", "java")
# Neither pack has Objective-C rules: such files are named as not covered.
SAST_UNCOVERED = ("objective-c",)
MASK_MIN_LENGTH = 12
# gitleaks' catch-all rule: one per quoted high-entropy value under a
# key-like name. In history it produced 566 of 644 hits on ios-apps, mostly
# lockfile hashes, so there it is counted and not turned into findings.
GENERIC_RULE = "generic-api-key"

INSTALL = {
    "semgrep": "brew install semgrep (или pipx install semgrep)",
    "gitleaks": "brew install gitleaks",
}


def _state(available, version=None, reason=None, binary=None):
    return {"available": available, "version": version, "reason": reason,
            "installed_by_us": False, "bin": binary, "latest": None, "updated": False,
            "previous_version": None, "update_error": None}


def _run(argv, cwd=None, timeout=RUN_TIMEOUT, env=None):
    try:
        return subprocess.run(argv, capture_output=True, text=True, cwd=cwd,
                              timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def _head(text, limit=300):
    return " ".join((text or "").split())[:limit]


def probe(name):
    binary = shutil.which(name)
    if not binary:
        return _state(False, reason="%s не установлен; поставить: %s" % (name, INSTALL[name]))
    if name == "semgrep":
        with _semgrep_home() as env:
            proc = _run([binary, "--version"], timeout=60, env=env)
    else:
        proc = _run([binary, "version"], timeout=60)
    if proc is None or proc.returncode != 0:
        return _state(False, reason="%s не запускается; переставить: %s"
                      % (name, INSTALL[name]), binary=binary)
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    return _state(True, version=lines[-1] if lines else None, binary=binary)


# ------------------------------------------------------------------- masking

def mask(value):
    if not value or len(value) < MASK_MIN_LENGTH:
        return "***"
    return value[:4] + "***"


def _secret_in_line(line, redacted_match):
    """The value gitleaks redacted, cut from the original `line`: the parts of
    the match around `REDACTED` are kept as gitleaks printed them, so they
    locate the value. None when the line does not hold them."""
    before, sep, after = (redacted_match or "").partition("REDACTED")
    if not sep or not before.strip():
        # `Match: "REDACTED"` -- the whole match is the secret and nothing
        # around it says where it starts in the line.
        return None
    if line.count(before) != 1:
        # Absent, or repeated: which occurrence holds the value is unknown.
        return None
    start = line.find(before)
    start += len(before)
    end = line.find(after, start) if after else len(line)
    if end <= start:
        return None
    return line[start:end]


def masked_hit(line, redacted_match):
    """`(mask, context)`: the mask of the redacted value and gitleaks' own
    redacted match with that mask in place of `REDACTED` -- only the text
    gitleaks printed around the value, never the rest of the line, which can
    hold other secrets. `("***", None)` when the value's edges are unknown."""
    value = _secret_in_line(line, redacted_match)
    if not value:
        return "***", None
    masked = mask(value)
    return masked, _head(redacted_match.replace("REDACTED", masked, 1), 200)


def _line_of(repo_root, rel, number, cache):
    if rel not in cache:
        try:
            cache[rel] = (Path(repo_root) / rel).read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            cache[rel] = []
    lines = cache[rel]
    return lines[number - 1] if 0 < number <= len(lines) else ""


# ------------------------------------------------------------------- gitleaks

def _gitleaks(state, mode, repo_root):
    """`(rows, reason)` for `gitleaks dir|git` with `--redact`. The report goes
    to a temp file that is removed; stdout and stderr are not kept."""
    tmp = tempfile.mkdtemp(prefix="code-health-gitleaks-")
    try:
        report = os.path.join(tmp, "report.json")
        proc = _run([state["bin"], mode, str(repo_root), "--redact", "--no-banner",
                     "--report-format", "json", "--report-path", report,
                     "--exit-code", "0", "--log-level", "error"])
        if proc is None:
            return None, "gitleaks %s не отработал за %d с" % (mode, RUN_TIMEOUT)
        if proc.returncode != 0:
            # Only the exit code: stderr can quote a config or a commit.
            return None, ("gitleaks %s завершился с кодом %d (запустить вручную, чтобы "
                          "увидеть)" % (mode, proc.returncode))
        try:
            with open(report, encoding="utf-8") as fh:
                rows = json.load(fh)
        except (OSError, ValueError) as exc:
            return None, "отчёт gitleaks %s не прочитан: %s" % (mode, _head(str(exc), 120))
        if not isinstance(rows, list):
            return None, "отчёт gitleaks %s не список" % mode
        return rows, None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _relative(path, repo_root):
    root = str(Path(repo_root).resolve())
    for base in (str(repo_root), root, os.path.realpath(str(repo_root))):
        prefix = base.rstrip("/") + "/"
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def scan_secrets(repo_root, state, tracked, with_history=True):
    """`(doc, issues, reasons)`. Working-tree hits only in tracked files; the
    rest (build output, checked-out dependencies) is counted as `untracked`."""
    doc = {"ran": False, "version": state.get("version")}
    if not state.get("available"):
        return doc, [], [state["reason"]]
    reasons = []
    rows, reason = _gitleaks(state, "dir", repo_root)
    issues = []
    if rows is None:
        reasons.append(reason)
    else:
        doc["ran"] = True
        cache, untracked = {}, 0
        for row in rows:
            rel = _relative(str(row.get("File", "")), repo_root)
            if rel not in tracked:
                untracked += 1
                continue
            number = int(row.get("StartLine") or 0)
            masked, context = masked_hit(_line_of(repo_root, rel, number, cache),
                                         row.get("Match"))
            issues.append({"tool": "gitleaks", "rule": str(row.get("RuleID")), "file": rel,
                           "line": number, "masked": masked, "context": context,
                           "entropy": round(float(row.get("Entropy") or 0), 2)})
        doc.update({"findings": len(issues), "untracked": untracked})
    if with_history and (Path(repo_root) / ".git").exists():
        doc["history"] = _history(repo_root, state, reasons)
    return doc, issues, reasons


def _history(repo_root, state, reasons):
    rows, reason = _gitleaks(state, "git", repo_root)
    if rows is None:
        reasons.append(reason)
        return {"ran": False}
    by_rule, first = {}, {}
    for row in rows:
        rule = str(row.get("RuleID"))
        by_rule[rule] = by_rule.get(rule, 0) + 1
        if rule == GENERIC_RULE:
            continue
        key = (rule, str(row.get("File")))
        date = str(row.get("Date") or "")
        if key not in first or date < first[key]["date"]:
            first[key] = {"rule": rule, "file": key[1], "date": date,
                          "commit": str(row.get("Commit") or "")[:12],
                          "line": int(row.get("StartLine") or 0)}
    leaks = sorted(first.values(), key=lambda r: (r["rule"], r["file"]))
    for leak in leaks:
        leak["file_exists"] = (Path(repo_root) / leak["file"]).exists()
    return {"ran": True, "hits": len(rows),
            "by_rule": dict(sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0]))),
            "leaks": leaks}


# -------------------------------------------------------------------- semgrep

class _semgrep_home:
    """An environment in which semgrep cannot be logged in and keeps no log.

    Dropping only `SEMGREP_APP*` was not enough (Codex review, 0.11.0): the
    token saved by `semgrep login` in `~/.semgrep/settings.yml` still
    authenticated rule downloads and the version check, `SEMGREP_URL` could
    point them elsewhere, and `SEMGREP_LOG_JSON_FILE` received full source
    lines. Every `SEMGREP_*` variable is dropped, and settings and logs go to a
    temp directory removed afterwards."""

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="code-health-semgrep-home-")
        env = {k: v for k, v in os.environ.items() if not k.startswith("SEMGREP_")}
        env.update({
            "SEMGREP_SETTINGS_FILE": os.path.join(self.tmp, "settings.yml"),
            "SEMGREP_LOG_FILE": os.path.join(self.tmp, "semgrep.log"),
            "SEMGREP_VERSION_CACHE_PATH": os.path.join(self.tmp, "version"),
            "SEMGREP_SEND_METRICS": "off",
            "SEMGREP_ENABLE_VERSION_CHECK": "0",
        })
        return env

    def __exit__(self, *exc):
        shutil.rmtree(self.tmp, ignore_errors=True)
        return False


def scan_sast(repo_root, state, languages):
    """`(doc, issues, reasons)` for semgrep over the repository. Skipped, not
    failed, when the repository has no mobile language."""
    present = [lang for lang in SAST_LANGUAGES if languages.get(lang)]
    uncovered = ["%s (%d)" % (lang, languages[lang]) for lang in SAST_UNCOVERED
                 if languages.get(lang)]
    doc = {"ran": False, "version": state.get("version")}
    if not present:
        doc["reason"] = "нет исходников Swift, Kotlin, Java"
        reasons = ["SAST не покрывает: %s" % ", ".join(uncovered)] if uncovered else []
        return doc, [], reasons
    if not state.get("available"):
        return doc, [], [state["reason"]]
    packs = list(SEMGREP_PACKS) + (list(SEMGREP_SWIFT_PACKS) if "swift" in present else [])
    tmp = tempfile.mkdtemp(prefix="code-health-semgrep-")
    try:
        out = os.path.join(tmp, "semgrep.json")
        argv = [state["bin"], "scan", "--metrics=off", "--disable-version-check",
                "--json", "--quiet", "-o", out]
        for pack in packs:
            argv += ["--config", pack]
        with _semgrep_home() as env:
            proc = _run(argv + ["."], cwd=str(repo_root), env=env)
        if proc is None:
            return doc, [], ["semgrep не отработал за %d с" % RUN_TIMEOUT]
        # Only the exit code: stderr can quote the code or a config.
        if proc.returncode != 0:
            return doc, [], ["semgrep завершился с кодом %d (нет сети для наборов правил "
                             "или ошибка конфига; запустить вручную, чтобы увидеть)"
                             % proc.returncode]
        try:
            with open(out, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return doc, [], ["semgrep не записал отчёт"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    issues = []
    for item in data.get("results") or []:
        extra = item.get("extra") or {}
        meta = extra.get("metadata") or {}
        issues.append({"tool": "semgrep", "rule": str(item.get("check_id")),
                       "file": _relative(str(item.get("path", "")), repo_root),
                       "line": (item.get("start") or {}).get("line"),
                       "severity": str(extra.get("severity", "")).lower(),
                       "message": _head(extra.get("message"), 200),
                       "cwe": meta.get("cwe")})
    errors = data.get("errors") or []
    doc.update({"ran": True, "packs": packs, "languages": present, "findings": len(issues),
                "files_scanned": len((data.get("paths") or {}).get("scanned") or []),
                "parse_errors": len(errors)})
    reasons = ["SAST не покрывает: %s" % ", ".join(uncovered)] if uncovered else []
    if not doc["files_scanned"]:
        doc["ran"] = False
        reasons.append("semgrep не просканировал ни одного файла")
    if errors:
        reasons.append("semgrep разобрал не всё: %d ошибок (чаще частичный разбор Swift), "
                       "правила в этих местах не сработали" % len(errors))
    return doc, issues, reasons


# ------------------------------------------------------------------- plists

def _truthy(value):
    return value is True or str(value).strip().upper() in ("YES", "TRUE", "1")


def scan_plists(repo_root, tracked):
    """`ats_disabled` for every tracked Info.plist whose NSAppTransportSecurity
    allows arbitrary loads (also only for web views or media)."""
    issues = []
    for rel in sorted(tracked):
        if not rel.endswith("Info.plist"):
            continue
        try:
            with (Path(repo_root) / rel).open("rb") as fh:
                data = plistlib.load(fh)
        except Exception:  # noqa: BLE001 -- a broken plist is not this layer's finding
            continue
        ats = data.get("NSAppTransportSecurity") if isinstance(data, dict) else None
        if not isinstance(ats, dict):
            continue
        # iOS 10+ ignores NSAllowsArbitraryLoads when any scoped key is
        # present, whatever its value: then only the scoped keys count.
        scoped = ("NSAllowsArbitraryLoadsInWebContent", "NSAllowsArbitraryLoadsForMedia",
                  "NSAllowsLocalNetworking")
        candidates = scoped[:2] if any(k in ats for k in scoped) \
            else ("NSAllowsArbitraryLoads",)
        keys = [k for k in candidates if _truthy(ats.get(k))]
        if keys:
            issues.append({"tool": "code-health", "rule": "ios.ats-disabled", "file": rel,
                           "line": _key_line(repo_root, rel, keys[0]), "severity": "warning",
                           "message": "App Transport Security выключен: %s" % ", ".join(keys),
                           "cwe": ["CWE-319"]})
    return issues


def _key_line(repo_root, rel, key):
    try:
        lines = (Path(repo_root) / rel).read_text(encoding="utf-8",
                                                  errors="replace").splitlines()
    except OSError:
        return None
    for number, line in enumerate(lines, 1):
        if "<key>%s</key>" % key in line:
            return number
    return None


# --------------------------------------------------------------------- layer

def measure_security(repo_root, inventory, tracked=None, files=None):
    """`(layer, tools)`. `tools` holds the states of semgrep and gitleaks for
    the document's `tools` block. `files` (measure.py `--files`) narrows the
    plist check and the reported hits; the scanners still read the repository."""
    tracked = set(_discovery.tracked_files(repo_root) if tracked is None else tracked)
    scope = tracked if files is None else tracked & set(files)
    languages = _discovery.languages_of(inventory.source)
    tools = {"gitleaks": probe("gitleaks")}
    needs_sast = any(languages.get(lang) for lang in SAST_LANGUAGES)
    if needs_sast:
        tools["semgrep"] = probe("semgrep")

    secrets_doc, secrets, reasons = scan_secrets(repo_root, tools["gitleaks"], tracked)
    sast_doc, sast, sast_reasons = scan_sast(repo_root, tools.get("semgrep") or {}, languages)
    reasons += sast_reasons
    plist_issues = scan_plists(repo_root, scope) if "swift" in languages \
        or "objective-c" in languages else []

    source = set(inventory.source)
    if files is not None:
        sast = [i for i in sast if i["file"] in scope]
        secrets = [i for i in secrets if i["file"] in scope]
    issues = sast + plist_issues
    for issue in sast:
        issue["in_source"] = issue["file"] in source
    # Info.plist is never "source" to the inventory (it is not code), yet it
    # is the app's own configuration; only test targets' plists are left out.
    for issue in plist_issues:
        issue["in_source"] = not any("Test" in part
                                     for part in issue["file"].split("/")[:-1])
    ran = secrets_doc["ran"] or sast_doc["ran"]
    if not ran:
        status = "not_measured"
    elif reasons or (needs_sast and not sast_doc["ran"]) or not secrets_doc["ran"]:
        status = "partial"
    else:
        status = "measured"
    layer = {"status": status, "reason": "; ".join(reasons) or None,
             "sast": sast_doc, "secrets": secrets_doc,
             "issues": sorted(issues, key=lambda i: (i["rule"], i["file"], i["line"] or 0)),
             "secret_hits": sorted(secrets, key=lambda i: (i["rule"], i["file"], i["line"]))}
    for state in tools.values():
        state.pop("bin", None)
    return layer, tools
