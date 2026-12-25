#!/usr/bin/env python3
"""PreToolUse hook: DENY foreground CI-poll commands and ALLOW the plugin's own
background watcher launch, pointing the session at the watcher either way.

Fires on a `Bash` or `Monitor` command the session is *about to run*. Four
branches:

* **Duplicate deny** — if the command is this plugin's own watcher launch for a
  PR this session already has a live watcher on, it returns a `deny` naming the
  running task. One watcher per PR is enough: it re-reads the PR head on every
  poll, so it covers the latest push, and a second one wakes the session twice
  for every event. The deny names the `TaskStop` call that stops the incumbent,
  so restarting the watch stays available. Off under `PR_SENTINEL_DISABLE=1`
  and under the `PR_SENTINEL_OVERRIDE` escape hatch; an unreadable transcript
  or an unrecognised launch shape defers, never denies.

* **Auto-allow** — if the command is *unambiguously* this plugin's own watcher
  launch (`bash <own-watcher> <PR>`), it returns a PreToolUse `allow` so the
  session isn't prompted by the base Bash permission on every (re)launch. The
  match is airtight and fail-safe: a single simple command, no operators /
  redirects / substitutions / globs, `argv[1]` resolving (via realpath) to this
  plugin's own `pr-sentinel-watch.sh`, and `argv[2]` a bare positive integer or
  a `https://github.com/<owner>/<repo>/pull/<n>` URL — the two forms the watcher
  itself accepts. The launch may carry leading `PR_SENTINEL_*=<value>`
  assignments, the only per-launch route to a setting like `WATCH_UNTIL` when
  every settings file is shared; a leading assignment outside that namespace is
  not this shape and defers (`watcher_launch_pr`).
  ANY doubt -> defer (emit nothing), never allow. Gated by
  `PR_SENTINEL_AUTOALLOW` (default on; `0`/`false`/empty disables) and off when
  `PR_SENTINEL_DISABLE=1`.

* **Deny** — if the command is a blocking foreground poll (`gh pr checks
  --watch`, `gh run watch`, or a `while/until … sleep …` loop that polls `gh`),
  it returns a PreToolUse `deny` whose reason points at the watcher. The deny is
  UNIFORM across permission modes: a hard `deny` (never `ask`), so a
  `bypassPermissions`/headless run self-corrects instead of stalling on an
  unanswerable prompt.

  The deny is scoped to the harm it names. A call submitted with
  `run_in_background` cannot block the session or burn idle tokens, so it is
  never denied, and neither is a Monitor, which always runs off the main thread.
  For a run with no PR to watch (a tag-triggered release build) those two are
  the fix, so the deny names both. A poll loop is denied
  only when it polls GitHub via `gh`; a loop around `curl` against an unrelated
  host isn't CI polling under any reading, and this hook has no business
  refusing it.

* **Overlap deny** — if the command is a `gh pr create` and this branch collides
  with an already-open PR, it returns a `deny` naming that PR and the shared
  paths. Two branches rewriting the same function is duplicated or mutually
  invalidating work, and review is an expensive place to discover it. Suspected
  from LINE RANGES, not paths, and decided by a trial merge where that PR's head
  is here; see `pr_sentinel_overlap`. Gated by `PR_SENTINEL_OVERLAP_ENABLED` (default on;
  `0`/`false` disables) and off under `PR_SENTINEL_DISABLE=1`. An open PR the
  create's own `--title` or `--body` says it replaces ("Supersedes #N") is not
  counted; see `pr_create_replaced`. One it names there as a planned sibling
  ("Sibling of #N") is reported instead of denied, and any colliding PR it
  does not name still denies; see `pr_create_siblings`. Unlike the poll
  deny this one applies to a detached call too — backgrounding a create still
  opens the PR, so it is not the fix here.

Escape hatch: `PR_SENTINEL_OVERRIDE=<reason>` (any non-empty value) downgrades
the deny — the hook defers, letting the command proceed under the normal
permission system — for the rare legitimate one-off. It is honoured as an
INLINE prefix on the command itself (`PR_SENTINEL_OVERRIDE=why gh run watch 5`)
as well as in the hook's own environment; the inline form is the only one a
session can reach from inside a Bash call, and it's the form the deny message
names. This mirrors prod-guard's `PROD_GUARD_OVERRIDE`.

Locality: every branch but the overlap deny is purely local — the proposed
command string plus the session transcript, for the watchers this session
launched. The overlap deny is the one exception and asks GitHub, through the
`gh` the session is already authenticated to, for the open PRs and the diffs of
the few that share a path. It reads code, never prose: no PR body, no comments,
no review text, not even the PR title. See `PRIVACY.md`.

Fail modes: defers silently (emits nothing) on ANY uncertainty — any other tool,
unparseable command/input, a shape it doesn't recognise. It NEVER denies a
command it isn't sure about, and it can never break a session.
`PR_SENTINEL_DEBUG=1` re-raises for debugging.

Reached from `scripts/pr-sentinel.py`, which reads the hook JSON on stdin and
calls `run()` with it; this module emits a PreToolUse decision on stdout.
"""
import json
import os
import re
import shlex
import sys

