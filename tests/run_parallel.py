#!/usr/bin/env python3
"""Run the unittest suites across several processes: `make test`.

Usage: python3 tests/run_parallel.py [tests-dir]

Exits 0 only if every test discovery found passed or was skipped, and prints
each skip. CI runs `python3 -m unittest discover tests` instead, so the serial
run stays checked.

A test whose method carries `runs_alone = True` waits until the others are
done, then runs with nothing beside it.

On a busy machine it raises `PR_SENTINEL_PROBE_TIMEOUT_SCALE` unless that is
already set. The watcher and overlap suites multiply their time limits by it;
the other suites' limits are fixed.
"""
import math
import os
import re
import subprocess
import sys
import time
import unittest
# Imported before discovery: the suites put `scripts/` on sys.path, where
# `queue.py` hides the standard `queue` module this one needs.
from concurrent.futures import ThreadPoolExecutor

CHUNK = 6
MAX_JOBS = 8
SCALE = "PR_SENTINEL_PROBE_TIMEOUT_SCALE"
MAX_SCALE = 5


def default_jobs(cpus):
    """Processes to run at once: half the cores, from 2 up to MAX_JOBS. Not the
    load average, which still counts a run that finished a minute ago."""
    return max(2, min(MAX_JOBS, cpus // 2))


def load_scale(load, cpus):
    """Time limit multiplier: 1 up to half the cores busy, then in step with
    the load. A load left over from a finished run can raise it needlessly."""
    return max(1, min(MAX_SCALE, math.ceil(2 * load / cpus)))


def discover(directory):
    """(test id, runs alone) for every test under `directory`."""
    found, pending = [], [unittest.defaultTestLoader.discover(directory)]
    while pending:
        item = pending.pop()
        if isinstance(item, unittest.TestSuite):
            pending.extend(item)
        else:
            method = getattr(item, item._testMethodName, None)
            found.append((item.id(), getattr(method, "runs_alone", False)))
    return sorted(found)


def run(directory, ids):
    """(passed, tests run, skips, output) of one unittest process over `ids`."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (directory, env.get("PYTHONPATH")) if p)
    proc = subprocess.run([sys.executable, "-m", "unittest", "-v", *ids],
                          capture_output=True, text=True, env=env)
    output = proc.stdout + proc.stderr
    # The last match: a test can print a line like it, but not after the end.
    ran = int((re.findall(r"^Ran (\d+) tests? in", proc.stderr, re.M)
               or [0])[-1])
    # Usually `<test> ... skipped '<reason>'`. The name is missing when Python
    # 3.10 skips a whole class, or when the test wrote a line to stderr first.
    skips = re.findall(r"^(?:.* )?skipped ['\"].*$", proc.stderr, re.M)
    passed = proc.returncode == 0
    # A class that skips itself in setUpClass has none of its tests counted.
    if passed and ran != len(ids) and not (
            ran < len(ids)
            and re.search(r"^OK \(.*\bskipped=\d+", proc.stderr, re.M)):
        passed = False
        output += "\nthis process ran %d of its %d tests:\n  %s\n" % (
            ran, len(ids), "\n  ".join(ids))
    return passed, ran, skips, output


def main(directory):
    start = time.monotonic()
    tests = discover(directory)
    # A suite that does not import. Only this process has the reason: in a
    # fresh one its placeholder test fails with an unrelated error.
    if unittest.defaultTestLoader.errors:
        print("\n".join(unittest.defaultTestLoader.errors), file=sys.stderr)
        return 1
    if not tests:
        print("no tests found in %s" % directory, file=sys.stderr)
        return 1
    names = [name for name, _ in tests]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        # Only one of them can be looked up by name, so the other would not run.
        print("two tests share a name: %s" % ", ".join(twice), file=sys.stderr)
        return 1
    alone = [name for name, by_itself in tests if by_itself]
    shared = [name for name, by_itself in tests if not by_itself]
    # Dealt out in turn, so one suite's slow tests spread over many chunks.
    count = -(-len(shared) // CHUNK)
    chunks = [shared[i::count] for i in range(count)]
    jobs = (int(os.environ.get("TEST_JOBS") or 0)
            or default_jobs(os.cpu_count() or 1))
    if not os.environ.get(SCALE):
        load = os.getloadavg()[0]
        scale = load_scale(load, os.cpu_count() or 1)
        if scale > 1:
            os.environ[SCALE] = str(scale)
            print("load average %.0f: watcher and overlap time limits are "
                  "%d times longer" % (load, scale), file=sys.stderr)

    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(lambda ids: run(directory, ids), chunks))
    results += [run(directory, [name]) for name in alone]

    skips = [line for _, _, lines, _ in results for line in lines]
    failed = [output for passed, _, _, output in results if not passed]
    for text in skips + failed:
        print(text, file=sys.stderr)
    print("%s: ran %d of %d tests, skips: %d, %d at a time, in %.0fs"
          % ("FAILED" if failed else "OK", sum(ran for _, ran, _, _ in results),
             len(tests), len(skips), jobs, time.monotonic() - start),
          file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(os.path.abspath(
        sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(__file__))))
