"""The shared bash tokenizer: heredoc bodies, and the two callers' agreement.

Dropping the bodies is the half with teeth. Before it, every line of a body
a command merely *writes* arrived in command position, so writing a fixture or
a PR body that quoted a command read as having run it — the guard denied a
`cat >` for the poll command inside its heredoc, and the nudge announced a push
that never happened.

The agreement corpus is the other half. This tokenizer exists as one module
because it used to exist as two that drifted; the corpus fails if they drift
again.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                os.pardir, 'scripts'))
import pr_sentinel_tokenize as tokenize   # noqa: E402
import pr_sentinel_guard as guard         # noqa: E402
import pr_sentinel_hook as hook           # noqa: E402


def _fixture_write(body):
    """The shape that started this: a session writing a case file whose lines
    are command strings."""
    return "cat > tests/fixtures/cases.txt <<'EOF'\n" + body + "\nEOF\ngit status"


class HeredocBodies(unittest.TestCase):
    def test_a_body_line_is_not_a_command(self):
        self.assertEqual(
            tokenize.simple_commands("cat > f <<'EOF'\ngit push\nEOF"),
            [['cat'], ['f'], ['EOF']])

    def test_the_command_after_a_heredoc_is_still_seen(self):
        """The body is dropped; the shell after it is not."""
        self.assertIn(
            ['gh', 'pr', 'create', '--body-file', 'body.md'],
            tokenize.simple_commands(
                "cat > body.md <<'EOF'\nmulti\nline body\nEOF\n"
                'gh pr create --body-file body.md'))

    def test_dash_delimiter_and_indented_terminator(self):
        self.assertNotIn(
            ['git', 'push'],
            tokenize.simple_commands('cat <<-EOF\n\tgit push\n\tEOF\ngit status'))

    def test_several_heredocs_on_one_line_consume_bodies_in_order(self):
        groups = tokenize.simple_commands(
            'cat <<A <<B\ngit push\nA\ngh pr create\nB\ngit status')
        self.assertNotIn(['git', 'push'], groups)
        self.assertNotIn(['gh', 'pr', 'create'], groups)
        self.assertIn(['git', 'status'], groups)

    def test_a_here_string_opens_no_body(self):
        """`<<<` is a here-string, a different token — the line after it is
        ordinary shell and must still classify."""
        self.assertIn(['git', 'push'],
                      tokenize.simple_commands('cat <<< word\ngit push'))

    def test_an_unterminated_delimiter_takes_the_rest(self):
        """Nothing after it can be attributed, so the caller defers."""
        self.assertNotIn(['git', 'push'],
                         tokenize.simple_commands("cat <<'EOF'\ngit push\n"))

    def test_a_terminator_needs_the_line_to_itself(self):
        self.assertNotIn(
            ['git', 'push'],
            tokenize.simple_commands("cat <<'EOF'\nEOF is not the end\ngit push\nEOF"))

    def body_of(self, command):
        """The `--body` value of the one `gh` command in `command`."""
        argv, = [g for g in tokenize.simple_commands(command) if g[0] == 'gh']
        return argv[argv.index('--body') + 1]

    def test_a_body_inside_double_quotes_is_kept_as_written(self):
        """The guard reads `Replaces #5` out of it."""
        body = 'Replaces #5.\nIt\'s "don\'t" and \\n `x` $(y)\n(gh pr create'
        for start, end in (("<<'EOF'\n", '\nEOF\n)'), ("<<-'EOF'\n", '\n\tEOF\n)'),
                           ("<<'EOF'\n", '\nEOF)')):
            self.assertEqual(
                self.body_of('gh pr create --title "it\'s" --body "$(cat '
                             + start + body + end + '" --draft'),
                '$(cat ' + start + body + end)

    def test_a_command_an_unquoted_body_runs_is_still_seen(self):
        for slashes, poll in (('', 'gh_run_watch'), ('\\', None),
                              ('\\\\', 'gh_run_watch'), ('\\\\\\', None)):
            command = ('x="$(cat <<EOF\n"%s$(gh run watch 5)"\nEOF\n)"' % slashes)
            self.assertEqual(guard.classify_poll(command), poll, command)

    def test_a_heredoc_in_a_brace_substitution(self):
        """bash 5.3's `${ command; }`, which older bash rejects, so it is out
        of the corpus `ReservedWordsAgainstBash` runs."""
        for start, end in (('${ ', '}'), ('${| ', '}'), ('"${ ', '}"'),
                           ('"${ { :; }; ', '}"'), ('"${ echo }; ', '}"')):
            command = ("x=" + start + "cat <<'EOF'\nit's \" )\n}\n"
                       "gh pr create\nEOF\n" + end)
            self.assertFalse(guard.is_pr_create(command), command)
            self.assertEqual(guard.classify_poll(command + _AFTER),
                             'gh_run_watch', command)

    def test_a_string_bash_rejects_defers_or_retries(self):
        command = "cat <<'EOF'\nit's\ngit push\nEOF\necho \"\ngh pr create"
        self.assertEqual(tokenize.simple_commands(command), [])
        self.assertEqual(tokenize.simple_commands(
            "x=$(cat <<'EOF'\nit's\nEOF\ngh run watch 5"), [])
        lenient = tokenize.simple_commands(command, lenient=True)
        self.assertIn(['gh', 'pr', 'create'], lenient)
        self.assertNotIn(['git', 'push'], lenient)

    def test_an_ansi_c_quote_does_not_hide_the_heredoc_after_it(self):
        self.assertNotIn(['git', 'push'], tokenize.simple_commands(
            "echo $'it\\'s'\ncat <<'EOF'\ngit push\nEOF", lenient=True))

    def test_a_cd_is_scoped_by_the_shell_and_not_by_a_body(self):
        self.assertFalse(hook._may_scope_a_cd(
            "cat <<'EOF'\nit's (a) | b\nEOF\ncd x"))
        self.assertTrue(hook._may_scope_a_cd(
            "cat <<'EOF'\nit's\nEOF\n(cd x); echo 'done'"))


class CallerBehaviour(unittest.TestCase):
    """The two classifications the body lines used to reach."""

    def test_the_guard_does_not_deny_a_fixture_of_poll_commands(self):
        self.assertIsNone(guard.classify_poll(
            _fixture_write('gh pr checks --watch\ngh run watch 123')))

    def test_the_guard_does_not_deny_a_fixture_naming_pr_create(self):
        self.assertFalse(guard.is_pr_create(_fixture_write('gh pr create --fill')))

    def test_the_hook_does_not_nudge_for_a_written_push(self):
        self.assertIsNone(hook.detect_action(_fixture_write('git push')))

    def test_a_real_command_still_classifies(self):
        """Controls: the probes above can report either way."""
        self.assertEqual(guard.classify_poll('gh pr checks --watch'),
                         'gh_pr_checks_watch')
        self.assertTrue(guard.is_pr_create('gh pr create --fill'))
        self.assertEqual(hook.detect_action('git push -u origin claude/foo'),
                         'git_push')


class UnbalancedQuotes(unittest.TestCase):
    """The one place the callers legitimately differ: what a quote shlex cannot
    balance costs. The guard denies, so it defers on the whole string; the hook
    only nudges, so it retries a line at a time."""

    BAD = "gh pr create --title \"it's"

    def test_strict_returns_nothing(self):
        self.assertEqual(tokenize.simple_commands(self.BAD), [])

    def test_lenient_recovers_the_line(self):
        self.assertIn(['gh', 'pr', 'create', '--title', '"it\'s'],
                      tokenize.simple_commands(self.BAD, lenient=True))


# Q73: a reserved word opening a simple command, each in front of a command a
# classifier must see. `ReservedWordsAgainstBash` asks real bash which of them
# run that command; `CallersAgree` holds both entry points to one tokenization.
RESERVED_CORPUS = (
    'if true; then git push origin feat; fi',
    'if false; then :; elif true; then git push origin feat; fi',
    'if false; then :; else git push origin feat; fi',
    'if git push origin feat; then :; fi',
    'if ! git push origin feat; then :; fi',
    'for b in a; do git push origin $b; done',
    'while true; do git push origin feat; break; done',
    'while git push origin feat; do break; done',
    'until git push origin feat; do break; done',
    '{ git push origin feat; }',
    'if true; then { git push origin feat; }; fi',
    '! git push origin feat',
    'time git push origin feat',
    'time -p git push origin feat',
    '! time git push origin feat',
    'time ! git push origin feat',
    'case x in x) git push origin feat;; esac',
    'if true; then FOO=1 git push origin feat; fi',
    'time FOO=1 git push origin feat',
    '! FOO=1 git push origin feat',
    'if true\nthen\ngit push origin feat\nfi',
    'git push origin then',
    'function g { git push origin feat; }; g',
    'FOO=1 then git push origin feat',
    'echo then git push origin feat',
    'if true; then gh pr checks 1 --watch; fi',
    'while gh pr checks 1 --watch; do break; done',
    'until false; do gh run watch 5; break; done',
    'if true; then gh pr create --fill; fi',
    'if true; then PR_SENTINEL_OVERRIDE=why gh run watch 5; fi',
)

# Q84: a wrapper running the command after it. `env -i` and `command -p` are
# left to `WrapperOptions`: each searches a default PATH, so bash would find the
# real `git` rather than the stub.
WRAPPER_CORPUS = (
    'command git push origin feat',
    'command -v git push origin feat',
    'command -V git',
    'env git push origin feat',
    'env FOO=1 git push origin feat',
    'env -u FOO git push origin feat',
    'env -uFOO BAR=1 git push origin feat',
    'exec git push origin feat',
    'exec -a x git push origin feat',
    'nohup git push origin feat',
    'nohup FOO=1 git push origin feat',
    # `command` first: it is a builtin, so `nohup command` finds nothing to
    # exec on Linux.
    'FOO=1 command env BAR=2 nohup git push origin feat',
    'if true; then env git push origin feat; fi',
    'command gh pr checks 1 --watch',
    'env GH_TOKEN=x gh run watch 5',
    'nohup gh pr checks 1 --watch',
    'command gh pr create --fill',
    'env FOO=1 gh pr create --fill',
)

# Q91: wrappers that are programs, each run for real where it is installed.
# `command time` is the program; a bare `time` is bash's reserved word.
PROGRAM_CORPUS = (
    'nice git push origin feat',
    'nice -n 5 git push origin feat',
    'nice -n5 git push origin feat',
    'nice -5 git push origin feat',
    'nice -n 5 -n 3 git push origin feat',
    'nice -n 5 gh pr checks 1 --watch',
    'nice FOO=1 git push origin feat',
    'nice',
    'timeout 5 git push origin feat',
    'timeout 5 gh run watch 5 --exit-status',
    'timeout 5 gh pr create --fill',
    'timeout -- 5 git push origin feat',
    'timeout -k 1 5 gh run watch 5',
    'timeout -s KILL 5 gh run watch 5',
    'timeout -sKILL -k1 5 gh run watch 5',
    'timeout -fps TERM 5 gh run watch 5',
    'timeout -vk 1 5 gh run watch 5',
    'timeout 5 FOO=1 gh run watch 5',
    'timeout 5',
    'FOO=1 timeout 5 git push origin feat',
    'if true; then timeout 5 git push origin feat; fi',
    'stdbuf -oL gh run watch 5',
    'stdbuf -o L -eL gh run watch 5',
    'stdbuf -i 0 git push origin feat',
    'command time git push origin feat',
    'command time -p gh run watch 5',
    'command time -o /dev/null gh run watch 5',
    'command time -ao /dev/null git push origin feat',
    'nice timeout 5 gh run watch 5',
    'nohup timeout 5 nice -n 5 env FOO=1 git push origin feat',
)
# Long options, which the BSD builds of these programs do not take.
GNU_CORPUS = (
    'nice --adjustment 5 git push origin feat',
    'nice --adjustment=5 git push origin feat',
    'nice --adj 5 git push origin feat',
    'nice --help git push origin feat',
    'timeout --signal KILL 5 gh run watch 5',
    'timeout --sig KILL 5 gh run watch 5',
    'timeout --kill-after=1 5 gh run watch 5',
    'timeout --k 1 5 gh run watch 5',
    'timeout --foreground --preserve-status 5 gh run watch 5',
    'timeout --help 5 gh run watch 5',
    'timeout --vers 5 gh run watch 5',
    'stdbuf --output L gh run watch 5',
    'stdbuf --o L --error=L gh run watch 5',
    'stdbuf --version gh run watch 5',
    'command time --output /dev/null git push origin feat',
    'command time --form %e git push origin feat',
    'command time -f %e git push origin feat',
    'command time --version git push origin feat',
)

# Q87: a function body runs only when the function is called.
FUNCTION_CORPUS = (
    'function f { gh pr checks 1 --watch; }',
    'function f { gh pr create --fill; }',
    'f() { gh pr create --fill; }',
    'f() { gh pr checks 1 --watch; }; f',
    'function f { git push origin feat; }',
    'function f() { git push origin feat; }; f',
    'f() { git push origin feat; }\nf',
    'f () { git push origin feat; }; FOO=1 f',
    'f() ( git push origin feat )',
    'f() ( git push origin feat ); f',
    'g() { f; }; f() { git push origin feat; }; g',
    'g() { f; }; f() { git push origin feat; }',
    'f() { gh pr checks 1 --watch; }; eval f',
    'f() { gh pr checks 1 --watch; }; eval "f"',
    'f() { gh pr checks 1 --watch; }; trap f EXIT',
    'f() { gh pr checks 1 --watch; }; echo "$(f)"',
    'f() { gh pr checks 1 --watch; }; echo `f`',
    'f() { gh pr checks 1 --watch; }; g=f; $g',
    'f() { gh pr create --fill; }; eval f',
    'f() { git push origin feat; }; eval f',
    'f() { git push origin feat; }; trap f EXIT',
    'f() { git push origin feat; }; fx',
    'f() { { git push origin feat; }; }',
    'f() { { git push origin feat; }; }; f',
    'if true; then f() { git push origin feat; }; f; fi',
    'f() { gh run watch 5; }; git push origin feat',
)

# A comment starts at a `#` opening a word and ends before its newline.
COMMENT_CORPUS = (
    'true # note\ngit push origin feat',
    "# it's a note\ngit push origin feat",
    'true # note\ngh run watch 5',
    'if true; then true # note\nfi\ngh pr create --fill',
    'if true # note\nthen gh pr checks 1 --watch\nfi',
    'cat > /dev/null <<EOF # note\nbody\nEOF\ngit push origin feat',
    'cat > /dev/null <<EOF\n# heading\nEOF\ngit push origin feat',
    'echo a#b; git push origin feat',
    'echo $#; gh run watch 5',
    'echo ${HOME#/}; git push origin feat',
    "echo ''#b; git push origin feat",
    'true;# note; gh run watch 5',
    'true # git push origin feat',
    '# gh run watch 5',
    'git push origin feat # gh pr create --fill',
)

# Heredoc bodies holding quotes, brackets and command text, each before or
# around a command a classifier must see, and `<<` that opens no heredoc.
_AFTER = '\ngh run watch 5 && echo \'done\''
HEREDOC_CORPUS = (
    "cat > /dev/null <<'EOF'\nthe parser's fault\nEOF" + _AFTER,
    "cat > /dev/null <<'EOF'\nthe parser's fault\nEOF\n"
    "gh pr create --body-file b.md --title 'x'",
    "cat > /dev/null <<'EOF'\nit's\nEOF\ngit push origin 'feat'",
    # The odd quote would pair with a later one, around the delimiter.
    "cat <<'EOF'\nit's\nEOF\necho 'a'; git push origin feat; echo b",
    'cat <<EOF\na "b\nEOF' + _AFTER,
    "cat <<'EOF'\n(it's `x $(y ${z \\\nEOF" + _AFTER,
    "cat <<'EOF'\nit's\ngh pr checks 1 --watch\ngit push origin feat\nEOF",
    "gh pr create --title \"it's\" --body \"$(cat <<'EOF'\n"
    "say \"don't\"\nEOF\n)\"",
    "echo \"$(cat <<'EOF'\nsay \"\ngh run watch 5\n\"\nEOF\n)\"",
    "echo \"$(cat <<'EOF'\nit's \"\nEOF)\"" + _AFTER,
    "x=$(cat <<'EOF'\nit's )\nEOF\n)" + _AFTER,
    "x=`cat <<'EOF'\nit's\nEOF\n`" + _AFTER,
    "x=\"$(case a in a) cat <<'EOF'\nit's \"\nEOF\n;; esac)\"" + _AFTER,
    "x=\"$(cat <<'EOF')\"\nit's\nEOF" + _AFTER,
    "cat <<'EOF' - $(cat <<X)\n/dev/null\nX\nit's\nEOF" + _AFTER,
    "cat <<A <<'B'\nit's\nA\nit's\nB" + _AFTER,
    "cat <<-'EOF'\n\tit's\n\tEOF" + _AFTER,
    "cat <<'EOF'\nit's\n\tEOF\n EOF\nEOF \ngh pr create\nEOF" + _AFTER,
    "cat <<\\EOF\nit's\nEOF" + _AFTER,
    "cat <<E'O'\"F\"\nit's\nEOF" + _AFTER,
    "cat << 'A B'\nit's\nA B" + _AFTER,
    "cat <<''\nit's\n" + _AFTER,
    "cat <<EOF\nit's \\\nEOF\ngh pr create\nEOF" + _AFTER,
    "cat <<'EOF'\nit's \\\nEOF" + _AFTER,
    "cat <<EOF # it's\nit's\nEOF" + _AFTER,
    "cat <<'EOF' | cat && echo \"a\nb\"\nit's\nEOF" + _AFTER,
    "p=a}; echo ${p%%b} ${#p}; cat <<'EOF'\nit's\nEOF" + _AFTER,
    'echo "<<EOF" \'<<EOF\' \\<\\<EOF' + _AFTER,
    "true # <<EOF it's" + _AFTER,
    'cat <<<EOF' + _AFTER,
    # bash breaks words at a space, a tab and a newline, and nothing else blank.
    "cat <<'EOF'\r\nit's\r\nEOF\r" + _AFTER,
    "echo \u3000#b <<'EOF'\ngh run watch 5\nEOF",
    'x=${y:-<<EOF}' + _AFTER,
    'x=`cat <<EOF`' + _AFTER,
    "echo it\\'s; cat <<'EOF'\nit's\nEOF" + _AFTER,
    "echo a#b <<'EOF'\nit's\nEOF" + _AFTER,
    "x=$((cat <<'EOF'\ngh pr create\nEOF\n) ; echo a)" + _AFTER,
    "x=\"$( (echo) ; cat <<'EOF'\nit's \"\nEOF\n)\"" + _AFTER,
    "echo \"$(echo \"$(cat <<'EOF'\nit's (\nEOF\n)\")\"" + _AFTER,
    'x=$((1<<2)); ((x<<2))' + _AFTER,
    'x=$( (cat <<EOF\nit\'s\nEOF\n) )' + _AFTER,
)

# Strings bash runs nothing for — a syntax error, or a quoted word it looks up
# as a command — that still classify. The lexer has dropped the quotes and
# never sees the syntax, so these nudge: noise, never a missed push.
RESERVED_NOISE = (
    'true | ! git push origin feat',
    "'then' git push origin feat",
    'then git push origin feat',
    # `command` skips functions, so this looks `f` up on PATH.
    'f() { git push origin feat; }; command f',
    # Any mention of the name keeps the body, since a call need not be in
    # command position (review-g on #229).
    'f() { git push origin feat; }; echo f',
)

_STUB = '#!/bin/sh\necho "$(basename "$0") $*" >> "$STUB_LOG"\nexit 1\n'
_WATCHES = ('gh_pr_checks_watch', 'gh_run_watch')


class ReservedWordsAgainstBash(unittest.TestCase):
    """Each classifier agrees with real bash about what a command string runs,
    with `git` and `gh` stubbed to log their argv (Q73). bash is the oracle,
    so a row cannot pass by restating the code."""

    @classmethod
    def setUpClass(cls):
        bash = shutil.which('bash')
        major = bash and subprocess.run(
            [bash, '-c', 'echo ${BASH_VERSINFO[0]}'],
            capture_output=True, text=True).stdout.strip()
        if not major or int(major) < 4:
            # bash 3.2 runs nothing for `! !` or `time --`; CI's bash is 5.
            raise unittest.SkipTest('needs bash 4+, found %r' % major)
        cls.bash = bash
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = cls._tmp.name
        cls.stubs = os.path.join(tmp, 'bin')
        os.mkdir(cls.stubs)
        for name in ('git', 'gh'):
            path = os.path.join(cls.stubs, name)
            with open(path, 'w') as fh:
                fh.write(_STUB)
            os.chmod(path, 0o755)
        cls.forge = os.path.join(tmp, 'forge')
        subprocess.run(['git', 'init', '-q', '-b', 'work', cls.forge], check=True)
        subprocess.run(['git', 'remote', 'add', 'origin',
                        'git@github.com:owner/repo.git'],
                       cwd=cls.forge, check=True)
        cls.log = os.path.join(tmp, 'log')

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def ran(self, command, programs='/usr/bin'):
        """The stubbed commands bash runs for `command`, as 'git push …'.
        `programs` is a directory searched before the system's."""
        open(self.log, 'w').close()
        subprocess.run(
            ['env', '-i', 'PATH=%s:%s:/usr/bin:/bin' % (self.stubs, programs),
             'STUB_LOG=' + self.log, self.bash, '--norc', '--noprofile',
             '-c', command],
            cwd=self.forge, capture_output=True, timeout=10)
        with open(self.log) as fh:
            return fh.read().splitlines()

    def test_the_classifiers_see_what_bash_runs(self):
        for command in (RESERVED_CORPUS + WRAPPER_CORPUS + FUNCTION_CORPUS
                        + COMMENT_CORPUS + HEREDOC_CORPUS
                        + ('git push origin feat',)):
            self.assert_agrees(command, self.ran(command))

    def link_programs(self, gnu):
        """A directory holding each wrapper program installed here, and their
        names: the system's own build, or with `gnu` the one taking long
        options, which Homebrew installs as `gnice` beside macOS's `nice`."""
        programs, found = tempfile.mkdtemp(dir=self._tmp.name), set()
        for name in ('nice', 'timeout', 'stdbuf', 'time'):
            for path in filter(None, map(shutil.which, (name, 'g' + name))):
                if gnu and subprocess.run([path, '--version'],
                                          capture_output=True).returncode:
                    continue
                os.symlink(path, os.path.join(programs, name))
                found.add(name)
                break
        return programs, found

    def test_the_classifiers_see_what_a_program_wrapper_runs(self):
        for corpus, gnu in ((PROGRAM_CORPUS, False), (GNU_CORPUS, True)):
            programs, found = self.link_programs(gnu)
            self.assertTrue(gnu or 'nice' in found)
            for command in corpus:
                needs = {'nice', 'timeout', 'stdbuf', 'time'} & set(command.split())
                if needs <= found:
                    with self.subTest(command=command, gnu=gnu):
                        self.assert_agrees(command, self.ran(command, programs))

    def assert_agrees(self, command, ran):
        pushed = any(r.startswith('git push') for r in ran)
        created = any(r.startswith('gh pr create') for r in ran)
        watched = any(r.startswith('gh run watch') or
                      (r.startswith('gh pr checks') and '--watch' in r)
                      for r in ran)
        want = 'pr_create' if created else 'git_push' if pushed else None
        self.assertEqual(hook.detect_action(command, self.forge), want,
                         '%r ran %r' % (command, ran))
        self.assertEqual(guard.is_pr_create(command), created, repr(command))
        self.assertEqual(guard.classify_poll(command) in _WATCHES, watched,
                         '%r ran %r' % (command, ran))

    def test_noise_bash_runs_nothing_for(self):
        for command in RESERVED_NOISE:
            self.assertEqual(self.ran(command), [], repr(command))
            self.assertEqual(hook.detect_action(command, self.forge),
                             'git_push', repr(command))

    def test_a_poll_loop_in_a_function_denies_only_when_called(self):
        loop = 'f() { while true; do gh pr checks 1; sleep 0; break; done; }'
        self.assertIsNone(guard.classify_poll(loop))
        self.assertEqual(self.ran(loop), [])
        self.assertEqual(guard.classify_poll(loop + '; f'), 'sleep_loop')
        self.assertEqual(self.ran(loop + '; f'), ['gh pr checks 1'])

    def test_an_override_behind_then_is_read(self):
        self.assertEqual(guard.inline_override(
            'if true; then PR_SENTINEL_OVERRIDE=why gh run watch 5; fi'), 'why')


