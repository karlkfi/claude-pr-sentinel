#!/usr/bin/env python3
"""Run the unittest suites across several processes: `make test`.

Usage: python3 tests/run_parallel.py [tests-dir]

Exits 0 only if every test discovery found was run and passed. CI runs
`python3 -m unittest discover tests` instead, so the serial run stays checked.

A test whose method carries `runs_alone = True` waits until the others are
done, then runs with nothing beside it.
"""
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


def default_jobs(cpus):
    """Processes to run at once: half the cores, from 2 up to MAX_JOBS. Not the
    load average, which still counts a run that finished a minute ago."""
    return max(2, min(MAX_JOBS, cpus // 2))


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
    """(passed, tests run, output) of one unittest process over `ids`."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (directory, env.get("PYTHONPATH")) if p)
    proc = subprocess.run([sys.executable, "-m", "unittest", *ids],
                          capture_output=True, text=True, env=env)
    ran = re.search(r"^Ran (\d+) tests? in", proc.stderr, re.M)
    return (proc.returncode == 0, int(ran.group(1)) if ran else 0,
            proc.stdout + proc.stderr)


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
    alone = [name for name, by_itself in tests if by_itself]
    shared = [name for name, by_itself in tests if not by_itself]
    # Dealt out in turn, so one suite's slow tests spread over many chunks.
    count = -(-len(shared) // CHUNK)
    chunks = [shared[i::count] for i in range(count)]
    jobs = (int(os.environ.get("TEST_JOBS") or 0)
            or default_jobs(os.cpu_count() or 1))

    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(lambda ids: run(directory, ids), chunks))
    results += [run(directory, [name]) for name in alone]

    failed = [output for passed, _, output in results if not passed]
    for output in failed:
        print(output, file=sys.stderr)
    ran = sum(number for _, number, _ in results)
    ok = not failed and ran == len(tests)
    print("%s: ran %d of %d tests, %d at a time, in %.0fs"
          % ("OK" if ok else "FAILED", ran, len(tests), jobs,
             time.monotonic() - start), file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(os.path.abspath(
        sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(__file__))))
