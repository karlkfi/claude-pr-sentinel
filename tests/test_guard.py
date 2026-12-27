#!/usr/bin/env python3
"""Tests for scripts/pr_sentinel_guard.py (the PreToolUse foreground-poll deny).

Run with: python3 -m unittest discover tests

Two layers:
  * Unit tests import the module and exercise the poll-shape classifier.
  * End-to-end tests invoke the plugin's entry point as a subprocess, feed it
    the hook stdin JSON, and assert the emitted deny decision (or silence /
    override). The entry point dispatches on `hook_event_name`, so every
    payload here carries the one a real PreToolUse call carries.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from importlib import util
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "pr-sentinel.py"
MODULE = REPO / "scripts" / "pr_sentinel_guard.py"
WATCHER = str((REPO / "scripts" / "pr-sentinel-watch.sh").resolve())

_spec = util.spec_from_file_location("pr_sentinel_guard", MODULE)
guard = util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def run_guard(payload, env=None):
    """Invoke the guard as a subprocess; return (stdout, stderr, returncode)."""
    run_env = dict(os.environ)
    run_env.setdefault("CLAUDE_PLUGIN_ROOT", "/opt/plugins/pr-sentinel")
    # Never leak a real override from the ambient environment into a test.
    run_env.pop("PR_SENTINEL_OVERRIDE", None)
    if env:
        run_env.update(env)
    proc = subprocess.run(
        ["python3", str(SCRIPT)],
        input=json.dumps(payload), capture_output=True, text=True,
        env=run_env, timeout=15, check=False,
    )
    return proc.stdout, proc.stderr, proc.returncode


def bash_payload(command, background=False, transcript=None, tool_use_id=None):
    tool_input = {"command": command}
    if background:
        tool_input["run_in_background"] = True
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": tool_input}
    if transcript:
        payload["transcript_path"] = transcript
    if tool_use_id:
        payload["tool_use_id"] = tool_use_id
    return payload


def monitor_payload(command, transcript=None):
    """A Monitor call as Claude Code hands it to a matcher that names Monitor.
    Under a bare `Bash` matcher it arrives as `Bash` with only the command and
    description (seen on 2.1.317 and later), so `hooks.json` has to name it."""
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Monitor",
               "tool_input": {"command": command, "description": "d",
                              "timeout_ms": 1800000}}
    if transcript:
        payload["transcript_path"] = transcript
    return payload


def transcript_with_live_watcher(pr, tmpdir, task_id="bk1", completed=False,
                                 tool_id="toolu_w", started=True):
    """A synthetic transcript in which this session launched a watcher on `pr`
    as a background task — still running unless `completed`.

    `started=False` writes only the launch's own `tool_use` entry, with no
    result and so no task id: what the transcript looks like from inside the
    PreToolUse hook deciding that very launch, since the harness writes the
    entry before running the hook."""
    entries = [
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": tool_id, "name": "Bash",
             "input": {"command": f'bash "{WATCHER}" {pr}',
                       "run_in_background": True}}]}},
    ]
    if started:
        entries.append(
            {"type": "user", "toolUseResult": {"backgroundTaskId": task_id},
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": tool_id,
                  "content":
                      f"Command running in background with ID: {task_id}."}]}})
    if completed:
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


class ClassifyPollUnit(unittest.TestCase):
    def test_gh_pr_checks_watch(self):
        self.assertEqual(guard.classify_poll("gh pr checks --watch"),
                         "gh_pr_checks_watch")
        self.assertEqual(guard.classify_poll("gh pr checks 12 --watch"),
                         "gh_pr_checks_watch")
        self.assertEqual(guard.classify_poll("gh pr checks -w"),
                         "gh_pr_checks_watch")
        # env prefix and trailing chain don't hide it
        self.assertEqual(
            guard.classify_poll("GH_TOKEN=x gh pr checks --watch && echo ok"),
            "gh_pr_checks_watch")

    def test_gh_run_watch(self):
        self.assertEqual(guard.classify_poll("gh run watch"), "gh_run_watch")
        self.assertEqual(guard.classify_poll("gh run watch 999"), "gh_run_watch")
        self.assertEqual(guard.classify_poll("GH_TOKEN=x gh run watch 3"),
                         "gh_run_watch")

    def test_sleep_loops(self):
        self.assertEqual(
            guard.classify_poll("while true; do sleep 5; gh pr checks; done"),
            "sleep_loop")
        self.assertEqual(
            guard.classify_poll("until gh pr checks; do sleep 10; done"),
            "sleep_loop")
        self.assertEqual(
            guard.classify_poll(
                "until ! gh run view -q .status | grep -q completed; "
                "do sleep 15; done"),
            "sleep_loop")
        # `gh` inside a command substitution — the tokenizer hands that back as
        # one opaque token, so the subject check reads the raw string (#36)
        self.assertEqual(
            guard.classify_poll(
                'until [ "$(gh run view 7 --json status --jq .status)" '
                '= "completed" ]; do sleep 30; done'),
            "sleep_loop")
        self.assertEqual(
            guard.classify_poll(
                "until /usr/local/bin/gh pr checks; do sleep 10; done"),
            "sleep_loop")

    def test_sleep_loops_on_non_gh_subjects_pass(self):
        """A poll loop this plugin has no claim on — nothing about it is CI
        (#36)."""
        for cmd in (
            "until curl -sS https://example.test/versions.json "
            "| grep -q '1.3.0'; do sleep 20; done",
            "until [ -f build/done ]; do sleep 5; done",
            "while ! nc -z localhost 8080; do sleep 1; done",
            # 'gh' as a filename fragment is not a `gh` invocation
            "until [ -f out.gh ]; do sleep 5; done",
        ):
            self.assertIsNone(guard.classify_poll(cmd), cmd)

    def test_non_poll_commands_pass(self):
        # gh status reads that DON'T block
        self.assertIsNone(guard.classify_poll("gh pr checks"))
        self.assertIsNone(guard.classify_poll("gh pr checks 12"))
        self.assertIsNone(guard.classify_poll("gh run list"))
        self.assertIsNone(guard.classify_poll("gh run view 12"))
        self.assertIsNone(guard.classify_poll("gh pr view 12"))
        # the watcher launch itself must never be denied
        self.assertIsNone(
            guard.classify_poll('bash scripts/pr-sentinel-watch.sh 42'))
        # a bare sleep is not a poll loop (too fuzzy to deny)
        self.assertIsNone(guard.classify_poll("sleep 5"))
        # loop keyword without sleep, or sleep-word only in a string
        self.assertIsNone(
            guard.classify_poll("while read line; do echo $line; done < file"))
        self.assertIsNone(guard.classify_poll("echo 'while you sleep'"))
        self.assertIsNone(guard.classify_poll("git status"))
        self.assertIsNone(guard.classify_poll(""))


class NewlineSeparatorUnit(unittest.TestCase):
    r"""A bare newline separates two simple commands.

    Listing `\n` in `punctuation_chars` is not on its own enough: shlex's
    default `whitespace` holds `\n` too and eats it first, gluing the two
    commands into one so neither `is_pr_create` nor the poll classifier ever
    sees the second one's leading word. Every assertion here fails without the
    `lex.whitespace` line in `simple_commands`.
    """

    def test_newline_splits_simple_commands(self):
        self.assertEqual(
            guard.simple_commands("echo hi\ngh pr create --fill"),
            [["echo", "hi"], ["gh", "pr", "create", "--fill"]])

    def test_pr_create_after_a_heredoc_is_seen(self):
        """How an agent actually composes a PR: write the body to a file, then
        open the PR on the next line."""
        self.assertTrue(guard.is_pr_create(
            "cat > /tmp/body.md <<'EOF'\n"
            "Fixes the thing.\n"
            "EOF\n"
            "gh pr create --title t --body-file /tmp/body.md"))

    def test_a_heredoc_body_line_is_not_a_command(self):
        """Q30: once the newline separated, every line of a body the command
        merely writes arrived in command position, so a PR body quoting the
        bare command in a fenced block earned an overlap deny. The tokenizer
        consumes the body to its delimiter; `tests/test_tokenize.py` owns the
        rest of that behaviour."""
        self.assertFalse(guard.is_pr_create(
            "cat > /tmp/b.md <<'EOF'\n"
            "gh pr create is what an agent runs here\n"
            "EOF\n"
            "git status"))

    def test_a_prose_mention_in_a_heredoc_is_not_a_command(self):
        """These never matched, even before the body was consumed: only a line
        whose leading tokens are the command reached a classifier. Kept as the
        lower bound, so a future tokenizer change that over-matches fails here
        rather than in the deny."""
        for body in ("The gh pr create call was allowed.",
                     "- the gh pr create guard missed it",
                     "$ gh pr create --fill",
                     "Run `gh pr create` to open it."):
            self.assertFalse(
                guard.is_pr_create("cat > /tmp/b.md <<'EOF'\n"
                                   + body + "\nEOF\ngit status"), body)

    def test_poll_after_a_newline_is_classified(self):
        self.assertEqual(guard.classify_poll("echo starting\ngh run watch 5"),
                         "gh_run_watch")


    def test_a_poll_after_a_comment_is_classified(self):
        for command in ("true # note\ngh run watch 5",
                        "# it's a note\ngh run watch 5",
                        "echo a#b; gh run watch 5",
                        "[ $# -gt 0 ]; gh run watch 5"):
            self.assertEqual(guard.classify_poll(command), "gh_run_watch", command)
        for command in ("true # gh run watch 5", "true; # gh run watch 5\nls",
                        "# gh run watch 5"):
            self.assertIsNone(guard.classify_poll(command), command)


class ReservedWordCdUnit(unittest.TestCase):
    """Where a `gh pr create` runs when a `cd` before it sits behind a reserved
    word (Q73). A branch or loop body may never run, so it names nowhere."""

    def test_a_cd_that_always_runs_moves_the_create(self):
        for cmd in ("if cd /b; then gh pr create; fi",
                    "{ cd /b; }; gh pr create",
                    "while cd /b; do gh pr create; break; done",
                    # Q97: the create runs only if its body did, `cd` included.
                    "if c; then cd /b; gh pr create; fi",
                    "case x in x) cd /b; gh pr create;; esac",
                    "A=(); cd /b; gh pr create",
                    "c && { :; cd /b; gh pr create; }"):
            self.assertEqual(guard.pr_create_cwd("/a", cmd), "/b", cmd)

    def test_a_cd_that_may_not_run_names_nowhere(self):
        for cmd in ("if c; then cd /b; fi; gh pr create",
                    "if c; then :; else cd /b; fi; gh pr create",
                    "for d in x; do cd /b; done; gh pr create",
                    "function f { cd /b; }; f; gh pr create",
                    # Q97: a `cd` later in the body carries no reserved word.
                    "if c; then :; cd /b; fi; gh pr create",
                    "if c; then :; cd /b; else gh pr create; fi",
                    "for d in x; do :; cd /b; done; gh pr create",
                    "c && { :; cd /b; }; gh pr create",
                    "case x in y) cd /b;; esac; gh pr create",
                    "case x in y) cd /b;; x) gh pr create;; esac",
                    "case x in y) cd /b;& z) gh pr create;; esac",
                    "function f { :; cd /b; }; f; gh pr create",
                    "f() { :; cd /b; }; gh pr create; f",
                    "f()\n{ :; cd /b; }\ngh pr create; f",
                    "coproc if c; then :; cd /b; gh pr create; fi"):
            self.assertIsNone(guard.pr_create_cwd("/a", cmd), cmd)

    def test_a_cd_in_a_function_never_called_does_not_move(self):
        """Q87: bash runs nothing in the body, so the create runs where it was."""
        for cmd in ("function f { cd /b; }; gh pr create",
                    "f() { cd /b; }; gh pr create"):
            self.assertEqual(guard.pr_create_cwd("/a", cmd), "/a", cmd)


class CdShellUnit(unittest.TestCase):
    """Where a `gh pr create` runs when a `cd` before it may not have run, or
    ran in another shell (Q101). An unknown directory declines the check."""

    MOVES = (
        "cd /b; {create}",
        "cd /b && {create} | cat",
        "cd /b && {create} &\nwait",
        "cd /b 2>&1 && {create}",
        "cd /b &>/dev/null; {create}",
        "cd /b || exit; {create}",
        "true && cd /b && {create}",
        "true | cat; cd /b && {create}",
        "true & cd /b && {create}",
        "cd /b; true & {create}",
        "true |\ncat\ncd /b && {create}",
        "T=$(true | cat); cd /b && {create}",
        "cd /b && T=$(true | cat) && {create}",
        "cd /b && ( {create} )",
        "( cd /b && {create} )",
        "( cd /b && {create} | cat )",
        "true | { cd /b; {create}; }",
        "{ cd /b; {create}; } | cat",
        "{ true | cat; }; cd /b; {create}",
        "(case x in x) cd /b; {create};; esac)",
        "cd /b && cat <<'EOF'\n(a) | b & c\nEOF\n{create}",
        "pushd /b >/dev/null && {create}",
    )
    STAYS = (
        "false && cd /b; {create}",
        "true || cd /b; {create}",
        "false && cd /b || {create}",
        "(cd /b); {create}",
        "(cd /b) && {create}",
        "(cd /b; true); {create}",
        "T=$(cd /b\ntrue | cat); {create}",
        "( (cd /b); {create} )",
        "T=$(cd /b); {create}",
        "cat <(cd /b) && {create}",
        "true | cd /b; {create}",
        "true |\ncd /b\n{create}",
        "true |& cd /b; {create}",
        "cd /b | cat; {create}",
        "cd /b 2>/dev/null | cat && {create}",
        "true | { cd /b; }; {create}",
        "{ cd /b; } | cat; {create}",
        "{ :; cd /b; } 2>&1 | cat; {create}",
        "if true; then :; fi | { cd /b; }; {create}",
        "cd /b & {create}",
        "true; cd /b && true & {create}",
        "cd /b &&\ntrue & {create}",
        "cd /b && case y in x) ;; esac & {create}",
        "pushd /b; pushd +1; {create}",
        "{ cd /b; } & {create}",
        "if (cd /b); then {create}; fi",
        "if true | cd /b; then {create}; fi",
        "(case x in x) cd /b;; esac); {create}",
        "(case x in (x) cd /b;; esac); {create}",
    )

    def cwd(self, template):
        return guard.pr_create_cwd(
            "/a", template.replace("{create}", "gh pr create --fill"))

    def test_a_cd_in_the_creates_own_shell_moves_it(self):
        for template in self.MOVES:
            self.assertEqual(self.cwd(template), "/b", template)

    def test_a_cd_that_does_not_move_the_create_names_nowhere(self):
        for template in self.STAYS:
            self.assertIsNone(self.cwd(template), template)

    def test_a_popd_names_nowhere(self):
        self.assertIsNone(self.cwd("pushd /b && popd && {create}"))

    def test_a_pushd_or_popd_with_n_moves_nothing(self):
        self.assertEqual(self.cwd("pushd -n /b && {create}"), "/a")
        self.assertEqual(self.cwd("pushd /b && popd -n && {create}"), "/b")

    def test_a_pushd_drops_the_branch_a_checkout_before_it_named(self):
        self.assertEqual(guard.pr_create_head(
            "git checkout x && pushd /b && gh pr create"), "")

    def test_bash_agrees(self):
        """bash is the oracle for both tables: it prints where each runs."""
        if subprocess.run(["bash", "-c", "((BASH_VERSINFO[0] >= 4))"],
                          check=False).returncode:
            self.skipTest("needs bash 4+ for `|&`")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            a, b, out = (os.path.join(tmp, name) for name in ("a", "b", "out"))
            os.mkdir(a)
            os.mkdir(b)
            for templates, want in ((self.MOVES, b), (self.STAYS, a)):
                for template in templates:
                    script = template.replace("/b", b).replace(
                        "{create}", "pwd > " + out)
                    subprocess.run(["bash", "--norc", "-c", script + "\nwait"],
                                   cwd=a, capture_output=True, timeout=30)
                    with open(out) as fh:
                        self.assertEqual(fh.read().strip(), want, template)
                    os.remove(out)


class InlineOverrideUnit(unittest.TestCase):
    """The inline `PR_SENTINEL_OVERRIDE=<reason>` prefix — the only form of the
    escape hatch a session can reach from inside a Bash call."""

    def test_prefix_on_the_poll_itself(self):
        self.assertEqual(
            guard.inline_override('PR_SENTINEL_OVERRIDE=one-off gh run watch 5'),
            "one-off")
        # quoted multi-word reason
        self.assertEqual(
            guard.inline_override(
                'PR_SENTINEL_OVERRIDE="format probe on a finished run" '
                'gh run watch 5'),
            "format probe on a finished run")

    def test_prefix_survives_chains_redirects_and_keywords(self):
        for cmd in (
            'mkdir -p out && PR_SENTINEL_OVERRIDE=why gh run watch 5 > out/x',
            'PR_SENTINEL_OVERRIDE=why gh run watch 5 2>&1 | head -5',
            'GH_TOKEN=x PR_SENTINEL_OVERRIDE=why gh pr checks --watch',
            'until gh pr checks; do PR_SENTINEL_OVERRIDE=why sleep 20; done',
        ):
            self.assertEqual(guard.inline_override(cmd), "why", cmd)

    def test_non_prefix_occurrences_do_not_count(self):
        for cmd in (
            'echo PR_SENTINEL_OVERRIDE=x && gh run watch 5',
            'gh run watch 5 --repo o/PR_SENTINEL_OVERRIDE=x',
            'PR_SENTINEL_OVERRIDE= gh run watch 5',      # empty value
            'PR_SENTINEL_OVERRIDE="  " gh run watch 5',  # whitespace-only
            'gh run watch 5',
        ):
            self.assertEqual(guard.inline_override(cmd), "", cmd)


class OverrideAdvice(unittest.TestCase):
    """Q85: the override form the deny advises has to be one bash runs, and
    one the guard then reads; the form it used to advise is neither."""

    OLD = ('PR_SENTINEL_OVERRIDE="why" while :; do gh pr checks 9; '
           'sleep 30; done')

    @classmethod
    def setUpClass(cls):
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("needs bash")

    def parses(self, command):
        """Whether bash accepts `command`, read with `-n` so nothing runs."""
        return subprocess.run([self.bash, "-n", "-c", command],
                              capture_output=True).returncode == 0

    def advised(self, shape, command):
        example = re.search(r'gh command itself: (.*?)\. Inside',
                            guard.build_reason(shape)).group(1)
        return (example.replace("…", ":").replace("<PR>", "9")
                .replace("<command>", command))

    def test_the_advised_forms_parse_and_override(self):
        for shape, command in (("sleep_loop", ""),
                               ("gh_run_watch", "gh run watch 5"),
                               ("gh_pr_checks_watch", "gh pr checks 9 --watch")):
            advised = self.advised(shape, command)
            self.assertTrue(self.parses(advised), advised)
            self.assertEqual(guard.inline_override(advised), "why this once",
                             advised)
            self.assertIsNotNone(guard.classify_poll(advised), advised)

    def test_the_old_loop_advice_does_not_parse_and_is_denied(self):
        self.assertFalse(self.parses(self.OLD))
        self.assertEqual(guard.inline_override(self.OLD), "")
        out, _, _ = run_guard(bash_payload(self.OLD))
        hso = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn("while …; do PR_SENTINEL_OVERRIDE=",
                      hso["permissionDecisionReason"])

    def test_a_prefix_bash_rejects_does_not_count(self):
        for command in (
                'PR_SENTINEL_OVERRIDE=why until gh pr checks 9; do sleep 1; done',
                'PR_SENTINEL_OVERRIDE=why if true; then gh run watch 5; fi',
                'PR_SENTINEL_OVERRIDE=why for i in 1; do gh run watch 5; done',
                'PR_SENTINEL_OVERRIDE=why { gh run watch 5; }',
                # Q96: `(` is an operator to the tokenizer, not a word.
                'PR_SENTINEL_OVERRIDE=why (gh pr checks 5 --watch)',
                'A=1 PR_SENTINEL_OVERRIDE=why ( gh run watch 5 )',
                'PR_SENTINEL_OVERRIDE=why > out (gh run watch 5)',
                'PR_SENTINEL_OVERRIDE=why > out 2> err (gh run watch 5)',
                'PR_SENTINEL_OVERRIDE=why > out A=1 (gh run watch 5)',
                'true && PR_SENTINEL_OVERRIDE=why (gh run watch 5)',
                'if true; then PR_SENTINEL_OVERRIDE=why (gh run watch 5); fi'):
            self.assertFalse(self.parses(command), command)
            self.assertEqual(guard.inline_override(command), "", command)

    def test_a_prefix_in_the_loop_condition_counts(self):
        """The advice's second form, for a loop whose body has no gh."""
        command = ('while ! PR_SENTINEL_OVERRIDE=why gh pr checks 9; '
                   'do sleep 30; done')
        self.assertIn("while ! PR_SENTINEL_OVERRIDE=",
                      guard.build_reason("sleep_loop"))
        self.assertTrue(self.parses(command))
        self.assertEqual(guard.inline_override(command), "why")

    def test_a_statement_before_the_loop_still_counts(self):
        """bash runs it, and it states the reason; the advice does not name it."""
        for command in (
                'PR_SENTINEL_OVERRIDE=why; while :; do gh pr checks 9; '
                'sleep 30; done',
                'PR_SENTINEL_OVERRIDE=why; (gh run watch 5)',
                'PR_SENTINEL_OVERRIDE=why;(gh run watch 5)',
                'PR_SENTINEL_OVERRIDE=why\n(gh run watch 5)',
                'PR_SENTINEL_OVERRIDE=why && (gh run watch 5)',
                'PR_SENTINEL_OVERRIDE=why > out; (gh run watch 5)'):
            self.assertTrue(self.parses(command), command)
            self.assertEqual(guard.inline_override(command), "why", command)

    def test_a_paren_that_opens_no_subshell_keeps_the_prefix(self):
        for command in (
                'PR_SENTINEL_OVERRIDE=why gh run watch $(cat id)',
                'PR_SENTINEL_OVERRIDE=why ID=$(cat id) gh run watch 5',
                'PR_SENTINEL_OVERRIDE=why IDS=(5 6) gh run watch 5',
                'PR_SENTINEL_OVERRIDE=why gh run watch 5 > $(cat name)',
                'PR_SENTINEL_OVERRIDE=why gh run watch 5 > >(tee log)',
                # The tokenizer does not nest these quotes, so `map` or `f`
                # reads as a word in front of a `(`.
                'PR_SENTINEL_OVERRIDE=why gh run watch "$(gh x --jq "map(.id)")"',
                'PR_SENTINEL_OVERRIDE=why gh run watch "$(gh x -f "q=a f(x)")"',
                'PR_SENTINEL_OVERRIDE=why gh pr create --body "$(cat <<\'E\'\n'
                'Handles "f(x)".\nE\n)"',
                'PR_SENTINEL_OVERRIDE=why ID="$(gh x --jq "map(.id)")" gh run watch 5',
                'PR_SENTINEL_OVERRIDE=why ID="`gh x --jq "map(.id)"`" gh run watch 5',
                'PR_SENTINEL_OVERRIDE=why > "$(f "g(x)")" gh run watch 5',
                'PR_SENTINEL_OVERRIDE=why > out gh run watch "$(gh x --jq "map(.id)")"',
                '(PR_SENTINEL_OVERRIDE=why gh run watch 5)'):
            self.assertTrue(self.parses(command), command)
            self.assertEqual(guard.inline_override(command), "why", command)


class WatcherLaunchUnit(unittest.TestCase):
    """The airtight, fail-safe watcher-launch matcher behind the auto-allow."""

    def setUp(self):
        self._saved = os.environ.get("CLAUDE_PLUGIN_ROOT")
        os.environ["CLAUDE_PLUGIN_ROOT"] = str(REPO)

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("CLAUDE_PLUGIN_ROOT", None)
        else:
            os.environ["CLAUDE_PLUGIN_ROOT"] = self._saved

    def test_exact_launch_matches(self):
        self.assertTrue(guard.is_watcher_launch(f"bash {WATCHER} 42"))
        # quoted path (the form the PostToolUse nudge emits) still matches
        self.assertTrue(guard.is_watcher_launch(f'bash "{WATCHER}" 6'))
        # a relative path that resolves to the same file matches (realpath, not
        # string, comparison)
        self.assertTrue(guard.is_watcher_launch(
            "bash scripts/../scripts/pr-sentinel-watch.sh 6"))

    def test_near_misses_never_match(self):
        cases = [
            f"bash {WATCHER} 6 --force",          # extra trailing arg
            f"bash {WATCHER}",                     # missing PR number
            f"bash {WATCHER} abc",                 # non-digit PR
            f"bash {WATCHER} 0",                   # zero is not a valid PR
            f"bash {WATCHER} -6",                  # negative / flag-shaped
            f"bash {WATCHER} 6; rm -rf /",         # chained command
            f"bash {WATCHER} 6 && echo hi",        # chained command
            f"bash {WATCHER} 6 | tee log",         # pipe
            f"bash {WATCHER} 6 > /tmp/x",          # redirect
            f"bash {WATCHER} $(echo 6)",           # command substitution
            f"bash {WATCHER} `echo 6`",            # backtick substitution
            f"bash {WATCHER} 6 &",                 # background operator
            f"sh {WATCHER} 6",                     # not bash
            f"bash {REPO}/scripts/pr_sentinel_hook.py 6",   # different script
            f"bash {WATCHER}-evil 6",              # look-alike path
            "bash /opt/other/pr-sentinel-watch.sh 6",       # unrelated path
            f"bash {WATCHER}* 6",                  # glob
        ]
        for cmd in cases:
            self.assertFalse(guard.is_watcher_launch(cmd), cmd)

    def test_own_env_prefix_matches(self):
        """`PR_SENTINEL_*` is the only per-launch route to a setting like
        WATCH_UNTIL: one machine runs orchestrator and worker sessions wanting
        different values, and every settings file is shared."""
        self.assertEqual(
            guard.watcher_launch_pr(
                f"PR_SENTINEL_WATCH_UNTIL=closed bash {WATCHER} 42"), "42")
        # several, and the URL form, still resolve to the same PR
        self.assertEqual(
            guard.watcher_launch_pr(
                f"PR_SENTINEL_WATCH_UNTIL=closed PR_SENTINEL_INTERVAL=30 "
                f'bash "{WATCHER}" https://github.com/o/r/pull/42'), "42")
        # the namespace is matched by pattern, so a knob added later works
        # without touching this file
        self.assertEqual(
            guard.watcher_launch_pr(
                f"PR_SENTINEL_FUTURE_KNOB=x bash {WATCHER} 42"), "42")

    def test_foreign_env_prefix_never_matches(self):
        """The strip is this plugin's namespace and nothing else. Whatever
        survives it runs unprompted, so a blanket strip would auto-allow
        arbitrary code: bash sources BASH_ENV before the script body, leaving
        argv[1]'s realpath check intact and irrelevant."""
        cases = [
            f"BASH_ENV=/tmp/evil.sh bash {WATCHER} 6",   # sourced before body
            f"PATH=/tmp/evil bash {WATCHER} 6",          # hijacks gh/sed/tr
            f"LD_PRELOAD=/tmp/e.so bash {WATCHER} 6",    # injected into libc
            f"GH_TOKEN=secret bash {WATCHER} 6",         # unrelated namespace
            # mixed, either order: a foreign name stops the strip where it
            # stands and the token count then refuses the launch
            f"BASH_ENV=/tmp/e.sh PR_SENTINEL_WATCH_UNTIL=closed "
            f"bash {WATCHER} 6",
            f"PR_SENTINEL_WATCH_UNTIL=closed BASH_ENV=/tmp/e.sh "
            f"bash {WATCHER} 6",
            # lowercase is a different variable; the watcher reads the
            # uppercase name, so this is a foreign assignment
            f"pr_sentinel_watch_until=closed bash {WATCHER} 6",
            # a substitution in the value is caught before the strip runs
            f"PR_SENTINEL_INTERVAL=$(evil) bash {WATCHER} 6",
            # the prefix does not excuse any other near miss
            f"PR_SENTINEL_WATCH_UNTIL=closed sh {WATCHER} 6",
            f"PR_SENTINEL_WATCH_UNTIL=closed bash {WATCHER} 6 --force",
            f"PR_SENTINEL_WATCH_UNTIL=closed bash {WATCHER}-evil 6",
        ]
        for cmd in cases:
            self.assertFalse(guard.is_watcher_launch(cmd), cmd)


class GuardEndToEnd(unittest.TestCase):
    def _assert_deny(self, out, shape_hint):
        obj = json.loads(out)
        hso = obj["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        reason = hso["permissionDecisionReason"]
        self.assertIn("pr-sentinel-watch.sh", reason)
        self.assertIn("background", reason.lower())
        self.assertIn("PR_SENTINEL_OVERRIDE", reason)
        self.assertIn(shape_hint, reason)
        return reason

    def test_deny_gh_pr_checks_watch(self):
        out, _, _ = run_guard(bash_payload("gh pr checks --watch"))
        reason = self._assert_deny(out, "gh pr checks --watch")
        self.assertIn("/opt/plugins/pr-sentinel", reason)  # CLAUDE_PLUGIN_ROOT

    def test_deny_gh_run_watch(self):
        out, _, _ = run_guard(bash_payload("gh run watch 5"))
        self._assert_deny(out, "gh run watch")

    def test_deny_poll_after_a_newline(self):
        """A newline separates the poll from whatever preceded it. Without the
        split the guard reads one command whose leading word is `echo` and
        falls open on the poll behind it."""
        out, _, _ = run_guard(bash_payload("echo starting\ngh run watch 5"))
        self.assertNotEqual(out.strip(), "",
                            "guard fell silent on a poll behind a newline")
        self._assert_deny(out, "gh run watch")

    def test_deny_sleep_loop(self):
        out, _, _ = run_guard(
            bash_payload("until gh pr checks; do sleep 20; done"))
        self._assert_deny(out, "poll loop")

    def test_override_downgrades_to_allow(self):
        # A non-empty override defers (emits nothing) so the command proceeds
        # under the normal permission system.
        out, _, rc = run_guard(bash_payload("gh pr checks --watch"),
                               env={"PR_SENTINEL_OVERRIDE": "flaky infra once"})
        self.assertEqual(out.strip(), "")
        self.assertEqual(rc, 0)

    def test_inline_override_downgrades_to_allow(self):
        # The form the deny message names, with nothing in the environment.
        for cmd in (
            'PR_SENTINEL_OVERRIDE="one-off format probe" gh run watch 5',
            'mkdir -p out && PR_SENTINEL_OVERRIDE=why gh run watch 5 > out/x',
        ):
            out, _, rc = run_guard(bash_payload(cmd))
            self.assertEqual(out.strip(), "", cmd)
            self.assertEqual(rc, 0)

    def test_deny_names_the_backgrounded_fallback(self):
        # The remedy for a run with no PR to watch (#36).
        out, _, _ = run_guard(bash_payload("gh run watch 5"))
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("no PR to watch", reason)
        self.assertIn("run_in_background", reason)
        # Bounded, and not "this same command": foreground-guard refuses an
        # unbounded watch or a poll loop in the background too.
        self.assertIn("timeout <seconds> gh run watch <run-id> --exit-status",
                      reason)
        self.assertIn("timeout <seconds> bash -c '<loop>'", reason)
        self.assertIn("Monitor", reason)
        self.assertNotIn("re-run this same command", reason)

    def test_deny_names_the_inline_prefix_form(self):
        out, _, _ = run_guard(bash_payload("gh run watch 5"))
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("inline", reason)
        self.assertIn("PR_SENTINEL_OVERRIDE=<reason>", reason)

    def test_override_empty_still_denies(self):
        out, _, _ = run_guard(bash_payload("gh run watch"),
                              env={"PR_SENTINEL_OVERRIDE": ""})
        self.assertEqual(json.loads(out)["hookSpecificOutput"]
                         ["permissionDecision"], "deny")

    def test_silent_on_non_poll_command(self):
        out, _, rc = run_guard(bash_payload("gh pr checks"))
        self.assertEqual(out.strip(), "")
        self.assertEqual(rc, 0)

    def test_silent_on_watcher_launch(self):
        out, _, _ = run_guard(
            bash_payload('bash "$CLAUDE_PLUGIN_ROOT/scripts/pr-sentinel-watch.sh" 42'))
        self.assertEqual(out.strip(), "")

    def test_silent_on_non_bash_tool(self):
        out, _, _ = run_guard({"hook_event_name": "PreToolUse",
                               "tool_name": "Read",
                               "tool_input": {"file_path": "/x"}})
        self.assertEqual(out.strip(), "")

    def test_unparseable_input_defers(self):
        run_env = dict(os.environ)
        run_env.pop("PR_SENTINEL_OVERRIDE", None)
        proc = subprocess.run(
            ["python3", str(SCRIPT)],
            input="not json", capture_output=True, text=True,
            env=run_env, timeout=15, check=False,
        )
        self.assertEqual(proc.stdout.strip(), "")
        self.assertEqual(proc.returncode, 0)

    def test_debug_reraises_on_bad_input_shape(self):
        # tool_input is a string, not a dict -> .get would raise; DEBUG=1
        # surfaces it instead of failing open.
        run_env = dict(os.environ)
        run_env.pop("PR_SENTINEL_OVERRIDE", None)
        run_env["PR_SENTINEL_DEBUG"] = "1"
        proc = subprocess.run(
            ["python3", str(SCRIPT)],
            input=json.dumps({"hook_event_name": "PreToolUse",
                              "tool_name": "Bash", "tool_input": "oops"}),
            capture_output=True, text=True, env=run_env, timeout=15, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Traceback", proc.stderr)


class BackgroundedCallsEndToEnd(unittest.TestCase):
    """`run_in_background` is the harness's own signal that the call can't
    block the session — the harm the deny names. So it defers (#36)."""

    def test_backgrounded_polls_are_not_denied(self):
        for cmd in (
            "gh run watch 5 --exit-status",
            "timeout 600 gh run watch 5 --exit-status",
            "gh pr checks --watch",
            'until [ "$(gh run view 7 --json status --jq .status)" '
            '= "completed" ]; do sleep 30; done',
        ):
            out, _, rc = run_guard(bash_payload(cmd, background=True))
            self.assertEqual(out.strip(), "", cmd)
            self.assertEqual(rc, 0)

    def test_same_command_in_the_foreground_still_denies(self):
        # The second is the form the deny's own advice names, for a background
        # task: in the foreground it blocks the session until the timeout.
        for cmd in ("gh run watch 5 --exit-status",
                    "timeout 600 gh run watch 5 --exit-status"):
            out, _, _ = run_guard(bash_payload(cmd))
            self.assertEqual(json.loads(out)["hookSpecificOutput"]
                             ["permissionDecision"], "deny", cmd)

    def test_falsey_background_flag_still_denies(self):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": "gh run watch 5",
                                  "run_in_background": False}}
        out, _, _ = run_guard(payload)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]
                         ["permissionDecision"], "deny")


