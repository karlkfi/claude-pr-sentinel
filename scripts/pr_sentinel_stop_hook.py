#!/usr/bin/env python3
"""Stop hook: the backstop that makes the advisory PostToolUse nudge reliable.

When a session ends its turn responsible for a pull request it has not concluded
(one it opened with `gh pr create`, or one it launched a watcher for),
with no live watcher tracking it, this hook BLOCKS the stop ONCE and tells the
session to launch the pr-sentinel background watcher before stopping. It respects
`stop_hook_active` so it can never loop: a stop that is itself the continuation
of a prior stop-hook block is allowed straight through.

Its inputs are all LOCAL: the session's own transcript (`transcript_path`) and
each watcher's own output file (its path learned from the harness's completion
notification for that background task). It makes NO network call, reads no
process table, writes nothing, and never touches the PR body or comment stream
(the excluded injection channel — see docs/DESIGN.md). Signals used:

  * Which PR is this session responsible for?  -> a `gh pr create` correlated
    with the PR URL that command printed, plus any PR the session launched a
    watcher for (a session that babysits a PR owns its follow-through, e.g. one
    resumed onto a branch whose PR an earlier session opened). When the create
    printed a URL the transcript never captured — output redirected to a log,
    or truncated — a second route resolves the number: the harness's own
    `pr-link` record, but ONLY one that is both emitted inside that create's own
    tool-call window and names a PR this transcript has not mentioned before.
    Both narrowings are load-bearing, because a `pr-link` standing alone is not
    an ownership signal: the harness emits one for ANY PR URL the session
    surfaces — a `gh pr view`/`gh pr comment` on someone else's PR produces the
    same record as a create — and it re-emits an already-linked PR after
    unrelated commands, so a stale one can land in a failed create's window.
    Reading "referenced" as "opened" caused false-positive blocks (PR #22); these
    two conditions keep the fallback clear of that while giving the backstop a
    resolution path the PostToolUse nudge does not share (#60). Best-effort: the
    harness emits these records for the session's own repo, so a create run
    against a different one leaves nothing to correlate. That case — and the
    larger one where no record is emitted at all — is covered by reading the
    file the create redirected its own output to: `gh pr create … > out.log`
    printed the URL, just not where the transcript could see it. The path comes
    from the create's own command string (model-authored, never tool output or
    CI-log text), is read byte-capped, and yields nothing unless it holds a
    github.com PR URL — so a command that opened no PR resolves nothing.
  * Is a watcher still running?  -> a `run_in_background` launch of
    `pr-sentinel-watch.sh <PR>` records a `tool_use` id; when that background
    task exits, the harness records a `<task-notification>` carrying the same
    `<tool-use-id>` and a `<status>`. A watcher is LIVE iff its launch id has no
    task-notification yet. This is a harness-generated record — untrusted CI-log
    text cannot forge it. A live background watch that is NOT this plugin's
    watcher is read off the same launches and never answers this question: it
    covers merge state, and need not report check conclusions at all, so the
    block still fires and only names it, rather than telling a session that
    armed one that nothing is watching (Q40).
  * Was the PR handed off?  -> a `gh pr merge`/`close`, or a watcher terminal
    `ready`/`closed`/`blocked` report (NOT the non-terminal `ready_watching` and
    `blocked_watching` notices a `PR_SENTINEL_WATCH_UNTIL=closed` watcher emits
    on a still-open PR — that watcher keeps polling and may yet exit needing a
    relaunch, so treating it as a handoff would reopen the coverage gap the mode
    exists to close).
    For each completed watcher the hook reads that
    watcher's OWN output file DIRECTLY (path from the task-notification), so the
    signal does not depend on how — or whether — the session surfaced the output:
    a Bash `cat`/`tail` of it counts, not only the Read tool (issue #14). A
    concluded marker is trusted only as a whole line, in text with no CI-log
    excerpt banner: only a `check_failure` report embeds a log, so a marker
    beside a banner could be a forged log line. The file is a temp
    file the plugin cannot keep — it is reaped while long sessions are still
    running — so when it is gone the report is recovered from the transcript:
    the Read tool's result for that path, or the result of the `cat`/`tail`
    that read it, keyed on the command naming a path the hook already knows is
    that launch's output file. A `tail` too short to reach the event line still
    prints the report's last line, which repeats the event. When the same call
    ran something after the read, a marker counts only where the report itself
    must have put it (`_read_concludes`).
    Without that second route a session resumed
    after a gap re-blocks over a PR its watcher concluded days earlier.
    A launch that redirected the watcher's own output —
    `… pr-sentinel-watch.sh 42 > w42.log 2>&1` — leaves
    that task output file holding only the echoed exit code, so the report is
    read from the redirect target instead; the path comes from the launch's own
    command string, the same model-authored source the create route reads, and
    a `$VAR` in it resolves against a literal that command assigned earlier.

  * Is the Claude desktop app's PR bar on this session?  -> a `tool_use` whose
    name starts `mcp__ccd_pr__`. It never suppresses the block — a bound PR
    wakes nobody while the app's Auto-fix is off — and only adds a clause
    answering the app's own "never poll CI yourself" instruction.

We cannot verify check status locally (that needs a network call), so "checks
still pending" is approximated as "owned, not handed off, unwatched". The block
is safe under that approximation: it fires at most once per stop-chain
(`stop_hook_active` lets the continuation through) and only asks the session to
launch the watcher, which then authoritatively determines check state (and exits
`ready` at once if the PR is already green). A watcher wake-up starts a NEW
stop-chain, so a genuinely-stuck PR could re-block on each relaunch; to avoid
that livelock we DAMPEN, and the stop is allowed with a non-blocking warning
instead. A `check_failure` dampens once two separate watcher runs have reported
it at the same head SHA with no failure gone: every dampenable event asks the
session to push, so an unmoved head is proof no push happened between them. A
`git push` after the later report ends that proof, and the PR blocks again. A
heal event (`conflict`, `behind`, `base_fixed`, `dequeued`, and a `base_failure`
notice that ran out the watch budget) dampens on its FIRST report, provided no
Bash call in this transcript has run `git push` since that report arrived: the
usual reason a heal report stands is that the heal is already committed locally
and waiting on the project's gate, which is exactly when a relaunch has no move
available (#50), and the push check stands in for the second report's head SHA.
It reads only the transcript's own command strings, tokenized; any `git … push`
counts, a deletion or a failed push included, so the error is toward blocking.
A push made through a wrapper script, through a shell tool other than Bash, or
from outside this session leaves no such call, and gets the warning where a
relaunch would have earned a block.

The same dampening covers the case with no watcher report at all: a PR this hook
already blocked over once, with no watcher launched since, is warned about
rather than blocked again. The one signal it reads for that is a record only the
harness writes — its own verbatim copy of the earlier block — so nothing a tool
result carries can fake it. Repeating an ask the session did not act on cannot
help the session that had no move to make: one working under a dispatch protocol
never runs `gh pr merge` for a PR another session concludes, which leaves the
watcher's terminal report as its only route to a quiet turn end, and nothing at
all once the watcher fails to arm (#77). The first block still fires, because
launching the watcher is the right ask even there — on an already-merged PR it
answers `closed` on the first poll.

Fail-open on ANY uncertainty: unparseable input, unreadable transcript, no
opened PR, a concluded PR, or a live watcher -> emit nothing (allow the stop). It
must never break a session. PR_SENTINEL_DEBUG=1 re-raises. PR_SENTINEL_DISABLE=1
disables it (parity with the PostToolUse nudge).

Reached from `scripts/pr-sentinel.py`, which reads the Stop hook JSON on stdin
and calls `run()` with it; this module emits a block decision on stdout (or
nothing).
"""
import calendar
import collections
import json
import os
import re
import sys
import time