# A second watcher on a PR one is already watching wakes the session twice for
# every event and polls GitHub twice as often. The live-watcher read is the
# same one the Stop hook uses; the path insert makes the sibling import work
# whether this file is run as a script or loaded by path (as the tests load it).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pr_sentinel_watchers as watchers   # noqa: E402
import pr_sentinel_overlap as overlap     # noqa: E402
import pr_sentinel_tokenize as tokenize   # noqa: E402

# Any of these in the raw command string means it is NOT a single simple
# command we can safely auto-allow: command separators / operators (`;` `|`
# `&`), redirects (`<` `>`), command/parameter substitution (`$` backtick),
# subshell / process substitution (`(` `)`), brace expansion (`{` `}`), a
# backslash escape, or globs (`*` `?` `[`). Presence of any -> defer, never
# allow. (Newlines are covered by the separators too.) Quotes are allowed so
# the nudge's `bash "<path>" N` form matches.
_AUTOALLOW_FORBIDDEN = set(';|&<>$`()*?[]{}\\\n\r')

# The other identifier the watcher accepts: a github.com PR URL. Anchored, so
# it validates a whole argument rather than finding one inside a longer string
# — this is an allow decision, so the match has to be exact.
_WATCHER_PR_URL_RE = re.compile(
    r'\Ahttps://github\.com/[^/\s]+/[^/\s]+/pull/([1-9][0-9]*)/?\Z')

# Leading assignments the watcher launch may carry: this plugin's OWN namespace
# and nothing else. Deliberately not `_strip_env_prefix`, which drops any
# assignment — that helper serves the deny path, where seeing past a prefix can
# only widen what gets refused. Here the direction inverts: whatever survives
# this strip runs unprompted, so a blanket strip would auto-allow
# `BASH_ENV=evil.sh bash <watcher> N`, and bash sources BASH_ENV before the
# script body — arbitrary code, with argv[1]'s realpath check still passing.
# Matching the namespace by pattern rather than by an enumerated list keeps a
# new PR_SENTINEL_* knob working without a code change; every name in it is a
# tuning knob the watcher reads, none names a path or an executable.
_PLUGIN_ASSIGNMENT_RE = re.compile(r'\APR_SENTINEL_[A-Z0-9_]+=')


def _autoallow_enabled():
    """Whether the watcher-launch auto-allow is active. On by default; off when
    `PR_SENTINEL_AUTOALLOW` is `0`/`false`/empty, or the plugin is disabled via
    `PR_SENTINEL_DISABLE=1` (disabled plugin -> no auto-allow)."""
    if os.environ.get('PR_SENTINEL_DISABLE') == '1':
        return False
    val = os.environ.get('PR_SENTINEL_AUTOALLOW')
    if val is None:
        return True  # default on
    return val.strip().lower() not in ('', '0', 'false')


def _expected_watcher_path():
    """The realpath of THIS plugin's own watcher script, derived from the hook's
    own location (`<root>/scripts/pr_sentinel_guard.py`) or `CLAUDE_PLUGIN_ROOT`.
    No version to hardcode -> upgrade-proof. None on any resolution failure."""
    root = os.environ.get('CLAUDE_PLUGIN_ROOT')
    if root and root.strip():
        scripts_dir = os.path.join(root, 'scripts')
    else:
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        return os.path.realpath(
            os.path.join(scripts_dir, 'pr-sentinel-watch.sh'))
    except OSError:
        return None


