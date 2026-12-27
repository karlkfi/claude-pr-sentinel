#!/usr/bin/env python3
"""PostToolUse hook: after a session opens or pushes a pull request, nudge it
to launch the pr-sentinel background watcher instead of foreground-polling CI.

Fires on a `Bash` command that ran `gh pr create` and printed a PR URL, or a
branch `git push` that did not obviously fail. Emits `additionalContext`
describing the exact background-task command to run — unless this session
already has a live watcher on that PR, in which case it says so and names the
`TaskStop` call, because a running watcher re-reads the PR head on every poll
and a second one only doubles the wake-ups. It is ADVISORY — a hook
cannot force the model to call a tool, so this asks; it does not compel. The
Stop-hook backstop (`scripts/pr_sentinel_stop_hook.py`) is what makes the
launch reliable, and recovers a nudge this hook never emitted.

The hook is PURELY LOCAL: it inspects the just-run command string and its
output text, reads the session transcript for the watchers this session
launched, and at most asks the local repo whether a pushed ref is a tag or the
default branch. It never makes a network call. It never reads the PR body or
any comment stream — the only PR text it ever touches is a URL it echoes back.

Fail modes: defers silently (emits nothing) on any uncertainty — non-Bash
tool, unrecognised command, cancelled command, disabled flag. It can never
break a session.

Reached from `scripts/pr-sentinel.py`, which reads the hook JSON on stdin and
calls `run()` with it; this module emits a PostToolUse decision on stdout.
"""
import json
import os
import re
import subprocess
import sys

# A watcher already running on this PR makes a second one pure duplication —
# both wake the session for the same event. The live-watcher read is the same
# one the Stop hook uses; the path insert makes the sibling import work whether
# this file is run as a script or loaded by path (as the tests load it).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pr_sentinel_watchers as watchers   # noqa: E402
import pr_sentinel_tokenize as tokenize   # noqa: E402

# A github.com PR URL, e.g. https://github.com/owner/repo/pull/123
PR_URL_RE = re.compile(r'https://github\.com/[^/\s]+/[^/\s]+/pull/(\d+)')

# Signals in command output that the git/gh command failed. Conservative: if
# any appears we defer rather than nudge on a push that didn't land.
FAILURE_SIGNALS = (
    'fatal:',
    'error:',
    '! [rejected]',
    'failed to push',
    'everything up-to-date',   # nothing was pushed; no new PR work
    'gh: ',                    # gh error prefix
    'could not',
)

# `gh` reports an API failure as a status line — `HTTP 503: No server is
# currently available … (https://api.github.com/graphql)` — carrying none of
# the signals above. Matched as a pattern because a literal `http` would hit an
# ordinary URL, and restricted to 4xx/5xx so a logged 200 can't silence us.
HTTP_ERROR_RE = re.compile(r'\bHTTP [45]\d\d\b')


def simple_commands(command):
    """Split a bash command string into simple commands. Lenient: a string
    shlex rejects is retried line by line rather than dropped, so a stray quote
    never leaves the caller with nothing to match."""
    return tokenize.simple_commands(command, lenient=True)


# `git`'s own options that take the next word as their value, from git.c's
# handle_options at v2.55.0 (`man git` omits `--shallow-file`). git reads these
# by exact name, never by prefix.
GIT_VALUE_FLAGS = frozenset((
    '-C', '-c', '--config-env', '--git-dir', '--work-tree', '--namespace',
    '--attr-source', '--shallow-file',
))
# Options git acts on in place of the subcommand, so none after one runs. A bare
# `--exec-path` prints the path; `--exec-path=<dir>` goes on to the subcommand.
GIT_EXIT_FLAGS = frozenset((
    '-h', '--help', '-v', '--version', '--exec-path', '--html-path',
    '--man-path', '--info-path',
))

