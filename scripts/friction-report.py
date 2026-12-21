#!/usr/bin/env python3
"""Report pr-sentinel's activity and friction, from local session transcripts.

Read-only analyzer. The plugin writes no telemetry (see PRIVACY.md): it emits
nudges on stdout and watcher reports into background-task output, and Claude
Code already records both — plus the triggering command, cwd, and timestamp —
in ``~/.claude/projects/**/*.jsonl``. This tool re-reads those records and
answers the three questions the roadmap's R3 asks:

  1. how often the advisory nudge fired;
  2. how often a watcher was actually launched in response (follow-through);
  3. which watcher events dominated, and so where CI time is spent.

Nothing here changes the plugin or adds collection: it parses data Claude Code
already persisted locally.

Usage:
    python3 scripts/friction-report.py                  # last 7 days
    python3 scripts/friction-report.py --since all
    python3 scripts/friction-report.py --since 2026-08-01 --repo gateway
    python3 scripts/friction-report.py --json           # machine-readable

Three record shapes carry the signal, and each is anchored so the plugin's own
source, tests, and fixtures are not counted as usage — this repository's
transcripts are full of all three, and a substring match reports development
noise as activity:

  nudge    an ``attachment`` of type ``hook_success`` whose ``hookName`` is
           ``PostToolUse:Bash`` and whose ``stdout`` parses to an
           ``additionalContext`` beginning with ``pr-sentinel:``.
  launch   an ``assistant`` Bash or Monitor ``tool_use`` whose command
           *invokes* the watcher (``bash "<path>/pr-sentinel-watch.sh"
           <target>``). Matching the bare filename instead counts every
           ``grep``, ``cat`` and ``git diff`` that merely names the script:
           measured over the local corpus, that reads 2558 launches where 2372
           happened, and inflates the foreground-launch count from 22 to 207.
  event    a watcher report inside a ``user`` ``tool_result`` — a line reading
           ``PR-SENTINEL EVENT: <name>`` followed by its ``PR: <target>`` line,
           which echoes the launch's own argument: a number or a PR URL.
  decision the PreToolUse guard's own verdict, which the transcript splits
           across two places — see ``GUARD_CATEGORY``.

A backgrounded watcher's report does **not** come back through the launch's own
tool_result, so there is no ``tool_use_id`` join to be had: the harness hands it
over as a task-output file the session then reads (``Read``, ``cat``, or
``TaskOutput``). Measured over the local corpus, 7 of 2054 reports join to their
launch and 2047 do not. Reports are therefore matched wherever they surface and
deduplicated per session on (event, PR, report body), which collapses the same
file being read twice — 352 of those 2054, 17% — without merging two genuinely
distinct runs. The body includes the ``PR:`` line, so one PR reported both as a
number and as a URL counts twice: a watcher echoes one form for its whole life,
so two forms are two launches.

A transcript can hold the same record twice, and a forked session's transcript
starts with a copy of its parent's records, each keeping its ``uuid``. Every
count skips a ``uuid`` already seen anywhere in the run, before the record is
dispatched, so a fork does not re-count its parent's nudges, launches and
decisions. Three counts need more than a skip, because a fork can hold a copy
beside something of its own that the copy answers or repeats: follow-through, a
watcher report and a deny. Each is read over every record a transcript holds,
copies included, and an occurrence in a fork is merged with the parent's when
the two share a ``uuid`` — see ``collect``. That keeps every count independent
of the order the transcripts are walked in.

Records are read by ``type``. The ``api-request-blob`` records that newer
transcripts hold repeat tool results without a ``timestamp``, so reading them
would count each repeat and get it past ``--since``; nothing here does.

Every one of those matchers is anchored on text something else writes, so when
that text moves a matcher reads nothing, and a low count reads exactly like
quiet. Each anchored count is therefore printed beside its near misses — a
record carrying the signal that the anchor refused — and the event section is
printed at zero whenever there were launches, rather than dropped:

  event    a line that is a whole ``PR-SENTINEL EVENT: <name>`` header with no
           readable ``PR:`` line under it. Not zero in a healthy corpus,
           mostly because a filtered read of a report leaves its header beside
           a later field, and also because a doc can quote a header.
           This report's ``--since all`` over 3812 local transcripts read 281
           on 2026-12-13, against 218 on 2026-11-25, so read it against a
           baseline rather than a threshold.
  deny     an error result carrying ``pr-sentinel: refusing`` that no deny was
           read from: a new harness prefix, or no call to join it to. 0, beside
           361 denies, in the same 2026-12-13 reading.

The guard's decisions carry no rate, only counts. foreground-guard's report
divides its prompts by Bash calls because its decision stream holds nothing but
prompts; this guard's holds allows too, and it emits nothing at all on a defer,
so no denominator in the transcripts makes "how often did the guard object"
answerable. The ratio that is answerable — overrides against denies — needs
none, and it is the one this report prints.
"""
import argparse
import collections
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shlex
import sys

# The guard's own branch predicates, so the override split below is decided by
# the code the deny would have run rather than by a second opinion that can
# drift from it. The path insert makes the sibling import work whether this
# file is run as a script or loaded by path, as the tests load it — the same
# shape pr_sentinel_guard.py uses for its own siblings.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pr_sentinel_guard as guard   # noqa: E402