class MonitorCallsEndToEnd(unittest.TestCase):
    """A Monitor runs off the main thread and reports on its own, so it is
    detached like a backgrounded Bash call and loses only the poll deny."""

    POLL = ('while true; do s=$(gh run list --repo owner/repo --commit abc123 '
            '--json status --jq ".[].status" 2>/dev/null || true); '
            'if ! printf "%s\\n" "$s" | grep -qv completed; then '
            'printf "%s\\n" "$s"; break; fi; sleep 30; done')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_monitor_poll_is_not_denied(self):
        out, _, rc = run_guard(monitor_payload(self.POLL))
        self.assertEqual(out.strip(), "")
        self.assertEqual(rc, 0)

    def test_the_same_loop_in_a_foreground_bash_call_still_denies(self):
        out, _, _ = run_guard(bash_payload(self.POLL))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]
                         ["permissionDecision"], "deny")

    def test_duplicate_watcher_in_a_monitor_is_still_denied(self):
        t = transcript_with_live_watcher("7", self.tmp.name)
        out, _, _ = run_guard(
            monitor_payload(f'bash "{WATCHER}" 7', transcript=t),
            env={"CLAUDE_PLUGIN_ROOT": str(REPO)})
        self.assertTrue(out.strip(), "expected a decision, got silence")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]
                         ["permissionDecision"], "deny")

    def test_websocket_monitor_has_no_command_and_defers(self):
        out, _, rc = run_guard({
            "hook_event_name": "PreToolUse", "tool_name": "Monitor",
            "tool_input": {"ws": {"url": "wss://example.com/s"},
                           "description": "d", "timeout_ms": 1000}})
        self.assertEqual(out.strip(), "")
        self.assertEqual(rc, 0)