# The launch/completion records are read through the shared scan all three
# hooks use, so "is a watcher live for this PR" has exactly one definition.
# The path insert makes the sibling import work whether this file is run as a
# script or loaded by path (as the tests load it).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pr_sentinel_watchers as watchers   # noqa: E402
import pr_sentinel_guard as guard         # noqa: E402

PR_URL_RE = watchers.PR_URL_RE
WATCH_ARG_RE = watchers.WATCH_ARG_RE
NOTIF_TOOL_ID_RE = watchers.NOTIF_TOOL_ID_RE
NOTIF_OUTFILE_RE = watchers.NOTIF_OUTFILE_RE
pr_number = watchers.pr_number

# A watcher TERMINAL report that means "nothing left to babysit" for a PR.
# `blocked` counts: its two causes — an outstanding approval, or a required
# check that never registered — both need a human, and neither can be waited
# out, so re-blocking the stop would only have the session relaunch a watcher
# that re-reports it (the livelock the check_failure dampening exists to avoid).
# `unchecked` counts for the same reason: no check has reported on the head at
# all, which is either a repo that runs none on this PR or an Actions incident,
# and neither is a thing the session can fix by pushing. `ready_draft` counts as
# `ready` does: green, with the one remaining step (`gh pr ready`) the session's
# own, so a watcher relaunched over it would re-report it forever.
CONCLUDED_EVENTS = frozenset(
    ('ready', 'ready_draft', 'closed', 'blocked', 'unchecked'))

# The events the watcher reports and then keeps polling past. Any other event
# ends its run, so a report holds at most one that is not in here. The PR is
# still open after a `*_watching` notice, so none of these is a handoff.
NOTICE_EVENTS = frozenset(
    ('base_failure', 'repeat_failure', 'repeat_report', 'ready_watching',
     'ready_draft_watching', 'blocked_watching', 'unchecked_watching'))

# An event line, whole. A CI log line and the report's own `Failed checks:`
# line can both carry the words further in, where a job's name put them. The
# number is the one the Read tool or `grep -n` puts ahead of a line.
_EVENT_LINE = r'^(?:[ \t]*\d+[\t:])?PR-SENTINEL EVENT: (%s)$'

# The banner the watcher prints before every embedded CI-log excerpt. Everything
# from the FIRST such banner onward is semi-untrusted log text (a compromised
# dependency's test output can reach it), so a trusted `PR-SENTINEL EVENT:`
# marker is only honoured in the report header region ABOVE it. The watcher
# always writes its own header first, so the real marker always precedes this.
LOG_EXCERPT_BANNER = '----- BEGIN CI LOG EXCERPT'
LOG_EXCERPT_END = '----- END CI LOG EXCERPT'

# What every watcher report opens with. Used to tell a file the watcher wrote
# from one it did not: a launch that redirected the watcher's output leaves the
# harness's own task output file holding just the echoed exit code, which is
# non-empty and says nothing.
EVENT_MARKER = 'PR-SENTINEL EVENT:'

# The last line of a report, repeating its event for a session that read only a
# `tail`. Trusted only through `_read_concludes`.
END_MARKER_RE = re.compile(r'^PR-SENTINEL END: ([\w-]+)$', re.MULTILINE)

# Either marker, as a command prints it.
_MARKER_RE = re.compile(r'^PR-SENTINEL (EVENT|END): ([\w-]+)$', re.MULTILINE)

# What the harness adds to a task's output file once the task has exited.
_EXIT_LINES_RE = re.compile(r'\n\n\[exited with code \d+\]$', re.MULTILINE)

# What the harness leaves where it cut a long tool result, which may have
# dropped the report's real last line.
_CUT_RESULT_RE = re.compile(
    r'<persisted-output>|characters truncated\]|earlier output omitted')

# Terminal events a repeat of which means "nothing moved": every one of them
# asks the session to change the PR and push, so a second report at the SAME head
# commit proves no push happened between them. `check_failure` is the original
# case (#9); the heal events are the ones where a repeat is most reliably NOT
# actionable — the session has usually already healed the branch on disk and is
# waiting on its own gate before pushing, so the remote head cannot have moved
# yet (#50). `base_fixed` is a heal event in that sense too: it asks for a
# rebase and a push, so a second one at the same head says the branch was
# never updated. The non-terminal notices (`base_failure`, `repeat_failure`,
# `repeat_report`, `ready_watching`, `blocked_watching`, `unchecked_watching`)
# are excluded: the watcher keeps polling past them, so they are not the report
# the session is being blocked over — except a `timeout` ending a watch on a
# `base_failure` or repeat notice, which `_report_signature` signs as the event
# that notice stands for. So are the concluded events, which already suppress
# the block outright.
DAMPENABLE_EVENT_RE = re.compile(
    _EVENT_LINE % 'check_failure|conflict|behind|dequeued|base_fixed',
    re.MULTILINE)

# Any watcher event marker, terminal or notice. Used only to tell which event
# ENDED a report, for the one non-dampenable terminal that still gets dampened:
# a `timeout` after a `base_failure` or repeat notice. That watch spent its
# whole budget on a state the session has nothing to push for, so a relaunch at
# the same head waits out another identical hour.
ANY_EVENT_RE = re.compile(_EVENT_LINE % r'[\w-]+', re.MULTILINE)

# The events whose single report dampens while the session has not pushed since
# it: each one's next action is a heal or a human, not a diagnosis, so a second
# report would tell the session nothing it did not already have. `check_failure`
# is left out — a failure is usually news, and acting on it is what the block
# is for.
HEAL_EVENTS = frozenset(
    ('conflict', 'behind', 'base_fixed', 'dequeued', 'base_failure'))

# The opening words of the block message, which double as how a block this hook
# ALREADY made is found on a later turn: the harness records the reason verbatim
# in records only it writes (see `_prior_block_prs`).
BLOCK_MARKER = 'pr-sentinel: you are ending your turn'

# The PRs a recorded block named, from that message's own phrasing
# ("pull request #7" / "pull requests #7, #9").
_BLOCKED_PRS_RE = re.compile(r'pull requests?\s+((?:#\d+(?:,\s*)?)+)')
_HASH_NUM_RE = re.compile(r'#(\d+)')

# The dampening reason for a PR this hook already blocked over once with no
# watcher launched since. Not an event name, so a future watcher event cannot
# collide with it.
REPEAT_ASK = 'repeat_ask'

# The report-header fields that identify WHICH occurrence of an event it is: the
# head commit SHA (every dampenable event carries one) and, for `check_failure`,
# the set of failed checks. Both are matched only in the header region (above the
# excerpt banner), so a forged line in a CI log cannot drive the dampening.
# Deliberately NOT line-anchored: a Read result reaches the transcript in
# `cat -n` form (a line-number + tab prefix), and the header region is entirely
# watcher-authored, so a leading, unanchored search is both safe and
# prefix-robust.
FAILED_CHECKS_RE = re.compile(r'Failed checks:[ \t]*([^\n]*)')
HEAD_SHA_RE = re.compile(r'Head SHA:[ \t]*(\S+)')
# The report a `repeat_failure` or `repeat_report` notice declined to repeat.
ALREADY_REPORTED_RE = re.compile(
    r'Already reported:[ \t]*(check_failure|conflict|behind|base_fixed)(?![\w-])')

