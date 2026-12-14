"""PRIVACY.md's "no network access" and "writes nothing to disk" claims.

Each component runs in a child Python whose socket connects, process spawns and
file writes are recorded, and the record is compared against what PRIVACY.md
says that component does. Only the inputs driven here are covered; a code path
none of them reaches is not.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
ENTRY = SCRIPTS / "pr-sentinel.py"
WATCHER = str((SCRIPTS / "pr-sentinel-watch.sh").resolve())

# Installed in the child before the component runs. Every socket connect, DNS
# lookup and outbound send is refused, a `gh` spawn is refused (the overlap
# check fails silent on that), and each attempt is appended to the log.
PROBE = r'''
import builtins, io, json, os, runpy, socket, subprocess, sys

_log = os.environ.pop("PRIVACY_PROBE_LOG")
_open = io.open

def record(kind, detail):
    with _open(_log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps([kind, detail]) + "\n")

def refuse_net(name):
    def refused(*args, **kwargs):
        record("network", name)
        raise OSError("network refused by the privacy probe")
    return refused

socket.socket.connect = refuse_net("connect")
socket.socket.connect_ex = refuse_net("connect_ex")
socket.socket.sendto = refuse_net("sendto")
socket.create_connection = refuse_net("create_connection")
socket.getaddrinfo = refuse_net("getaddrinfo")

_popen_init = subprocess.Popen.__init__

def popen(self, args, *a, **k):
    argv = [args] if isinstance(args, (str, bytes)) else list(args)
    argv = [str(x) for x in argv]
    record("exec", argv)
    if os.path.basename(argv[0]) == "gh":
        raise OSError("gh refused by the privacy probe")
    return _popen_init(self, args, *a, **k)

subprocess.Popen.__init__ = popen

# subprocess itself may start a child through posix_spawn, after Popen has
# already recorded it, so that one is left alone.
for name in ("system", "execv", "execve", "execvp", "execvpe", "spawnv",
             "spawnve"):
    if hasattr(os, name):
        def refused(*args, _name=name, **kwargs):
            record("exec", [_name] + [str(x) for x in args[:2]])
            raise OSError("process refused by the privacy probe")
        setattr(os, name, refused)

def opener(file, mode="r", *a, **k):
    if any(c in mode for c in "wax+"):
        record("write", str(file))
    elif isinstance(file, (str, os.PathLike)):
        record("read", str(file))
    return _open(file, mode, *a, **k)

builtins.open = io.open = opener

# Python 3.10's pathlib holds its own reference to io.open.
import pathlib
if hasattr(pathlib, "_NormalAccessor"):
    pathlib._NormalAccessor.open = staticmethod(opener)

_os_open = os.open
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

def os_open(path, flags, *a, **k):
    if str(path) != os.devnull:
        record("write" if flags & _WRITE else "read", str(path))
    return _os_open(path, flags, *a, **k)

os.open = os_open

for name in ("mkdir", "makedirs", "rename", "replace", "remove", "unlink",
             "rmdir", "symlink", "link", "chmod", "utime"):
    original = getattr(os, name)
    def wrapped(*args, _orig=original, _name=name, **kwargs):
        record("write", _name + " " + str(args[0]))
        return _orig(*args, **kwargs)
    setattr(os, name, wrapped)

script = sys.argv[1]
sys.argv = sys.argv[1:]
runpy.run_path(script, run_name="__main__")
'''

# What PostToolUse may run, per PRIVACY.md: reads of the local repo's refs and
# remote configuration. Matched on the leading arguments, since `git config`
# and `git remote` also write and contact remotes.
LOCAL_GIT = (("rev-parse",), ("symbolic-ref",), ("config", "--get"),
             ("config", "--get-all"), ("remote", "get-url"))


def probe(script, args=(), stdin="", env=None, cwd=None):
    """Run `script` under the probe; return (events, completed process)."""
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "events.jsonl"
        log.touch()
        run_env = dict(os.environ)
        run_env["PRIVACY_PROBE_LOG"] = str(log)
        run_env["CLAUDE_PLUGIN_ROOT"] = str(REPO)
        run_env.pop("PR_SENTINEL_OVERRIDE", None)
        if env:
            run_env.update(env)
        proc = subprocess.run(
            [sys.executable, "-c", PROBE, str(script), *args],
            input=stdin, capture_output=True, text=True, env=run_env,
            cwd=cwd, timeout=60, check=False)
        events = [json.loads(line) for line in log.read_text().splitlines()]
    return events, proc


def kinds(events, kind):
    return [detail for k, detail in events if k == kind]


def transcript(tmp, records):
    path = Path(tmp) / "session.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(path)


def bash_use(command, tool_id):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tool_id, "name": "Bash",
         "input": {"command": command}}]}}


def bash_result(text, tool_id):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_id, "content": text}]}}


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def make_repo(path):
    git(path, "init", "-q", "-b", "main")
    git(path, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "--allow-empty", "-m", "init")
    git(path, "remote", "add", "origin", "git@github.com:owner/repo.git")
    git(path, "update-ref", "refs/remotes/origin/main", "main")


class TheProbeFires(unittest.TestCase):
    """The instrument, before it is trusted to report an absence."""

    def test_it_records_a_connect_a_spawn_and_a_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "probe_target.py"
            out = Path(tmp) / "written.txt"
            target.write_text(
                "import socket, subprocess\n"
                "try:\n"
                "    socket.create_connection(('127.0.0.1', 9), timeout=1)\n"
                "except OSError:\n"
                "    pass\n"
                "try:\n"
                "    subprocess.run(['gh', '--version'])\n"
                "except OSError:\n"
                "    pass\n"
                f"open({str(out)!r}, 'w').write('x')\n"
                f"open({str(out)!r}).read()\n")
            events, proc = probe(target)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(kinds(events, "network"), ["create_connection"])
        self.assertEqual(kinds(events, "exec"), [["gh", "--version"]])
        self.assertEqual(kinds(events, "write"), [str(out)])
        self.assertIn(str(out), kinds(events, "read"))


class Hooks(unittest.TestCase):
    """The entry point, and the three handlers it dispatches to."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def assert_local(self, events, proc, git_reads=False):
        """No connection and no write. No process either, unless `git_reads`,
        which allows the PostToolUse handler's local git reads and nothing
        else."""
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(kinds(events, "network"), [])
        self.assertEqual(kinds(events, "write"), [])
        if not git_reads:
            self.assertEqual(kinds(events, "exec"), [])
        for argv in kinds(events, "exec"):
            self.assertEqual(os.path.basename(argv[0]), "git", argv)
            self.assertTrue(
                any(tuple(argv[1:1 + len(p)]) == p for p in LOCAL_GIT), argv)

    def test_post_tool_use_on_a_push_and_a_create(self):
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        make_repo(repo)
        path = transcript(self.tmp.name, [])
        cases = [
            ("git push origin main",
             "To github.com:owner/repo.git\n   abc..def  main -> main\n"),
            ("git push",
             "To github.com:owner/repo.git\n   abc..def  main -> main\n"),
            ("gh pr create --fill",
             "https://github.com/owner/repo/pull/7\n"),
        ]
        execs = []
        for command, response in cases:
            payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                       "tool_input": {"command": command},
                       "tool_response": response, "cwd": str(repo),
                       "transcript_path": path}
            events, proc = probe(ENTRY, stdin=json.dumps(payload),
                                 cwd=str(repo))
            self.assert_local(events, proc, git_reads=True)
            self.assertTrue(proc.stdout.strip(), command)
            self.assertNotIn("git@github.com", proc.stdout)
            execs += kinds(events, "exec")
        self.assertTrue(execs, "no push case reached git")

    def test_stop_on_an_unwatched_pr(self):
        path = transcript(self.tmp.name, [
            bash_use("gh pr create --fill", "toolu_c"),
            bash_result("https://github.com/owner/repo/pull/42\n", "toolu_c")])
        payload = {"hook_event_name": "Stop", "transcript_path": path,
                   "stop_hook_active": False}
        events, proc = probe(ENTRY, stdin=json.dumps(payload))
        self.assert_local(events, proc)
        self.assertIn('"block"', proc.stdout)

    def pre_tool_use(self, command, transcript=None, background=False,
                     cwd=None, env=None):
        tool_input = {"command": command}
        if background:
            tool_input["run_in_background"] = True
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": tool_input, "cwd": cwd or self.tmp.name}
        if transcript:
            payload["transcript_path"] = transcript
        return probe(ENTRY, stdin=json.dumps(payload), cwd=cwd, env=env)

    def decision(self, proc):
        return json.loads(proc.stdout)["hookSpecificOutput"][
            "permissionDecision"]

    def test_pre_tool_use_poll_deny(self):
        events, proc = self.pre_tool_use("gh pr checks 7 --watch")
        self.assert_local(events, proc)
        self.assertEqual(self.decision(proc), "deny")

    def test_pre_tool_use_auto_allow_and_duplicate_deny(self):
        launch = f'bash "{WATCHER}" 7'
        events, proc = self.pre_tool_use(launch, background=True)
        self.assert_local(events, proc)
        self.assertEqual(self.decision(proc), "allow")
        live = transcript(self.tmp.name, [
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_w", "name": "Bash",
                 "input": {"command": launch, "run_in_background": True}}]}},
            {"type": "user", "toolUseResult": {"backgroundTaskId": "bk1"},
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "toolu_w",
                  "content": "Command running in background with ID: bk1."}]}}])
        events, proc = self.pre_tool_use(launch, transcript=live,
                                         background=True)
        self.assert_local(events, proc)
        self.assertEqual(self.decision(proc), "deny")

    def test_unknown_event_is_silent(self):
        payload = {"hook_event_name": "SessionStart"}
        events, proc = probe(ENTRY, stdin=json.dumps(payload))
        self.assert_local(events, proc)
        self.assertEqual(proc.stdout, "")

    def test_pre_tool_use_create_is_the_one_that_calls_gh(self):
        """The overlap check is the disclosed network path, and the probe sees
        it. With `gh` refused the check fails silent rather than denying."""
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        make_repo(repo)
        for line in ("x = 0\n", "x = 1\n"):
            (repo / "app.py").write_text(line)
            git(repo, "add", "app.py")
            git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-q", "-m", line)
            if line == "x = 0\n":
                git(repo, "update-ref", "refs/remotes/origin/main", "main")
                git(repo, "switch", "-q", "-c", "feature")
        body = repo / "notes.md"
        body.write_text("Replaces #7\n")
        command = "gh pr create --title t --body-file notes.md"
        events, proc = self.pre_tool_use(command, cwd=str(repo))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn('"deny"', proc.stdout)
        self.assertEqual(kinds(events, "network"), [])
        self.assertEqual(kinds(events, "write"), [])
        self.assertNotIn(str(body), kinds(events, "read"))
        self.assertNotIn("notes.md", " ".join(kinds(events, "read")))
        self.assertNotIn("notes.md", " ".join(
            arg for argv in kinds(events, "exec") for arg in argv[1:]
            if arg != command))
        programs = [os.path.basename(a[0]) for a in kinds(events, "exec")]
        self.assertIn("gh", programs)
        events, proc = self.pre_tool_use(
            command, cwd=str(repo),
            env={"PR_SENTINEL_OVERLAP_ENABLED": "false"})
        self.assertNotIn("gh", [os.path.basename(a[0])
                                for a in kinds(events, "exec")])


