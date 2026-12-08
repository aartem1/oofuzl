#!/usr/bin/env python3
"""Size the Sonar scan's memory before it runs, and explain an out-of-memory
failure after it.

The SonarScanner engine is a JVM; JS/TS analysis adds a Node process. On a
large repository the JVM default dies hours into nothing: hh-android (Kotlin,
1.43M lines, 34 811 indexed files) ran out of heap in the Kotlin sensor with
`-Xmx8g` and passed with `-Xmx16g`. Giving more is not free either: the
scanner, Node and the Docker VM that hosts SonarQube share one machine, and a
sum above it gets a process killed (references/sonar.md, triage table).

Plan mode (default): reads `summary.by_language` of measure.json, sizes the
heap and Node limit, checks the sum against the memory the scanner can use,
and prints `env` and `properties` to pass to the scanner. Exit 1 when the
automatic size does not fit: the scan would die midway, so it is not started.
A manual value (`--heap-gb`, `--node-gb`, `-Xmx` in SONAR_SCANNER_JAVA_OPTS)
always wins; above the budget it only adds a note.

`--explain-log LOG`: reads a failed scanner log and names the setting that ran
out and the next value to try, or says that value no longer fits.
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys

GB = 1 << 30
HEAP_FLOOR_GB = 4
# Above ~31 GB the JVM loses compressed object pointers: more heap holds less.
HEAP_CAP_GB = 30
HEAP_BASE_GB = 2
# GB per million lines. Kotlin and Java: hh-android (1.43M) needs more than
# 8 and passes with 16; 9.5 gives it exactly 16. Other languages the JVM
# analyses are far lighter.
HEAP_PER_MLOC_JVM = 9.5
HEAP_PER_MLOC_OTHER = 2.0
JVM_LANGS = ("kotlin", "java")
NODE_LANGS = ("javascript", "typescript")
# Node's own default old-space limit on a 64-bit machine is about 4 GB; the
# plugin never sets it lower.
NODE_FLOOR_GB = 4
NODE_CAP_GB = 16
NODE_BASE_GB = 1
NODE_PER_MLOC = 8.0
JVM_OVERHEAD_GB = 1     # metaspace, threads, code cache: outside -Xmx
SERVER_GB = 4           # SonarQube (web, CE, Elasticsearch) and PostgreSQL
RESERVE_FLOOR_GB = 4    # the OS and the person's own apps
RESERVE_SHARE = 0.15
GROWTH = 1.5            # next value after an out-of-memory failure

XMX = re.compile(r"-Xmx(\d+)([gGmMkK]?)")
# hh-android died at this heap: a larger automatic need is measured, not guessed.
STOP_ABOVE_GB = 8
NODE_OOM = ("running out of memory", "JavaScript heap out of memory", "Reached heap limit")
NODE_LIMIT = re.compile(r"heap size limit (\d+) ?MB")


class RealEnv:
    def __init__(self):
        self.platform = sys.platform
        self.env = dict(os.environ)

    def host_memory(self):
        try:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (ValueError, OSError, AttributeError):
            pass
        code, out, _ = self.run(["sysctl", "-n", "hw.memsize"])
        return int(out.strip()) if code == 0 and out.strip().isdigit() else None

    def run(self, argv, timeout=30):
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, "", str(exc)
        return p.returncode, p.stdout, p.stderr


def _gb(value):
    return round(value / GB, 1)


def _loc(langs, names):
    return sum((langs.get(n) or {}).get("loc", 0) for n in names) / 1e6


def auto_heap_gb(langs):
    other = sum(v.get("loc", 0) for k, v in langs.items() if k not in JVM_LANGS) / 1e6
    need = HEAP_BASE_GB + HEAP_PER_MLOC_JVM * _loc(langs, JVM_LANGS) + HEAP_PER_MLOC_OTHER * other
    return max(HEAP_FLOOR_GB, min(HEAP_CAP_GB, math.ceil(need)))


def auto_node_gb(langs):
    """(limit to set, memory Node is expected to use) or (None, 0) without JS/TS."""
    mloc = _loc(langs, NODE_LANGS)
    if mloc == 0:
        return None, 0
    use = min(NODE_CAP_GB, math.ceil(NODE_BASE_GB + NODE_PER_MLOC * mloc))
    return max(NODE_FLOOR_GB, use), use


def _docker_vm_bytes(env):
    code, out, _ = env.run(["docker", "info", "--format", "{{.MemTotal}}"])
    return int(out.strip()) if code == 0 and out.strip().isdigit() else None


def budget(env, scanner):
    """Memory the scanner (JVM + Node) may take, with how it was counted."""
    host = env.host_memory()
    vm = _docker_vm_bytes(env)
    in_vm = env.platform in ("darwin", "win32", "cygwin")
    if scanner == "docker":
        total = vm if vm else host
        return total - SERVER_GB * GB, {"docker_vm_gb": _gb(total) if total else None,
                                        "server_gb": SERVER_GB}
    reserve = max(RESERVE_FLOOR_GB * GB, RESERVE_SHARE * host)
    # On macOS and Windows the Docker daemon is a VM that can take its whole
    # allocation from the host; on Linux the containers share the host.
    docker = vm if (in_vm and vm) else SERVER_GB * GB
    return host - docker - reserve, {"host_gb": _gb(host), "docker_vm_gb": _gb(vm) if vm else None,
                                     "docker_counted_gb": _gb(docker), "reserve_gb": _gb(reserve)}


def _java_opts(environ, flag, auto):
    """(heap GB, its source, SONAR_SCANNER_JAVA_OPTS). The user's other
    options (truststore, proxy, GC) stay; only -Xmx is set or replaced."""
    opts = environ.get("SONAR_SCANNER_JAVA_OPTS", "").strip()
    found = XMX.findall(opts)
    if flag:
        opts = XMX.sub("", opts).split()
        return flag, "override", " ".join(opts + ["-Xmx%dg" % flag])
    if found:
        size, unit = found[-1]
        return _to_gb(size, unit), "override", opts
    return auto, "auto", " ".join(opts.split() + ["-Xmx%dg" % auto])


def _to_gb(size, unit):
    shift = {"g": 0, "m": 10, "k": 20, "": 30}[unit.lower()]
    return max(1, math.ceil(int(size) / (1 << shift)))


def plan(env, langs, *, scanner="native", heap_gb=None, node_gb=None):
    available, counted = budget(env, scanner)
    avail_gb = available / GB
    notes = []
    auto_heap = auto_heap_gb(langs)
    heap, heap_source, java_opts = _java_opts(env.env, heap_gb, auto_heap)
    if heap_source == "auto" and auto_heap <= STOP_ABOVE_GB and heap + JVM_OVERHEAD_GB > avail_gb:
        # Up to 8 GB the size is a margin, not a measured need: fit the heap
        # into what is left instead of stopping (the JVM default ran here before).
        heap = max(2, int(avail_gb - JVM_OVERHEAD_GB))
        java_opts = XMX.sub("-Xmx%dg" % heap, java_opts)
        notes.append("Памяти мало: куча сканера уменьшена до %d ГБ под доступные %.1f ГБ." % (
            heap, avail_gb))
    node_limit, node_use = auto_node_gb(langs)
    node_source = "auto"
    if node_gb:
        node_limit, node_use, node_source = node_gb, node_gb, "override"
    need = heap + JVM_OVERHEAD_GB + node_use
    doc = {"heap_gb": heap, "heap_source": heap_source, "node_gb": node_limit,
           "node_source": node_source if node_limit else None,
           "need_gb": need, "budget_gb": _gb(available), "fits": need <= avail_gb,
           "env": {"SONAR_SCANNER_JAVA_OPTS": java_opts},
           "properties": ({"sonar.javascript.node.maxspace": str(node_limit * 1024)}
                          if node_limit else {}),
           "counted": counted, "notes": notes}
    # The scan is stopped only for an automatic heap that cannot fit by
    # itself: that is the measured failure (hh-android died at 8 GB). Node
    # limits are estimates and a manual value is the user's call: notes.
    doc["stop"] = (heap_source == "auto" and heap > STOP_ABOVE_GB
                   and heap + JVM_OVERHEAD_GB > avail_gb)
    return doc


def _why(doc):
    c = doc["counted"]
    if "host_gb" in c:
        return "ОЗУ %s ГБ − Docker %s ГБ − запас %s ГБ" % (c["host_gb"], c["docker_counted_gb"],
                                                       c["reserve_gb"])
    return "VM Docker %s ГБ − сервер SonarQube %d ГБ" % (c["docker_vm_gb"], c["server_gb"])


def _fix(doc):
    c = doc["counted"]
    if "host_gb" in c and c["docker_vm_gb"] is not None and c["docker_counted_gb"] == c["docker_vm_gb"]:
        free = ("уменьшите память VM Docker (Docker Desktop → Settings → Resources; colima — "
                "`colima start --memory N`) или закройте тяжёлые приложения и повторите")
    elif "host_gb" in c:
        free = "закройте тяжёлые приложения или запустите аудит на машине с большим объёмом памяти"
    else:
        free = "увеличьте память VM Docker или запустите сканер на хосте (без --scanner docker)"
    return free + ("; либо задайте память явно: sonar_memory.py --heap-gb N "
                   "(тогда скан может упасть по памяти)")


def _log_heap(text):
    lines = re.findall(r"SONAR_SCANNER_JAVA_OPTS=.*", text)
    found = XMX.findall(lines[-1]) if lines else []
    return _to_gb(*found[-1]) if found else None


def explain_log(doc, text):
    """Which memory ran out and what to set next."""
    if "OutOfMemoryError: Metaspace" in text:
        return {"cause": "metaspace", "message": "Сканеру не хватило Metaspace, а не кучи: уберите "
                "или увеличьте -XX:MaxMetaspaceSize в SONAR_SCANNER_JAVA_OPTS."}
    if "unable to create native thread" in text:
        return {"cause": "native", "message": "JVM не смогла создать поток: машине не хватило "
                "памяти или лимита потоков, куча тут ни при чём. Освободите память и повторите."}
    if "OutOfMemoryError" in text:
        current = _log_heap(text)
        res = {"cause": "jvm_heap", "current_gb": current}
        if current is None:
            # The scanner logs SONAR_SCANNER_JAVA_OPTS only when it is set:
            # this scan ran on the JVM default, not on the planned heap.
            nxt = doc["heap_gb"]
            what = "Сканеру не хватило кучи JVM: скан шёл с кучей по умолчанию."
        else:
            nxt = min(HEAP_CAP_GB, math.ceil(current * GROWTH))
            what = "Сканеру не хватило кучи JVM (-Xmx%dg)." % current
        if current is not None and nxt <= current:
            res.update(next=None, fits=False, message="%s Это потолок плагина (%d ГБ): больше куча "
                       "не поможет. Сузьте область анализа (sonar.exclusions для сгенерированного и "
                       "чужого кода) или разбейте проект на части." % (what, HEAP_CAP_GB))
            return res
        need = nxt + JVM_OVERHEAD_GB + (doc["need_gb"] - doc["heap_gb"] - JVM_OVERHEAD_GB)
        res["next"] = {"SONAR_SCANNER_JAVA_OPTS": "-Xmx%dg" % nxt}
        setting = "SONAR_SCANNER_JAVA_OPTS=-Xmx%dg (или sonar_memory.py --heap-gb %d)" % (nxt, nxt)
    elif any(s in text for s in NODE_OOM):
        m = NODE_LIMIT.search(text)
        current = round(int(m.group(1)) / 1024) if m else (doc["node_gb"] or NODE_FLOOR_GB)
        nxt = min(NODE_CAP_GB, math.ceil(current * GROWTH))
        what = "Анализу JS/TS не хватило памяти Node (%d ГБ)." % current
        res = {"cause": "node_heap", "current_gb": current}
        if nxt <= current:
            res.update(next=None, fits=False, message="%s Это потолок плагина (%d ГБ): сузьте "
                       "область анализа JS/TS (sonar.exclusions для сборок и сгенерированного кода)."
                       % (what, NODE_CAP_GB))
            return res
        need = doc["heap_gb"] + JVM_OVERHEAD_GB + nxt
        res["next"] = {"sonar.javascript.node.maxspace": str(nxt * 1024)}
        setting = "-Dsonar.javascript.node.maxspace=%d (или sonar_memory.py --node-gb %d)" % (
            nxt * 1024, nxt)
    else:
        return {"cause": None, "message": "В логе нет OutOfMemoryError. Если процесс убила система "
                "(код 137, «Killed»), памяти не хватило всей машине: уменьшите кучу или освободите "
                "память, а не увеличивайте её."}
    fits = need <= doc["budget_gb"]
    res.update(need_gb=need, budget_gb=doc["budget_gb"], fits=fits)
    if fits:
        res["message"] = "%s Следующая попытка: %s." % (what, setting)
    else:
        res["message"] = ("%s Следующее значение не помещается: нужно %d ГБ, доступно %s ГБ (%s). "
                          "Исправить: %s." % (what, need, doc["budget_gb"], _why(doc), _fix(doc)))
    return res


def main_with(env, argv):
    parser = argparse.ArgumentParser(prog="sonar_memory.py")
    parser.add_argument("--measure", required=True, help="measure.json of this audit")
    parser.add_argument("--scanner", choices=("native", "docker"), default="native",
                        help="where the scanner runs: on the host (default) or in Docker")
    parser.add_argument("--heap-gb", type=int, help="scanner JVM heap, overrides the automatic size")
    parser.add_argument("--node-gb", type=int, help="Node heap for JS/TS, overrides the automatic size")
    parser.add_argument("--explain-log", help="a failed scanner log: what ran out, what to set next")
    args = parser.parse_args(argv)
    with open(args.measure) as fh:
        langs = (json.load(fh).get("summary") or {}).get("by_language") or {}
    doc = plan(env, langs, scanner=args.scanner, heap_gb=args.heap_gb, node_gb=args.node_gb)
    if args.explain_log:
        with open(args.explain_log, errors="replace") as fh:
            res = explain_log(doc, fh.read())
        return 0, json.dumps(res, ensure_ascii=False, indent=2), res["message"] + "\n"
    reason = ("Памяти не хватит: скану нужно около %d ГБ (куча сканера %d + %d сверх кучи + Node %d), "
              "а доступно %s ГБ (%s)." % (doc["need_gb"], doc["heap_gb"], JVM_OVERHEAD_GB,
                                           doc["need_gb"] - doc["heap_gb"] - JVM_OVERHEAD_GB,
                                           doc["budget_gb"], _why(doc)))
    if doc["stop"]:
        doc.update(status="failed", reason=reason, fix=_fix(doc))
        err = "Скан Sonar не запущен: %s\nИсправить: %s\n" % (reason, doc["fix"])
        return 1, json.dumps(doc, ensure_ascii=False, indent=2), err
    if not doc["fits"]:
        doc["notes"].append(reason + " Скан идёт: куча задана явно или не хватает только оценки "
                            "для Node, но может упасть по памяти.")
    doc["status"] = "ready"
    return 0, json.dumps(doc, ensure_ascii=False, indent=2), "".join(n + "\n" for n in doc["notes"])


def main(argv=None):
    code, out, err = main_with(RealEnv(), sys.argv[1:] if argv is None else argv)
    print(out)
    if err:
        sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(main())