# The hook reads only the HEADER of a watcher output file (the marker and the
# check_failure signature both sit above the first CI-log excerpt), so a byte cap
# bounds the read: it comfortably spans the fixed-template header plus the first
# excerpt banner, and a truncated read only ever yields watcher-authored header
# text, which is safe.
_OUTFILE_READ_CAP = 65536

# A tool call, matched on the raw line. Used ONLY to close a `gh pr create`'s
# correlation window, and only while one is open, so it costs nothing on the
# rest of the transcript. It has to work on the raw line because most tool calls
# carry none of the needles below and are never parsed. Matching the `type`
# field keeps it off a `tool_use_id` on a result entry.
TOOL_USE_LINE_RE = re.compile(r'"type":\s*"tool_use"')

# The Claude desktop app's PR tools. A session that called one is running under
# the app's PR bar, whose instructions tell the model never to poll CI itself —
# the opposite of this hook's ask — so the block has to say which one applies.
APP_PR_TOOL_PREFIX = 'mcp__ccd_pr__'

# Cheap line pre-filter: only JSON-parse transcript lines that can carry a
# signal we care about. Everything else (the bulk of a session) is skipped.
# The shared scan's needles are unioned in so a single pass feeds it too.
_NEEDLES = tuple(set(
    ('PR-SENTINEL EVENT', 'pr create', 'pr merge', 'pr close', '/pull/',
     'push', BLOCK_MARKER, APP_PR_TOOL_PREFIX)
) | set(watchers.SCAN_NEEDLES))


# The redirect on the same simple command as a `gh pr create`: `> out.log`,
# `>> out.log`, `&> out.log`. A backtick in the target is left alone — the hook
# cannot run a substitution, and guessing would read the wrong file. `$` is
# captured and resolved against `_ASSIGN_RE` below.
_REDIRECT_RE = re.compile(r"""(?:&|\d)?>>?\s*("[^"`]+"|'[^'`]+'|[^\s;&|<>`]+)""")

# A `NAME=<literal>` assignment, which is what a redirect target built from a
# variable expands against: sessions routinely park a long scratchpad path in
# one and redirect through it (`S=/tmp/…/scratchpad`, then `… > "$S/w.log"`),
# and refusing that shape left an already-merged PR blocking the stop. Only
# a plain literal value counts — one carrying `$` or a backtick is skipped, so
# nothing half-expanded ever becomes a path.
_ASSIGN_RE = re.compile(
    r"""(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=("[^"$`]*"|'[^'`]*'|[^\s;&|<>$`]*)""")

# `$VAR` / `${VAR}` inside a redirect target.
_VAR_RE = re.compile(r'\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?')

# A `cd` to a literal path earlier in the same command, which is what a relative
# redirect target resolves against (`cd /path/to/repo && gh pr create … > o.log`).
_CD_RE = re.compile(r"""\bcd\s+("[^"$`]+"|'[^'$`]+'|[^\s;&|<>$`]+)""")

# The create's redirected output is read only for its URL, so a small cap is
# plenty: `gh` prints the URL on the first line.
_REDIRECT_READ_CAP = 8192

# How far a redirect file's mtime may predate its create's own entry timestamp
# before the file reads as a leftover from an earlier run. Only clock jitter
# needs absorbing — a genuinely stale log is minutes or hours old, not seconds.
_MTIME_SLACK = 60


def _unquote(token):
    return token.strip().strip('"\'')


def _expand_vars(token, command_prefix):
    """`token` with every `$VAR`/`${VAR}` replaced by the literal that `VAR` was
    assigned earlier in the SAME command string (last assignment wins), or
    `None` if any `$` survives — an inherited environment variable, a
    substitution, or a name never assigned here. Only the command the harness
    recorded is consulted, so the expansion reads a path the model wrote, never
    the hook's own environment."""
    assigned = {}
    for m in _ASSIGN_RE.finditer(command_prefix):
        value = _unquote(m.group(2))
        if value:
            assigned[m.group(1)] = value
    out = _VAR_RE.sub(lambda m: assigned.get(m.group(1), m.group(0)), token)
    return None if '$' in out else out


def _redirect_target(command, cd_before, segment_from, cwd, appends_ok=True):
    """The absolute path the simple command running at `segment_from` sent its
    output to, or None. Only that command's own segment is considered, so an
    unrelated redirect elsewhere in a chain is not mistaken for it. A relative
    target resolves against a literal `cd` before `cd_before`, else the entry's
    `cwd`; `/dev/…` and anything the hook cannot expand yield None. With
    `appends_ok` false, `>>` is declined too."""
    segment = re.split(r'[;\n]|&&|\|\||(?<![0-9&])\|',
                       command[segment_from:])[0]
    rm = _REDIRECT_RE.search(segment)
    if not rm:
        return None
    if not appends_ok and '>>' in rm.group(0):
        return None
    target = _unquote(rm.group(1))
    if '$' in target:
        # Single quotes suppress expansion in the shell, so a `$` inside them is
        # part of the filename and there is nothing here to resolve it against.
        if rm.group(1).startswith("'"):
            return None
        target = _expand_vars(target, command[:segment_from + rm.start(1)])
        if target is None:
            return None
    if not target or target.startswith('/dev/'):
        return None
    if target.startswith('~'):
        target = os.path.expanduser(target)
    if os.path.isabs(target):
        return target
    cm = _CD_RE.search(command[:cd_before])
    base = os.path.expanduser(_unquote(cm.group(1))) if cm else (cwd or '')
    if not os.path.isabs(base):
        return None
    return os.path.join(base, target)


def _create_redirect_path(command, cwd):
    """The absolute path a `gh pr create` in this command sent its output to, or
    None."""
    m = re.search(r'\bgh\b(?:\s+\S+)*?\s+pr\s+create\b', command)
    return _redirect_target(command, m.start(), m.end(), cwd) if m else None


def _watcher_redirect_path(command, cwd):
    """The absolute path a watcher launch in this command sent the WATCHER's own
    output to, or None — `bash …/pr-sentinel-watch.sh 42 > w42.log 2>&1; …`,
    the shape a session reaches for so a backgrounded call can carry its exit
    status out. The redirect takes the terminal report away from the harness's
    task output file, which is where the handoff signal below is read from, so
    the launch's own command string is what says where the report went instead.

    Truncating redirects only: `>>` appends run after run, so the header region
    — the only region a marker is trusted in — stays the FIRST run's, and a
    later relaunch would keep reading an event it never reported."""
    m = WATCH_ARG_RE.search(command)
    if not m:
        return None
    # The segment runs from the script name, not from after the PR argument,
    # so a terminator glued to it (`… watch.sh 42; git log > x`) can never put
    # the NEXT command's redirect inside this launch's segment.
    return _redirect_target(command, m.start(), m.start(), cwd,
                            appends_ok=False)


def _entry_epoch(timestamp):
    """An entry's ISO-8601 UTC `timestamp` as epoch seconds, or None if absent
    or in a shape this cannot read."""
    if not isinstance(timestamp, str):
        return None
    try:
        return calendar.timegm(time.strptime(timestamp[:19], '%Y-%m-%dT%H:%M:%S'))
    except ValueError:
        return None


