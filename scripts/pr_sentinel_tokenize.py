#!/usr/bin/env python3
"""The shared bash tokenizer behind every command classification this plugin
makes — the PostToolUse nudge's `classify_command` and the PreToolUse guard's
`classify_poll` / `is_pr_create`.

It exists as one module because it used to exist as two. The same function
lived in `pr_sentinel_hook.py` and `pr_sentinel_guard.py` with the same job,
and the newline defect was fixed in one copy three PRs and eighteen hours
before the other, so for that window the guard's denies tokenized commands
differently from the nudge that pointed at them. Nothing detected the split:
each suite exercised its own module.

Three shell facts do the work here:

* **A newline separates simple commands.** Listing `\\n` in `punctuation_chars`
  is not enough on its own — shlex's default `whitespace` holds it too and eats
  it before the punctuation rule is consulted, gluing two commands into one so
  the second one's leading word never reaches a classifier.

* **A heredoc body is text, not shell.** Once the newline separates, every line
  of a body a command merely *writes* arrives in command position. A session
  writing a test fixture, or a PR body quoting a command in a fenced block,
  then reads as having run it: the guard denied `cat > cases.txt <<'EOF'` for
  the `gh pr checks --watch` inside it, and the nudge announced a push that
  never happened. `strip_heredoc_bodies` consumes each body to its delimiter so
  a classifier only ever sees shell the session actually runs.

* **A reserved word is not a command word, and neither is a wrapper.** The
  groups split only on operators, so `then git push` keeps its `then` (Q73) and
  `env git push` its `env` (Q84). `split_command` is the one strip every
  classifier reads through.

Callers differ on one point, so it is a parameter rather than a fork: what to
do with a string shlex will not take. The guard returns nothing and defers
(never deny on a parse it could not make); the nudge retries a line at a time,
because an apostrophe in a heredoc PR body otherwise cost it the `gh pr create`
on the line after.
"""
import os
import re
import shlex

# The operator characters that separate simple commands. shlex groups a run of
# them into a single token, so `;\n` arrives whole and `<<<` never looks like
# the `<<` that opens a heredoc.
OPERATOR_CHARS = ';()<>|&\n'


