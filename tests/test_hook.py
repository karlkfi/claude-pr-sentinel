#!/usr/bin/env python3
"""Tests for scripts/pr_sentinel_hook.py (the PostToolUse nudge).

Run with: python3 -m unittest discover tests

Two layers:
  * Unit tests import the module and exercise command classification and the
    failure heuristic.
  * End-to-end tests invoke the plugin's entry point as a subprocess, feed it
    the hook stdin JSON, and assert the emitted additionalContext (or silence).
    The entry point dispatches on `hook_event_name`, so every payload here
    carries the one a real PostToolUse call carries.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from importlib import util
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "pr-sentinel.py"
MODULE = REPO / "scripts" / "pr_sentinel_hook.py"

_spec = util.spec_from_file_location("pr_sentinel_hook", MODULE)
hook = util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def run_hook(payload, env=None):
    """Invoke the hook as a subprocess; return (stdout, stderr)."""
    run_env = dict(os.environ)
    run_env.setdefault("CLAUDE_PLUGIN_ROOT", "/opt/plugins/pr-sentinel")
    if env:
        run_env.update(env)
    proc = subprocess.run(
        ["python3", str(SCRIPT)],
        input=json.dumps(payload), capture_output=True, text=True,
        env=run_env, timeout=15, check=False,
    )
    return proc.stdout, proc.stderr


def bash_payload(command, response="", cwd=None, transcript=None):
    payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_response": response,
    }
    if cwd:
        payload["cwd"] = cwd
    if transcript:
        payload["transcript_path"] = transcript
    return payload


def transcript_with_live_watcher(prs, tmpdir, completed=()):
    """A synthetic transcript in which this session launched a background
    watcher on each PR in `prs`; those also in `completed` have exited."""
    entries = []
    for pr in prs:
        tool_id = f"toolu_w{pr}"
        task_id = f"bk{pr}"
        entries.append({"type": "assistant", "message": {
            "role": "assistant", "content": [
                {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {
                    "command": f'bash "/opt/w/pr-sentinel-watch.sh" {pr}',
                    "run_in_background": True}}]}})
        entries.append({"type": "user",
                        "toolUseResult": {"backgroundTaskId": task_id},
                        "message": {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": tool_id,
                             "content": "Command running in background with "
                                        f"ID: {task_id}."}]}})
        if pr in completed:
            entries.append({"type": "queue-operation", "content": (
                "<task-notification>\n"
                f"<tool-use-id>{tool_id}</tool-use-id>\n"
                f"<output-file>/tmp/s/tasks/{task_id}.output</output-file>\n"
                "<status>completed</status>\n</task-notification>")})
    path = os.path.join(tmpdir, "transcript.jsonl")
    with open(path, "w") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")
    return path


def make_repo(path):
    """A repo holding one commit and the tag `v9.9.9`, for the bare-ref probe."""
    git = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=path, check=True)
    subprocess.run(git + ["tag", "v9.9.9"], cwd=path, check=True)


def make_repo_with_default(path, default):
    """A repo checked out on `work`, holding the tag `v0.9.0` and a remote HEAD
    naming `default` — the shape the default-branch probe reads. The checked-out
    branch is deliberately neither, so `HEAD` and the default branch can't be
    confused for each other."""
    git = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", "-b", "work", path], check=True)
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=path, check=True)
    subprocess.run(git + ["tag", "v0.9.0"], cwd=path, check=True)
    subprocess.run(git + ["symbolic-ref", "refs/remotes/origin/HEAD",
                          "refs/remotes/origin/" + default], cwd=path, check=True)


def make_repo_with_remote(path, url):
    """A repo checked out on `work` whose `origin` points at `url` — the shape
    the push-remote probe reads."""
    git = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", "-b", "work", path], check=True)
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=path, check=True)
    subprocess.run(git + ["remote", "add", "origin", url], cwd=path, check=True)


# `git push` arguments, each run against a scratch bare remote by
# `PushOptionsAgainstGit`. git answers whether a branch moved; none of these
# rows states an expectation of its own.
PUSH_CORPUS = (
    "origin claude/foo",
    "-o -d origin claude/foo",
    "--push-option -d origin claude/foo",
    "-o --tags origin claude/foo",
    "-od origin claude/foo",
    "-onotify origin claude/foo",
    "--push-option=x origin claude/foo",
    "--push-opt -n origin claude/foo",
    "--force-with-lease origin claude/foo",
    "origin -- claude/foo",
    "--del origin claude/foo",
    "--de origin claude/foo",
    "-fd origin claude/foo",
    "-do x origin claude/foo",
    "--delete --no-delete origin claude/foo",
    "--no-del origin claude/foo",
    "--d origin claude/foo",
    "--no-d origin claude/foo",
    "-n origin claude/foo",
    "-dn origin claude/foo",
    "--dr origin claude/foo",
    "--no-dr origin claude/foo",
    "--dry-run --no-dry-run origin claude/foo",
    "--tags origin claude/foo",
    "--ta origin claude/foo",
    "--t origin claude/foo",
    "--tags origin",
    "origin :claude/foo",
    "origin +:claude/foo",
    "origin :",
    "origin :refs/heads/nope claude/foo",
)


class PushOptionsAgainstGit(unittest.TestCase):
    """The push walk agrees with git about whether a push moves a branch
    (Q75). Each row pushes from a branch one commit ahead of the remote's
    copy, so a real push changes a `refs/heads/` ref there and anything else
    leaves them all alone."""

    GIT = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t"]

    def moved_a_branch(self, args):
        with tempfile.TemporaryDirectory() as tmp:
            bare, work = os.path.join(tmp, "r.git"), os.path.join(tmp, "w")
            run = lambda *a, **k: subprocess.run(
                list(a), check=True, capture_output=True, **k)
            run("git", "init", "-q", "--bare", bare)
            run("git", "-C", bare, "config", "receive.advertisePushOptions",
                "true")
            run("git", "init", "-q", "-b", "claude/foo", work)
            run(*self.GIT, "commit", "-q", "--allow-empty", "-m", "a", cwd=work)
            run("git", "tag", "v1", cwd=work)
            run("git", "remote", "add", "origin", bare, cwd=work)
            run("git", "push", "-q", "origin", "claude/foo", cwd=work)
            run(*self.GIT, "commit", "-q", "--allow-empty", "-m", "b", cwd=work)

            def heads():
                return subprocess.run(
                    ["git", "-C", bare, "for-each-ref", "refs/heads/"],
                    capture_output=True, text=True, check=True).stdout
            before = heads()
            subprocess.run(["git", "push"] + args.split(), cwd=work,
                           capture_output=True, timeout=30)
            after = heads()
            # A deletion changes the heads too, and is not a push to watch.
            return before != after and after != ""

    def test_the_walk_agrees_with_git(self):
        for args in PUSH_CORPUS:
            moved = self.moved_a_branch(args)
            self.assertEqual(hook._read_push(["push"] + args.split())[1], moved,
                             "git push %s %s a branch" %
                             (args, "moved" if moved else "moved no"))


class ClassificationUnit(unittest.TestCase):
    def test_detect_pr_create(self):
        self.assertEqual(hook.detect_action("gh pr create --fill"), "pr_create")

    def test_detect_pr_create_with_env_prefix(self):
        self.assertEqual(
            hook.detect_action("GH_TOKEN=x gh pr create -t hi -b there"),
            "pr_create")

    def test_detect_git_push(self):
        self.assertEqual(hook.detect_action("git push -u origin claude/foo"),
                         "git_push")

    def test_pr_create_wins_over_push(self):
        self.assertEqual(
            hook.detect_action("git push origin HEAD && gh pr create --fill"),
            "pr_create")

    def test_ignore_git_push_delete(self):
        self.assertIsNone(hook.detect_action("git push origin --delete claude/foo"))
        self.assertIsNone(hook.detect_action("git push --tags"))
        # An empty source deletes the destination (Q90).
        self.assertIsNone(hook.detect_action("git push origin :claude/foo"))
        self.assertIsNone(hook.detect_action(
            "git push origin :claude/foo +:claude/bar"))
        self.assertEqual(hook.detect_action(
            "git push origin :claude/foo claude/bar"), "git_push")

    def test_a_deletion_beside_a_release_cut_is_silent(self):
        # git 2.55.0 deletes claude/foo and advances main: no PR work.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "remote", "add", "origin",
                            "https://github.com/owner/repo.git"], cwd=tmp,
                           check=True)
            for ref in ("main", "v0.9.0"):
                cmd = "git push origin :claude/foo " + ref
                self.assertIsNone(hook.detect_action(cmd, tmp), cmd)
            self.assertEqual(hook.detect_action(
                "git push origin :claude/foo claude/bar", tmp), "git_push")

    def test_a_push_that_sends_nothing_is_silent(self):
        # A dry run moves no ref and `--help` reads a manual page (Q63).
        for cmd in ("git push --dry-run origin HEAD:refs/heads/x",
                    "git push -n origin claude/foo",
                    "git push -fn origin claude/foo",
                    "git push -nv origin claude/foo",
                    "git push --dr origin claude/foo",
                    "git push --dry-ru origin claude/foo",
                    "git push -u --dry-run",
                    "git push --help",
                    "git push -h",
                    "git -C . push --dry-run origin claude/foo"):
            self.assertIsNone(hook.detect_action(cmd), cmd)

    def test_an_n_inside_an_option_value_is_not_a_dry_run(self):
        # `-o` takes the rest of its word as the value, and after `--` every
        # word is positional.
        for cmd in ("git push -onotify origin claude/foo",
                    "git push -o no-ci origin claude/foo",
                    "git push --no-verify origin claude/foo",
                    "git push -o -n origin claude/foo",
                    "git push -fo -n origin claude/foo",
                    "git push --push-option -n origin claude/foo",
                    "git push origin -- -n"):
            self.assertEqual(hook.detect_action(cmd), "git_push", cmd)

    def test_ignore_tag_refspec_push(self):
        # A release cut is not PR work — issue #34.
        self.assertIsNone(
            hook.detect_action("git push origin refs/tags/v1.3.0-rc.5"))
        self.assertIsNone(hook.detect_action("git push origin +refs/tags/v1.0"))
        self.assertIsNone(hook.detect_action("git push origin :refs/tags/v1.0"))

    def test_push_with_a_branch_among_the_refspecs_still_nudges(self):
        self.assertEqual(
            hook.detect_action("git push origin claude/foo refs/tags/v1.0"),
            "git_push")
        self.assertEqual(hook.detect_action("git push origin refs/heads/claude/foo"),
                         "git_push")

    def test_bare_tag_name_resolved_against_the_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_repo(tmp)
            self.assertIsNone(hook.detect_action("git push origin v9.9.9", tmp))
            self.assertEqual(hook.detect_action("git push origin claude/foo", tmp),
                             "git_push")
            self.assertEqual(hook.detect_action("git push origin HEAD", tmp),
                             "git_push")

    def test_ignore_default_branch_push(self):
        # A release cut pushes the default branch and a tag together — neither
        # ever has a PR of its own (Q5).
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            for cmd in ("git push origin HEAD:main v0.9.0",
                        "git push origin main",
                        "git push origin refs/heads/main",
                        "git push origin +main:main"):
                self.assertIsNone(hook.detect_action(cmd, tmp), cmd)
            # A branch that isn't the default still nudges, including the
            # checked-out one reached as `HEAD`.
            for cmd in ("git push origin claude/foo",
                        "git push origin HEAD",
                        "git push origin HEAD:main claude/foo"):
                self.assertEqual(hook.detect_action(cmd, tmp), "git_push", cmd)

    def test_default_branch_is_read_not_assumed(self):
        # `main` is not privileged: the probe reads the remote's own HEAD.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "trunk")
            self.assertIsNone(hook.detect_action("git push origin trunk", tmp))
            self.assertEqual(hook.detect_action("git push origin main", tmp),
                             "git_push")

    def test_default_branch_push_without_a_remote_head_still_nudges(self):
        # No symref to read: fail toward the old behaviour.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo(tmp)
            self.assertEqual(hook.detect_action("git push origin main", tmp),
                             "git_push")

    def test_bare_ref_without_a_repo_still_nudges(self):
        # The probe can't answer outside a repo; fail toward the old behaviour.
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(hook.detect_action("git push origin v9.9.9", tmp),
                             "git_push")

    def test_push_to_a_filesystem_remote_is_silent(self):
        # A scratch repo pushed to over a filesystem path has no forge on the
        # other end, so no PR to babysit (#106).
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            make_repo_with_remote(work, os.path.join(tmp, "remote.git"))
            for cmd in ("git push origin HEAD:refs/heads/main",
                        "git push origin claude/foo",
                        "git push -u origin claude/foo",
                        "git push"):
                self.assertIsNone(hook.detect_action(cmd, work), cmd)

    def test_push_to_a_file_url_remote_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            make_repo_with_remote(work, "file://" + os.path.join(tmp, "r.git"))
            self.assertIsNone(hook.detect_action("git push origin claude/foo",
                                                 work))

    def test_push_to_a_hosted_remote_still_nudges(self):
        # No hostname allowlist: `gh` serves GitHub Enterprise under arbitrary
        # hostnames, so anything reachable over a network stays PR work.
        for url in ("https://github.com/owner/repo.git",
                    "git@github.com:owner/repo.git",
                    "ssh://git@git.example.invalid:2222/owner/repo.git",
                    "git@git.example.invalid:owner/repo.git"):
            with tempfile.TemporaryDirectory() as tmp:
                work = os.path.join(tmp, "work")
                make_repo_with_remote(work, url)
                self.assertEqual(
                    hook.detect_action("git push origin claude/foo", work),
                    "git_push", url)

    def test_a_path_in_place_of_a_remote_name_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            make_repo_with_remote(work, os.path.join(tmp, "remote.git"))
            direct = os.path.join(tmp, "other.git")
            self.assertIsNone(
                hook.detect_action("git push " + direct + " HEAD:main", work))
            self.assertEqual(
                hook.detect_action(
                    "git push git@github.com:owner/repo.git HEAD:claude/foo",
                    work),
                "git_push")

    def test_unresolvable_remote_name_still_nudges(self):
        # `upstream` isn't configured, so the URL can't be read. A bare word is
        # a remote name, not a directory: fail toward the old behaviour.
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            make_repo_with_remote(work, os.path.join(tmp, "remote.git"))
            self.assertEqual(
                hook.detect_action("git push upstream claude/foo", work),
                "git_push")

    def test_bare_push_resolves_the_branch_push_remote(self):
        # `git push` names no remote; the current branch's does.
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            make_repo_with_remote(work, "https://github.com/owner/repo.git")
            subprocess.run(["git", "remote", "add", "scratch",
                            os.path.join(tmp, "remote.git")], cwd=work,
                           check=True)
            self.assertEqual(hook.detect_action("git push", work), "git_push")
            subprocess.run(["git", "config", "branch.work.pushRemote",
                            "scratch"], cwd=work, check=True)
            self.assertIsNone(hook.detect_action("git push", work))

    def test_bare_push_from_the_default_branch_is_silent(self):
        # A refspec-less push carries no refspec to read, so #82's rule saw
        # nothing to suppress and a release cut from `main` still nudged (Q14).
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "checkout", "-q", "-b", "main"], cwd=tmp,
                           check=True)
            self.assertIsNone(hook.detect_action("git push", tmp))
            self.assertIsNone(hook.detect_action("git push -u", tmp))
            subprocess.run(["git", "checkout", "-q", "work"], cwd=tmp, check=True)
            self.assertEqual(hook.detect_action("git push", tmp), "git_push")

    def test_bare_push_under_push_default_upstream(self):
        # `upstream` sends `branch.<cur>.merge`, so the local branch name is
        # the wrong answer in both directions.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "config", "push.default", "upstream"],
                           cwd=tmp, check=True)
            subprocess.run(["git", "config", "branch.work.merge",
                            "refs/heads/main"], cwd=tmp, check=True)
            self.assertIsNone(hook.detect_action("git push", tmp))
            subprocess.run(["git", "config", "branch.work.merge",
                            "refs/heads/work"], cwd=tmp, check=True)
            self.assertEqual(hook.detect_action("git push", tmp), "git_push")

    def test_bare_push_is_triangular_under_simple(self):
        # Triangular is where `simple` and `upstream` disagree about what a
        # bare push even means: `simple` sends the current branch's own name to
        # the push remote, and `upstream` refuses the push outright. Measured
        # on git 2.55.0.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            for key, value in (("remote.pushDefault", "other"),
                               ("branch.work.remote", "origin"),
                               ("branch.work.merge", "refs/heads/main")):
                subprocess.run(["git", "config", key, value], cwd=tmp, check=True)
            subprocess.run(["git", "symbolic-ref", "refs/remotes/other/HEAD",
                            "refs/remotes/other/work"], cwd=tmp, check=True)
            # `simple` reads the branch name `work`, which is `other`'s default.
            self.assertIsNone(hook.detect_action("git push", tmp))
            # `upstream` would read `refs/heads/main`, which is not.
            subprocess.run(["git", "config", "push.default", "upstream"],
                           cwd=tmp, check=True)
            self.assertEqual(hook.detect_action("git push", tmp), "git_push")

    def test_bare_push_reads_a_configured_push_refspec(self):
        # `remote.<name>.push` beats `push.default` — measured on git 2.55.0.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            # A URL, because `get-url` on a section that has none echoes the
            # remote's own name back and the filesystem rule then fires.
            subprocess.run(["git", "remote", "add", "origin",
                            "https://github.com/owner/repo.git"], cwd=tmp,
                           check=True)
            subprocess.run(["git", "config", "remote.origin.push",
                            "refs/heads/work:refs/heads/main"], cwd=tmp,
                           check=True)
            self.assertIsNone(hook.detect_action("git push", tmp))
            subprocess.run(["git", "config", "--add", "remote.origin.push",
                            "refs/heads/work:refs/heads/claude/foo"], cwd=tmp,
                           check=True)
            self.assertEqual(hook.detect_action("git push", tmp), "git_push")

    def test_bare_push_that_names_no_single_ref_still_nudges(self):
        # `matching` sends every branch already on both ends and `nothing`
        # sends none; a detached HEAD has no branch to imply. Fail toward the
        # old behaviour in all three.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "checkout", "-q", "-b", "main"], cwd=tmp,
                           check=True)
            for mode in ("matching", "nothing", "unheard-of"):
                subprocess.run(["git", "config", "push.default", mode],
                               cwd=tmp, check=True)
                self.assertEqual(hook.detect_action("git push", tmp),
                                 "git_push", mode)
            subprocess.run(["git", "config", "push.default", "simple"],
                           cwd=tmp, check=True)
            subprocess.run(["git", "checkout", "-q", "--detach"], cwd=tmp,
                           check=True)
            self.assertEqual(hook.detect_action("git push", tmp), "git_push")

    def test_bare_push_tag_refspec_from_config_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "remote", "add", "origin",
                            "https://github.com/owner/repo.git"], cwd=tmp,
                           check=True)
            subprocess.run(["git", "config", "remote.origin.push",
                            "refs/tags/v0.9.0"], cwd=tmp, check=True)
            self.assertIsNone(hook.detect_action("git push", tmp))

    def test_a_separated_option_value_is_not_read_as_the_remote(self):
        # `-o ci.skip` put `ci.skip` where the remote belongs and slid every
        # refspec one place right, so a release cut that skips CI nudged while
        # the `=`-joined spelling of the same flag stayed silent (Q46).
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "remote", "add", "origin",
                            "https://github.com/owner/repo.git"], cwd=tmp,
                           check=True)
            for flag in ("-o ci.skip", "--push-option ci.skip",
                         "--recurse-submodules on-demand",
                         "--repo git@github.com:owner/repo.git",
                         "--exec /x/rp", "--receive-pack /x/rp"):
                for ref in ("v0.9.0", "main"):
                    cmd = "git push " + flag + " origin " + ref
                    self.assertIsNone(hook.detect_action(cmd, tmp), cmd)
                cmd = "git push " + flag + " origin claude/foo"
                self.assertEqual(hook.detect_action(cmd, tmp), "git_push", cmd)

    def test_an_optional_value_option_keeps_its_next_word(self):
        # The control for the rule above, and it has to run: git reads the word
        # after these as the repository rather than as the option's value
        # (measured on git 2.55.0), so consuming it would lose the remote.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "remote", "add", "origin",
                            "https://github.com/owner/repo.git"], cwd=tmp,
                           check=True)
            for flag in ("--force-with-lease", "--signed",
                         "--force-if-includes"):
                cmd = "git push " + flag + " origin v0.9.0"
                self.assertIsNone(hook.detect_action(cmd, tmp), cmd)
                cmd = "git push " + flag + " origin claude/foo"
                self.assertEqual(hook.detect_action(cmd, tmp), "git_push", cmd)

    def test_a_git_level_option_does_not_hide_the_subcommand(self):
        # `git -C <path> push` put the path where `push` belongs, so the
        # subcommand was never seen and a real PR push went unwatched — the
        # silent direction of the same defect (Q46).
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "remote", "add", "origin",
                            "https://github.com/owner/repo.git"], cwd=tmp,
                           check=True)
            for flag in ("-C " + tmp, "-c push.default=current",
                         "--git-dir " + tmp + "/.git", "--work-tree " + tmp,
                         "--namespace ns", "--config-env core.foo=HOME",
                         "--attr-source HEAD", "--shallow-file x",
                         "--exec-path=" + tmp):
                cmd = "git " + flag + " push origin claude/foo"
                self.assertEqual(hook.detect_action(cmd, tmp), "git_push", cmd)
                cmd = "git " + flag + " push origin v0.9.0"
                self.assertIsNone(hook.detect_action(cmd, tmp), cmd)

    def test_a_git_option_that_exits_runs_no_push(self):
        # git prints and exits on each of these, so the push never runs
        # (measured on git 2.55.0 against a bare remote; Q89).
        for flag in ("--version", "-v", "-h", "--help", "--exec-path",
                     "--html-path", "--list-cmds=main"):
            cmd = "git " + flag + " push origin claude/foo"
            self.assertIsNone(hook.detect_action(cmd), cmd)

    def test_joined_option_values_are_unaffected(self):
        # The `=`-joined spellings were already silent; they stay that way.
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            subprocess.run(["git", "remote", "add", "origin",
                            "https://github.com/owner/repo.git"], cwd=tmp,
                           check=True)
            for flag in ("-oci.skip", "--push-option=ci.skip",
                         "--receive-pack=/x/rp", "--repo=/elsewhere.git",
                         "--force-with-lease=refs/heads/x"):
                cmd = "git push " + flag + " origin v0.9.0"
                self.assertIsNone(hook.detect_action(cmd, tmp), cmd)

    def test_the_push_walk_consumes_only_a_value_taking_option(self):
        def positionals(*args):
            return hook._read_push(list(args))[0]
        self.assertEqual(positionals("push", "-o", "ci.skip", "origin", "main"),
                         ["push", "origin", "main"])
        self.assertEqual(positionals("push", "--push-opt", "ci.skip", "origin",
                                     "main"), ["push", "origin", "main"])
        self.assertEqual(positionals("push", "--force-with-lease", "origin",
                                     "main"), ["push", "origin", "main"])
        self.assertEqual(positionals("-C", "x", "push", "origin"),
                         ["push", "origin"])
        # A bare `-` is an argument, not an option, and must survive.
        self.assertEqual(positionals("push", "-"), ["push", "-"])
        # A value-taking option at the end has no value to eat and must not loop.
        self.assertEqual(positionals("push", "-o"), ["push"])
        self.assertIsNone(hook._read_push(["status"]))

    def test_option_values_and_abbreviations_read_as_git_reads_them(self):
        """The row's table (Q75), each verdict git 2.55.0's against a bare
        remote: a value is not a flag, and a prefix git takes is the option."""
        for cmd in ("git push -o -d origin claude/foo",
                    "git push --push-option -d origin claude/foo",
                    "git push -o --tags origin claude/foo",
                    "git push --push-opt -n origin claude/foo",
                    "git push --tags origin claude/foo",
                    "git push --no-del origin claude/foo"):
            self.assertEqual(hook.detect_action(cmd), "git_push", cmd)
        for cmd in ("git push --del origin claude/foo",
                    "git push -fd origin claude/foo",
                    "git push -do x origin claude/foo",
                    "git push --d origin claude/foo",
                    "git push --tags origin"):
            self.assertIsNone(hook.detect_action(cmd), cmd)

    def test_local_push_url_helper(self):
        for url in ("/tmp/scratch/remote.git", "../remote.git",
                    "~/scratch/remote.git", "file:///tmp/r.git",
                    "/tmp/odd:name/remote.git"):
            self.assertTrue(hook._is_local_push_url(url), url)
        for url in ("https://github.com/owner/repo.git",
                    "git@github.com:owner/repo.git",
                    "ssh://git@example.invalid/owner/repo.git",
                    "git://example.invalid/owner/repo.git", None, ""):
            self.assertFalse(hook._is_local_push_url(url), url)

    def test_a_contraction_in_a_heredoc_body_costs_no_nudge(self):
        # It made shlex reject the whole string, so nothing classified and
        # nothing nudged (#76).
        self.assertEqual(hook.detect_action(
            "cat > body.md <<'EOF'\nit's fine\nEOF\n"
            "gh pr create --body-file body.md"), "pr_create")
        self.assertEqual(hook.detect_action(
            "cat > body.md <<'EOF'\ndoesn't work\nEOF\n"
            "git push -u origin claude/foo"), "git_push")

    def test_unbalanced_quote_on_the_gh_line_itself(self):
        self.assertEqual(hook.detect_action('gh pr create --title "it\'s'),
                         "pr_create")

    def test_newline_separates_simple_commands(self):
        # shlex counted the newline as whitespace and ate it before the
        # punctuation rule could split on it, folding the create into the
        # preceding argv, so nothing nudged — issue #76.
        self.assertEqual(
            hook.simple_commands("echo hi\ngh pr create --title t"),
            [["echo", "hi"], ["gh", "pr", "create", "--title", "t"]])
        self.assertEqual(
            hook.detect_action("echo hi\ngh pr create --title t"), "pr_create")
        self.assertEqual(
            hook.detect_action("git status\ngit push -u origin claude/foo"),
            "git_push")

    def test_pr_create_after_a_heredoc(self):
        # The ordinary shape for a body longer than a line, and the one a
        # session reverts to even after applying the workaround (#76).
        self.assertEqual(hook.detect_action(
            "cat > body.md <<'EOF'\nmulti\nline body\nEOF\n"
            "gh pr create --body-file body.md"), "pr_create")

    def test_newline_inside_quotes_is_not_a_separator(self):
        self.assertEqual(
            hook.simple_commands('gh pr create -t "a\nb"'),
            [["gh", "pr", "create", "-t", "a\nb"]])

    def test_ignore_unrelated(self):
        self.assertIsNone(hook.detect_action("gh pr view 12"))
        self.assertIsNone(hook.detect_action("gh pr list"))
        self.assertIsNone(hook.detect_action("git status"))
        self.assertIsNone(hook.detect_action("echo push"))

    def test_failure_heuristic(self):
        self.assertTrue(hook.looks_failed("fatal: not a git repository"))
        self.assertTrue(hook.looks_failed("! [rejected]  main -> main"))
        self.assertTrue(hook.looks_failed("Everything up-to-date"))
        self.assertFalse(hook.looks_failed(
            "https://github.com/o/r/pull/42\nbranch pushed"))

    def test_failure_heuristic_http_status(self):
        # `gh` API errors carry none of the literal signals (#54).
        self.assertTrue(hook.looks_failed(
            "HTTP 503: No server is currently available to service your "
            "request. (https://api.github.com/graphql)"))
        self.assertTrue(hook.looks_failed(
            "failed to get runs: HTTP 404: Not Found "
            "(https://api.github.com/repos/o/r/actions/runs)"))
        self.assertTrue(hook.looks_failed("HTTP 422 (https://api.github.com/x)"))
        # 2xx isn't a failure, and a bare `http` must not match a URL.
        self.assertFalse(hook.looks_failed("HTTP 200 OK"))
        self.assertFalse(hook.looks_failed("http://example.invalid/pull/1"))


class PushDirectory(unittest.TestCase):
    """A push's remote, tags and default branch are read in the repository the
    push runs in — moved by `cd` and `git -C` — not the session's (Q51)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        # `forge` pushes to a hosted remote; `scratch` to a bare repo on disk.
        self.forge = os.path.join(self.tmp, "forge")
        self.scratch = os.path.join(self.tmp, "scratch")
        make_repo_with_remote(self.forge, "git@github.com:owner/repo.git")
        make_repo_with_remote(self.scratch, os.path.join(self.tmp, "r.git"))

    def test_a_cd_behind_a_reserved_word_moves_the_push(self):
        """`if cd x; then git push` runs the push in x: the `cd` reads past
        `if` as the push reads past `then` (Q73)."""
        for cmd in ("if cd " + self.scratch + "; then git push origin x; fi",
                    "{ cd " + self.scratch + "; }; git push origin x",
                    "! cd " + self.scratch + "; git push origin x"):
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)
        # `git -C` is read past `then` too: from the scratch repo, a push into
        # the forge nudges.
        self.assertEqual(hook.detect_action(
            "if true; then git -C " + self.forge + " push origin x; fi",
            self.scratch), "git_push")

    def test_a_cd_that_may_not_run_leaves_the_directory_unknown(self):
        """A branch not taken or a loop run zero times leaves the shell where
        it was, so after one the push's repository is unknown, which nudges."""
        for cmd in ("if false; then cd " + self.scratch + "; fi; git push origin x",
                    "if c; then :; else cd " + self.scratch + "; fi; git push origin x",
                    "for d in; do cd " + self.scratch + "; done; git push origin x",
                    "function f { cd " + self.scratch + "; }; f; git push origin x",
                    "f() { cd " + self.scratch + "; }; f; git push origin x"):
            self.assertEqual(hook.detect_action(cmd, self.forge), "git_push", cmd)

    def pushed_in(self, cmd):
        """The repositories bash runs `git push` in for `cmd`, from the forge,
        with `git` stubbed to log its directory."""
        bash = shutil.which("bash")
        major = bash and subprocess.run(
            [bash, "-c", "echo ${BASH_VERSINFO[0]}"],
            capture_output=True, text=True).stdout.strip()
        if not major or int(major) < 4:
            self.skipTest("needs bash 4+ for coproc, found %r" % major)
        stubs = os.path.join(self.tmp, "bin")
        os.makedirs(stubs, exist_ok=True)
        stub = os.path.join(stubs, "git")
        with open(stub, "w") as fh:
            fh.write('#!/bin/sh\npwd >> "$STUB_LOG"\n')
        os.chmod(stub, 0o755)
        log = os.path.join(self.tmp, "log")
        open(log, "w").close()
        subprocess.run(
            ["env", "-i", "PATH=%s:/usr/bin:/bin" % stubs, "STUB_LOG=" + log,
             bash, "--norc", "--noprofile", "-c", cmd + "\nwait"],
            cwd=self.forge, capture_output=True, timeout=10, check=False)
        with open(log) as fh:
            return [os.path.basename(line) for line in fh.read().split()]

    def test_a_cd_later_in_a_body_ends_with_it(self):
        """Q97: the reserved word sits on the body's first command alone, so a
        `cd` further in has to be placed by the body it is in. bash is the
        oracle: each of these pushes from the forge."""
        cd = "cd " + self.scratch
        for cmd in ("if false; then true; " + cd + "; fi; {push}",
                    "if true; then :; else true; " + cd + "; fi; {push}",
                    "if true; then :; elif true; " + cd + "; then :; fi; {push}",
                    "if false; then true; " + cd + "; else {push}; fi",
                    "for d in; do true; " + cd + "; done; {push}",
                    "while false; do true; " + cd + "; done; {push}",
                    "until true; do true; " + cd + "; done; {push}",
                    "false && { true; " + cd + "; }; {push}",
                    "true || { true; " + cd + "; }; {push}",
                    "false && if true; " + cd + "; then :; fi; {push}",
                    "false && while true; " + cd + "; do break; done; {push}",
                    "if false; then { true; " + cd + "; }; fi; {push}",
                    "if false; then if true; then :; fi; " + cd + "; fi; {push}",
                    "if { false; } then true; " + cd + "; fi; {push}",
                    "false && { true; echo > done; " + cd + "; }; {push}",
                    "function f { true; " + cd + "; }; {push}; f",
                    "function f\n{ " + cd + "; }\n{push}; f",
                    "function f\n{ true; " + cd + "; }\n{push}; f",
                    "if true; then function f\n{ " + cd + "; }\n{push}; fi; f",
                    "coproc { true; " + cd + "; }; {push}",
                    "coproc job { true; " + cd + "; }; {push}",
                    # A comment ends before its newline, and `#` inside a word
                    # opens none, so neither hides the word closing the body.
                    "if false; then " + cd + " # note\nfi\n{push}",
                    "for d in; do " + cd + "; true # it's\ndone\n{push}",
                    "if false; then " + cd + "; echo a#b\nfi\n{push}",
                    "if false; then " + cd + "; [ $# -gt 0 ]\nfi\n{push}"):
            cmd = cmd.replace("{push}", "git push origin x")
            self.assertEqual(self.pushed_in(cmd), ["forge"], cmd)
            self.assertEqual(hook.detect_action(cmd, self.forge), "git_push", cmd)

    def test_a_cd_holds_to_the_end_of_its_body(self):
        """A push in the same body runs only after the `cd` before it, and a
        body that has closed leaves a later `cd` alone."""
        cd = "cd " + self.scratch
        for cmd in ("if true; then " + cd + "; {push}; fi",
                    "if true; then true; " + cd + "; {push}; fi",
                    "for d in a; do true; " + cd + "; {push}; done",
                    "true && { true; " + cd + "; {push}; }",
                    "if true; then " + cd + "; if true; then {push}; fi; fi",
                    "{ true; " + cd + "; }; {push}",
                    "if true; " + cd + "; then {push}; fi",
                    "while true; " + cd + "; do {push}; break; done",
                    "if true; then :; fi; " + cd + "; {push}",
                    "for d in a; do :; done; " + cd + "; {push}",
                    "function f { :; }; f; " + cd + "; {push}"):
            cmd = cmd.replace("{push}", "git push origin x")
            self.assertEqual(self.pushed_in(cmd), ["scratch"], cmd)
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)

    def test_a_cd_behind_env_moves_nothing(self):
        """`env` and `nohup` run `cd` as a child process, so the shell that
        pushes stays in the forge (Q84)."""
        for cmd in ("env cd " + self.scratch + " && git push origin x",
                    "nohup cd " + self.scratch + "; git push origin x"):
            self.assertEqual(hook.detect_action(cmd, self.forge), "git_push", cmd)
        self.assertIsNone(hook.detect_action(
            "command cd " + self.scratch + " && git push origin x", self.forge))

    def test_a_cd_in_a_function_never_called_does_not_move(self):
        """Q87: bash runs nothing in the body, so from the scratch repo the
        push stays there and is silent."""
        for cmd in ("function f { cd " + self.forge + "; }; git push origin x",
                    "f() { cd " + self.forge + "; }; git push origin x"):
            self.assertIsNone(hook.detect_action(cmd, self.scratch), cmd)

    def test_a_cd_behind_and_or_may_not_have_run(self):
        """In each, bash 5.3.15 runs the push without having run the `cd`
        (Q83), so the push's directory is unknown, which nudges."""
        s = self.scratch
        for cmd in ("false && cd " + s + "; git push origin x",
                    "true || cd " + s + "; git push origin x",
                    "false && cd " + s + " || git push origin x",
                    "true || cd " + s + " && git push origin x",
                    "false && cd " + s + " 2>/dev/null\ngit push origin x"):
            self.assertEqual(hook.detect_action(cmd, self.forge), "git_push",
                             cmd)

    def test_a_cd_joined_to_the_push_by_and_ran(self):
        """The push runs only if every `&&` before it passed, the `cd` among
        them, so the push is read in the `cd`'s directory."""
        s = self.scratch
        for cmd in ("true && cd " + s + " && git push origin x",
                    "true && cd " + s + " 2>/dev/null && git push origin x",
                    "true &&\ncd " + s + " &&\ngit push origin x",
                    "true && cd " + s + " && \ngit push origin x",
                    "git fetch && cd " + s + " && git add . && git push origin x"):
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)

    def test_a_cd_behind_and_or_reads_through_a_wrapper(self):
        """`command cd` moves the shell and `env cd` does not (Q84), under the
        same `&&` rule as a bare `cd` (Q83)."""
        s = self.scratch
        for cmd in ("true && command cd " + s + " && git push origin x",
                    "true && cd " + s + " && env git push origin x"):
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)
        for cmd in ("false && command cd " + s + "; git push origin x",
                    "true && env cd " + s + " && git push origin x",
                    "false && cd " + s + "; nohup git push origin x"):
            self.assertEqual(hook.detect_action(cmd, self.forge), "git_push",
                             cmd)

    def test_a_removed_function_body_keeps_its_place_in_the_list(self):
        """A definition is a command of its own: a newline after it ends the
        list, and an `&&` after it joins the push to it, not to the `cd`."""
        s, f = self.scratch, "function f { :; }"
        for cmd in ("false && cd " + s + " && " + f + "\ngit push origin x",
                    "false && cd " + s + "; " + f + " && git push origin x"):
            self.assertEqual(hook.detect_action(cmd, self.forge), "git_push",
                             cmd)
        self.assertIsNone(hook.detect_action(
            "true && cd " + s + " && " + f + " && git push origin x",
            self.forge))

    def test_cd_into_a_scratch_repo_is_silent(self):
        # The observed shape: a forge session building a throwaway repo.
        for cmd in ("cd " + self.scratch + " && git push origin abc:refs/x",
                    "cd ../scratch; git push origin HEAD:refs/heads/main",
                    "cd -P -- " + self.scratch + "\ngit push",
                    "pushd " + self.scratch + " && git push origin x"):
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)

    def test_pushd_n_leaves_the_push_where_it_was(self):
        self.assertEqual(hook.detect_action(
            "pushd -n " + self.scratch + " && git push origin x", self.forge),
            "git_push")

    def test_cd_into_a_forge_repo_nudges(self):
        # The quiet direction: a real PR push read in a scratch session's repo.
        self.assertEqual(hook.detect_action(
            "cd " + self.forge + " && git push origin claude/foo",
            self.scratch), "git_push")

    def test_git_dash_c_names_the_repository(self):
        self.assertIsNone(hook.detect_action(
            "git -C " + self.scratch + " push origin x", self.forge))
        self.assertEqual(hook.detect_action(
            "git -C " + self.forge + " push origin claude/foo", self.scratch),
            "git_push")
        # Each `-C` is taken relative to the one before, as git applies them.
        self.assertIsNone(hook.detect_action(
            "git -C " + self.tmp + " -C scratch push origin x", self.forge))
        # A value-taking option before `-C` must not end the walk (Q89).
        for flag in ("--config-env core.foo=HOME", "--attr-source HEAD"):
            cmd = "git " + flag + " -C " + self.scratch + " push origin x"
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)
            self.assertEqual(hook._git_cwd(cmd.split(), self.forge),
                             self.scratch, cmd)
        for cmd in ("git --git-dir=../scratch/.git push origin x",
                    "GIT_DIR=../scratch/.git git push origin x"):
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)

    def test_dot_dot_through_a_symlink_lands_where_the_shell_would(self):
        # `link` -> scratch/sub. bash's `cd` folds `link/..` textually back to
        # tmp; `cd -P` and git's `-C` follow the link and land in scratch.
        os.mkdir(os.path.join(self.scratch, "sub"))
        os.symlink(os.path.join(self.scratch, "sub"),
                   os.path.join(self.forge, "link"))
        self.assertEqual(hook.detect_action(
            "cd link/.. && git push origin claude/foo", self.forge), "git_push")
        for cmd in ("cd -P link/.. && git push origin x",
                    "git -C link/.. push origin x"):
            self.assertIsNone(hook.detect_action(cmd, self.forge), cmd)

    def test_a_cd_after_the_push_does_not_move_it(self):
        self.assertEqual(hook.detect_action(
            "git push origin claude/foo && cd " + self.scratch, self.forge),
            "git_push")

    def test_tags_are_read_in_the_pushed_repo(self):
        # `v9.9.9` is a tag in the session's repo only, so it is a branch name
        # in the repo being pushed and the push is PR work.
        session = os.path.join(self.tmp, "tagged")
        make_repo(session)
        self.assertEqual(hook.detect_action(
            "cd " + self.forge + " && git push origin v9.9.9", session),
            "git_push")
        self.assertIsNone(hook.detect_action("git push origin v9.9.9", session))

    def test_a_directory_it_cannot_name_nudges(self):
        # No local read can be aimed at it, so none can silence the push:
        # nudge, as for every other answer the repo can't give.
        for cmd in ('cd "$WORK" && git push origin claude/foo',
                    "cd - && git push origin claude/foo",
                    "pushd /x && popd && git push origin claude/foo",
                    "cd ~nobody-here && git push origin claude/foo",
                    'git --git-dir="$D" push origin claude/foo',
                    'GIT_DIR="$D" git push origin claude/foo'):
            self.assertEqual(hook.detect_action(cmd, self.scratch), "git_push",
                             cmd)

    def test_a_path_remote_is_silent_even_where_the_directory_is_unknown(self):
        self.assertIsNone(hook.detect_action(
            'cd "$WORK" && git push /srv/backup.git claude/foo', self.forge))

    def test_a_cd_that_may_not_persist_nudges(self):
        # None of these `cd`s moves the shell that runs the last push, which
        # goes to the forge — measured in bash 5.3.15. The hook can't tell
        # which one a `cd` sat in, so it reads the directory as unknown.
        for cmd in ("(cd ../scratch); git push origin feat",
                    "(cd ../scratch && git push origin feat); "
                    "git push origin feat",
                    "cd ../scratch | cat; git push origin feat",
                    "cd ../scratch & git push origin feat",
                    "D=$(cd ../scratch && pwd); git push origin feat"):
            self.assertEqual(hook.detect_action(cmd, self.forge), "git_push",
                             cmd)
        # `&&`, `||` and a `2>&1` redirect scope nothing.
        self.assertIsNone(hook.detect_action(
            "cd ../scratch 2>&1 && git push origin x || true", self.forge))

    def test_a_relative_cd_with_no_session_directory_nudges(self):
        self.assertEqual(hook.detect_action(
            "cd scratch && git push origin x", None), "git_push")