def _redirected_pr_urls(path, created_after=None):
    """The github.com PR URLs in a create's redirected output file. Empty on any
    I/O trouble or when the file names no PR — a create that opened nothing
    (`--help`, a failure, `--dry-run`) leaves no URL to find.

    `created_after` is the create's own timestamp, and a file older than that is
    ignored: log paths get reused (`tmp/prcreate.log` in the same worktree run
    after run), so a create that failed would otherwise read the PREVIOUS run's
    URL and claim a PR this session never opened. An unreadable timestamp skips
    the check rather than suppressing the route."""
    try:
        if created_after is not None:
            if os.path.getmtime(path) < created_after - _MTIME_SLACK:
                return []
        with open(path, encoding='utf-8', errors='replace') as fh:
            text = fh.read(_REDIRECT_READ_CAP)
    except OSError:
        return []
    return [m.group(0) for m in PR_URL_RE.finditer(text)]


def _is_pr_create(command):
    """True if a command string runs `gh pr create`. The guard's classifier,
    because the create's output is what this hook credits as the session's own
    PRs: a script written through a heredoc that merely names `gh pr create`
    once claimed every PR URL that script went on to print."""
    return guard.is_pr_create(command, lenient=True)


# Shells whose `-c` string is itself a command line.
_SHELLS = frozenset(('bash', 'sh', 'zsh', 'dash'))


def _pr_close_targets(command):
    """PR numbers a `gh pr merge`/`gh pr close` in this command concludes.
    Tokenized like `_is_pr_create`: a heredoc or a quoted string that only
    names `gh pr merge 42` would otherwise conclude 42 and hide its block."""
    targets = set()
    for group in guard.tokenize.simple_commands(command, True):
        argv = guard._strip_env_prefix(list(group))
        if (len(argv) > 3 and os.path.basename(argv[0]) == 'gh'
                and argv[1] == 'pr' and argv[2] in ('merge', 'close')):
            num = pr_number(argv[3])
            if num:
                targets.add(num)
    return targets


def _runs_git_push(command):
    """True if any simple command in `command` carries a `git` word followed by
    `push`, which reaches through `timeout`, `sudo`, `env`, `xargs` and the like
    without naming them, and into a `bash -c` string. Deliberately looser than
    the PostToolUse classifier, which resolves the remote with local `git`
    reads: here a false positive only costs a block, so a deletion, a failed
    push and an `echo git push` all count."""
    for group in guard.tokenize.simple_commands(command, True):
        for i, word in enumerate(group):
            base = os.path.basename(word)
            if base == 'git' and 'push' in group[i + 1:]:
                return True
            if base in _SHELLS:
                for flag, arg in zip(group[i + 1:], group[i + 2:]):
                    if (flag.startswith('-') and 'c' in flag
                            and _runs_git_push(arg)):
                        return True
    return False


def _block_texts(content):
    """Yield text from a message `content`, which may be a string, or a list of
    blocks (tool_result / text) whose payloads are strings or nested blocks."""
    if isinstance(content, str):
        yield content
        return
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        if isinstance(block.get('text'), str):
            yield block['text']
        inner = block.get('content')
        if isinstance(inner, str):
            yield inner
        elif isinstance(inner, list):
            for sub in inner:
                if isinstance(sub, dict) and isinstance(sub.get('text'), str):
                    yield sub['text']


def _entry_text(obj, content):
    """All human/tool text on one transcript entry: message content plus a
    structured Bash `toolUseResult` stdout/stderr, if present."""
    parts = list(_block_texts(content))
    tur = obj.get('toolUseResult')
    if isinstance(tur, dict):
        parts += [tur[k] for k in ('stdout', 'stderr') if isinstance(tur.get(k), str)]
    return '\n'.join(parts)


_notification_text = watchers.notification_text


def _report_header_region(text):
    """The part of a watcher report ABOVE its first CI-log excerpt — the region
    the watcher itself writes, before any semi-untrusted log text. Splitting at
    the FIRST banner is what makes it forgery-proof: the real header always
    precedes all excerpts, so a marker planted inside a log cannot climb above
    one. If no banner is present the whole text is header."""
    return text.split(LOG_EXCERPT_BANNER, 1)[0]


def _shows_log(text):
    """True if either CI-log banner is in `text`. Only a `check_failure` report
    embeds a log. A `tail` can start inside one, where a forged marker has no
    BEGIN banner above it but still has the END banner below."""
    return LOG_EXCERPT_BANNER in text or LOG_EXCERPT_END in text


def _shows_unfinished(text):
    """True if `text` holds a report on a PR that is not finished: one that
    embeds a log, or ended on an event that leaves the PR open."""
    events = {*ANY_EVENT_RE.findall(text), *END_MARKER_RE.findall(text)}
    return _shows_log(text) or bool(events - NOTICE_EVENTS - CONCLUDED_EVENTS)


def _reports_concluded(text):
    """True if this report text says its PR is finished.

    Every event that ends a run has to agree, so a forged `ready` from the log
    cannot overrule the `check_failure` a `grep` printed above it."""
    return (not CONCLUDED_EVENTS.isdisjoint(ANY_EVENT_RE.findall(text))
            and not _shows_unfinished(text))


_WORD = r"""(?:"[^"]*"|'[^']*'|[^\s"';&|<>()]+)"""
_OPTIONS = r'(?:\s+(?:-[-\w=+]+|\+?\d+))*'
_STDERR = r'(?:\s+2>(?:&1|\s*/dev/null))?'


def _report_read(command, path):
    """The read of `path` that opens `command`, or None.

    Only a `cd` may come first, and the read may name no other file: anything
    else could print a log ahead of the report, or open a group, a loop or a
    substitution whose output is filtered further on. The groups:

      * tail1, tail2 — the options of the `tail` that prints to the last line
      * picks — set when a `grep` or `sed` chose the lines
      * rest — the commands after the read, blank when it ran alone"""
    file = r"""(?:%s|"%s"|'%s')""" % ((re.escape(path),) * 3)
    slices = rf'(?:head|tail){_OPTIONS}{_STDERR}'
    picks = rf'(?:grep|sed){_OPTIONS}\s+{_WORD}'
    return re.match(
        rf'\s*(?:cd\s+{_WORD}\s*(?:&&|;|\n)\s*)*'
        rf'(?:tail(?P<tail1>{_OPTIONS})\s+{file}{_STDERR}'
        rf'|cat\s+{file}{_STDERR}\s*\|\s*tail(?P<tail2>{_OPTIONS}){_STDERR}'
        rf'|(?:cat|head|tail){_OPTIONS}\s+{file}{_STDERR}(?:\s*\|\s*{slices})*'
        rf'|(?P<picks>(?:(?:cat|head|tail){_OPTIONS}|{picks})\s+{file}{_STDERR}'
        rf'(?:\s*\|\s*(?:{slices}|{picks}{_STDERR}))*))'
        r'\s*(?:$|;|&&|\|\||\n)(?P<rest>.*)', command, re.DOTALL)


def _tail_lines(options):
    """How many lines a `tail` with these options prints, or None if that is
    not one plain count."""
    if not options.strip():
        return 10
    m = re.fullmatch(r'\s+(?:-n\s*|--lines=|-)(\d+)', options)
    return int(m.group(1)) if m else None


def _read_concludes(command, path, text):
    """True if `text`, the result of `command`, shows the report at `path`
    ending on a finished PR.

    When other commands ran after the read, one of them may have printed a log,
    so a marker counts only where the report itself must have put it: the event
    on the first line, or the end marker with the harness's exit lines after it,
    all within the lines `tail` was asked for. The marker alone is not enough:
    the harness drops a blank first line, which moves the next command's output
    up by one. Discarding stderr hides that the file was gone, which moves it
    all the way up."""
    read = _report_read(command, path)
    if read is None or _shows_log(text):
        return False
    tail = read['tail1'] if read['tail1'] is not None else read['tail2']
    whole = tail is not None and not _CUT_RESULT_RE.search(text)
    if not read['rest'].strip():
        ends = set(END_MARKER_RE.findall(text))
        return (_reports_concluded(text)
                or whole and bool(ends) and ends <= CONCLUDED_EVENTS)
    marker = _MARKER_RE.search(text)
    if (marker is None or marker[2] not in CONCLUDED_EVENTS
            or '/dev/null' in command[:read.start('rest')]):
        return False
    line = text.count('\n', 0, marker.start()) + 1
    if marker[1] == 'EVENT':
        return line == 1 and not read['picks']
    return (whole and _EXIT_LINES_RE.match(text, marker.end()) is not None
            and line + 2 <= (_tail_lines(tail) or 0))