def watcher_launch_pr(command):
    """The PR number if `command` is unambiguously `bash <own-watcher> <PR>`:

      * no shell operator / redirect / substitution / glob (`_AUTOALLOW_FORBIDDEN`)
      * after dropping leading `PR_SENTINEL_*` assignments, exactly three
        tokens, `argv[0]` basename `bash`
      * `argv[1]` realpath-equals this plugin's own watcher script
      * `argv[2]` a bare positive integer, or a github.com PR URL

    Both identifier forms normalise to the number, so a URL launch and a bare
    number for the same PR are one PR to the duplicate check.

    The leading assignments are this plugin's own namespace only
    (`_PLUGIN_ASSIGNMENT_RE`): `PR_SENTINEL_WATCH_UNTIL` and friends are
    per-launch settings with no per-launch route otherwise, since one machine
    runs orchestrator and worker sessions that want different values and every
    settings file is shared. A foreign assignment stops the strip where it
    stands, so the token count then refuses the launch — including when it is
    mixed in among recognised ones, in either order.

    Any doubt returns None so the caller defers rather than allowing — or, for
    the duplicate check, rather than denying."""
    if any(c in _AUTOALLOW_FORBIDDEN for c in command):
        return None
    try:
        argv = shlex.split(command)  # posix; respects quotes
    except ValueError:
        return None
    i = 0
    while i < len(argv) and _PLUGIN_ASSIGNMENT_RE.match(argv[i]):
        i += 1
    argv = argv[i:]
    if len(argv) != 3:
        return None
    if os.path.basename(argv[0]) != 'bash':
        return None
    if re.match(r'\A[1-9][0-9]*\Z', argv[2]):
        pr = argv[2]
    else:
        m = _WATCHER_PR_URL_RE.match(argv[2])
        if m is None:
            return None
        pr = m.group(1)
    expected = _expected_watcher_path()
    if expected is None:
        return None
    try:
        if os.path.realpath(argv[1]) != expected:
            return None
    except OSError:
        return None
    return pr


def is_watcher_launch(command):
    """True if `command` is this plugin's own watcher launch."""
    return watcher_launch_pr(command) is not None


def simple_commands(command):
    """Split a bash command string into simple commands. Strict: a string
    shlex rejects comes back empty so the caller defers — this side denies, and
    a deny on a parse we could not make is the wrong direction."""
    return tokenize.simple_commands(command)


_ASSIGNMENT_RE = re.compile(r'\A([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z', re.S)


def _strip_env_prefix(argv):
    """Drop leading reserved words, wrappers and NAME=VALUE assignments so
    `then GH_TOKEN=x gh run watch` (Q73) and `env gh run watch` (Q84) still
    resolve to `gh`."""
    argv = tokenize.split_command(argv)[1]
    i = 0
    while i < len(argv) and _ASSIGNMENT_RE.match(argv[i]):
        i += 1
    return argv[i:]


# Words that open a compound command. bash stops looking for reserved words at
# an assignment, so `PR_SENTINEL_OVERRIDE=why while …` is a syntax error that
# runs nothing (Q85, measured under bash 5.3.15).
COMPOUND_OPENERS = frozenset((
    'while', 'until', 'if', 'for', 'select', 'case', '{', 'function'))


def _prefixes_subshell(groups):
    """Whether only assignments and redirects stand between the start of the
    simple command heading `groups` (from `joined_commands`) and a `(`. bash
    rejects that. A `$` or a backtick in the word before the `(` counts as no:
    the tokenizer does not nest quotes, so the `(` may be text inside a
    `"$(jq "map(x)")"`."""
    for n, (_, _, argv, end) in enumerate(groups):
        words = argv[1:] if n else tokenize.split_reserved(argv)[1]
        redirect = '<' in end or '>' in end
        if redirect and words and words[-1].isdigit():
            words = words[:-1]           # the file descriptor of `2>`
        if not all(_ASSIGNMENT_RE.match(w) for w in words):
            return False
        if not redirect:
            return (end.startswith('(') and not argv[-1].endswith('=')
                    and not set('$`') & set(argv[-1]))
    return False


def inline_override(command, lenient=False):
    """The reason from an inline `PR_SENTINEL_OVERRIDE=<reason>` prefix on any
    simple command in `command`, or ''. Covers the prefix on the poll itself
    (`PR_SENTINEL_OVERRIDE=why gh run watch 5`) and on a later link of a chain
    (`mkdir -p out && PR_SENTINEL_OVERRIDE=why gh run watch 5 > out/x`).

    A session cannot set a variable in THIS hook's environment from inside a
    Bash call, so the inline prefix is the only reachable form of the escape
    hatch — and the one `build_reason` names. Only a real leading assignment
    counts: the name as an argument (`echo PR_SENTINEL_OVERRIDE=x && gh run
    watch`) does not, and neither does an empty value, nor a prefix in front
    of `while`, `if` or a subshell, which bash rejects: the deny then stands,
    and its advice names the form bash runs (Q85). `lenient` is the
    tokenizer's."""
    groups = tokenize.joined_commands(command, lenient)
    for n, (_, _, group, _) in enumerate(groups):
        words = tokenize.split_reserved(group)[1]
        i = 0
        while i < len(words) and _ASSIGNMENT_RE.match(words[i]):
            i += 1
        if i < len(words) and words[i] in COMPOUND_OPENERS:
            continue
        if _prefixes_subshell(groups[n:]):
            continue
        for word in words[:i]:
            m = _ASSIGNMENT_RE.match(word)
            if m.group(1) == 'PR_SENTINEL_OVERRIDE' and m.group(2).strip():
                return m.group(2)
    return ''