# The watcher emits exactly one header line per event, `report_header <name>`.
# Grouping them by what the event asks of the session is what turns a raw tally
# into "where does the time go": `work` events are the ones the plugin exists to
# catch, and a run dominated by `degraded` means the watch is losing to its own
# budget rather than reporting on CI.
#
# This mapping is the report's contract with the watcher, and
# test_event_kinds_cover_every_watcher_event fails the build when the watcher
# gains an event this file does not classify.
EVENT_KIND = {
    'check_failure': 'work',      # CI failed — the session has a fix to push
    'conflict':      'work',      # needs a base merge
    'behind':        'work',      # same fix, before it becomes a conflict
    'base_fixed':    'work',      # base green, head predates it — rebase
    'dequeued':      'work',      # left the merge queue, re-enqueue owed
    'blocked':       'work',      # green but a merge requirement is unmet
    'unchecked':     'work',      # no check reported at all — verify, don't merge
    'ready':         'done',      # green and mergeable — hand back
    'ready_draft':   'done',      # green, but a draft — the author undrafts
    'closed':        'done',      # merged or closed
    'timeout':       'degraded',  # watch budget elapsed with no verdict
    'error':         'degraded',  # gh unreachable after retries
    'base_failure':  'notice',    # inherited from the base; watch continues
    'repeat_failure': 'notice',   # already reported at this head; watch continues
    'repeat_report': 'notice',    # a heal event already reported at this head
    'ready_watching': 'notice',   # green, still watching for a sibling merge
    'ready_draft_watching': 'notice',
    'blocked_watching': 'notice',
    'unchecked_watching': 'notice',
}

KIND_HINT = {
    'work':     'the watcher caught something — the plugin earning its keep',
    'done':     'terminal: the PR needed no further babysitting',
    'degraded': 'the watch ended with no verdict — consider a longer budget',
    'notice':   'reported without exiting; the watch continued',
}

# The nudge's two openings, from build_context() in pr_sentinel_hook.py.
NUDGE_PREFIX = 'pr-sentinel:'
NUDGE_CREATE = re.compile(r'^pr-sentinel: You just opened pull request #(\d+)')
# Every nudge spells the launch out as `bash "<watcher>" <target>`; the target is
# a PR URL, a bare PR number, or a placeholder when the push path could not
# resolve one.
NUDGE_TARGET = re.compile(r'bash "[^"]*pr-sentinel-watch\.sh" (\S+)')

# A github.com PR URL, the form the create-path nudge and its launch use — the
# repo-qualified identifier, since a bare number resolves against whichever
# directory the watcher is launched from. Anchored: this reads a whole target.
PR_URL = re.compile(r'\Ahttps://github\.com/[^/\s]+/[^/\s]+/pull/([1-9][0-9]*)/?\Z')

# A report's `PR:` line is the URL `gh pr view` returns, on whatever host `gh`
# serves, GitHub Enterprise included. Only reports widen: the watcher refuses
# any other host's URL as its argument, so a nudge or launch naming one is not
# a PR it watches.
REPORT_PR_URL = re.compile(
    r'\Ahttps://[^/\s]+/[^/\s]+/[^/\s]+/pull/([1-9][0-9]*)/?\Z')

# The Stop hook's backstop block — the authoritative record of a nudge that was
# NOT followed, since it fires only on an open PR with no live watcher. R3
# predates the Stop hook (R1); without this line the follow-through rate has
# no independent check.
STOP_BLOCK = re.compile(r'^pr-sentinel: you are ending your turn')

# An actual invocation, not a mention. Anchored on `bash` so a grep, cat, find
# or heredoc naming the script is not counted as a launch.
LAUNCH = re.compile(
    r'(?:^|[\s;&|(])bash\s+"?([^"\s]*pr-sentinel-watch\.sh)"?\s+(\S+)')


def target_pr(target):
    """The PR number a nudge, launch or report target names, or None for the
    push-path placeholder. Both identifier forms normalise to the number, so a
    nudge naming a URL and a launch typed as a bare number join as one PR."""
    target = target.strip('"\'')
    if target.isdigit():
        return target
    m = PR_URL.match(target)
    return m.group(1) if m else None


def report_pr(target):
    """The PR number a watcher report's `PR:` line names, or None."""
    m = REPORT_PR_URL.match(target.strip('"\''))
    return m.group(1) if m else target_pr(target)


# A `Read` renders the task-output file with `<lineno>\t` prefixes; a `cat`
# does not. Strip either shape before matching a report line.
LINE_NO = re.compile(r'^\s*\d+\t')
EVENT_HEADER = re.compile(r'^PR-SENTINEL EVENT:\s*([a-z_]+)\s*$')
EVENT_PR = re.compile(r'^PR:\s*(\d+|https://\S+)\s*$')
# How far past a header the body hash reaches. Reports are far shorter; this
# only bounds the work done on a pathological line.
REPORT_LINES = 40