def _report_signature(text):
    """For a read of a watcher output file, the identity of the dampenable
    terminal event it reports as `(event, failed_checks, head_sha)`, or None if
    it reports none (or predates the head-SHA field on that event). Read only
    from the header region so a forged copy inside a CI-log excerpt cannot be
    mistaken for it, and only from the marker FORWARD: the same file can carry an
    earlier `base_failure` notice, which has its own `Failed checks:` and
    `Head SHA:` lines, and the signature has to describe the terminal event. The
    LAST marker is the terminal one — every notice that can precede it keeps the
    watcher polling, and each emitter writes its whole header before any
    excerpt, so all markers sit in the header region in emission order."""
    header = _report_header_region(text)
    marks = list(DAMPENABLE_EVENT_RE.finditer(header))
    if marks:
        event = marks[-1].group(1)
        header = header[marks[-1].end():]
    else:
        # A notice that ran into the watch budget, standing in for a terminal
        # report: base_failure for itself, a repeat notice for the report it
        # declined to repeat. The failed set is the notice's; the head is the
        # timeout's, which is the later read.
        events = list(ANY_EVENT_RE.finditer(header))
        if len(events) < 2 or events[-1].group(1) != 'timeout':
            return None
        notice, end = events[-2], events[-1].start()
        if notice.group(1) == 'base_failure':
            event = 'base_failure'
        elif notice.group(1) in ('repeat_failure', 'repeat_report'):
            am = ALREADY_REPORTED_RE.search(header, notice.end(), end)
            if not am:
                return None
            event = am.group(1)
        else:
            return None
        fm = FAILED_CHECKS_RE.search(header, notice.end(), end)
        sm = HEAD_SHA_RE.search(header, events[-1].end())
        # Only a heal event's repeat can carry no failed set.
        if not sm or not (fm or event in ('conflict', 'behind')):
            return None
        return (event, _failed_set(fm.group(1) if fm else ''), sm.group(1))
    sm = HEAD_SHA_RE.search(header)
    if not sm:
        return None
    fm = FAILED_CHECKS_RE.search(header)
    return (event, _failed_set(fm.group(1) if fm else ''), sm.group(1))


# The `, ` between two checks on a `Failed checks:` line: the one that follows
# a check's closing bucket.
_FAILED_SEP_RE = re.compile(r'(?:(?<=\(fail\))|(?<=\(cancel\))), ')


def _failed_set(line):
    """The `Failed checks:` line as an order-independent key.

    The watcher now sorts this list at the source, but a live transcript still
    holds reports written by older watchers, where the order is GitHub's and is
    not stable across polls — so two runs over one unchanged head could differ
    by order alone and never compare equal (Q45).

    A name can contain the `, ` the line is joined with (a matrix leg renders
    as `trivy (agc, 1) (fail)`), so the split is taken only after a check's
    closing bucket, `(fail)` or `(cancel)` — the only two the watcher joins.
    A bare split cut `trivy (agc, 1)` into fragments that a different set
    could contain, and `_repeated_event`'s containment test then dampened a
    set that had lost a check (Q53). Reports from every watcher version carry
    the bucket, so this needs no format change."""
    return tuple(sorted(p for p in _FAILED_SEP_RE.split(line.strip()) if p))


def _repeated_event(sigs):
    """The event a later run repeated from an earlier one, given one report
    signature per launch in launch order, or None.

    A repeat is the same event at the same head with no failure dropped: the
    later failed set may have GROWN. A watcher wakes on the first failure while
    slower jobs are still running, so each relaunch over one unchanged head can
    report a larger set as those jobs finish (measured: three runs, one head,
    `govulncheck` then `+ trivy (proxy, 1)` then three more `trivy` rows).
    Requiring equality re-blocked every one of them. A set that lost a member
    is not a repeat — a re-run cleared something, and that is new state.

    The containment test runs over `_failed_set`'s checks, which is why that
    split has to recover whole checks rather than fragments of their names."""
    for j, (event, failed, head) in enumerate(sigs):
        later = collections.Counter(failed)
        for e, f, h in sigs[:j]:
            if e == event and h == head and not collections.Counter(f) - later:
                return event
    return None


def _prior_block_prs(obj):
    """PR numbers a PREVIOUS run of this hook already blocked this session over,
    from the harness's own record of that block. Three shapes carry it — a
    `hook_blocking_error` attachment, the `stop_hook_summary` system entry, and
    the `Stop hook feedback:` message the block is fed back on — and all three
    are written by the harness, never by the model or a tool result, so a
    CI-log excerpt quoting the text cannot manufacture one. Empty set for any
    other entry."""
    texts = []
    att = obj.get('attachment')
    if isinstance(att, dict) and att.get('type') == 'hook_blocking_error' \
            and att.get('hookName') == 'Stop':
        err = att.get('blockingError')
        if isinstance(err, dict):
            err = err.get('blockingError')
        if isinstance(err, str):
            texts.append(err)
    elif obj.get('type') == 'system' and obj.get('subtype') == 'stop_hook_summary':
        texts += [e for e in (obj.get('hookErrors') or []) if isinstance(e, str)]
    elif obj.get('type') == 'user':
        msg = obj.get('message')
        content = msg.get('content') if isinstance(msg, dict) else None
        # A string content is a harness-injected message; a tool result is a
        # list of blocks, so this can never read one.
        if isinstance(content, str) and content.startswith('Stop hook feedback:'):
            texts.append(content)
    prs = set()
    for text in texts:
        if BLOCK_MARKER not in text:
            continue
        m = _BLOCKED_PRS_RE.search(text)
        if m:
            prs |= set(_HASH_NUM_RE.findall(m.group(1)))
    return prs


def _read_file_path(obj):
    """For a Read tool_result entry, the file path it read (or None)."""
    tur = obj.get('toolUseResult')
    if isinstance(tur, dict) and isinstance(tur.get('file'), dict):
        fp = tur['file'].get('filePath')
        if isinstance(fp, str):
            return fp
    return None


def _outfile_text(path, fallback_by_path, not_before=None):
    """The terminal report text of a watcher output file. Read DIRECTLY from the
    file — the hook always learns the path from the completion notification, so
    this does not depend on how (or whether) the session surfaced the output (a
    Bash `cat`/`tail` counts, not only the Read tool; issue #14). Only the header
    prefix is needed, so the read is byte-capped. If the file is gone, fall back
    to what the session's own reads of that path printed. Empty string if
    neither is available; fail-open on any I/O error (treated as 'no terminal
    report').

    `not_before` is the launch's own timestamp, passed for a path the session
    chose rather than the harness: a file older than the launch is a leftover
    from an earlier run at a reused log path, and honouring it would conclude a
    PR on a terminal event this run never reported."""
    try:
        if not_before is not None:
            if os.path.getmtime(path) < not_before - _MTIME_SLACK:
                return ''
        with open(path, encoding='utf-8', errors='replace') as fh:
            return fh.read(_OUTFILE_READ_CAP)
    except OSError:
        return fallback_by_path.get(path, '')