def _leading_word(group):
    """The command word of a simple-command group, after stripping leading
    reserved words like `do`/`then` and env assignments. '' if none."""
    argv = _strip_env_prefix(list(group))
    return os.path.basename(argv[0]) if argv else ''


def _is_gh_pr_checks_watch(group):
    argv = _strip_env_prefix(list(group))
    if not argv or os.path.basename(argv[0]) != 'gh':
        return False
    rest = argv[1:]
    non_flags = [a for a in rest if not a.startswith('-')]
    if non_flags[:2] != ['pr', 'checks']:
        return False
    return '--watch' in rest or '-w' in rest


def _is_gh_run_watch(group):
    argv = _strip_env_prefix(list(group))
    if not argv or os.path.basename(argv[0]) != 'gh':
        return False
    rest = argv[1:]
    non_flags = [a for a in rest if not a.startswith('-')]
    return non_flags[:2] == ['run', 'watch']


# `gh pr create --help` asks what the command does; it opens nothing, so there
# is no PR to overlap with.
_PR_CREATE_PROBE_FLAGS = frozenset({'--help', '-h'})


def _is_gh_pr_create(group):
    argv = _strip_env_prefix(list(group))
    if not argv or os.path.basename(argv[0]) != 'gh':
        return False
    rest = argv[1:]
    non_flags = [a for a in rest if not a.startswith('-')]
    if non_flags[:2] != ['pr', 'create']:
        return False
    return _PR_CREATE_PROBE_FLAGS.isdisjoint(rest)


def is_pr_create(command, lenient=False):
    """Whether `command` opens a pull request. Matched on a simple command's
    own leading word, so a `gh pr create` inside a quoted commit message or a
    heredoc body is not one. `lenient` is the tokenizer's: the Stop hook passes
    it so an apostrophe in a PR body does not cost it the create beside it."""
    return any(_is_gh_pr_create(group)
               for group in tokenize.simple_commands(command, lenient))


# The flags `gh pr create` reads a value for, from `gh pr create --help` on gh
# 2.103.3, `--repo` inherited. Every other flag is a boolean.
_CREATE_VALUE_LONG = frozenset({
    '--assignee', '--attach', '--base', '--body', '--body-file', '--head',
    '--label', '--milestone', '--project', '--recover', '--reviewer',
    '--template', '--title', '--repo'})
_CREATE_VALUE_SHORT = frozenset('aBbFHlmprTtR')


def _flag_value(group, long, short):
    """The value `gh` gives a create's flag, or ''.

    Walked the way `pflag` walks it, because the guard must read the title and
    body the PR will actually carry. Four spellings — `--base x`, `--base=x`,
    `-B x`, `-Bx` — and short booleans cluster (`-dBx`). A value flag takes the
    next word whatever it starts with, so `--title -bX` is a title and not a
    body. A repeated flag keeps its LAST value. `--` ends the flags.
    """
    rest = _strip_env_prefix(list(group))[1:]
    value, i = '', 0
    while i < len(rest):
        arg, i = rest[i], i + 1
        if arg == '--':
            break
        if arg.startswith('--'):
            name, eq, inline = arg.partition('=')
            if name in _CREATE_VALUE_LONG and not eq and i < len(rest):
                inline, i = rest[i], i + 1
            if name == long:
                value = inline
        elif arg.startswith('-') and len(arg) > 1:
            for j, ch in enumerate(arg[1:], 1):
                if ch not in _CREATE_VALUE_SHORT:
                    if arg[j + 1:j + 2] == '=':
                        break                # `-d=true`: the boolean's value
                    continue                 # a boolean, or one gh refuses
                inline = arg[j + 1:]
                if inline.startswith('='):
                    inline = inline[1:]      # `-b=x`, as pflag reads it
                elif not inline and i < len(rest):
                    inline, i = rest[i], i + 1
                if '-' + ch == short:
                    value = inline
                break
    return value


def _ref_value(value):
    """A flag value as a ref name, or ''. `gh` takes `--base --draft` as the
    base "--draft", which no branch is called and which git would read as an
    option, so a dash-leading value names nothing here."""
    return '' if value.startswith('-') else value


def _pr_create_base(group):
    return _ref_value(_flag_value(group, '--base', '-B'))


def pr_create_base(command, lenient=False):
    """The branch a `gh pr create` says it targets, or '' when it says nothing.

    On a stacked branch this is the parent PR's head rather than the default
    branch, and the command is the only place that fact is written down — the
    repo's own refs cannot tell a stack from an ordinary branch. Read from the
    same simple command that matched the create, so a `--base` belonging to
    some other command in the chain is not borrowed.
    """
    for group in tokenize.simple_commands(command, lenient):
        if _is_gh_pr_create(group):
            base = _pr_create_base(group)
            if base:
                return base
    return ''