# --- the PreToolUse guard's own decisions ------------------------------------
#
# The transcript splits them across two places, and reading only the first
# reports the guard as never blocking anything — the mistake foreground-guard
# hit as its issue #25.
#
#   allow   an ``attachment`` whose ``hookName`` is in ``GUARD_HOOKS`` and whose
#           ``command`` names this plugin's guard script. Claude Code persists
#           hook stdout for a call it goes on to run, so the auto-allow lands
#           here and the denies do not.
#   deny    the error the blocked call handed back, whose text is the reason the
#           guard printed, joined to its command by ``tool_use_id``. Claude Code
#           2.1.281 and later put ``PreToolUse:<tool> hook error: `` ahead of it.
#   report  an attachment like an allow's that carries ``additionalContext`` and
#           no ``permissionDecision``: the overlap check speaking without
#           deciding, so the call took the normal permission flow. See
#           ``REPORT_CATEGORY``.
#
# A defer leaves neither, and three unlike things produce one: the guard had no
# opinion; an escape-hatch downgrade removed the opinion it had (see
# ``inline_override`` for the only trace that leaves); or it could not reach one.
# The last is the overlap branch, whose probes fail silent —
# ``pr_sentinel_overlap.capture`` returns the same ``(None, '')`` for a `gh` call
# that timed out as for one that never launched — so a check that could not run
# reads here exactly like a check that found nothing. Zero overlap denies is
# therefore not evidence that no branch overlapped. That distinction is not in
# the transcript, and no reading of it can recover what the guard did not
# record.
#
# Measured over the local corpus (893 transcripts, 2026-08-19): 2234 allow
# attachments, all ``hook_success``; 52 denies recovered from tool results (34
# ``sleep_loop``, 18 ``gh run watch``); 19 inline overrides. Not one deny in the
# attachment stream, and not one defer anywhere.
# The hook command recorded with each decision, which is what tells our
# PreToolUse verdict from a sibling guard's. Both spellings, because the report
# reads transcripts older than the change. Releases through 0.9.0 wired a script
# per event (`pr-sentinel-guard.py`); the single entry point wires one script to
# all three, and the hookName is what separates them.
GUARD_SCRIPT = re.compile(r'pr-sentinel(?:-guard)?\.py')
# The tools the guard speaks on, as `hooks.json` matches them.
GUARD_TOOLS = ('Bash', 'Monitor')
GUARD_HOOKS = tuple('PreToolUse:' + t for t in GUARD_TOOLS)
# Only this attachment type carries a verdict. Any other means the hook crashed
# or was cancelled, so the call ran unguarded — counted as `error`, never folded
# into the allows.
HOOK_OK = 'hook_success'
# Every message this plugin emits opens with this (docs/DESIGN.md), the guard's
# reasons among them. tests/test_friction_report.py holds each message to it.
OPENER = re.compile(r'\Apr-sentinel:\s')
# A deny as the transcript holds it: the opener, behind whichever prefix the
# harness put on the tool result.
DENY_TEXT = re.compile(
    r'\A(?:Error:\s*|PreToolUse:\w+ hook error:\s*)?pr-sentinel:\s')
# What every deny reason says wherever it sits, so an error result DENY_TEXT
# refused can still be counted as a near miss.
REFUSAL = re.compile(r'pr-sentinel: refusing')

# One category per decision branch in pr_sentinel_guard.py, keyed on a stable
# substring of that branch's own reason builder. The mapping is this report's
# contract with the guard, and test_guard_categories_cover_every_branch fails
# the build when the guard grows a branch this file does not classify.
GUARD_CATEGORY = {
    'auto-allow': re.compile(r'auto-approving the first-party PR Sentinel'),
    'poll':       re.compile(r'refusing to foreground-poll CI'),
    'duplicate':  re.compile(r'refusing a SECOND watcher on'),
    'overlap':    re.compile(r'refusing `gh pr create`'),
}

# The guard's reports, one per builder in pr_sentinel_overlap.py, keyed on a
# stable substring of its opener. Neither is a deny, so neither is in
# GUARD_CATEGORY; test_report_categories_cover_every_report holds this mapping
# to the guard's call sites.
REPORT_CATEGORY = {
    # build_report: a create only the lenient parse could read.
    'lenient': re.compile(r'could not be parsed strictly'),
    # build_sibling_report: a create naming its colliding PR as a sibling,
    # where the deny was loosened to a report.
    'sibling': re.compile(r'collides with an open PR its own --title or '
                          r'--body names as a sibling'),
}

GUARD_HINT = {
    'auto-allow': 'watcher launches waved past the base Bash prompt',
    'poll':       'a foreground CI poll refused — the plugin earning its keep',
    'duplicate':  'a second watcher on a PR already being watched',
    'overlap':    'a `gh pr create` over an open PR\'s own lines',
    'lenient':    'reported, not denied: a create only the lenient parse read',
    'sibling':    'reported, not denied: a create naming its collision a '
                  'sibling',
    'other':      'reason matched no known branch — the signatures have drifted',
}

# The escape hatch leaves no decision record — it makes the guard defer, and a
# defer is silence — so it is counted from the command the session ran instead.
# This reads the documented form: a real leading assignment on some simple
# command, not the name appearing as an argument. The guard's own tokenizer does
# not split on a newline (Q25), so a prefix on a second line is counted here and
# was not honoured there; that gap closes when Q25 does.
_ASSIGNMENT = re.compile(r'\A[A-Za-z_][A-Za-z0-9_]*=')
_OVERRIDE_ASSIGNMENT = re.compile(r'\APR_SENTINEL_OVERRIDE=\S')
_OPERATORS = re.compile(r'[;|&\n()]+')
# A heredoc body is text the command writes, not shell it runs, and a newline
# inside one otherwise reads as an operator putting the next line's first word
# in command position. Measured over the local corpus, that counted 3 records
# as overrides — a commit message about the escape hatch, a `cat >` writing the
# guard's own source, and a probe script — and no real one.
_HEREDOC = re.compile(r'''<<-?\s*['"]?([A-Za-z_][A-Za-z0-9_]*)['"]?''')


def parse_since(spec):
    """Return a tz-aware UTC cutoff datetime, or None. Accepts Nd/Nh/Nm or a
    YYYY-MM-DD date."""
    if not spec:
        return None
    now = dt.datetime.now(dt.timezone.utc)
    m = re.fullmatch(r'(\d+)([dhm])', spec)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {'d': dt.timedelta(days=n),
                 'h': dt.timedelta(hours=n),
                 'm': dt.timedelta(minutes=n)}[unit]
        return now - delta
    try:
        d = dt.datetime.strptime(spec, '%Y-%m-%d')
        return d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        sys.exit("--since: expected Nd/Nh/Nm or YYYY-MM-DD, got %r" % spec)


