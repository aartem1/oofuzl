"""Which files exist, which are source, which are tests, which are neither.

Pattern matching implements gitwildmatch semantics, not fnmatch. This matters:
`**/dist/**` must match top-level `dist/a.js` as well as `packages/web/dist/a.js`,
and neither `fnmatch.fnmatch` nor `PurePath.match` gets that right.

`SOURCE_EXT` is the other half of "which files exist": a tracked, non-binary
file is not automatically source. Documentation, lockfiles and configuration
are text, and measuring them as code puts a 1000-line design document into
`summary.by_cut` and produces `file_too_long` findings nobody can act on --
observed on this plugin's own repository, where 40 `.md` files outnumbered
16 `.py` files and three of three hard file-level findings were prose.
`guard.py` has always filtered by the same set (its `SUPPORTED_EXT`); before
this set existed the audit and the ratchet disagreed about what a file even
is. The two copies are pinned to each other by
`tests/test_parser_agreement.py`, the same way the CSV parser and the
thresholds are.
"""

import collections
import os
import re
import subprocess
from pathlib import Path

Inventory = collections.namedtuple("Inventory", "source tests skipped")

WALK_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__",
    ".venv", "venv", ".tox", ".mypy_cache", ".ruff_cache",
}

BINARY_PROBE_BYTES = 8192

# The one definition of "this file is code". Duplicated verbatim in
# `guard.py` as `SUPPORTED_EXT` -- that file never imports code_health --
# and pinned to this copy by tests/test_parser_agreement.py.
# The plugin's own folder in a target repository: the vendored guard copy,
# the baseline and the config. Never the repository's code, and not left to
# `config.exclude`, which a repository may replace with its own list.
TOOL_DIR = "/.code-health"

SOURCE_EXT = frozenset({
    ".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".java",
    ".kt", ".rs", ".rb", ".php", ".c", ".h", ".cpp", ".cc", ".hpp",
    ".cs", ".swift", ".scala", ".lua", ".m", ".mm",
}) | {".vue", ".svelte", ".sql", ".sh"}
# Measured for file size only. lizard reads functions out of some of these
# with wrong line numbers (a `.vue` script block is shifted), and a file
# size is all the ratchet needs to stop logic piling up there.
FILE_ONLY_EXT = frozenset({".vue", ".svelte", ".sql", ".sh"})

# The language a layer names when it says what it did not measure. File-only
# extensions are absent on purpose: no layer but size was promised for them.
LANGUAGE_BY_EXT = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript",
    ".mjs": "javascript", ".cjs": "javascript", ".ts": "javascript",
    ".tsx": "javascript", ".go": "go", ".java": "java", ".kt": "kotlin",
    ".rs": "rust", ".rb": "ruby", ".php": "php", ".c": "c", ".h": "c",
    ".cpp": "c++", ".cc": "c++", ".hpp": "c++", ".cs": "c#",
    ".swift": "swift", ".scala": "scala", ".lua": "lua",
    ".m": "objective-c", ".mm": "objective-c",
}


def languages_of(relpaths):
    """`{language: file count}` over code files; file-only extensions skipped."""
    counts = {}
    for rel in relpaths:
        language = LANGUAGE_BY_EXT.get(os.path.splitext(rel)[1])
        if language:
            counts[language] = counts.get(language, 0) + 1
    return counts


def compile_pattern(pattern):
    """Translate one gitwildmatch pattern into a regex over a POSIX relpath.

    Two gitignore rules that a naive translation drops, and that matter
    because users copy `exclude` entries straight out of `.gitignore`:
    a trailing slash means "directory", and a pattern that matches a
    DIRECTORY excludes everything under it. Without the `(?:/.*)?` tail,
    `vendor` and `build/` matched nothing at all -- neither the directory
    nor a single file inside it.
    """
    anchored = pattern.startswith("/")
    pat = (pattern[1:] if anchored else pattern).rstrip("/")
    # A pattern with no slash matches its basename at any depth.
    if "/" not in pat:
        anchored = False
        pat = "**/" + pat

    parts = pat.split("/")
    out = ["^"]
    if not anchored and parts and parts[0] != "**":
        out.append("(?:[^/]+/)*")

    for index, segment in enumerate(parts):
        last = index == len(parts) - 1
        if segment == "**":
            # `**/` is zero or more directories; a trailing `/**` is everything below.
            out.append(".*" if last else "(?:[^/]+/)*")
            continue
        out.append(_segment_regex(segment))
        if not last:
            out.append("/")
    # A matched directory takes everything below it with it.
    out.append("(?:/.*)?$")
    return re.compile("".join(out))


def _segment_regex(segment):
    buf = []
    for ch in segment:
        if ch == "*":
            buf.append("[^/]*")
        elif ch == "?":
            buf.append("[^/]")
        else:
            buf.append(re.escape(ch))
    return "".join(buf)


def matches_any(relpath, compiled):
    return any(rx.match(relpath) for rx in compiled)


def _git_tracked(repo_root):
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "-z"],
            capture_output=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return [p for p in out.stdout.decode("utf-8", "replace").split("\0") if p]


def _walk(repo_root):
    found = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in WALK_SKIP_DIRS]
        for name in filenames:
            abs_path = Path(dirpath) / name
            found.append(abs_path.relative_to(repo_root).as_posix())
    return sorted(found)