def _pr_create_head(group):
    """The `--head` this create declares, or ''. A fork's `owner:branch` is cut
    to the branch, the part that can name a ref here."""
    return _ref_value(_flag_value(group, '--head', '-H').rsplit(':', 1)[-1])


# "Replaces #1, #2 and #3", "Supersedes #9", "Closes #4". The PR numbers are
# read up to the end of the clause, so "Closes #4. See #5" names only #4. A
# `#N` glued to a word or a path (`o/r#5`, `x#5`) belongs to another repo or is
# not a reference at all.
_REPLACES_RE = re.compile(r'\b(?:replac(?:es|ing)|supersed(?:es|ing)|closes)\b'
                          r'([^\n]*)', re.IGNORECASE)
_CLAUSE_END_RE = re.compile(r'[.;!?](?:\s|$)')
_PR_REF_RE = re.compile(r'(?<![\w/])#([0-9]+)\b')


# "Sibling of #2294", "- Siblings of #2294 and #2295", "feat: x (sibling of
# #2294)". Deliberately not a word `_REPLACES_RE` reads: a sibling stays open,
# and a reviewer closes what a PR says it supersedes.
#
# Anchored, because this one waives a deny: the phrase has to open a line (a
# list bullet or task box may come first) or follow an opening bracket, so
# "not a sibling of #5" and "which was a sibling of #5" name nothing. The list
# is `#N` joined only by `,` / `and`, so "Sibling of #5, also fixes #6" names
# #5 alone. A contradiction later in the line ("… is wrong") is not seen; it
# sits in the text the reviewer reads.
_SIBLING_RE = re.compile(
    r'(?:^|[(\[])[ \t]*(?:[-*+][ \t]+(?:\[[ xX]\][ \t]+)?)?siblings?[ \t]+of'
    r'[ \t]+(#[0-9]+\b(?:[ \t]*(?:,[ \t]*and|,|and)[ \t]*#[0-9]+\b)*)',
    re.IGNORECASE | re.MULTILINE)


def _named_prs(pattern, text):
    numbers = set()
    for m in pattern.finditer(text or ''):
        clause = _CLAUSE_END_RE.split(m.group(1), 1)[0]
        numbers.update(int(n) for n in _PR_REF_RE.findall(clause))
    return numbers


def replaced_prs(text):
    """The PR numbers `text` says it replaces, supersedes or closes."""
    return _named_prs(_REPLACES_RE, text)


def sibling_prs(text):
    """The PR numbers `text` names as siblings ("Sibling of #N")."""
    return {int(n) for m in _SIBLING_RE.finditer(text or '')
            for n in re.findall(r'#([0-9]+)', m.group(1))}


def _create_text_prs(command, parse, lenient):
    """`parse` over a `gh pr create`'s own `--title` and `--body`."""
    for group in tokenize.simple_commands(command, lenient):
        if _is_gh_pr_create(group):
            return (parse(_flag_value(group, '--title', '-t'))
                    | parse(_flag_value(group, '--body', '-b')))
    return set()


def pr_create_siblings(command, lenient=False):
    """The open PRs a `gh pr create` names, in its own `--title` or `--body`,
    as planned siblings: parallel work split on purpose, to merge in sequence.

    A collision with a named sibling is reported rather than denied, so the
    claim costs what "Supersedes" costs — a statement the reviewer reads in the
    PR — without the reviewer closing anything on it. The deny names the PR it
    collides with, so a session can learn the number there and write the line;
    the report is what keeps that case in front of the session and the PR body
    in front of the reviewer. Read from the same text, and only that text, as
    `pr_create_replaced`.
    """
    return _create_text_prs(command, sibling_prs, lenient)


def pr_create_replaced(command, lenient=False):
    """The open PRs a `gh pr create` says, in its own `--title` or `--body`,
    that it replaces.

    A PR that deliberately replaces others overlaps them by construction, and
    the override is the wrong tool for that: it says nothing a reviewer reads.
    The body does. Naming #N there is a claim the reviewer will act on, so the
    exemption costs a public, checkable statement rather than a hidden prefix.

    Only the command's own text is read. A `--body-file` is a file the hook does
    not open, and nothing is read from GitHub — the replaced PR's own text is
    as closed a channel here as everywhere else.
    """
    return _create_text_prs(command, replaced_prs, lenient)


def pr_create_repo(command, lenient=False):
    """The `--repo` a `gh pr create` opens its PR in, or '' for the one `gh`
    resolves from the working directory. The open PRs compared have to be that
    repo's, or a create into an upstream is judged against the fork's queue."""
    for group in tokenize.simple_commands(command, lenient):
        if _is_gh_pr_create(group):
            return _flag_value(group, '--repo', '-R')
    return ''