def parse_ts(rec):
    ts = rec.get('timestamp')
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts.replace('Z', '+00:00'))
    except ValueError:
        return None


def blocks(rec):
    """The content blocks of a record's message, or an empty list."""
    msg = rec.get('message')
    if not isinstance(msg, dict):
        return []
    content = msg.get('content')
    return content if isinstance(content, list) else []


def result_text(block):
    """The text of a tool_result block. Content is a bare string or a list of
    typed blocks depending on how the harness recorded it; both reach here."""
    content = block.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(c.get('text', '') for c in content
                       if isinstance(c, dict) and c.get('type') == 'text')
    return ''


def find_headers(text):
    """Yield (event, pr, body_hash) for every whole-line event header in `text`,
    with `pr` None where no readable `PR:` line sits directly under it."""
    lines = [LINE_NO.sub('', l) for l in text.split('\n')]
    for i, line in enumerate(lines):
        m = EVENT_HEADER.match(line)
        if not m:
            continue
        m_pr = EVENT_PR.match(lines[i + 1]) if i + 1 < len(lines) else None
        pr = report_pr(m_pr.group(1)) if m_pr else None
        body = []
        for j in range(i, min(len(lines), i + REPORT_LINES)):
            if j > i and EVENT_HEADER.match(lines[j]):
                break
            body.append(lines[j].rstrip())
        digest = hashlib.sha1('\n'.join(body).encode('utf-8')).hexdigest()
        yield m.group(1), pr, digest


def find_reports(text):
    """Yield (event, pr, body_hash) for each watcher report in `text`.

    A report is a `PR-SENTINEL EVENT: <name>` line immediately followed by its
    `PR: <target>` line. Requiring the pair is what separates a real report from
    the watcher's own source, where the header is `report_header`'s `$1`, and
    from a test asserting on the string, where the marker sits mid-line inside
    Python rather than at the start of one. A header without the pair is a near
    miss, which `find_headers` also yields.
    """
    return (h for h in find_headers(text) if h[1] is not None)


def nudge_context(rec):
    """The pr-sentinel nudge carried by a PostToolUse attachment, or None.

    Anchored on the hook's own prefix so another plugin's PostToolUse output,
    recorded in exactly this shape, is not counted as ours.
    """
    att = rec.get('attachment')
    if not isinstance(att, dict) or att.get('hookName') != 'PostToolUse:Bash':
        return None
    stdout = att.get('stdout') or ''
    if NUDGE_PREFIX not in stdout:
        return None
    try:
        out = json.loads(stdout)
    except ValueError:
        return None
    ctx = ((out.get('hookSpecificOutput') or {}).get('additionalContext') or '')
    return ctx if ctx.startswith(NUDGE_PREFIX) else None


def guard_category(reason, categories=GUARD_CATEGORY):
    """The decision branch a guard reason came from, or 'other'."""
    for name, rx in categories.items():
        if rx.search(reason):
            return name
    return 'other'


def guard_decision(rec):
    """The guard verdict carried by a PreToolUse attachment, or None.

    Anchored on the hook command naming this plugin's guard script, so a
    sibling guard's decision — recorded in exactly this shape, on the same
    call — is not counted as ours.
    """
    att = rec.get('attachment')
    if not isinstance(att, dict) or att.get('hookName') not in GUARD_HOOKS:
        return None
    if not GUARD_SCRIPT.search(att.get('command') or ''):
        return None
    if att.get('type') != HOOK_OK:
        # No verdict to read: the hook never ran to completion, so the call
        # went through unguarded rather than deferred. `category` carries the
        # attachment type instead of a branch — build_report keeps the two
        # apart rather than ranking a failure alongside a decision.
        return {'decision': 'error', 'category': att.get('type') or 'unknown',
                'command': ''}
    stdout = att.get('stdout') or ''
    if not stdout.strip():
        return None  # silent: the guard had no opinion
    try:
        out = json.loads(stdout)
    except ValueError:
        return None
    hso = out.get('hookSpecificOutput') or {}
    decision = hso.get('permissionDecision')
    if decision is None:
        context = hso.get('additionalContext') or ''
        if not OPENER.match(context):
            return None
        return {'decision': 'report',
                'category': guard_category(context, REPORT_CATEGORY),
                'command': ''}
    if decision not in ('allow', 'deny'):
        return None
    reason = hso.get('permissionDecisionReason') or ''
    return {'decision': decision, 'category': guard_category(reason),
            'command': ''}


def guard_deny(block, commands):
    """The guard deny carried by an error tool_result block, or None.

    The block must join back to a `tool_use` of one of `GUARD_TOOLS`: an error
    opening with the same prefix against any other tool is not one of its
    denies.
    """
    if not block.get('is_error'):
        return None
    text = result_text(block).strip()
    if not DENY_TEXT.match(text):
        return None
    command = commands.get(block.get('tool_use_id'))
    if command is None:
        return None
    return {'decision': 'deny', 'category': guard_category(text),
            'command': command}


def strip_heredocs(command):
    """`command` with every heredoc body removed (see `_HEREDOC`). An unclosed
    delimiter takes the rest of the string with it."""
    while True:
        m = _HEREDOC.search(command)
        if not m:
            return command
        rest = command[m.end():]
        end = re.search(r'(?m)^\s*%s\s*$' % re.escape(m.group(1)), rest)
        command = command[:m.start()] + (rest[end.end():] if end else '')