def tracked_files(repo_root):
    """git's tracked files, or every file outside `WALK_SKIP_DIRS` when
    `repo_root` is not a git checkout."""
    files = _git_tracked(repo_root)
    return files if files is not None else _walk(Path(repo_root))


def _head(abs_path):
    """The first bytes of a file, or None when it cannot be read."""
    try:
        with abs_path.open("rb") as handle:
            return handle.read(BINARY_PROBE_BYTES)
    except OSError:
        return None


# A generator announces itself in a comment at the top of the file. Measured
# on ios-apps, where 1992 tracked files (187k lines) carry one: AnalyticsGen,
# SwiftGen (spelled "Automaticaly"), Sourcery, FigmaGen, a bare "// Generated";
# on hh-android, 2438 analytics-gen files say "Этот файл сгенерирован" in the
# class KDoc on line 11, after `@file:Suppress`, the package and the imports.
#
# Only the preamble is read: comment lines, blank lines and package/import
# lines before the first other line of code. A generator's own template in a
# string (`const val HEADER = """/*` ...) comes after code and is not read.
# The mark must open the comment: "Generated by ...", "This file is
# generated", "WARNING: Этот файл сгенерирован" -- while "a wrapper over the
# auto-generated stubs" or "DO NOT EDIT the order of this list" is a
# hand-written comment about something else. The short marks count only in
# the first few lines; a sentence about the file itself anywhere in the
# preamble.
GENERATED_HEAD_LINES = 6
_COMMENT_LINE = re.compile(r"^\s*(?://+|/\*+|\*+|#+|--)\s?(.*)$")
_PREAMBLE_CODE = re.compile(
    r"^\s*(?:package\s|import\s|@file:|@_exported\s|#!|from\s+\S+\s+import\s|"
    r"[\"']use strict[\"'])")
_MARK_PREFIX = r"^(?:[A-Za-z]+:\s*)?"
_GENERATED_MARK = re.compile(
    _MARK_PREFIX + r"(?:"
    r"(?:this\s+file\s+(?:is|was|has\s+been)\s+)?"
    r"(?:automatica(?:l)?ly[\s-]+|auto-?)?generated"
    r"(?:\s+(?:using|by|with|from)\b|\s+file\b|\W*$)"
    r"|code\s+generated\s+by\b"
    r"|autogenerated\b"
    r"|@generated\b"
    r"|DO NOT (?:EDIT|MODIFY)\W*$)",
    re.IGNORECASE)
_FILE_IS_GENERATED = re.compile(
    _MARK_PREFIX + r"(?:this\s+file\s+(?:is|was|has\s+been)\s+"
    r"(?:automatically\s+|auto-?)?generated\b"
    r"|этот\s+файл\s+(?:был\s+)?(?:автоматически\s+)?сгенерирован)",
    re.IGNORECASE)


def is_generated(head):
    """True when the comment preamble of a file names a code generator."""
    text = head.decode("utf-8", "replace") if isinstance(head, bytes) else head
    in_block = False
    for number, line in enumerate(text.splitlines()):
        comment = _COMMENT_LINE.match(line)
        if in_block:
            # Inside `/* … */` a line is comment text with or without a `*`.
            body = (comment.group(1) if comment else line).strip()
            in_block = "*/" not in line
        elif not comment:
            if line.strip() and not _PREAMBLE_CODE.match(line):
                return False
            continue
        else:
            body = comment.group(1).strip()
            in_block = line.lstrip().startswith("/*") and "*/" not in line[line.index("/*") + 2:]
        if _FILE_IS_GENERATED.match(body):
            return True
        if number < GENERATED_HEAD_LINES and _GENERATED_MARK.match(body):
            return True
    return False


def enumerate_files(repo_root, cfg, restrict=None):
    """Split the repository into source files, test files, and skip counters."""
    repo_root = Path(repo_root)
    candidates = _git_tracked(repo_root)
    if candidates is None:
        candidates = _walk(repo_root)
    if restrict is not None:
        wanted = set(restrict)
        candidates = [p for p in candidates if p in wanted]

    exclude = [compile_pattern(p) for p in [TOOL_DIR] + list(cfg["exclude"])]
    tests_pat = [compile_pattern(p) for p in cfg["tests"]]
    max_bytes = cfg["max_file_bytes"]

    source, tests = [], []
    skipped = {"binary": 0, "too_large": 0, "symlink": 0, "not_source": 0,
               "generated": 0}

    for rel in candidates:
        abs_path = repo_root / rel
        if abs_path.is_symlink():
            skipped["symlink"] += 1
            continue
        if not abs_path.is_file():
            continue
        if matches_any(rel, exclude):
            continue
        if os.path.splitext(rel)[1] not in SOURCE_EXT:
            # Tracked, readable, and not code. Counted rather than dropped
            # silently, so "412 files" and "40 files were not measured as
            # source" are both visible in the same summary.
            skipped["not_source"] += 1
            continue
        try:
            size = abs_path.stat().st_size
        except OSError:
            continue
        if size > max_bytes:
            skipped["too_large"] += 1
            continue
        head = _head(abs_path)
        if head is None or b"\0" in head:
            skipped["binary"] += 1
            continue
        if is_generated(head):
            # Nobody edits it by hand: a finding there has no fix but the
            # generator's template. Counted, so the share stays visible.
            skipped["generated"] += 1
            continue
        (tests if matches_any(rel, tests_pat) else source).append(rel)

    return Inventory(sorted(source), sorted(tests), skipped)
