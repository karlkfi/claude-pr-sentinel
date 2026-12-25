#!/usr/bin/env python3
"""Tests for tests/run_parallel.py, over throwaway suites.

Run with: python3 -m unittest discover tests
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "run_parallel.py"
sys.path.insert(0, str(RUNNER.parent))
import run_parallel  # noqa: E402


class RunParallel(unittest.TestCase):
    def run_suite(self, body, jobs="3"):
        """(exit code, stderr) of the runner over one suite holding `body`."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "test_sample.py").write_text(
                "import os, time, unittest\n"
                "LOG = %r\n" % os.path.join(tmp, "log")
                + textwrap.dedent(body), encoding="utf-8")
            env = dict(os.environ, TEST_JOBS=jobs)
            proc = subprocess.run([sys.executable, str(RUNNER), tmp], env=env,
                                  capture_output=True, text=True, timeout=60)
        return proc.returncode, proc.stderr

    def test_a_passing_suite_runs_every_test(self):
        rc, err = self.run_suite("""
            class T(unittest.TestCase):
                pass
            for n in range(20):
                setattr(T, "test_%d" % n, lambda self: None)
            """)
        self.assertEqual(rc, 0, err)
        self.assertIn("OK: ran 20 of 20 tests, skips: 0, 3 at a time", err)

    def test_one_failure_among_many_fails_and_is_shown(self):
        rc, err = self.run_suite("""
            class T(unittest.TestCase):
                def test_bad(self):
                    self.fail("the reason")
            for n in range(20):
                setattr(T, "test_%d" % n, lambda self: None)
            """)
        self.assertEqual(rc, 1)
        self.assertIn("the reason", err)
        self.assertIn("FAILED: ran 21 of 21", err)

    def test_a_suite_that_does_not_import_fails(self):
        rc, err = self.run_suite("import no_such_module\n")
        self.assertEqual(rc, 1)
        self.assertIn("no_such_module", err)

    def test_a_process_that_exits_0_early_fails(self):
        # Its status says it passed, so only the count shows tests are missing.
        rc, err = self.run_suite("""
            class T(unittest.TestCase):
                def test_a(self):
                    os._exit(0)
                def test_b(self):
                    pass
            """)
        self.assertEqual(rc, 1)
        self.assertIn("this process ran 0 of its 2 tests", err)
        self.assertIn("test_sample.T.test_a", err)

    def test_a_class_that_skips_itself_passes_and_is_shown(self):
        # unittest counts none of its tests as run.
        rc, err = self.run_suite("""
            class T(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("needs a newer bash")
                def test_a(self):
                    pass
                def test_b(self):
                    pass
            """)
        self.assertEqual(rc, 0, err)
        self.assertIn("needs a newer bash", err)
        self.assertIn("OK: ran 0 of 2 tests, skips: 1", err)

    def test_a_skip_after_output_is_shown(self):
        # The output takes the rest of the test's own line, so the skip is on
        # the next one, as it is for a skipped class on Python 3.10.
        rc, err = self.run_suite("""
            class T(unittest.TestCase):
                def test_a(self):
                    os.write(2, b"noise\\n")
                    self.skipTest("no reason to run")
            """)
        self.assertEqual(rc, 0, err)
        self.assertIn("skipped 'no reason to run'", err)
        self.assertIn("skips: 1", err)

    def test_two_tests_with_one_name_fail(self):
        rc, err = self.run_suite("""
            class T(unittest.TestCase):
                def test_a(self):
                    self.fail("never looked up")
            First = T
            class T(unittest.TestCase):
                def test_a(self):
                    pass
            """)
        self.assertEqual(rc, 1)
        self.assertIn("two tests share a name: test_sample.T.test_a", err)

    def test_an_empty_directory_fails(self):
        rc, err = self.run_suite("")
        self.assertEqual(rc, 1)
        self.assertIn("no tests found", err)

    def test_a_marked_test_runs_after_the_others_finish(self):
        # `test_a` sorts first, so only the mark can put it last.
        rc, err = self.run_suite("""
            class T(unittest.TestCase):
                def test_a(self):
                    with open(LOG) as log:
                        self.assertEqual(len(log.read()), 8)
                test_a.runs_alone = True
            def slow(self):
                time.sleep(0.2)
                with open(LOG, "a") as log:
                    log.write(".")
            for n in range(8):
                setattr(T, "test_b%d" % n, slow)
            """)
        self.assertEqual(rc, 0, err)

    def test_the_default_leaves_half_the_cores_free(self):
        for cpus, want in ((64, 8), (18, 8), (8, 4), (1, 2)):
            with self.subTest(cpus=cpus):
                self.assertEqual(run_parallel.default_jobs(cpus), want)


if __name__ == "__main__":
    unittest.main()