# Flags that leave `git checkout <x>` / `git switch <x>` meaning "go to branch
# x". Anything else — `-b`, `-c`, `--detach`, `--orphan` — is a different
# operation, and the checked-out branch stays the better guess.
_SWITCH_QUIET_FLAGS = frozenset({'-q', '--quiet', '-f', '--force',
                                 '--progress', '--no-progress'})


def _switch_target(group):
    """The branch a `git checkout <branch>` or `git switch <branch>` moves to,
    or ''. A path checkout (`-- path`, two operands) is not a move."""
    argv = _strip_env_prefix(list(group))
    if (len(argv) < 3 or os.path.basename(argv[0]) != 'git'
            or argv[1] not in ('checkout', 'switch')):
        return ''
    operands = []
    for arg in argv[2:]:
        if arg.startswith('-') and arg not in _SWITCH_QUIET_FLAGS:
            return ''
        if not arg.startswith('-'):
            operands.append(arg)
    return operands[0] if len(operands) == 1 else ''


def pr_create_head(command, lenient=False):
    """The branch a `gh pr create` opens, or '' for the checked-out one.

    The hook runs before the command does, so in `git checkout x && gh pr
    create` HEAD is still the previous branch. A `--head` on the create wins;
    otherwise the last checkout or switch ahead of it in the chain names the
    branch.
    """
    moved = ''
    for group in tokenize.simple_commands(command, lenient):
        if _is_gh_pr_create(group):
            return _pr_create_head(group) or moved
        if _is_cd(group):
            moved = ''                   # a checkout before it was another repo's
        moved = _switch_target(group) or moved
    return ''


def _is_cd(group):
    argv = _strip_env_prefix(list(group))
    return bool(argv) and argv[0] == 'cd'


def _cd_target(group, here):
    """The directory a `cd` lands in from `here`, or None when the command
    alone cannot say — `cd -`, a variable, a substitution."""
    operands = [a for a in _strip_env_prefix(list(group))[1:]
                if a not in ('-L', '-P', '-e', '--')]
    if not operands:
        return os.path.expanduser('~')
    target = operands[0]
    if target == '-' or '$' in target or '`' in target:
        return None
    return os.path.normpath(os.path.join(here, os.path.expanduser(target)))


def pr_create_cwd(cwd, command, lenient=False):
    """The directory a `gh pr create` runs in, or None when it is unknowable.

    The hook runs before the command does, so in `cd ../fork && gh pr create`
    the session's directory is still the old checkout, and judging from there
    compares another repo's branch against another repo's open PRs."""
    here, moved_in = cwd, ()
    for _, body, group, _ in tokenize.joined_commands(command, lenient):
        if tokenize.left_body(moved_in, body):
            return None                  # the last `cd` may not have run
        if _is_gh_pr_create(group):
            return here
        if _is_cd(group):
            if body is None:
                return None              # in a function or `coproc` body
            moved_in = body
            here = _cd_target(group, here or '.')
            if here is None:
                return None
    return here


def create_overlaps(cwd, command, lenient=False):
    """(deny, siblings): the overlap hits that decide about this create.

    `deny` is the PRs it collides with that it names neither as replaced nor
    as a sibling; `siblings` the ones it names as siblings, which are reported
    instead. Each is `overlap.deciding`'s, so neither rests on path-only
    entries alone, and a replaced PR is in neither."""
    cwd = pr_create_cwd(cwd, command, lenient)
    if cwd is None:
        return [], []                    # somewhere the command alone can't name
    hits = overlap.overlapping_prs(cwd,
                                   pr_create_base(command, lenient),
                                   pr_create_head(command, lenient),
                                   pr_create_repo(command, lenient))
    replaced = pr_create_replaced(command, lenient)
    siblings = pr_create_siblings(command, lenient)
    hits = [hit for hit in hits if hit[0] not in replaced]
    return (overlap.deciding([hit for hit in hits if hit[0] not in siblings]),
            overlap.deciding([hit for hit in hits if hit[0] in siblings]))


# `gh` in command position: at the start, after whitespace or a shell operator,
# or opening a substitution (`$(gh …)`, `` `gh …` ``) — which the tokenizer
# hands back as one opaque token, so this is matched on the raw string. An
# optional path prefix covers `/usr/local/bin/gh`.
_GH_COMMAND_RE = re.compile(r'(?:\A|[\s;|&(`!])(?:[^\s;|&(`]*/)?gh\s')


def polls_gh(command):
    """Whether `command` invokes `gh` anywhere — the only CI a poll loop can be
    watching, since this plugin reads GitHub through `gh` and nothing else. A
    loop around some other subject is not this hook's business."""
    return bool(_GH_COMMAND_RE.search(command))


def is_backgrounded(tool_input):
    """Whether the Bash call was submitted with `run_in_background` — the
    harness's own signal that it will not block the session. Any truthy value
    counts; an unrecognised shape reads as backgrounded, which errs toward not
    denying."""
    return bool(tool_input.get('run_in_background'))