# `git push`'s long options, from `git push --git-completion-helper-all` on git
# 2.55.0. git takes any unambiguous prefix of one (`--del` is `--delete`) and
# refuses an ambiguous one (`--d`) without pushing (Q75).
PUSH_LONG = frozenset((
    'verbose', 'quiet', 'repo', 'all', 'branches', 'mirror', 'delete', 'tags',
    'dry-run', 'porcelain', 'force', 'force-with-lease', 'force-if-includes',
    'recurse-submodules', 'thin', 'receive-pack', 'exec', 'set-upstream',
    'progress', 'prune', 'no-verify', 'follow-tags', 'signed', 'atomic',
    'push-option', 'ipv4', 'ipv6', 'verify',
    'no-verbose', 'no-quiet', 'no-repo', 'no-all', 'no-branches', 'no-mirror',
    'no-delete', 'no-tags', 'no-dry-run', 'no-porcelain', 'no-force',
    'no-force-with-lease', 'no-force-if-includes', 'no-recurse-submodules',
    'no-thin', 'no-receive-pack', 'no-exec', 'no-set-upstream', 'no-progress',
    'no-prune', 'no-follow-tags', 'no-signed', 'no-atomic', 'no-push-option',
))
# The ones that take the next word as their value when no `=` gives one.
# `--force-with-lease` and `--signed` take a value only after `=`, and read the
# next word as the repository.
PUSH_LONG_VALUE = frozenset((
    'repo', 'push-option', 'receive-pack', 'exec', 'recurse-submodules'))


def _push_long(token):
    """The `git push` option a `--name[=value]` token resolves to, '' for one
    git refuses as ambiguous, or None for one this list does not hold — a
    typo, or an option newer than the list, read as a push either way."""
    name = token[2:].split('=', 1)[0]
    if name in PUSH_LONG:
        return name
    matches = [o for o in PUSH_LONG if o.startswith(name)]
    if len(matches) > 1:
        return ''
    return matches[0] if matches else None


def _read_push(args):
    """For a `git` argv after `git` itself: (positionals, sends) when it runs
    `push`, else None. `positionals` starts at `push`, then the remote and the
    refspecs, with every option and its value removed. `sends` is False for a
    push that moves no branch: a deletion, by `--delete` or by refspecs that
    are all `:dst`, a dry run, help, an option git
    refuses, or `--tags` with no refspec, which sends only tags. Beside a
    refspec, `--tags` adds the tags and the refspec is pushed as usual.

    One walk, so an option's value is never read as a flag: `-o -d` carries
    the push option `-d` (Q75). Measured on git 2.55.0 against a bare remote."""
    i = 0
    while i < len(args) and len(args[i]) > 1 and args[i].startswith('-'):
        if args[i] in GIT_EXIT_FLAGS or args[i].startswith('--list-cmds='):
            return None
        i += 2 if args[i] in GIT_VALUE_FLAGS else 1
    if args[i:i + 1] != ['push']:
        return None
    positionals = ['push']
    flags = {'delete': False, 'dry-run': False, 'tags': False}
    refused = False
    rest = args[i + 1:]
    i = 0
    while i < len(rest):
        arg = rest[i]
        i += 1
        if arg == '--':
            positionals.extend(rest[i:])
            break
        if arg in ('--help', '-h'):
            refused = True
        elif arg.startswith('--'):
            option = _push_long(arg)
            if option == '':
                refused = True
            elif option in flags:
                flags[option] = True
            elif option and option[3:] in flags and option.startswith('no-'):
                flags[option[3:]] = False
            elif option in PUSH_LONG_VALUE and '=' not in arg:
                i += 1
        elif arg.startswith('-') and len(arg) > 1:
            for j, letter in enumerate(arg[1:], 1):
                if letter == 'd':
                    flags['delete'] = True
                elif letter == 'n':
                    flags['dry-run'] = True
                elif letter == 'o':
                    i += j == len(arg) - 1   # `-fo VALUE`: the value is next
                    break
        else:
            positionals.append(arg)
    tags_only = flags['tags'] and len(positionals) <= 2
    deletes = positionals[2:] and all(map(_is_deletion_ref, positionals[2:]))
    sends = not (refused or flags['delete'] or flags['dry-run'] or tags_only
                 or deletes)
    return positionals, sends


def _is_deletion_ref(ref):
    """True for `:dst`, which deletes dst. A bare `:` is the matching push and
    sends branches."""
    ref = ref.lstrip('+')
    return ref.startswith(':') and ref != ':'


def _strip_env_prefix(argv):
    """Drop leading NAME=VALUE assignments so `GH_TOKEN=x gh pr create` still
    resolves to `gh`."""
    i = 0
    while i < len(argv) and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', argv[i]):
        i += 1
    return argv[i:]


# The directory a command runs in when the hook cannot name it — a `cd $DIR`,
# a `cd -`, a `popd`. Every local read answers "can't tell" there,
# which each caller already treats as branch work: nudge (Q51).
UNKNOWN_DIR = object()