def lex(text):
    """shlex tokens for a command string, with newlines separating rather than
    vanishing. Raises ValueError on an unbalanced quote."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=OPERATOR_CHARS)
    lexer.whitespace_split = True
    lexer.whitespace = lexer.whitespace.replace('\n', '')
    return list(lexer)


def lex_by_line(command):
    """Tokens for a command shlex will not take whole. Retry a line at a time
    and fall back to a plain split for the one line carrying the bad quote —
    rarely the line running `gh`."""
    tokens = []
    for line in command.splitlines():
        try:
            tokens.extend(lex(line))
        except ValueError:
            tokens.extend(line.split())
        tokens.append('\n')
    return tokens


def _is_operator(token):
    return bool(token) and all(c in OPERATOR_CHARS for c in token)


def _lines(tokens):
    """`tokens` as [(line_tokens, separator_token_or_None)], split on the
    operator tokens that carry a newline."""
    out, cur = [], []
    for token in tokens:
        if _is_operator(token) and '\n' in token:
            out.append((cur, token))
            cur = []
        else:
            cur.append(token)
    out.append((cur, None))
    return out


def strip_heredoc_bodies(tokens):
    """`tokens` with every heredoc body dropped, keeping the separators between
    the lines that remain.

    A `<<` token opens one and the token after it names the delimiter (`<<-EOF`
    lexes the `-` onto that name; `<<<` is a here-string and is a different
    token entirely). Several may open on one line, and bash reads their bodies
    in order. A delimiter that never reappears takes the rest of the string
    with it, which leaves the caller deferring — the safe direction for a hook
    that either denies or asserts a push happened.
    """
    out, pending, active = [], [], None
    for line, separator in _lines(tokens):
        if active is not None:
            if line == [active]:
                active = pending.pop(0) if pending else None
            continue
        for i, token in enumerate(line):
            if token == '<<' and i + 1 < len(line):
                delimiter = line[i + 1].lstrip('-')
                if delimiter:
                    pending.append(delimiter)
        out.extend(line)
        if pending:
            active = pending.pop(0)
        if separator is not None:
            out.append(separator)
    return out


# Reserved words that can open a simple command without being its command word
# (Q73): `if true; then git push; fi` splits into a group reading `then git
# push`, and its first word is not `git`. bash 5.3 runs the command after every
# one of these. `function` is followed by the name it defines, and `time` by
# its own `-p` / `--`. A quoted `'then'` is a command bash cannot find, but the
# lexer has already dropped the quotes, so it strips the same — a nudge for a
# string that ran nothing, the noise direction.
RESERVED_PREFIX = frozenset((
    '!', '{', 'if', 'then', 'elif', 'else', 'do', 'while', 'until', 'time',
    'coproc', 'function'))

# The prefixes after which the command may never run (a branch not taken, a
# loop body run zero times, a function body only defined) or runs in a
# subshell (`coproc`), so a `cd` there does not say where the next command
# runs.
UNSURE_PREFIX = frozenset(('then', 'elif', 'else', 'do', 'coproc', 'function'))


def split_reserved(argv):
    """(prefix, rest): the reserved words opening a simple command, and the
    command after them. Only the leading run counts — after an assignment or
    the command word, bash reads `then` as an ordinary word."""
    i = 0
    while i < len(argv) and argv[i] in RESERVED_PREFIX:
        word = argv[i]
        i += 1
        if word == 'function':
            i += 1
        elif word == 'time':
            while i < len(argv) and argv[i] in ('-p', '--'):
                i += 1
    return list(argv[:i]), list(argv[i:])


_ASSIGNMENT_RE = re.compile(r'\A[A-Za-z_][A-Za-z0-9_]*=')

# Commands that run their arguments as a command (Q84), each with the short
# options that take a value and the ones after which the wrapper runs nothing a
# classifier can name: `command -v` only looks the word up, `env -S` hides the
# command inside one string, and `env -C` moves it somewhere the hook cannot
# follow. Options from bash 5.3's builtins, and from macOS and GNU `env`.
WRAPPERS = {
    'command': ('', 'vV'),
    'exec': ('a', ''),
    'nohup': ('', ''),
    'env': ('auLPU', 'CS'),
}

# `env` and `nohup` exec a program, so a builtin after one runs in a child
# process: `env cd x` moves nothing, and there is no `exec` binary at all.
# `command` stays readable, since macOS ships /usr/bin/command.
CHILD_ONLY = frozenset(('cd', 'pushd', 'popd', 'exec'))


def strip_wrappers(argv):
    """`argv` with each leading wrapper and its options removed, so `env FOO=1
    nohup git push` reads as `FOO=1 git push`. Leading assignments stay in
    front, `env`'s own among them, for the callers that read them. Comes back
    with no command word when the wrapper runs nothing a classifier can name."""
    out, rest, assigns, child = [], list(argv), True, False
    while True:
        i = 0
        while i < len(rest) and _ASSIGNMENT_RE.match(rest[i]):
            i += 1
        if i and not assigns:
            return out           # `nohup FOO=1 git` runs a command named FOO=1
        out, rest = out + rest[:i], rest[i:]
        word = os.path.basename(rest[0]) if rest else ''
        if child and word in CHILD_ONLY:
            return out
        if word not in WRAPPERS:
            return out + rest
        child = child or word in ('env', 'nohup')
        valued, inert = WRAPPERS[word]
        i = 1
        while i < len(rest) and rest[i].startswith('-'):
            arg = rest[i]
            i += 1
            if arg == '--':
                break
            if arg == '-' and word != 'env':
                i -= 1
                break
            if arg.startswith('--'):     # GNU env's long forms
                name = arg[2:].split('=', 1)[0]
                if name in ('chdir', 'split-string'):
                    return out
                if name in ('unset', 'argv0') and '=' not in arg:
                    i += 1
                continue
            for j, c in enumerate(arg[1:], 1):
                if c in inert:
                    return out
                if c in valued:
                    i += j == len(arg) - 1   # the value is the next word
                    break
        rest, assigns = rest[i:], word == 'env'


def split_command(argv):
    """(prefix, rest): `split_reserved`, then `strip_wrappers` over the rest —
    the command word every classifier should read."""
    prefix, rest = split_reserved(argv)
    return prefix, strip_wrappers(rest)


def simple_commands(command, lenient=False):
    """Split a bash command string into simple commands — a list of argv lists
    — on the operators that separate them (`&&`, `||`, `|`, `;`, `(`, `)`,
    redirects, newlines), with heredoc bodies removed.

    `lenient` picks what an unbalanced quote costs: False returns `[]` so the
    caller defers on the whole string, True retries line by line.
    """
    try:
        tokens = lex(command)
    except ValueError:
        if not lenient:
            return []
        tokens = lex_by_line(command)
    groups, cur = [], []
    for token in strip_heredoc_bodies(tokens):
        if _is_operator(token):
            if cur:
                groups.append(cur)
            cur = []
        else:
            cur.append(token)
    if cur:
        groups.append(cur)
    return groups