class ManualTools(unittest.TestCase):

    def test_activity_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "project"
            proj.mkdir()
            transcript(proj, [
                bash_use("PR_SENTINEL_OVERRIDE=why gh pr create --fill", "t1"),
                bash_use("gh pr checks 7 --watch", "t2"),
                bash_result("https://github.com/owner/repo/pull/7\n", "t1")])
            events, proc = probe(SCRIPTS / "friction-report.py",
                                 ["--transcripts", tmp])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.strip())
        self.assertEqual(kinds(events, "network"), [])
        self.assertEqual(kinds(events, "exec"), [])
        self.assertEqual(kinds(events, "write"), [])

    def test_migration_helper_writes_only_under_its_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "claude-code-sessions"
            (store / "a").mkdir(parents=True)
            other = store / "a" / "local_2.json"
            other.write_text(json.dumps({"somethingElse": True}))
            (store / "a" / "local_1.json").write_text(json.dumps({
                "autoFixEnabled": True, "prState": "MERGED",
                "prRepository": "owner/repo", "prNumber": 1, "title": "t"}))
            env = {"PR_SENTINEL_SESSIONS_ROOT": str(store),
                   "PR_SENTINEL_ASSUME_APP_QUIT": "1"}
            script = SCRIPTS / "pr-sentinel-migrate-autofix.py"
            dry, dry_proc = probe(script, env=env)
            applied, proc = probe(script, ["--apply"], env=env)
            flag = json.loads((store / "a" / "local_1.json").read_text())
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stderr)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIs(flag["autoFixEnabled"], False)
        self.assertEqual(kinds(dry + applied, "network"), [])
        self.assertEqual(kinds(dry + applied, "exec"), [])
        self.assertEqual(kinds(dry, "write"), [])
        writes = kinds(applied, "write")
        self.assertTrue(writes)
        for w in writes:
            self.assertIn(str(store), w)
            self.assertNotIn("local_2.json", w)


if __name__ == "__main__":
    unittest.main()