def classify_poll(command):
    """Return a short poll-shape label for a foreground-poll command, or None.

    Labels: 'gh_pr_checks_watch', 'gh_run_watch', 'sleep_loop'. None means the
    command is not a recognised foreground poll (defer — do NOT deny)."""
    groups = simple_commands(command)
    if not groups:
        return None
    has_loop_kw = False
    has_sleep = False
    for group in groups:
        if _is_gh_pr_checks_watch(group):
            return 'gh_pr_checks_watch'
        if _is_gh_run_watch(group):
            return 'gh_run_watch'
        # The second read takes `while` after an assignment too. bash rejects
        # that string, but the override advice taught it until Q85, so it is
        # denied with advice naming the form bash runs rather than let through
        # to a syntax error.
        loop_words = (tokenize.split_reserved(group)[0]
                      + tokenize.split_reserved(_strip_env_prefix(group))[0])
        if {'while', 'until'} & set(loop_words):
            has_loop_kw = True
        if _leading_word(group) == 'sleep':
            has_sleep = True
    if has_loop_kw and has_sleep and polls_gh(command):
        return 'sleep_loop'
    return None


_SHAPE_DESC = {
    'gh_pr_checks_watch': '`gh pr checks --watch` blocks the session until CI '
                          'finishes',
    'gh_run_watch': '`gh run watch` blocks the session until the run finishes',
    'sleep_loop': 'a `while/until … sleep …` poll loop blocks the session and '
                  'burns tokens',
}


def build_reason(shape):
    """The deny (fix-it) message pointing the session at the watcher."""
    plugin_root = os.environ.get('CLAUDE_PLUGIN_ROOT', '')
    watcher = os.path.join(plugin_root, 'scripts', 'pr-sentinel-watch.sh') \
        if plugin_root else 'scripts/pr-sentinel-watch.sh'
    desc = _SHAPE_DESC.get(shape, 'this command foreground-polls CI')
    example = ('while …; do PR_SENTINEL_OVERRIDE="why this once" '
               'gh pr checks <PR>; sleep 30; done' if shape == 'sleep_loop'
               else 'PR_SENTINEL_OVERRIDE="why this once" <command>')
    return (
        f'pr-sentinel: refusing to foreground-poll CI — {desc}. Launch the '
        f'PR Sentinel watcher as a BACKGROUND task (run_in_background) instead:\n'
        f'    bash "{watcher}" <PR>\n'
        f'It sleeps (zero idle tokens) and wakes this session when a check '
        f'fails, a conflict appears, the PR goes green, or the PR closes. '
        f'When it wakes you, act on the reported event, push, and relaunch it. '
        f'Never auto-merge.\n'
        f'If there is no PR to watch — a tag-triggered release build, or a '
        f'push to main — run a bounded watch as a background task '
        f'(run_in_background: true):\n'
        f'    timeout <seconds> gh run watch <run-id> --exit-status\n'
        f'or, with no run id yet, a bounded loop:\n'
        f"    timeout <seconds> bash -c '<loop>'\n"
        f'or give a polling loop to the Monitor tool, bounded by its '
        f'timeout_ms; only a foreground call is denied.\n'
        f'If you genuinely need this one command, re-run it with an inline '
        f'PR_SENTINEL_OVERRIDE=<reason> prefix on the gh command itself: '
        f'{example}. Inside a loop or an `if`, the prefix goes on the gh '
        f'command wherever it sits, in the body or the condition (`while ! '
        f'PR_SENTINEL_OVERRIDE=… gh pr checks <PR>; do …`), never in front '
        f'of `while`, `until` or `if`, where bash rejects the line as a '
        f'syntax error.'
    )


def build_duplicate_reason(pr, task_ids):
    """The reason attached to a duplicate-launch deny. Names the running task so
    the session can stop it in one call rather than being left with no move."""
    return (
        f'pr-sentinel: refusing a SECOND watcher on #{pr} — this session '
        f'already has one running, and it re-reads the PR head on every poll, '
        f'so it covers the latest push. Two watchers wake this session twice '
        f'for every event and poll GitHub twice as often. Do nothing: the '
        f'running watcher will wake you. '
        + watchers.stop_hint(pr, task_ids)
        + ' If you need a second one — or you have checked and that task is '
          'NOT running, so this PR would be left unwatched — re-run with an '
          'inline PR_SENTINEL_OVERRIDE=<reason> prefix.')


def build_allow_reason():
    """The reason attached to the watcher-launch auto-allow."""
    return (
        'pr-sentinel: auto-approving the first-party PR Sentinel watcher launch '
        '— a read-only background task that polls GitHub-controlled check state '
        'and wakes this session on a failure, conflict, green, or close. Gated '
        'by PR_SENTINEL_AUTOALLOW (set it to 0 to keep the base Bash prompt).'
    )