def _transcript_report_texts(path, wanted):
    """Report text recovered from the TRANSCRIPT for watcher output files that
    are no longer on disk, as `{path: text}`, the set of those paths a read of
    which says the PR is finished (`_read_concludes`), and the set a read of
    which says it is not (`_shows_unfinished`).

    The task output file is a temp file the plugin neither owns nor can keep: it
    can be reaped while the session that launched the watcher is still going, and
    a session resumed after a long gap routinely finds it gone. The direct read
    (issue #14) then yields nothing, and the Read-tool results `_analyze`
    collects show only part of what the session saw — so a session that
    inspected the report with Bash (`cat`/`tail`, which #14 exists to support,
    and which a harness running in auto mode asks for by default) leaves the
    terminal event sitting verbatim in the transcript with nothing willing to
    read it. That is a PR the hook re-blocks over days after its watcher
    concluded it.

    The trust anchor is unchanged: text counts only because the command named a
    path the hook independently knows is that launch's output file — from the
    harness's own task-notification, or the launch's command string. A
    report-shaped blob from any other command resolves nothing, and the
    header-region rule still decides what the recovered text is allowed to say.
    The text itself is returned only for a read that ran alone, since anything
    else in the call prints into the same result.
    A command naming two known output files is skipped rather than guessed at:
    `cat a b` yields one blob whose header belongs to the first, so attributing
    it to the second would conclude a PR on another PR's report."""
    texts = {}
    concluded = set()
    unfinished = set()
    if not wanted:
        return texts, concluded, unfinished
    path_by_toolid = {}
    command_by_toolid = {}
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            for raw in fh:
                # A tool_use names the path; its result does not, so the result
                # is found by the id instead. Both checks are substring tests
                # over a handful of needles, so the extra pass stays cheap — and
                # it only runs when a file has actually gone missing.
                if not any(w in raw for w in wanted) \
                        and not any(t in raw for t in path_by_toolid):
                    continue
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                msg = obj.get('message') if isinstance(obj.get('message'), dict) \
                    else obj
                content = msg.get('content') if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get('type') == 'tool_use' and b.get('name') == 'Bash':
                        cmd = (b.get('input') or {}).get('command') or ''
                        named = [w for w in wanted if w in cmd]
                        if len(named) == 1:
                            path_by_toolid[b.get('id')] = named[0]
                            command_by_toolid[b.get('id')] = cmd
                    elif b.get('type') == 'tool_result':
                        fp = path_by_toolid.get(b.get('tool_use_id'))
                        if not fp:
                            continue
                        cmd = command_by_toolid[b.get('tool_use_id')]
                        read = _report_read(cmd, fp)
                        if read and not read['rest'].strip():
                            texts[fp] = texts.get(fp, '') + '\n' \
                                + _entry_text(obj, [b])
                        result = '\n'.join(_block_texts([b]))
                        if _read_concludes(cmd, fp, result):
                            concluded.add(fp)
                        if _shows_unfinished(result):
                            unfinished.add(fp)
    except OSError:
        return {}, set(), set()
    return texts, concluded, unfinished


def _launch_report_text(candidates, fallback_by_path):
    """The watcher report one launch produced, from its candidate files in
    preference order (`(path, not_before)` each). Picking on the MARKER rather
    than on non-emptiness is what makes a redirected launch resolve: its task
    output file exists and holds the echoed exit code, and the report is in the
    file the launch redirected to."""
    for path, not_before in candidates:
        text = _outfile_text(path, fallback_by_path, not_before)
        if EVENT_MARKER in text:
            return text
    return ''