class WrapperOptions(unittest.TestCase):
    """What `strip_wrappers` steps over, for the forms bash cannot safely run
    here (Q84)."""

    def strip(self, command):
        return tokenize.strip_wrappers(command.split())

    def test_options_are_stepped_over(self):
        for command in ('env -i git push', 'env - git push', 'command -p git push',
                        'env -iu X git push', 'env --unset X git push',
                        'env --unset=X git push', 'exec -cla x git push',
                        'command -- git push', '/usr/bin/env git push',
                        'env -a x git push', 'env --argv0 x git push',
                        'env --uns X git push', 'gtimeout 5 git push',
                        '/usr/bin/time -l git push', 'nice --5 git push',
                        # uutils runs these; to GNU, `--` or `-s` is the command.
                        'timeout 5 -- git push', 'timeout 5 -s KILL git push',
                        'timeout -k 1 5 -v -- git push',
                        # From sudo's manual: running it needs a password.
                        'sudo git push', 'sudo -u root git push',
                        'sudo -uroot git push', 'sudo -nu root git push',
                        'sudo -EH -g wheel git push', 'sudo -h host git push',
                        'sudo -p prompt -C 3 -T 60 git push',
                        'sudo -r role -t type git push', 'sudo -k git push',
                        'sudo --user root git push', 'sudo --user=root git push',
                        'sudo --us root git push', 'sudo --preserve-env git push',
                        'sudo --preserve-env=HOME git push', 'sudo -- git push',
                        'sudo -s git push', 'sudo nice -n 5 git push',
                        'sudo --group x --host x --prompt x git push',
                        'sudo --close-from 3 --command-timeout 9 git push',
                        'sudo --role x --type x git push',
                        'env -L x git push', 'env -P x git push',
                        'env -U x git push', 'stdbuf -e L git push',
                        'stdbuf --error L --input 0 git push',
                        'gtime -f x --format x --output x git push'):
            self.assertEqual(self.strip(command), ['git', 'push'], command)

    def test_env_assignments_stay_in_front(self):
        self.assertEqual(self.strip('A=1 env B=2 nohup git push'),
                         ['A=1', 'B=2', 'git', 'push'])
        self.assertEqual(self.strip('sudo -u root B=2 git push'),
                         ['B=2', 'git', 'push'])

    def test_a_wrapper_running_nothing_namable_leaves_no_command(self):
        for command in ('command -v git push', 'command -pV git',
                        'env -C dir git push', 'env --chdir=dir git push',
                        'env -S git_push', 'exec', 'env FOO=1',
                        'env cd x', 'nohup exec git push', 'timeout 5 cd x',
                        'sudo cd x', 'env --help git push', 'timeout 5',
                        'sudo -l git push', 'sudo -e git push',
                        'sudo --list git push', 'sudo --edit git push',
                        'sudo -D dir git push', 'sudo --chdir=dir git push',
                        'sudo -R dir git push', 'sudo --chroot=dir git push',
                        'env --split-string=x git push',
                        'nohup --version git push',
                        'sudo -i git push', 'sudo --login git push'):
            self.assertFalse(
                [w for w in self.strip(command) if '=' not in w], command)