def redact_env(command):
    """`command` with the value of every leading `NAME=VALUE` assignment masked,
    the override's own reason excepted.

    The override ranking is the one place this report prints a command back, and
    a leading assignment is exactly where a session would have inlined a
    credential (`GH_TOKEN=…`). Best-effort and display-only: a token carrying a
    shell operator restarts the scan, which is enough for the chains a prefix
    actually appears in.
    """
    out, leading = [], True
    for token in command.split():
        if leading and _ASSIGNMENT.match(token):
            out.append(token if _OVERRIDE_ASSIGNMENT.match(token)
                       else token.split('=', 1)[0] + '=…')
            continue
        out.append(token)
        leading = any(c in ';|&' for c in token)
    return ' '.join(out)


def inline_override(command):
    """Whether `command` carries an inline `PR_SENTINEL_OVERRIDE=<reason>`
    prefix — the only form of the escape hatch a session can reach from inside
    a Bash call, and so the only one that leaves a trace. Read as the guard
    reads it: past reserved words, so the advised `while …; do
    PR_SENTINEL_OVERRIDE=why gh …` counts, and not in front of `while`, which
    bash rejects and the guard denies (Q85)."""
    for part in _OPERATORS.split(strip_heredocs(command)):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        words = guard.tokenize.split_reserved(words)[1]
        i = 0
        while i < len(words) and _ASSIGNMENT.match(words[i]):
            i += 1
        if i < len(words) and words[i] in guard.COMPOUND_OPENERS:
            continue
        if any(_OVERRIDE_ASSIGNMENT.match(word) for word in words[:i]):
            return True
    return False


# What each override bucket means. `none` is not a residue: an override on a
# command no branch would have denied is the escape hatch spent on nothing,
# which is worth seeing separately from one spent on a deny.
OVERRIDE_BRANCH_HINT = {
    'poll':      'a foreground poll the guard would have denied',
    'duplicate': 'a watcher launch, which is denied only when one is live',
    'overlap':   'a `gh pr create`, which is denied only when it overlaps',
    'lenient-create': 'a create only the lenient parse reads — reported, '
                      'never denied, so the prefix bought nothing',
    'none':      'no deny branch was reachable — the prefix bought nothing',
}


def override_branch(command, background):
    """Which deny branch this overridden command was headed for, or 'none'.

    Walks `pr_sentinel_guard.run()`'s own order with the override condition
    forced off: duplicate, then overlap, then the lenient create, then the
    backgrounded early return, then the poll deny. A create only the lenient
    parse reads is reported on and returned from before the poll deny, so an
    override on one bought nothing; it is kept apart from `none` because it is
    the guard's former silence on that create, not a wasted prefix, that
    taught sessions to write one. The prefix is left on the command — the guard's
    predicates strip leading assignments themselves, and the guard saw the
    prefix too, so stripping it here would be the less faithful reading.

    This is the branch a command is **shaped for**, not the verdict it would
    have drawn. Two of the three also test state no transcript holds: the
    duplicate deny needs a live watcher on that PR, and the overlap deny needs
    a create whose lines an open PR also changes. So `duplicate` and `overlap`
    are ceilings, `poll` is exact, and the split cannot under-report any of
    them.

    `poll` is exact because the guard's own poll branch reads nothing but the
    command and `run_in_background`, both of which the transcript records.

    The duplicate shape is read with this report's `LAUNCH` rather than the
    guard's `watcher_launch_pr`, which realpath-compares `argv[1]` against the
    watcher sitting beside *it*. Imported here that resolves to this checkout,
    while a recorded launch names the installed plugin's versioned cache path,
    so every one of them comes back None and the bucket would be a structural
    zero rather than a measurement.
    """
    m = LAUNCH.search(command)
    if m is not None and target_pr(m.group(2)) is not None:
        return 'duplicate'
    if guard.is_pr_create(command):
        return 'overlap'
    if guard.is_pr_create(command, lenient=True):
        return 'lenient-create'
    if background:
        return 'none'   # the guard returns above the poll deny
    return 'poll' if guard.classify_poll(command) else 'none'


def stop_block_count(rec):
    """How many pr-sentinel backstop blocks this stop_hook_summary carries."""
    if rec.get('subtype') != 'stop_hook_summary':
        return 0
    errors = rec.get('hookErrors')
    if not isinstance(errors, list):
        return 0
    return sum(1 for e in errors if isinstance(e, str) and STOP_BLOCK.match(e))