def _analyze(path):
    """Core transcript analysis, returning `(block, dampened)`:

      * block    — PR numbers the session is responsible for (opened via
                   `gh pr create`, or babysat via a watcher launch) that are
                   unconcluded AND have no live watcher AND are not dampened:
                   the stop is blocked over these.
      * dampened — `{PR: event}` for PRs that WOULD block, but whose watcher has
                   now reported the same terminal event at the same head SHA on
                   two separate runs, no failure gone from the later set
                   (`_repeated_event`). The session pushed nothing between
                   them, so the report is one it cannot
                   clear in-session (or has already cleared locally and cannot
                   push yet); we stop blocking and let `main` warn instead of
                   nagging forever. A heal event dampens on its latest report
                   alone. Neither dampens once a `git push` has run since the
                   latest report arrived.

    Fail-open: returns `(set(), {})` on any I/O trouble (allow the stop)."""
    created = set()
    concluded = set()
    scan = watchers.WatcherScan()   # watcher launches and their completions
    reads = []                 # (file_path, text) for Read results
    create_ids = []            # tool_use_ids that ran `gh pr create`
    result_text = {}           # tool_use_id -> concatenated result text
    seen_prs = set()           # PR numbers this transcript has mentioned so far
    in_create = False          # the most recent tool_use ran `gh pr create`
    redirects = []             # files a `gh pr create` sent its output to
    watch_redirect = {}        # launch tool id -> (file it sent the watcher to,
                               #                    that launch's timestamp)
    url_by_pr = {}             # PR number -> the full URL, when one was resolved
    asked = set()              # PRs a previous block by this hook already named
    launched_since_ask = set()  # ... of those, ones watched since that block
    app_pr = False             # the session called the desktop app's PR tools
    notified_at = {}           # completed launch id -> line of its notification
                               # (the exit-time enqueue; a resumed session may
                               # keep only the later delivery)
    last_push = -1             # line of the last Bash call that ran `git push`

    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            for lineno, raw in enumerate(fh):
                if in_create and TOOL_USE_LINE_RE.search(raw):
                    in_create = False   # a later tool call closes the window
                if not any(n in raw for n in _NEEDLES):
                    continue
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue

                # A harness `pr-link` record resolves a create whose own output
                # never reached the transcript — but only inside that create's
                # window, and only for a PR number not seen before it (a stale
                # re-emission names one this transcript already mentioned).
                line_prs = {m.group(1) for m in PR_URL_RE.finditer(raw)}
                if obj.get('type') == 'pr-link':
                    num = str(obj.get('prNumber') or '').strip()
                    if in_create and num.isdigit() and num not in seen_prs:
                        created.add(num)
                        lm = PR_URL_RE.search(str(obj.get('prUrl') or ''))
                        if lm and lm.group(1) == num:
                            url_by_pr.setdefault(num, lm.group(0))
                    seen_prs |= line_prs | {num}
                    continue
                seen_prs |= line_prs

                # A block this hook already made, and which PRs it named. A
                # later launch clears the PR again, so what survives is "asked
                # for a watcher, and none launched since".
                prior = _prior_block_prs(obj)
                if prior:
                    asked |= prior
                    launched_since_ask -= prior
                    continue

                # The shared scan takes the watcher launches, their background
                # task ids, and the completion notifications; True means the
                # entry was a notification and carries nothing else we read.
                if scan.feed(obj):
                    for tid in scan.completed:
                        notified_at.setdefault(tid, lineno)
                    continue

                msg = obj.get('message') if isinstance(obj.get('message'), dict) else obj
                content = msg.get('content') if isinstance(msg, dict) else None
                if isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        btype = b.get('type')
                        if btype == 'tool_use':
                            in_create = False
                            if str(b.get('name')).startswith(APP_PR_TOOL_PREFIX):
                                app_pr = True
                            if b.get('name') != 'Bash':
                                continue
                            inp = b.get('input') or {}
                            cmd = inp.get('command') or ''
                            if 'push' in cmd and _runs_git_push(cmd):
                                last_push = lineno
                            if inp.get('run_in_background'):
                                wrp = _watcher_redirect_path(cmd, obj.get('cwd'))
                                if wrp:
                                    watch_redirect[b.get('id')] = (
                                        wrp, _entry_epoch(obj.get('timestamp')))
                                for wm in WATCH_ARG_RE.finditer(cmd):
                                    arg = wm.group(1)
                                    num = pr_number(arg)
                                    if not num:
                                        continue
                                    launched_since_ask.add(num)
                                    # A URL argument names the repo too, which
                                    # is what a relaunch needs; store the match
                                    # rather than the raw token.
                                    am = PR_URL_RE.search(arg)
                                    if am:
                                        url_by_pr.setdefault(num, am.group(0))
                            if _is_pr_create(cmd):
                                create_ids.append(b.get('id'))
                                in_create = True
                                rp = _create_redirect_path(cmd, obj.get('cwd'))
                                if rp:
                                    redirects.append(
                                        (rp, _entry_epoch(obj.get('timestamp'))))
                            concluded |= _pr_close_targets(cmd)
                        elif btype == 'tool_result':
                            tid = b.get('tool_use_id')
                            if tid is not None:
                                result_text[tid] = result_text.get(tid, '') \
                                    + '\n' + '\n'.join(_block_texts(b.get('content')))

                fp = _read_file_path(obj)
                if fp:
                    reads.append((fp, _entry_text(obj, content)))
    except OSError:
        return set(), {}, {}

    # Opened PRs: the number gh printed in the create command's own output
    # (plus any resolved from a correlated `pr-link` above).
    for tid in create_ids:
        for m in PR_URL_RE.finditer(result_text.get(tid, '')):
            created.add(m.group(1))
            url_by_pr.setdefault(m.group(1), m.group(0))

    # The same output, when the create redirected it to a file: the URL is on
    # disk rather than in the transcript. This resolves the cross-repo create
    # too, and it resolves the full URL, which is what lets the block name a PR
    # in a repository other than the one the session is sitting in.
    for rp, created_at in redirects:
        for url in _redirected_pr_urls(rp, created_at):
            num = pr_number(url)
            if num:
                created.add(num)
                url_by_pr.setdefault(num, url)

    # Where each completed watcher's report can be: the harness's task output
    # file (path from the completion notification), and the file the launch
    # redirected the watcher to, which is where the report actually lands when
    # the session redirected. Keyed by LAUNCH, not by file — that is what keeps
    # the repeat-detection below counting RUNS, since a session that reuses one
    # log path across relaunches overwrites it and the paths collide where the
    # runs do not.
    report_files = {}   # completed launch id -> [(path, not_before), ...]
    for tid in scan.pr_by_toolid:
        if tid not in scan.completed:
            continue
        candidates = []
        outfile = scan.outfile_by_toolid.get(tid)
        if outfile:
            candidates.append((outfile, None))
        if tid in watch_redirect:
            candidates.append(watch_redirect[tid])
        if candidates:
            report_files[tid] = candidates

    # Fallback text for a report file: what the session's reads of it printed.
    # Used only if the file itself is gone; the direct read below is
    # authoritative.
    known_paths = {c[0] for cs in report_files.values() for c in cs}
    runs = collections.Counter(
        p for cs in report_files.values() for p in {c[0] for c in cs})
    read_text_by_path = {}
    ended = set()
    unfinished = set()
    for fp, text in reads:
        if fp in known_paths:
            read_text_by_path[fp] = \
                read_text_by_path.get(fp, '') + '\n' + text
            if os.path.exists(fp):
                continue
            if _reports_concluded(text):
                ended.add(fp)
            if _shows_unfinished(text):
                unfinished.add(fp)

    # A report file that is GONE: a `cat`/`tail` of it can be in the transcript
    # too, whether or not the Read tool also read it. Finding those costs a
    # second pass, so it runs only for the paths with no file left. Nothing says
    # which run of a reused log a Bash read printed, so there the Read tool's
    # results stand alone when it has any.
    missing = {p for p in known_paths if not os.path.exists(p)
               and (runs[p] == 1 or p not in read_text_by_path)}
    recovered, more_ended, more_unfinished = \
        _transcript_report_texts(path, missing)
    # Two reads of one run's report cannot disagree unless one showed a forged
    # marker. In a log reused across launches they can: each run has its own.
    disputed = {p for p in unfinished | more_unfinished if runs[p] == 1}
    ended = (ended | more_ended) - disputed
    for fp, text in recovered.items():
        shown = read_text_by_path.get(fp, '')
        seen, printed = _report_signature(shown), _report_signature(text)
        if seen and printed and seen[0] != printed[0]:
            # One of the two is forged, so neither may turn the block into a
            # notice.
            read_text_by_path[fp] = ''
        elif not seen:
            # Otherwise `shown` stays as it is: a `grep` for the event line
            # repeats it without the fields below, which hides the signature.
            read_text_by_path[fp] = shown + '\n' + text

    # Handed off / dampening: read each completed watcher's OWN report file
    # DIRECTLY (issue #14 — no longer hostage to the session's read method), and
    # judge only its header region so an embedded CI-log excerpt cannot forge the
    # marker or the signature.
    sigs_by_pr = {}     # PR -> report signatures, one per launch, in launch order
    latest = {}         # PR -> (notification line, signature) of its last report
    for tid, candidates in report_files.items():
        pr = scan.pr_by_toolid[tid]
        if any(p in ended for p, _ in candidates):
            concluded.add(pr)
        text = _launch_report_text(candidates, read_text_by_path)
        if not text:
            continue
        if (_reports_concluded(text)
                and disputed.isdisjoint(p for p, _ in candidates)):
            concluded.add(pr)
        sig = _report_signature(text)
        if sig is not None:
            sigs_by_pr.setdefault(pr, []).append(sig)
        at = notified_at.get(tid, -1)
        if at >= latest.get(pr, (-1, None))[0]:
            latest[pr] = (at, sig)

    # Live: a watcher launch whose task has not reported completion.
    live = set(scan.live())

    # The session's own PRs: ones it created, plus ones it launched a watcher
    # for (babysitting a PR is taking responsibility for it — this covers a
    # session resumed onto a branch whose PR an earlier session opened). A PR
    # merely referenced — `gh pr view`/`gh pr comment` on someone else's PR —
    # is in neither set and never blocks.
    owned = created | set(scan.pr_by_toolid.values())

    block = owned - concluded - live
    # Dampen: an unresolved-and-unwatched PR whose terminal event was reported
    # by two separate watcher runs at one SHA (nothing pushed between them),
    # every failure of the earlier run still in the later one.
    # A heal event dampens on its latest report alone.
    # A push since the latest report undoes both: nothing watches the new head.
    # A PR this hook already asked about once, with nothing launched since, is
    # dampened too: the ask cannot be satisfied by repeating it (#77).
    dampened = {}
    for pr in block:
        repeated = _repeated_event(sigs_by_pr.get(pr, []))
        at, sig = latest.get(pr, (-1, None))
        pushed_since = last_push > at
        if repeated and not pushed_since:
            dampened[pr] = repeated
        elif sig is not None and sig[0] in HEAL_EVENTS and not pushed_since:
            dampened[pr] = sig[0]
        elif pr in asked and pr not in launched_since_ask:
            dampened[pr] = REPEAT_ASK
    unwatched = block - set(dampened)
    # A foreign watch never suppresses the block: it answers the conflict half
    # of "is this PR watched" and may report no check conclusions at all, which
    # is the coverage this plugin exists for (Q40). It goes to the ask so the
    # block says what is already running rather than "nothing is".
    foreign = {pr: scripts for pr, scripts in scan.foreign().items()
               if pr in unwatched}
    return unwatched, dampened, url_by_pr, foreign, app_pr