class CallersAgree(unittest.TestCase):
    """Q31: `simple_commands` lived in both modules and the newline fix reached
    one three PRs before the other, so the guard's denies and the nudge
    tokenized the same command differently for eighteen hours. Nothing detected
    it — each suite exercised its own module. This is that detector."""

    CORPUS = (
        'git push -u origin claude/foo',
        'gh pr create --fill',
        'git push origin HEAD && gh pr create --fill',
        'echo hi\ngh pr create --title t',
        'git status; git push',
        "cat > body.md <<'EOF'\ngit push\nEOF\ngh pr create --body-file body.md",
        'cat <<-EOF\n\tgh pr checks --watch\n\tEOF',
        'cat <<< word\ngit push',
        'GH_TOKEN=x gh pr create --fill',
        'while true; do gh pr checks; sleep 5; done',
        'gh pr create -t "a\nb"',
        'echo "git push origin main" > note.txt',
    ) + (RESERVED_CORPUS + WRAPPER_CORPUS + PROGRAM_CORPUS + FUNCTION_CORPUS
         + COMMENT_CORPUS + HEREDOC_CORPUS)

    def test_the_two_entry_points_tokenize_alike(self):
        for command in self.CORPUS:
            self.assertEqual(guard.simple_commands(command),
                             hook.simple_commands(command), repr(command))


if __name__ == '__main__':
    unittest.main()