def emit_context(text):
    """Say `text` to the session without deciding anything; nothing if empty."""
    if text:
        print(json.dumps({'hookSpecificOutput': {
            'hookEventName': 'PreToolUse', 'additionalContext': text}}))


def run(data):
    """Decide the PreToolUse verdict for `data`, and print it if there is one.

    Called by the `pr-sentinel.py` entry point, which owns the stdin parse and
    the fail-open wrapper. Emitting nothing is the defer."""
    # `hooks.json` names Monitor so that it arrives as itself. A bare "Bash"
    # matcher catches it too (seen on Claude Code 2.1.317 and later), rewritten
    # to `Bash` with only the command and description, which reads as a
    # foreground call.
    tool_name = data.get('tool_name')
    if tool_name not in ('Bash', 'Monitor'):
        return
    tool_input = data.get('tool_input') or {}
    command = tool_input.get('command') or ''
    if not command.strip():
        return

    # Read once: all three denies honour the same escape hatch.
    overridden = bool(os.environ.get('PR_SENTINEL_OVERRIDE', '').strip()
                      or inline_override(command))

    # A launch for a PR this session is already watching is pure duplication;
    # deny it and name the task that would stop the incumbent. Checked before
    # the auto-allow, which would otherwise wave the duplicate straight through.
    # Fail-safe both ways: an unrecognised launch shape yields no PR number, and
    # an unreadable transcript yields no live watchers, so either defers.
    launch_pr = watcher_launch_pr(command)
    if (launch_pr and os.environ.get('PR_SENTINEL_DISABLE') != '1'
            and not overridden):
        # Exclude THIS call: the harness writes the in-flight Bash tool_use
        # entry before running the hook, so the transcript already names the
        # launch under decision.
        live = watchers.live_watchers(data.get('transcript_path'),
                                      exclude=(data.get('tool_use_id'),))
        if launch_pr in live:
            print(json.dumps({'hookSpecificOutput': {
                'hookEventName': 'PreToolUse',
                'permissionDecision': 'deny',
                'permissionDecisionReason': build_duplicate_reason(
                    launch_pr, live[launch_pr])}}))
            return

    # Auto-allow the plugin's OWN watcher launch (default on) so the session
    # isn't prompted by the base Bash permission on every (re)launch. The match
    # is airtight and fail-safe (see is_watcher_launch): any doubt falls through
    # to the normal permission system rather than allowing.
    if _autoallow_enabled() and is_watcher_launch(command):
        print(json.dumps({'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'permissionDecision': 'allow',
            'permissionDecisionReason': build_allow_reason()}}))
        return

    # A `gh pr create` over another open PR's lines. Ahead of the backgrounded
    # early return on purpose: backgrounding a create still opens the PR, so
    # unlike a foreground poll it is not the fix. The probes fail silent, so a
    # machine with no `gh`, no credentials, or a base ref that won't resolve
    # yields no hits and the create proceeds.
    report = ''
    if overlap.enabled() and not overridden and is_pr_create(command):
        hits, siblings = create_overlaps(data.get('cwd'), command)
        if hits:
            print(json.dumps({'hookSpecificOutput': {
                'hookEventName': 'PreToolUse',
                'permissionDecision': 'deny',
                'permissionDecisionReason': overlap.build_reason(hits)}}))
            return
        # Held to the end rather than printed here: a poll chained after the
        # create must still be denied, and the hook prints one verdict.
        if siblings:
            report = overlap.build_sibling_report(siblings)
    # A create the strict parse cannot lex — an apostrophe in its body is
    # enough — is one this side must not deny on. The lenient parse may still
    # find it, and then the check runs and REPORTS, so a defer here is no
    # longer silence the session reads as a deny it overrode. No decision is
    # set: the create takes the normal permission flow either way.
    elif (overlap.enabled() and not overridden
          and is_pr_create(command, lenient=True)):
        hits, siblings = create_overlaps(data.get('cwd'), command, lenient=True)
        emit_context(overlap.build_report(overlap.deciding(hits + siblings)))
        return

    # A detached call can't block the session or burn idle tokens, so the harm
    # the deny names doesn't apply. Checked after the auto-allow, which the
    # watcher's own (backgrounded) launch still needs.
    if tool_name == 'Monitor' or is_backgrounded(tool_input):
        emit_context(report)
        return

    if overridden:
        return  # escape hatch: defer to the normal permission system

    shape = classify_poll(command)
    if shape is None:
        emit_context(report)
        return  # not a recognised foreground poll: defer (never deny unsure)

    print(json.dumps({'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'permissionDecision': 'deny',
        'permissionDecisionReason': build_reason(shape)}}))