class HookEndToEnd(unittest.TestCase):
    def test_nudge_on_pr_create_with_url(self):
        out, _ = run_hook(bash_payload(
            "gh pr create --fill",
            "https://github.com/o/r/pull/42\n"))
        obj = json.loads(out)
        ctx = obj["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(obj["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("#42", ctx)  # prose may reference the PR as #42
        self.assertIn("pr-sentinel-watch.sh", ctx)
        # The Command line must interpolate the WHOLE URL, never a bare number:
        # `gh pr view 42` resolves against the launching directory, so a bare
        # number sends the watcher to whichever repo the session is sitting in.
        # Not `#N` either — the watcher rejects that outright.
        self.assertIn('pr-sentinel-watch.sh" https://github.com/o/r/pull/42', ctx)
        self.assertNotIn('pr-sentinel-watch.sh" 42', ctx)
        self.assertNotIn('pr-sentinel-watch.sh" #42', ctx)
        self.assertIn("/opt/plugins/pr-sentinel", ctx)  # CLAUDE_PLUGIN_ROOT
        self.assertIn("background", ctx.lower())
        self.assertIn("Never auto-merge", ctx)

    def test_create_in_another_repo_keeps_that_repo_in_the_command(self):
        """The launch command must carry the create's own owner/repo.

        A session working two repos at once (routine under parallel dispatch, or
        when a task in one repo files a row in another) can open a PR outside the
        directory it is sitting in. `gh pr view <number>` resolves against that
        directory, and PR numbers are dense and shared with issues, so the same
        number almost always exists in both — the watcher then reports a
        confident verdict about the wrong PR and exits 0. Measured against 0.9.0:
        a watcher launched on `15` from a sibling checkout reported `closed` /
        `MERGED` for an unrelated PR while the intended one stayed open."""
        out, _ = run_hook(bash_payload(
            "gh pr create --fill",
            "https://github.com/other-owner/other-repo/pull/15\n"))
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(
            'pr-sentinel-watch.sh" https://github.com/other-owner/other-repo/pull/15',
            ctx)
        self.assertNotIn('pr-sentinel-watch.sh" 15', ctx)

    def test_nudge_on_git_push_without_url(self):
        out, _ = run_hook(bash_payload(
            "git push -u origin claude/foo",
            "Branch 'claude/foo' set up to track 'origin/claude/foo'.\n"))
        obj = json.loads(out)
        ctx = obj["hookSpecificOutput"]["additionalContext"]
        self.assertIn("pr-sentinel-watch.sh", ctx)
        # No PR known -> a placeholder pointing the session to resolve it, and
        # leave to drop the nudge if the branch has no PR at all (#34). It asks
        # for the URL, not the number: resolved here it is resolved against the
        # repo just pushed to, and it pins the watcher for the whole watch.
        self.assertIn("PR URL", ctx)
        self.assertNotIn("PR number for this branch", ctx)
        self.assertIn("no open PR, ignore this", ctx)

    def test_silent_on_tag_push(self):
        out, _ = run_hook(bash_payload(
            "git push origin refs/tags/v1.3.0-rc.5",
            "To github.com:o/r.git\n * [new tag]  v1.3.0-rc.5 -> v1.3.0-rc.5\n"))
        self.assertEqual(out.strip(), "")

    def test_silent_on_bare_tag_push_with_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_repo(tmp)
            out, _ = run_hook(bash_payload(
                "git push origin v9.9.9",
                "To github.com:o/r.git\n * [new tag]  v9.9.9 -> v9.9.9\n",
                cwd=tmp))
        self.assertEqual(out.strip(), "")

    def test_silent_on_release_push_with_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_repo_with_default(tmp, "main")
            out, _ = run_hook(bash_payload(
                "git push origin main v0.9.0",
                "To github.com:o/r.git\n   abc1234..def5678  main -> main\n"
                " * [new tag]  v0.9.0 -> v0.9.0\n",
                cwd=tmp))
        self.assertEqual(out.strip(), "")

    def test_silent_on_a_push_to_a_scratch_remote(self):
        # The scratch-repo repro from #106: a bare repo on a filesystem path,
        # pushed to successfully, and nothing to babysit.
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            make_repo_with_remote(work, os.path.join(tmp, "remote.git"))
            out, _ = run_hook(bash_payload(
                "git push origin HEAD:refs/heads/main",
                "To " + os.path.join(tmp, "remote.git")
                + "\n * [new branch]  HEAD -> main\n",
                cwd=work))
        self.assertEqual(out.strip(), "")

    def test_silent_on_failed_push(self):
        out, _ = run_hook(bash_payload(
            "git push origin claude/foo",
            "! [rejected] claude/foo -> claude/foo (fetch first)\nerror: failed to push"))
        self.assertEqual(out.strip(), "")

    def test_silent_on_pr_create_that_hit_an_http_error(self):
        out, _ = run_hook(bash_payload(
            "gh pr create --fill",
            "HTTP 503: No server is currently available to service your "
            "request. (https://api.github.com/graphql)\n"))
        self.assertEqual(out.strip(), "")

    def test_silent_on_pr_create_without_a_url(self):
        # A create that opened a PR prints its URL; without one there is no PR
        # to watch, whatever the reason (#57).
        out, _ = run_hook(bash_payload(
            "gh pr create --fill", "Warning: 1 uncommitted change\n"))
        self.assertEqual(out.strip(), "")

    def test_silent_on_pr_create_that_opened_no_pr(self):
        # Flags that print instead of creating. `classify_command()` strips
        # flags, so all four arrive as `pr create` (#57).
        for command, response in (
            ("gh pr create --help",
             "Create a pull request on GitHub.\n\nUSAGE\n  gh pr create [flags]\n"),
            ("gh pr create -h",
             "Create a pull request on GitHub.\n\nUSAGE\n  gh pr create [flags]\n"),
            ("gh pr create --web",
             "Opening github.com/o/r/compare/main...claude/foo in your browser.\n"),
            ("gh pr create --fill --dry-run",
             "Would have created a Pull Request with:\ntitle:\tfix: a thing\n"),
        ):
            with self.subTest(command=command):
                out, _ = run_hook(bash_payload(command, response))
                self.assertEqual(out.strip(), "")

    def test_silent_on_interrupted_command(self):
        # A cancelled command's partial output carries no failure signal (#56).
        for command, stdout in (
            ("gh pr create --fill",
             "Creating pull request for claude/x into main\n"),
            ("git push -u origin claude/x", ""),
        ):
            out, _ = run_hook({
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "tool_response": {"stdout": stdout, "stderr": "",
                                  "interrupted": True, "isImage": False},
            })
            self.assertEqual(out.strip(), "", command)

    def test_nudge_when_interrupted_is_false(self):
        out, _ = run_hook({
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr create --fill"},
            "tool_response": {"stdout": "https://github.com/o/r/pull/7\n",
                              "stderr": "", "interrupted": False},
        })
        self.assertIn("#7", json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_silent_on_unrelated_command(self):
        out, _ = run_hook(bash_payload("git status", " M file"))
        self.assertEqual(out.strip(), "")

    def test_silent_on_non_bash_tool(self):
        out, _ = run_hook({"hook_event_name": "PostToolUse",
                           "tool_name": "Read",
                           "tool_input": {"file_path": "/x"},
                           "tool_response": "gh pr create"})
        self.assertEqual(out.strip(), "")

    def test_disabled_flag(self):
        out, _ = run_hook(bash_payload("gh pr create --fill",
                                       "https://github.com/o/r/pull/42"),
                          env={"PR_SENTINEL_DISABLE": "1"})
        self.assertEqual(out.strip(), "")

    def test_unparseable_input_defers(self):
        run_env = dict(os.environ)
        proc = subprocess.run(
            ["python3", str(SCRIPT)],
            input="not json", capture_output=True, text=True,
            env=run_env, timeout=15, check=False,
        )
        self.assertEqual(proc.stdout.strip(), "")
        self.assertEqual(proc.returncode, 0)

    def test_response_as_dict(self):
        out, _ = run_hook({
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr create --fill"},
            "tool_response": {"stdout": "https://github.com/o/r/pull/7\n",
                              "stderr": ""},
        })
        obj = json.loads(out)
        self.assertIn("#7", obj["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()


class LiveWatcherSuppression(unittest.TestCase):
    """A push to a PR this session is already watching must not produce a
    launch nudge: the running watcher re-reads the PR head every poll, so a
    second one only doubles the wake-ups."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _context(self, out):
        self.assertTrue(out.strip(), "expected additionalContext, got silence")
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_push_naming_a_watched_pr_is_told_not_to_relaunch(self):
        t = transcript_with_live_watcher(["42"], self.tmp.name)
        out, _ = run_hook(bash_payload(
            "git push", "https://github.com/o/r/pull/42\n", transcript=t))
        ctx = self._context(out)
        self.assertIn("ALREADY running", ctx)
        self.assertIn('TaskStop(task_id="bk42")', ctx)
        self.assertNotIn("Launch the PR Sentinel watcher", ctx)

    def test_push_naming_an_unwatched_pr_still_gets_the_launch_nudge(self):
        t = transcript_with_live_watcher(["42"], self.tmp.name,
                                         completed=["42"])
        out, _ = run_hook(bash_payload(
            "git push", "https://github.com/o/r/pull/42\n", transcript=t))
        self.assertIn("Launch the PR Sentinel watcher", self._context(out))

    def test_push_with_no_resolvable_number_names_the_live_prs(self):
        # The common shape: `git push` prints no PR URL, so the hook cannot tell
        # which PR this was. It names what is already watched and lets the
        # session decide, rather than asking for a launch unconditionally.
        t = transcript_with_live_watcher(["42", "43"], self.tmp.name)
        out, _ = run_hook(bash_payload("git push", "", transcript=t))
        ctx = self._context(out)
        self.assertIn("#42, #43", ctx)
        self.assertIn("do not launch a second watcher", ctx)

    def test_push_with_no_live_watcher_says_nothing_about_one(self):
        t = transcript_with_live_watcher([], self.tmp.name)
        out, _ = run_hook(bash_payload("git push", "", transcript=t))
        ctx = self._context(out)
        self.assertNotIn("already has a live watcher", ctx)
        self.assertIn("Launch the PR Sentinel watcher", ctx)

    def test_never_advises_restarting_a_running_watcher(self):
        # A live watcher re-reads the head SHA on every poll, so "restart it so
        # it tracks the latest push" was both wrong and the main source of
        # stacked watchers.
        for payload in (bash_payload("git push", ""),
                        bash_payload("gh pr create --fill",
                                     "https://github.com/o/r/pull/9\n")):
            out, _ = run_hook(payload)
            self.assertNotIn("restart it", self._context(out))

    def test_unreadable_transcript_falls_back_to_the_plain_nudge(self):
        out, _ = run_hook(bash_payload(
            "git push", "https://github.com/o/r/pull/42\n",
            transcript="/nonexistent/t.jsonl"))
        self.assertIn("Launch the PR Sentinel watcher", self._context(out))