class AutoAllowEndToEnd(unittest.TestCase):
    """The PreToolUse auto-allow for the plugin's own watcher launch."""

    def _run(self, command, env=None):
        run_env = {"CLAUDE_PLUGIN_ROOT": str(REPO)}
        if env:
            run_env.update(env)
        return run_guard(bash_payload(command), env=run_env)

    def _assert_allow(self, out):
        hso = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "allow")
        self.assertIn("PR_SENTINEL_AUTOALLOW", hso["permissionDecisionReason"])

    def _assert_not_allow(self, out):
        """Either silence (defer) or a non-allow decision — never allow."""
        if out.strip():
            self.assertNotEqual(
                json.loads(out)["hookSpecificOutput"]["permissionDecision"],
                "allow")

    def test_exact_launch_is_allowed(self):
        out, _, rc = self._run(f'bash "{WATCHER}" 42')
        self._assert_allow(out)
        self.assertEqual(rc, 0)

    def test_url_launch_is_allowed(self):
        """The create-path nudge launches with the whole PR URL, so a session
        working two repos does not watch the wrong repo's PR of that number.
        The auto-allow has to accept that form, or the fix costs a base Bash
        prompt on every launch."""
        out, _, rc = self._run(
            f'bash "{WATCHER}" https://github.com/o/r/pull/42')
        self._assert_allow(out)
        self.assertEqual(rc, 0)

    def test_url_and_number_are_the_same_pr(self):
        """Both identifier forms normalise to the number, so the duplicate
        check cannot be side-stepped by launching one of each."""
        self.assertEqual(
            guard.watcher_launch_pr(
                f'bash "{WATCHER}" https://github.com/o/r/pull/42'),
            "42")
        self.assertEqual(
            guard.watcher_launch_pr(
                f'bash "{WATCHER}" https://github.com/o/r/pull/42/'),
            "42")

    def test_backgrounded_launch_is_still_allowed(self):
        # The launch the nudge names IS backgrounded — the auto-allow runs
        # before the backgrounded-call defer, so the prompt is still skipped.
        out, _, _ = run_guard(bash_payload(f'bash "{WATCHER}" 42', background=True),
                              env={"CLAUDE_PLUGIN_ROOT": str(REPO)})
        self._assert_allow(out)

    def test_autoallow_off_defers(self):
        for val in ("0", "false", "FALSE", ""):
            out, _, _ = self._run(f"bash {WATCHER} 42",
                                  env={"PR_SENTINEL_AUTOALLOW": val})
            self.assertEqual(out.strip(), "", val)

    def test_disable_suppresses_autoallow(self):
        out, _, _ = self._run(f"bash {WATCHER} 42",
                              env={"PR_SENTINEL_DISABLE": "1"})
        self.assertEqual(out.strip(), "")

    def test_near_misses_are_not_allowed(self):
        # extra arg, non-digit PR, chained rm, redirect, look-alike script,
        # sh not bash, command substitution — none may auto-allow.
        for cmd in (
            f"bash {WATCHER} 6 --force",
            f"bash {WATCHER} notanumber",
            f"bash {WATCHER} 6; rm -rf /",
            f"bash {WATCHER} 6 > /tmp/x",
            f"bash {REPO}/scripts/pr_sentinel_hook.py 6",
            f"sh {WATCHER} 6",
            f"bash {WATCHER} $(echo 6)",
            # URL near-misses: the match is anchored, so nothing may ride
            # along before or after a well-formed PR URL, and only github.com
            # over https counts.
            f"bash {WATCHER} https://github.com/o/r/pull/6/files",
            f"bash {WATCHER} https://evil.example/github.com/o/r/pull/6",
            f"bash {WATCHER} http://github.com/o/r/pull/6",
            f"bash {WATCHER} https://github.com/o/r/pull/0",
            f"bash {WATCHER} https://github.com/o/r/issues/6",
        ):
            out, _, _ = self._run(cmd)
            self._assert_not_allow(out)

    def test_override_does_not_block_autoallow(self):
        # The override escape hatch targets the deny; the watcher launch is
        # still auto-allowed (checked before override defers).
        out, _, _ = self._run(f"bash {WATCHER} 42",
                              env={"PR_SENTINEL_OVERRIDE": "x"})
        self._assert_allow(out)