def scan(path, seen_uuids=None, admit=None):
    """Read one transcript and return its nudges, launches, events, Stop
    blocks, guard decisions and overrides, keyed by name.

    A record whose `uuid` is already in `seen_uuids` is a repeat — a copy in
    this file, or a fork's copy of its parent's. Its nudges and launches are
    still returned, marked `dup`, for the follow-through join; its nudge,
    launch, attachment, override and Stop-block counts are skipped.

    Watcher reports and denies are returned under `results`, one entry per
    occurrence, repeats included, each with the key it deduplicates on and
    its record's `uuid`: a session that reads a watcher's output more than
    once records the same bytes each time, and one deny can be recorded twice.
    `collect` merges them, because a fork can hold both a copy of its
    parent's read of a report and its own re-read of it.

    A record `admit(ts, cwd)` refuses never claims its `uuid`, so the copy a
    filter keeps is the one counted, whichever file holds it: a fork that
    `cd`'d records a different `cwd` on its copy of a parent's record.
    """
    if seen_uuids is None:
        seen_uuids = set()
    out = {'nudges': [], 'launches': [], 'stop_blocks': [],
           'decisions': [], 'overrides': [], 'results': []}
    # tool_use_id -> command, for the deny join. A tool_use always precedes its
    # result, so one streaming pass suffices.
    commands = {}
    try:
        fh = open(path, encoding='utf-8', errors='replace')
    except OSError:
        return out
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            rtype = rec.get('type')
            ts, cwd = parse_ts(rec), rec.get('cwd') or ''
            uuid = rec.get('uuid')
            if uuid and admit is not None and not admit(ts, cwd):
                uuid = None   # filtered out below; leaves the uuid unclaimed
            dup = bool(uuid) and uuid in seen_uuids
            if uuid:
                seen_uuids.add(uuid)

            if rtype == 'attachment':
                decision = guard_decision(rec)
                if decision is not None:
                    if not dup:
                        decision.update({'ts': ts, 'cwd': cwd})
                        out['decisions'].append(decision)
                    continue
                ctx = nudge_context(rec)
                if ctx is None:
                    continue
                m = NUDGE_TARGET.search(ctx)
                target = m.group(1) if m else ''
                out['nudges'].append({
                    'kind': 'create' if NUDGE_CREATE.match(ctx) else 'push',
                    'pr': target_pr(target),
                    'uuid': uuid, 'dup': dup,
                    'ts': ts, 'cwd': cwd,
                })
            elif rtype == 'assistant':
                for b in blocks(rec):
                    if not (isinstance(b, dict) and b.get('type') == 'tool_use'
                            and b.get('name') in GUARD_TOOLS):
                        continue
                    inp = b.get('input') or {}
                    command = inp.get('command') or ''
                    # A Monitor has no `run_in_background` and is always
                    # detached, which is how the guard reads it.
                    monitor = b['name'] == 'Monitor'
                    if b.get('id'):
                        commands[b['id']] = command
                    if not dup and inline_override(command):
                        out['overrides'].append({
                            'command': command,
                            'branch': override_branch(
                                command,
                                monitor or guard.is_backgrounded(inp)),
                            'ts': ts, 'cwd': cwd})
                    m = LAUNCH.search(command)
                    if not m:
                        continue
                    target = m.group(2).strip('"')
                    out['launches'].append({
                        'pr': target_pr(target),
                        'background': monitor
                            or bool(inp.get('run_in_background')),
                        'dup': dup,
                        'ts': ts, 'cwd': cwd,
                    })
            elif rtype == 'user':
                for b in blocks(rec):
                    if not (isinstance(b, dict)
                            and b.get('type') == 'tool_result'):
                        continue
                    text = result_text(b)
                    tid = b.get('tool_use_id')
                    deny = guard_deny(b, commands)
                    near = (deny is None and b.get('is_error')
                            and REFUSAL.search(text))
                    if deny or near:
                        item = deny or {}
                        item.update({'ts': ts, 'cwd': cwd})
                        out['results'].append({
                            'kind': 'decisions' if deny else 'near_denies',
                            # A deny with no id cannot be matched to a repeat
                            # of itself, so it stands alone.
                            'key': ('deny', tid or id(item)),
                            'uuid': uuid, 'item': item})
                    for event, pr, digest in find_headers(text):
                        out['results'].append({
                            'kind': 'events' if pr else 'near_events',
                            'key': (event, pr, digest), 'uuid': uuid,
                            'item': {'event': event, 'pr': pr,
                                     'ts': ts, 'cwd': cwd}})
            elif rtype == 'system' and not dup:
                n = stop_block_count(rec)
                if n:
                    out['stop_blocks'].append({'n': n, 'ts': ts, 'cwd': cwd})
    return out


def repo_name(cwd):
    """The repository directory a record was written from. A Claude Code
    worktree sits under its repository, so the part above it names the
    repository and the worktree's own basename names nothing."""
    return os.path.basename(cwd.split('/.claude/worktrees/')[0]) or '(unknown)'


def keep(item, cutoff, repo):
    if repo and repo not in (item.get('cwd') or ''):
        return False
    ts = item.get('ts')
    if cutoff and ts and ts < cutoff:
        return False
    return True