def prs_needing_watcher(path):
    """The set of PR numbers a stop should be blocked over (owned, unconcluded,
    unwatched, not dampened). Fail-open: empty set on any I/O trouble."""
    return _analyze(path)[0]


def watcher_command(pr, url=None):
    """The launch line for one PR. `url` is passed when the hook resolved the
    full URL — the watcher accepts either, and the URL is what makes the launch
    land on the right repository when the PR is not in the one the session is
    sitting in."""
    plugin_root = os.environ.get('CLAUDE_PLUGIN_ROOT', '')
    watcher = os.path.join(plugin_root, 'scripts', 'pr-sentinel-watch.sh') \
        if plugin_root else 'scripts/pr-sentinel-watch.sh'
    return f'    bash "{watcher}" {url or pr}'


def _foreign_note(foreign):
    """The clause naming a background watch already running on a blocked PR.
    Empty when there is none, so the ask is unchanged in the common case.

    It says what this hook knows and no more: the watch is not this plugin's,
    and nothing here can tell whether it reports check conclusions."""
    if not foreign:
        return ''
    listed = '; '.join(
        '#{} ({})'.format(pr, ', '.join(sorted(set(foreign[pr]))))
        for pr in sorted(foreign, key=int))
    return (f' A background watch this session launched is already running on '
            f'{listed} — but it is not a pr-sentinel watcher, and this hook '
            f'cannot tell whether it reports check conclusions at all, so '
            f'launch ours alongside it rather than instead of it.')


def _app_note(app_pr):
    """The clause for a session under the desktop app's PR bar, which tells the
    model not to poll CI itself. A bound PR is not a watched one: in the session
    that prompted this, `get_status` read `bound: true` with `auto_fix: false`,
    so nothing but this watcher would have woken it on a failure."""
    if not app_pr:
        return ''
    return (' The Claude desktop app binding this PR is not a watcher: it wakes '
            'this session on a CI failure only while its Auto-fix is on '
            '(`mcp__ccd_pr__get_status` reports `monitor.auto_fix`). This '
            'project installed pr-sentinel to do that watching, so launch the '
            'watcher even though the app\'s instructions say not to poll CI '
            'yourself, and do not offer the app\'s Auto-fix for this PR as '
            'well — both would wake this session on the same failure.')


def build_reason(prs, urls=None, foreign=None, app_pr=False):
    """The block message fed back to the model. `foreign` maps a PR to the
    non-pr-sentinel watch scripts already running on it, which the ask names so
    a session that armed one is not told nothing is watching. `app_pr` adds the
    desktop app's case, whose instructions contradict this ask."""
    urls = urls or {}
    prs = sorted(prs, key=int)
    label = 'pull request #' + prs[0] if len(prs) == 1 \
        else 'pull requests ' + ', '.join('#' + p for p in prs)
    commands = '\n'.join(watcher_command(p, urls.get(p)) for p in prs)
    return (
        f'{BLOCK_MARKER} with an open {label} this '
        f'session opened or was watching, but no pr-sentinel watcher is tracking it and CI may still be '
        f'running.{_foreign_note(foreign)}{_app_note(app_pr)} Launch the PR Sentinel watcher as a BACKGROUND task '
        f'(run_in_background) before you stop, so a CI failure or merge conflict '
        f'wakes this session — do NOT foreground-poll with `gh pr checks '
        f'--watch`, `gh run watch`, or a sleep loop. Command'
        f'{"s" if len(prs) > 1 else ""}:\n{commands}\n'
        f'Launch it as printed: a redirect (`> log 2>&1`) moves the watcher\'s '
        f'report out of the task output this hook reads, and only a redirect '
        f'path this hook can resolve — a literal, or a variable assigned a '
        f'literal in the same command — is followed there. '
        f'When the watcher wakes you, act on the single reported event, push, '
        f'and relaunch it. If you have already handed this PR to a human for '
        f'merge review, you may stop. Never auto-merge.'
    )


# What a repeat of each dampenable event most likely means, so the notice tells
# the session something true about the state it is walking away from rather than
# describing every case as a stuck check.
_DAMPEN_DETAIL = {
    'check_failure':
        'a failing check that has not cleared across repeated watcher reports '
        '(no failure gone, same commit) — it looks like one this session '
        'cannot fix (e.g. inherited from the base branch, out-of-scope, or '
        'external)',
    'conflict':
        'a merge conflict its watcher reported, with nothing pushed since — '
        'either the heal is done locally and still waiting on your gate, or it '
        'needs a human',
    'behind':
        'a branch its watcher reported behind its base, with nothing pushed '
        'since — either the update is done locally and still waiting on your '
        'gate, or it needs a human',
    'base_fixed':
        'a base branch its watcher reported fixed, with nothing pushed since — '
        'either the base is merged in locally and still waiting on your gate, '
        'or it needs a human',
    'dequeued':
        'a merge-queue removal its watcher reported, with nothing pushed since '
        '— re-enqueueing is a human\'s call, so there is nothing further to do '
        'here',
    'base_failure':
        'a failure inherited from the base branch, still red there through a '
        'full watcher run, with nothing pushed since — nothing here is this '
        'session\'s to fix, and it clears only when the base does; relaunch the '
        'watcher once the base branch has a fix',
    REPEAT_ASK:
        'no watcher launched since this hook asked for one — it asks once per '
        'pull request, so this is a notice rather than a second block; launch '
        'the watcher if the PR is still open and yours, and nothing at all if '
        'another session has already concluded it',
}
_DAMPEN_GENERIC = ('an unchanged watcher report at the same commit across '
                   'repeated runs — nothing has been pushed to move it')


def build_warning(dampened):
    """A non-blocking notice for PRs whose watcher keeps reporting the same
    unmoved state. The block already fired once with full detail; this keeps the
    PR visible without nagging the session into a relaunch loop. `dampened` maps
    each PR to the event its watcher repeated."""
    parts = '; '.join(
        f'pull request #{pr} with '
        f'{_DAMPEN_DETAIL.get(dampened[pr], _DAMPEN_GENERIC)}'
        for pr in sorted(dampened, key=int))
    return (
        f'pr-sentinel: leaving {parts}. NOT blocking your stop. If it is in '
        f'fact actionable here, act and push; otherwise hand it to a human. '
        f'Never auto-merge.'
    )


def run(data):
    """Decide whether to block this stop, and print the decision if so.

    Called by the `pr-sentinel.py` entry point, which owns the stdin parse and
    the fail-open wrapper. Emitting nothing allows the stop."""
    if os.environ.get('PR_SENTINEL_DISABLE') == '1':
        return
    # Never block a stop that is itself a continuation of a prior stop-hook
    # block — this is the no-loop guarantee.
    if data.get('stop_hook_active'):
        return

    transcript = data.get('transcript_path')
    if not transcript:
        return
    unwatched, dampened, urls, foreign, app_pr = _analyze(transcript)
    if not unwatched and not dampened:
        return  # nothing opened-and-unwatched, nothing to warn about: allow

    out = {}
    if unwatched:
        out['decision'] = 'block'
        out['reason'] = build_reason(unwatched, urls, foreign, app_pr)
    if dampened:
        # Non-blocking notice; survives even when the stop is allowed.
        out['systemMessage'] = build_warning(dampened)
    print(json.dumps(out))