def _resolve_dir(cwd, target, logical):
    """`target` taken from `cwd`, or UNKNOWN_DIR when either can't be named.
    `logical` folds `..` textually, as bash's `cd` does; git's `-C` calls
    chdir, so its `..` is left for the filesystem to follow."""
    if cwd is UNKNOWN_DIR or target == '-' or any(c in target for c in '$`*?['):
        return UNKNOWN_DIR
    target = os.path.expanduser(target)
    if target.startswith('~'):
        return UNKNOWN_DIR   # `~user` the hook's own account can't expand
    if not os.path.isabs(target):
        if not cwd:
            return UNKNOWN_DIR
        target = os.path.join(cwd, target)
    return os.path.normpath(target) if logical else target


def _after_cd(argv, cwd):
    """The directory the shell is left in after `argv`: moved by `cd` or
    `pushd`, unknown after `popd`, and `cwd` unchanged for anything else."""
    argv = _strip_env_prefix(argv)
    if not argv or argv[0] not in ('cd', 'pushd', 'popd'):
        return cwd
    args, physical = argv[1:], False
    while args and args[0].startswith('-') and args[0] != '-':
        option = args.pop(0)
        if option == '--':
            break
        if option == '-n' and argv[0] != 'cd':
            return cwd   # changes the directory stack alone
        physical = 'P' in option or (physical and 'L' not in option)
    if argv[0] == 'popd' or (
            argv[0] == 'pushd' and (not args or args[0].startswith('+'))):
        return UNKNOWN_DIR   # the directory stack is shell state we never saw
    return _resolve_dir(cwd, args[0] if args else '~', logical=not physical)


def _git_cwd(argv, cwd):
    """The directory a `git` command reads its repository from: `cwd` moved by
    each `-C`, in order, as git applies them, then by `--git-dir` or `GIT_DIR=`
    — every read the hook takes works from inside a `.git` directory."""
    git_dir = None
    i = 0
    while i < len(argv) and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', argv[i]):
        if argv[i].startswith('GIT_DIR='):
            git_dir = argv[i][len('GIT_DIR='):]
        i += 1
    i += 1   # `git` itself
    while i < len(argv) and argv[i].startswith('-'):
        token = argv[i]
        value = argv[i + 1] if i + 1 < len(argv) else ''
        if token == '-C' and value:
            cwd = _resolve_dir(cwd, value, logical=False)
        elif token == '--git-dir':
            git_dir = value
        elif token.startswith('--git-dir='):
            git_dir = token[len('--git-dir='):]
        i += 2 if token in GIT_VALUE_FLAGS else 1
    return _resolve_dir(cwd, git_dir, logical=False) if git_dir else cwd