def collect(paths, cutoff, repo):
    """Per-file scan, filtered, with a repeated `uuid` skipped across the run.

    Follow-through is joined per (file, PR): a nudge naming a PR is answered if
    that file ever launched a watcher on it. The join reads every nudge and
    launch the file holds, repeats included, and the pairs sharing a nudge's
    `uuid` — a fork and the parent it copied — are scored as one, answered if
    any of them is. A run-wide skip alone would keep each copy in whichever file
    the walk reached first, splitting a fork's own launch from the nudge it
    answered. A nudge whose PR the hook could not resolve is counted apart
    rather than scored, since nothing ties it to a particular launch.
    """
    out = {'nudges': [], 'launches': [], 'events': [], 'decisions': [],
           'overrides': [], 'near_events': [], 'near_denies': [],
           'stop_blocks': 0,
           'sessions': 0, 'answered': 0, 'unanswered': 0, 'unresolved': 0,
           'repos': collections.Counter()}
    seen_uuids = set()
    # (file, PR) -> answered, and the union-find that merges pairs sharing a
    # nudge uuid. Reports and denies use the same union over (file, kind,
    # key) nodes, so an occurrence in a fork and the parent's original count
    # once however the walk is ordered.
    pairs, parent, by_uuid = {}, {}, {}
    results, by_result_uuid = {}, {}

    def root(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for path in paths:
        found = scan(path, seen_uuids,
                     lambda ts, cwd: keep({'ts': ts, 'cwd': cwd}, cutoff, repo))
        kept = {k: [i for i in found[k]
                    if keep(i.get('item', i), cutoff, repo)]
                for k in found}
        for r in kept['results']:
            node = (path, r['kind'], r['key'])
            if node not in results:
                results[node] = r['item']
                parent[node] = node
            # Keyed with the uuid, not on it alone: one tool result can hold
            # two reports, and those are two events.
            if r['uuid']:
                other = by_result_uuid.setdefault(
                    (r['uuid'], r['kind'], r['key']), node)
                parent[root(other)] = root(node)
        launched = set(l['pr'] for l in kept['launches'] if l['pr'])
        for n in kept['nudges']:
            if not n['pr']:
                continue
            node = (path, n['pr'])
            if node not in pairs:
                pairs[node] = n['pr'] in launched
                parent[node] = node
            if n['uuid']:
                other = by_uuid.setdefault(n['uuid'], node)
                parent[root(other)] = root(node)

        # A near miss is counted but is not activity, so a transcript holding
        # nothing else is not a session — usually a doc quoting a header. Its
        # near misses still count: a matcher that drifted completely leaves
        # every transcript in exactly that state. Repeats do count toward the
        # session, since whether the parent or the fork holds the first copy
        # depends on the walk.
        if not (any(v for k, v in kept.items() if k != 'results')
                or any(not r['kind'].startswith('near_')
                       for r in kept['results'])):
            continue
        out['sessions'] += 1
        kept = {k: [i for i in v if not i.get('dup')] for k, v in kept.items()}
        for key in ('nudges', 'launches', 'decisions', 'overrides'):
            out[key] += kept[key]
        out['stop_blocks'] += sum(s['n'] for s in kept['stop_blocks'])
        out['unresolved'] += sum(1 for n in kept['nudges'] if not n['pr'])

    components = collections.defaultdict(list)
    for node in results:
        components[root(node)].append(node)
    for nodes in components.values():
        node = min(nodes, key=repr)
        out[node[1]].append(results[node])
    for item in out['events']:
        out['repos'][repo_name(item.get('cwd') or '')] += 1

    units = collections.defaultdict(bool)
    for node, answered in pairs.items():
        units[root(node)] |= answered
    out['answered'] = sum(1 for a in units.values() if a)
    out['unanswered'] = len(units) - out['answered']
    return out


def build_report(c):
    nudges = collections.Counter(n['kind'] for n in c['nudges'])
    events = collections.Counter(e['event'] for e in c['events'])
    kinds = collections.Counter()
    for name, n in events.items():
        kinds[EVENT_KIND.get(name, 'unknown')] += n
    foreground = sum(1 for l in c['launches'] if not l['background'])
    paired = c['answered'] + c['unanswered']
    verdicts = collections.Counter(d['decision'] for d in c['decisions'])
    guard_cats = collections.Counter(
        d['category'] for d in c['decisions'] if d['decision'] != 'error')
    guard_errors = collections.Counter(
        d['category'] for d in c['decisions'] if d['decision'] == 'error')
    override_cmds = collections.Counter(
        redact_env(o['command'])[:100] for o in c['overrides'])
    override_branches = collections.Counter(o['branch'] for o in c['overrides'])
    return {
        'sessions': c['sessions'],
        'nudges': nudges,
        'nudges_total': len(c['nudges']),
        'nudges_unresolved': c['unresolved'],
        'launches': len(c['launches']),
        'launches_foreground': foreground,
        'answered': c['answered'],
        'unanswered': c['unanswered'],
        'paired': paired,
        'follow_through': (100.0 * c['answered'] / paired) if paired else None,
        'stop_blocks': c['stop_blocks'],
        'events': events,
        'events_total': sum(events.values()),
        'events_near_miss': len(c['near_events']),
        'kinds': kinds,
        'repos': c['repos'],
        'guard_total': len(c['decisions']),
        'guard_verdicts': verdicts,
        'guard_categories': guard_cats,
        'guard_errors': guard_errors,
        'overrides': len(c['overrides']),
        'override_commands': override_cmds,
        'override_branches': override_branches,
        'denies': verdicts.get('deny', 0),
        'denies_near_miss': len(c['near_denies']),
    }


def print_guard(r, top):
    """The PreToolUse guard's own decisions, and the escape hatch that
    silences them."""
    if not (r['guard_total'] or r['overrides'] or r['denies_near_miss']):
        return
    print("Guard decisions (PreToolUse): %d" % r['guard_total'])
    for name, n in r['guard_categories'].most_common():
        print("  %5d  %-11s %s" % (n, name, GUARD_HINT.get(name, '')))
    for name, n in r['guard_errors'].most_common():
        print("  %5d  %-11s the hook never ran, so the call went unguarded"
              % (n, name))
    print("  %5d  near miss   a `pr-sentinel: refusing` error no deny was read"
          % r['denies_near_miss'])
    print("         from — non-zero is worth reading: the deny matcher may")
    print("         have drifted, or a test output quoted a reason")
    print()

    # Ratio, not rate: a defer is silence, so there is no denominator to divide
    # by (see the module docstring). Against the denies it does have meaning —
    # every downgrade is a deny the guard did not get to make.
    print("PR_SENTINEL_OVERRIDE prefixes: %d" % r['overrides'])
    print("         a downgrade makes the guard defer, and a defer leaves no")
    print("         record — so these are read off the commands themselves")
    if r['overrides'] and r['denies']:
        print("  %5.0f%%  as many as the %d denies the guard did make"
              % (100.0 * r['overrides'] / r['denies'], r['denies']))
    if r['override_branches']:
        # The total says a deny was routed around; it does not say WHICH, and
        # the three branches do not offer equally good rewrites. A `poll` count
        # near the total means the fix-it text is not landing, since that deny
        # names the exact background launch to run instead. An `overlap` count
        # near the total is the guard working: deciding whether two branches
        # should be one PR has no mechanical rewrite to comply with.
        print("  by the branch that would have fired:")
        for name, n in r['override_branches'].most_common():
            print("  %5d  %-10s %s" % (n, name,
                                       OVERRIDE_BRANCH_HINT.get(name, '')))
        print("         shapes, not verdicts: duplicate and overlap also turn")
        print("         on a live watcher and a real overlap, neither of which")
        print("         the transcript records, so both are ceilings")
    if r['override_commands']:
        print("  Top overridden commands (top %d):" % top)
        for cmd, n in r['override_commands'].most_common(top):
            print("  %5d  %s" % (n, cmd))
    print()


def print_text(r, top):
    if not (r['nudges_total'] or r['launches'] or r['events_total']
            or r['guard_total'] or r['overrides'] or r['events_near_miss']
            or r['denies_near_miss']):
        print("No pr-sentinel activity found for the given filters.")
        return
    print("pr-sentinel activity across %d session(s)" % r['sessions'])
    print()

    print("Nudges fired: %d" % r['nudges_total'])
    for kind, n in r['nudges'].most_common():
        where = 'on `gh pr create`' if kind == 'create' \
            else 'on a branch `git push`'
        print("  %5d  %s" % (n, where))
    if r['nudges_unresolved']:
        print("  %5d  named no PR number (push with no resolvable PR)"
              % r['nudges_unresolved'])
    print()

    print("Watchers launched: %d" % r['launches'])
    if r['launches_foreground']:
        print("  %5d  NOT backgrounded — these pinned the main thread"
              % r['launches_foreground'])
    print()

    if r['follow_through'] is None:
        print("Follow-through: no nudge named a PR, so none can be scored.")
    else:
        print("Follow-through: %.0f%% (%d of %d nudged PRs got a watcher)"
              % (r['follow_through'], r['answered'], r['paired']))
        if r['unanswered']:
            print("  %5d  nudged PRs never got one" % r['unanswered'])
    if r['stop_blocks']:
        print("  %5d  Stop-hook backstop blocks — a turn ended with an open,"
              % r['stop_blocks'])
        print("         unwatched PR and the hook had to intervene")
    print()

    # Printed at zero when watchers ran: a dropped section reads as "nothing to
    # report", which is also what a matcher that stopped matching produces.
    if r['events'] or r['launches'] or r['events_near_miss']:
        print("Watcher events — what actually woke sessions (%d):"
              % r['events_total'])
        for name, n in r['events'].most_common():
            print("  %5d  %-18s %s" % (n, name,
                                       EVENT_KIND.get(name, 'unknown')))
        print("  %5d  %-18s an event header with no readable `PR:` line"
              % (r['events_near_miss'], 'near miss'))
        print("         under it, not counted — compare against a baseline, as")
        print("         a filtered read or a quoted header also leaves one")
        print()
    if r['events']:
        print("By kind:")
        for kind, n in r['kinds'].most_common():
            print("  %5d  %-9s %s" % (n, kind, KIND_HINT.get(kind, '')))
        print()

    print_guard(r, top)

    if r['repos']:
        print("Events by repository (top %d):" % top)
        for name, n in r['repos'].most_common(top):
            print("  %5d  %s" % (n, name))


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--transcripts',
                    default=os.path.expanduser('~/.claude/projects'),
                    help='transcript root (default: ~/.claude/projects)')
    ap.add_argument('--since', default='7d',
                    help="time window: Nd/Nh/Nm or YYYY-MM-DD (default: 7d; "
                         "use 'all' for no limit)")
    ap.add_argument('--repo', default='',
                    help='only activity whose cwd contains this substring')
    ap.add_argument('--top', type=int, default=15, help='rows per ranking')
    ap.add_argument('--json', action='store_true', help='emit JSON')
    args = ap.parse_args()

    cutoff = None if args.since == 'all' else parse_since(args.since)
    paths = glob.glob(os.path.join(args.transcripts, '**', '*.jsonl'),
                      recursive=True)
    if not paths:
        sys.exit("No transcripts under %s" % args.transcripts)

    report = build_report(collect(paths, cutoff, args.repo))

    if args.json:
        print(json.dumps({
            'sessions': report['sessions'],
            'nudges': dict(report['nudges']),
            'nudges_total': report['nudges_total'],
            'nudges_unresolved': report['nudges_unresolved'],
            'launches': report['launches'],
            'launches_foreground': report['launches_foreground'],
            'answered': report['answered'],
            'unanswered': report['unanswered'],
            'follow_through': report['follow_through'],
            'stop_blocks': report['stop_blocks'],
            'events': dict(report['events']),
            'events_total': report['events_total'],
            'events_near_miss': report['events_near_miss'],
            'kinds': dict(report['kinds']),
            'guard_total': report['guard_total'],
            'guard_verdicts': dict(report['guard_verdicts']),
            'guard_categories': dict(report['guard_categories']),
            'guard_errors': dict(report['guard_errors']),
            'denies_near_miss': report['denies_near_miss'],
            'overrides': report['overrides'],
            'override_branches': dict(report['override_branches']),
            'top_overridden_commands':
                report['override_commands'].most_common(args.top),
            'top_repos': report['repos'].most_common(args.top),
        }, indent=2))
    else:
        print_text(report, args.top)


if __name__ == '__main__':
    main()