if __name__ == "__main__":
    unittest.main()


class DuplicateWatcherDeny(unittest.TestCase):
    """A launch for a PR this session is already watching is denied, because a
    second watcher wakes the session twice for every event. The deny names the
    background task id so stopping the incumbent is one tool call."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _launch(self, pr=7):
        return f'bash "{WATCHER}" {pr}'

    def _run(self, command, transcript=None, env=None):
        # CLAUDE_PLUGIN_ROOT must name THIS checkout, or the launch does not
        # resolve to the plugin's own watcher and nothing recognises it.
        run_env = {"CLAUDE_PLUGIN_ROOT": str(REPO)}
        run_env.update(env or {})
        return run_guard(bash_payload(command, transcript=transcript),
                         env=run_env)

    def _decision(self, out):
        self.assertTrue(out.strip(), "expected a decision, got silence")
        return json.loads(out)["hookSpecificOutput"]

    def test_second_launch_is_denied(self):
        t = transcript_with_live_watcher("7", self.tmp.name)
        out, _, rc = self._run(self._launch(), transcript=t)
        self.assertEqual(rc, 0)
        d = self._decision(out)
        self.assertEqual(d["permissionDecision"], "deny")
        self.assertIn("#7", d["permissionDecisionReason"])
        self.assertIn('TaskStop(task_id="bk1")', d["permissionDecisionReason"])

    def test_first_launch_is_still_auto_allowed(self):
        t = transcript_with_live_watcher("7", self.tmp.name, completed=True)
        out, _, _ = self._run(self._launch(), transcript=t)
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")

    def test_a_different_pr_is_not_a_duplicate(self):
        t = transcript_with_live_watcher("7", self.tmp.name)
        out, _, _ = self._run(self._launch(8), transcript=t)
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")

    def test_unreadable_transcript_never_denies(self):
        out, _, _ = self._run(
            self._launch(), transcript="/nonexistent/transcript.jsonl")
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")

    def test_missing_transcript_path_never_denies(self):
        out, _, _ = self._run(self._launch())
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")

    def test_override_downgrades_the_duplicate_deny(self):
        t = transcript_with_live_watcher("7", self.tmp.name)
        # Inline, which is the only form a session can reach: OVERRIDE is in
        # this plugin's namespace, so the launch is a recognised shape and the
        # override downgrades the duplicate deny to the ordinary auto-allow —
        # the same outcome as the environment form below.
        out, _, _ = self._run(
            f'PR_SENTINEL_OVERRIDE=why bash "{WATCHER}" 7', transcript=t)
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")
        out, _, _ = self._run(self._launch(), transcript=t,
                              env={"PR_SENTINEL_OVERRIDE": "why"})
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")

    def test_prefixed_relaunch_is_still_a_duplicate(self):
        """The duplicate deny and the auto-allow read one function, so seeing
        past the prefix has to reach both. Before that, an env-prefixed
        relaunch skipped the incumbent check and started a second watcher."""
        t = transcript_with_live_watcher("7", self.tmp.name)
        out, _, _ = self._run(
            f'PR_SENTINEL_WATCH_UNTIL=closed bash "{WATCHER}" 7', transcript=t)
        self.assertEqual(self._decision(out)["permissionDecision"], "deny")
        # a foreign prefix is not a recognised launch shape at all, so it
        # defers to the base permission rather than being denied as a duplicate
        out, _, _ = self._run(
            f'BASH_ENV=/tmp/evil.sh bash "{WATCHER}" 7', transcript=t)
        self.assertEqual(out.strip(), "")

    def test_disabled_plugin_never_denies(self):
        t = transcript_with_live_watcher("7", self.tmp.name)
        out, _, _ = self._run(self._launch(), transcript=t,
                              env={"PR_SENTINEL_DISABLE": "1"})
        self.assertEqual(out.strip(), "")

    def test_duplicate_denied_even_with_autoallow_off(self):
        # The deny is about duplication, not about the permission prompt.
        t = transcript_with_live_watcher("7", self.tmp.name)
        out, _, _ = self._run(self._launch(), transcript=t,
                              env={"PR_SENTINEL_AUTOALLOW": "0"})
        self.assertEqual(self._decision(out)["permissionDecision"], "deny")

    def test_a_sessions_first_launch_is_not_its_own_duplicate(self):
        # The harness writes the in-flight Bash tool_use entry BEFORE running
        # this hook, so the transcript already names the launch under decision
        # and nothing else. It has no task id and can never get a completion,
        # so counting it live refused the first watcher and poisoned the read
        # for the rest of the session.
        t = transcript_with_live_watcher("7", self.tmp.name, started=False)
        out, _, _ = self._run(self._launch(), transcript=t)
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")

    def test_the_in_flight_tool_use_id_is_excluded_by_name(self):
        # The second half of the fix, isolated: the incumbent here HAS a task
        # id, so only naming the call under decision can clear it.
        t = transcript_with_live_watcher("7", self.tmp.name, tool_id="toolu_x")
        out, _, _ = run_guard(
            bash_payload(self._launch(), transcript=t,
                         tool_use_id="toolu_x"),
            env={"CLAUDE_PLUGIN_ROOT": str(REPO)})
        self.assertEqual(self._decision(out)["permissionDecision"], "allow")
        # ... and a DIFFERENT id leaves the incumbent standing.
        out, _, _ = run_guard(
            bash_payload(self._launch(), transcript=t,
                         tool_use_id="toolu_other"),
            env={"CLAUDE_PLUGIN_ROOT": str(REPO)})
        self.assertEqual(self._decision(out)["permissionDecision"], "deny")