def _git_out(args, cwd):
    """Stdout of a local `git` read, stripped, or None when it could not be
    taken (git missing, not a repo, non-zero exit, a directory not known)."""
    if cwd is UNKNOWN_DIR:
        return None
    try:
        run = subprocess.run(
            ['git'] + args, cwd=cwd or None,
            capture_output=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if run.returncode != 0:
        return None
    return run.stdout.decode('utf-8', 'replace').strip()


def _default_branch(remote, cwd):
    """The remote's default branch name, read from the local
    `refs/remotes/<remote>/HEAD` symref — no network. None when the repo cannot
    answer (no such symref, a URL in place of a remote name, not a repo)."""
    head = _git_out(['symbolic-ref', '--short', 'refs/remotes/' + remote + '/HEAD'],
                    cwd)
    prefix = remote + '/'
    if not head or not head.startswith(prefix):
        return None
    return head[len(prefix):]


def _is_default_branch_ref(ref, default, cwd):
    """True if a push refspec lands on `default`, the remote's default branch.
    That branch never has a pull request of its own, so a push at it is a
    release cut rather than PR work. A None `default` means the repo could not
    answer: treat it as a branch and nudge, as before."""
    if not default:
        return False
    src, sep, dst = ref.lstrip('+').partition(':')
    target = dst if sep else src
    if target == 'HEAD':
        target = _git_out(['symbolic-ref', '--short', '--quiet', 'HEAD'], cwd)
    if not target:
        return False
    return target in (default, 'refs/heads/' + default)


def _push_remote(non_flags, cwd):
    """The remote a `git push` names, or the one a refspec-less push would use:
    git's own order — `branch.<current>.pushRemote`, `remote.pushDefault`,
    `branch.<current>.remote`, then `origin`."""
    if len(non_flags) > 1:
        return non_flags[1]
    branch = _git_out(['symbolic-ref', '--short', '--quiet', 'HEAD'], cwd)
    keys = []
    if branch:
        keys.append('branch.' + branch + '.pushRemote')
    keys.append('remote.pushDefault')
    if branch:
        keys.append('branch.' + branch + '.remote')
    for key in keys:
        value = _git_out(['config', '--get', key], cwd)
        if value:
            return value
    return 'origin'


def _looks_like_location(target):
    """True when a push's remote argument is already a URL or a path — git
    accepts either in place of a configured remote's name. A bare word stays a
    remote name, so an unreadable repo doesn't turn `origin` into a
    directory."""
    return ('://' in target
            or target.startswith(('/', './', '../', '~'))
            or ':' in target.partition('/')[0])


def _push_url(target, cwd):
    """The URL a push to `target` would go to, resolved against the local repo.
    None when the repo can't answer — no such remote, not a repo, no git."""
    url = _git_out(['remote', 'get-url', '--push', target], cwd)
    if url:
        return url
    return target if _looks_like_location(target) else None


def _is_local_push_url(url):
    """True if a push URL names a filesystem path — a scratch or backup repo,
    which can never carry a pull request (#106). Anything reachable over a
    network is not: `gh` serves GitHub Enterprise under arbitrary hostnames, so
    a hostname allowlist would silence real PR work. A None URL is unreadable
    rather than local: treat it as a forge and nudge, as before."""
    if not url:
        return False
    if url.startswith('file://'):
        return True
    if '://' in url:
        return False
    return ':' not in url.partition('/')[0]


def _is_tag_ref(ref, cwd):
    """True if a push refspec names a tag. `refs/tags/…` settles it outright; a
    bare name is resolved against the local repo."""
    src, _, dst = ref.lstrip('+').partition(':')
    probe = src or dst   # `:refs/tags/v1` deletes a tag; the name is on the right
    if not probe:
        return False
    if probe.startswith('refs/'):
        return probe.startswith('refs/tags/')
    if cwd is UNKNOWN_DIR:
        return False
    try:
        return subprocess.run(
            ['git', 'rev-parse', '--verify', '--quiet', 'refs/tags/' + probe],
            cwd=cwd or None, capture_output=True, timeout=5, check=False,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False   # can't tell: treat it as a branch and nudge, as before


def _implied_refspecs(remote, cwd):
    """The refspecs a `git push` naming none would send, read from local config.
    Git takes `remote.<name>.push` when it is set and otherwise follows
    `push.default`, whose default is `simple`.

    Empty when the repo can't name one ref: `matching` sends every branch that
    already exists on both ends and `nothing` sends none, and neither is a
    release-cut shape. #82's fallback applies to an empty answer — treat the
    push as branch work and nudge, as before.
    """
    configured = _git_out(['config', '--get-all', 'remote.' + remote + '.push'],
                          cwd)
    if configured:
        return configured.splitlines()
    branch = _git_out(['symbolic-ref', '--short', '--quiet', 'HEAD'], cwd)
    if not branch:
        return []   # detached HEAD: no branch to imply
    mode = _git_out(['config', '--get', 'push.default'], cwd) or 'simple'
    if mode in ('simple', 'current'):
        # Both send the current branch under its own name. `simple` refuses the
        # push outright when the upstream is named differently rather than
        # sending the upstream's name — measured on git 2.55.0.
        return [branch]
    if mode in ('upstream', 'tracking'):
        merge = _git_out(['config', '--get', 'branch.' + branch + '.merge'], cwd)
        return [merge] if merge else []
    return []


def classify_command(argv, cwd=None):
    """Return 'pr_create', 'git_push', or None for one simple command's argv,
    run in `cwd` — which a caller passes as UNKNOWN_DIR when it can't name it."""
    git_cwd = _git_cwd(argv, cwd)
    argv = _strip_env_prefix(argv)
    if not argv:
        return None
    head = os.path.basename(argv[0])
    rest = argv[1:]
    if head == 'gh' and 'pr' in rest:
        # gh pr create ... (flags may sit between; check the two subcommands)
        non_flags = [a for a in rest if not a.startswith('-')]
        if non_flags[:2] == ['pr', 'create']:
            return 'pr_create'
        return None
    if head == 'git':
        # A separated option value otherwise sits where a positional should:
        # `git -C <path> push` hides the subcommand and `git push -o ci.skip
        # origin <ref>` reads `ci.skip` as the remote (Q46).
        push = _read_push(rest)
        cwd = git_cwd
        if push is not None:
            non_flags, sends = push
            if not sends:
                return None
            remote = _push_remote(non_flags, cwd)
            # A push to a filesystem path is a scratch or bare repo, not PR
            # work — nothing on the other end can hold a pull request (#106).
            if _is_local_push_url(_push_url(remote, cwd)):
                return None
            # A push whose every refspec is a tag, the default branch or a
            # deletion is a release cut, not PR work — none has a PR of its own.
            # non_flags[1] is the remote, so refspecs start at [2]; a push that
            # names none sends whatever local config implies (Q14).
            refspecs = non_flags[2:] or _implied_refspecs(remote, cwd)
            if refspecs:
                default = _default_branch(remote, cwd)
                if all(_is_deletion_ref(r) or _is_tag_ref(r, cwd)
                       or _is_default_branch_ref(r, default, cwd)
                       for r in refspecs):
                    return None
            return 'git_push'
    return None


def command_dirs(command, cwd, lenient=True, shells=None):
    """Each simple command in the string as (argv, directory), the directory
    being where the `cd`s before it leave the shell (Q51), or UNKNOWN_DIR.
    A `cd` in a branch or loop body may not have run, so the directory is
    unknown once that body ends (Q73). It is unknown at once after a `cd` in a
    function or `coproc` body. A `cd` behind `&&` or `||` counts only while
    `&&` joins it to the command: `a && cd x && git push` pushes only if the
    `cd` ran (Q83).

    `shells` is `tokenize.subshells(command)`: a `cd` in one of those ranges
    counts until the range ends (Q101). Without it, any subshell in the string
    makes every `cd` unknown."""
    scoped = shells is None and _may_scope_a_cd(command)
    held = None   # the join of a `cd` known to have run only while `&&` follows
    moved_in = ()   # the body the last `cd` ran in
    moved_at = None   # the index of the last `cd`
    for n, (join, body, group, _) in enumerate(
            tokenize.joined_commands(command, lenient)):
        if (held and not held == join == '&&'
                or tokenize.left_body(moved_in, body)
                or moved_at is not None and any(
                    start <= moved_at < end <= n for start, end in shells or ())):
            cwd, held, moved_in = UNKNOWN_DIR, None, ()
        # `then git push` is a push and `then cd x` a cd: every reader takes
        # the command after any reserved words (Q73) and wrappers (Q84).
        argv = tokenize.split_command(group)[1]
        yield argv, cwd
        moved = _after_cd(argv, cwd)
        if moved is cwd:
            continue
        if scoped or body is None:
            cwd = UNKNOWN_DIR
        else:
            cwd, held, moved_in, moved_at = moved, join, body, n


def detect_action(command, cwd=None):
    """The most relevant action across all simple commands in the string, each
    classified in the directory it runs in. An unknown directory nudges."""
    action = None
    for argv, here in command_dirs(command, cwd):
        kind = classify_command(argv, here)
        if kind == 'pr_create':
            return 'pr_create'   # strongest signal, short-circuit
        if kind == 'git_push':
            action = 'git_push'
    return action


def _may_scope_a_cd(command):
    """True when the string holds a subshell, `$(…)`, pipe or background job.
    A `cd` inside one does not move the shell running the push, and the
    simple commands carry no trace of which one it sat in — so any `cd` in
    such a string leaves the directory unknown, which nudges."""
    for token in tokenize.shell_tokens(command, lenient=True):
        if not tokenize._is_operator(token):
            continue
        if '(' in token or ')' in token \
                or token.strip(';\n') in ('|', '&', '|&'):
            return True
    return False


def output_text(response):
    """Best-effort combined stdout/stderr text from the tool response, which
    may be a dict, a string, or absent."""
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        parts = []
        for key in ('stdout', 'stderr', 'output', 'content'):
            val = response.get(key)
            if isinstance(val, str):
                parts.append(val)
        return '\n'.join(parts)
    return ''


def looks_failed(text):
    low = text.lower()
    return (any(sig in low for sig in FAILURE_SIGNALS)
            or HTTP_ERROR_RE.search(text) is not None)


def build_live_context(pr_num, task_ids):
    """The nudge for a PR this session is ALREADY watching: don't stack another.

    The running watcher re-reads the PR's head SHA on every poll, so it covers
    the push that just happened — relaunching only doubles the wake-ups for
    every later event. Names the task id so stopping it is one tool call."""
    return (
        f'pr-sentinel: a watcher for #{pr_num} is ALREADY running in this '
        f'session, so this PR is covered — it re-reads the PR head on every '
        f'poll. Do NOT launch a second one: duplicate watchers wake this '
        f'session once each for the same event. '
        + watchers.stop_hint(pr_num, task_ids))


def build_context(action, pr_num, live=None, pr_url=None):
    """The advisory nudge injected as additionalContext. `pr_num` is the bare
    PR number (no `#`), or None — only reachable on the push path, since a
    create without a number never gets this far. `pr_url` is the whole PR URL
    the number came from, so it is set exactly when `pr_num` is. `live` maps PR
    number to the background task ids of watchers still running in this
    session."""
    plugin_root = os.environ.get('CLAUDE_PLUGIN_ROOT', '')
    watcher = os.path.join(plugin_root, 'scripts', 'pr-sentinel-watch.sh') \
        if plugin_root else 'scripts/pr-sentinel-watch.sh'
    # The watcher accepts a bare number or a github.com PR URL, NOT `#N`. Pass
    # the URL: `gh pr view <number>` resolves against the launching directory,
    # so a session working two repos watches whichever PR holds that number in
    # the one it happens to be sitting in — silently, since PR numbers are
    # dense and the wrong PR answers just as confidently as the right one.
    target = pr_url if pr_url else '<the PR URL for this branch>'
    if action == 'pr_create':
        lead = f'You just opened pull request #{pr_num}.'
    else:
        lead = 'You just pushed to a pull-request branch.'
    if not pr_num:
        # We could not resolve a number, so the session may be on a branch with
        # no PR at all. Let it drop the nudge instead of hunting for one (#34).
        lead += (' If this branch has no open PR, ignore this — a successful '
                 '`gh pr create` nudges again with the URL.')
    # With no number resolved we cannot tell whether this push was to a PR the
    # session is already watching, so name those PRs and let it decide. A
    # resolved-and-live number never reaches here — it took build_live_context.
    already = ''
    if not pr_num and live:
        named = ', '.join('#' + p for p in sorted(live, key=int))
        already = (f'This session already has a live watcher on {named} — if '
                   f'this push was to one of those, it is already covered; do '
                   f'not launch a second watcher for it. ')
    return (
        f'pr-sentinel: {lead} Launch the PR Sentinel watcher as a BACKGROUND '
        f'task (run_in_background) so CI failures and merge conflicts wake this '
        f'session — do NOT foreground-poll with `gh pr checks --watch`, '
        f'`gh run watch`, or a sleep loop. Command:\n'
        f'    bash "{watcher}" {target}\n'
        f'Launch it as printed: a redirect (`> log 2>&1`) moves the watcher\'s '
        f'report out of the task output the Stop backstop reads. '
        f'{already}When it exits and wakes you, fix the reported CI '
        f'failure or merge conflict, push, and relaunch it. Never auto-merge.'
    )


def run(data):
    """Emit the PostToolUse nudge for `data`, if the command earns one.

    Called by the `pr-sentinel.py` entry point, which owns the stdin parse and
    the fail-open wrapper."""
    if data.get('tool_name') != 'Bash':
        return
    if os.environ.get('PR_SENTINEL_DISABLE') == '1':
        return
    command = (data.get('tool_input') or {}).get('command') or ''
    if not command.strip():
        return

    action = detect_action(command, data.get('cwd'))
    if action is None:
        return  # not a PR-opening / branch-push command: defer

    response = data.get('tool_response')
    if isinstance(response, dict) and response.get('interrupted'):
        return  # the user cancelled the command mid-run: defer

    text = output_text(response)
    if looks_failed(text):
        return  # the command appears to have failed: defer

    m = PR_URL_RE.search(text)
    pr_num = m.group(1) if m else None
    pr_url = m.group(0) if m else None
    if action == 'pr_create' and pr_num is None:
        # A create that opened a PR prints its URL, so require one rather than
        # nudging unless we can prove failure (#57). Covers `--help`, `--web`,
        # `--dry-run`, and any failure shape FAILURE_SIGNALS doesn't carry.
        return

    # Watchers this session started that have not exited. Fail-open: an
    # unreadable transcript yields {}, which is the pre-feature nudge.
    live = watchers.live_watchers(data.get('transcript_path'))
    if pr_num and pr_num in live:
        context = build_live_context(pr_num, live[pr_num])
    else:
        context = build_context(action, pr_num, live, pr_url)
    print(json.dumps({'hookSpecificOutput': {
        'hookEventName': 'PostToolUse',
        'additionalContext': context}}))

