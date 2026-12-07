"""tree-sitter environment for Kotlin and Swift, and the run of `ts_scan.py`.

The grammars are compiled wheels, so they live in a venv of their own under
`lint.tools_dir()` and `ts_scan.py` runs under that venv's python, never under
the interpreter that runs `measure.py`. The venv is installed only with
`--install-missing`, from `ts_requirements.txt` with
`pip install --require-hashes --only-binary :all:`: every wheel is checked
against the sha256 pinned there, and a platform without a wheel is a reason,
not a compiler run.

Nothing here raises: a missing or broken environment is a tool state with
`available: False` and a reason, a failed scan is `(None, reason)`.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import externals as _externals
from . import lint as _lint

TS_VERSIONS = {"tree-sitter": "0.25.2", "kotlin": "1.1.0", "swift": "0.7.4"}
VERSION_LABEL = "tree-sitter %(tree-sitter)s, kotlin %(kotlin)s, swift %(swift)s" % TS_VERSIONS
DIR_NAME = "tree-sitter-%s-kt%s-sw%s" % (
    TS_VERSIONS["tree-sitter"], TS_VERSIONS["kotlin"], TS_VERSIONS["swift"])
PYTHON_ENV_OVERRIDE = "CODE_HEALTH_TREESITTER_PYTHON"
CHECKSUM = "sha256 (pip --require-hashes)"
MIN_PYTHON = (3, 10)

REQUIREMENTS = Path(__file__).resolve().parent / "ts_requirements.txt"
SCANNER = Path(__file__).resolve().parent / "ts_scan.py"
SCAN_EXTENSIONS = (".kt", ".kts", ".swift")

INSTALL_TIMEOUT = 900
PROBE_TIMEOUT = 120
SCAN_TIMEOUT = 1800

_IMPORT_CHECK = "import tree_sitter, tree_sitter_kotlin, tree_sitter_swift"


def venv_dir():
    return _lint.tools_dir() / DIR_NAME


def venv_python(directory=None):
    return (directory or venv_dir()) / "bin" / "python"


def _state(available, reason, **extra):
    state = _lint._state(available, VERSION_LABEL if available else None, reason,
                         "tree-sitter")
    state.update(extra)
    return state


def _imports_ok(python):
    proc = _externals._run([str(python), "-I", "-c", _IMPORT_CHECK], timeout=PROBE_TIMEOUT)
    return proc is not None and proc.returncode == 0


def _short(proc, limit=200):
    if proc is None:
        return "timeout or not executable"
    return " ".join(((proc.stderr or "") + " " + (proc.stdout or "")).split())[-limit:]


def _install(target):
    """`None` when `target` now holds a working venv, else the reason.
    Built in a temp folder next to `target` and moved into place, so a
    half-finished install is never mistaken for the tool."""
    root = target.parent
    work = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(dir=str(root), prefix=".tree-sitter-part-"))
        stage = work / "venv"
        proc = _externals._run([sys.executable, "-m", "venv", str(stage)],
                               timeout=INSTALL_TIMEOUT)
        if proc is None or proc.returncode != 0:
            return "could not create the tree-sitter venv: %s" % _short(proc)
        proc = _externals._run(
            [str(venv_python(stage)), "-m", "pip", "install", "--require-hashes",
             "--only-binary", ":all:", "--disable-pip-version-check", "--no-input",
             "-r", str(REQUIREMENTS)], timeout=INSTALL_TIMEOUT)
        if proc is None or proc.returncode != 0:
            return "pip could not install %s: %s" % (VERSION_LABEL, _short(proc))
        if not _imports_ok(venv_python(stage)):
            return "the installed tree-sitter packages do not import"
        # `bin/python` is a symlink to the base interpreter and finds its
        # site-packages through `pyvenv.cfg`, so the venv survives the move;
        # the import check below proves it at the final path.
        if target.exists():
            shutil.rmtree(str(target), ignore_errors=True)
        os.replace(str(stage), str(target))
        if not _imports_ok(venv_python(target)):
            shutil.rmtree(str(target), ignore_errors=True)
            return "the tree-sitter venv stopped working after it was moved into place"
        return None
    except Exception as exc:
        return "could not install tree-sitter: %s" % " ".join(str(exc).split())[:160]
    finally:
        if work is not None:
            shutil.rmtree(str(work), ignore_errors=True)


def resolve(install_missing=False):
    """The `tree-sitter` tool state. Never raises."""
    try:
        override = os.environ.get(PYTHON_ENV_OVERRIDE)
        if override:
            if _imports_ok(override):
                return _state(True, None, bin=override, source=PYTHON_ENV_OVERRIDE)
            return _state(False, "%s=%s cannot import tree_sitter, tree_sitter_kotlin and "
                          "tree_sitter_swift" % (PYTHON_ENV_OVERRIDE, override))
        python = venv_python()
        if python.is_file():
            if _imports_ok(python):
                return _state(True, None, bin=str(python))
            if not install_missing:
                return _state(False, "the tree-sitter venv at %s does not import its "
                              "packages; --install-missing rebuilds it" % venv_dir())
        elif not install_missing:
            return _state(False, "tree-sitter (%s) is not installed; --install-missing "
                          "installs it" % VERSION_LABEL)
        if sys.version_info < MIN_PYTHON:
            return _state(False, "tree-sitter needs Python %d.%d or newer, this is %d.%d"
                          % (MIN_PYTHON + sys.version_info[:2]))
        error = _install(venv_dir())
        if error:
            return _state(False, error)
        return _state(True, None, bin=str(venv_python()), installed_by_us=True,
                      checksum=CHECKSUM)
    except Exception as exc:
        return _state(False, "tree-sitter could not be resolved: %s"
                      % " ".join(str(exc).split())[:160])


def scan(repo_root, relpaths, state):
    """`(rows_by_file, None)` or `(None, reason)`.

    One `ts_scan.py` process reads every `.kt`, `.kts` and `.swift` path.
    A row with an `error` key (an unreadable file) is kept as it is; the
    caller sees `row["error"]` and treats that file as not scanned.
    `externals._run` has no stdin, so the process is started here.
    """
    paths = [p for p in relpaths if p.endswith(SCAN_EXTENSIONS)]
    if not state or not state.get("available"):
        return None, (state or {}).get("reason") or "tree-sitter is not available"
    if not paths:
        return {}, None
    try:
        proc = subprocess.run(
            [state["bin"], "-I", str(SCANNER), str(repo_root)], input="\n".join(paths) + "\n",
            capture_output=True, text=True, timeout=SCAN_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None, "ts_scan.py did not finish (timeout or not executable)"
    if proc.returncode != 0:
        return None, "ts_scan.py failed (exit %d): %s" % (proc.returncode, _short(proc))
    rows = {}
    for number, line in enumerate((proc.stdout or "").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            rows[row["file"]] = row
        except (ValueError, KeyError, TypeError) as exc:
            return None, "ts_scan.py output line %d is not a scan row: %s" % (
                number, " ".join(str(exc).split())[:100])
    return rows, None
