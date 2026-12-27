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

Four shell facts do the work here:

* **A newline separates simple commands.** Listing `\\n` in `punctuation_chars`
  is not enough on its own — shlex's default `whitespace` holds it too and eats
  it before the punctuation rule is consulted, gluing two commands into one so
  the second one's leading word never reaches a classifier.

* **A heredoc body is text, not shell.** Once the newline separates, every line
  of a body a command merely *writes* arrives in command position. A session
  writing a test fixture, or a PR body quoting a command in a fenced block,
  then reads as having run it: the guard denied `cat > cases.txt <<'EOF'` for
  the `gh pr checks --watch` inside it, and the nudge announced a push that
  never happened. `_HeredocScan` drops each body before shlex splits the
  string, so neither a command nor an apostrophe in one is read as shell.

* **A reserved word is not a command word, and neither is a wrapper.** The
  groups split only on operators, so `then git push` keeps its `then` (Q73) and
  `env git push` its `env` (Q84). `split_command` is the one strip every
  classifier reads through.

* **A function body runs when the function is called, not where it is
  written.** `strip_uncalled_functions` drops the definitions the string never
  calls (Q87), and keeps the rest: `f() { gh pr checks 5 --watch; }; f` polls.

Callers differ on one point, so it is a parameter rather than a fork: what to
do with a string shlex will not take. The guard returns nothing and defers
(never deny on a parse it could not make); the nudge retries a line at a time.
"""
import collections
import io
import os
import re
import shlex

# The operator characters that separate simple commands. shlex groups a run of
# them into a single token, so `;\n` arrives whole and `<<<` never looks like
# the `<<` that opens a heredoc.
OPERATOR_CHARS = ';()<>|&\n'


class _Source(io.StringIO):
    """shlex calls `readline` only to skip a comment. Stop short of the newline,
    which still separates the commands on either side."""

    def readline(self, *args):
        line = super().readline(*args)
        if line.endswith('\n'):
            self.seek(self.tell() - 1)
        return line


class _Lexer(shlex.shlex):
    """shlex opens a comment at any `#`; bash only at one starting a word, so
    `$#` and `a#b` are words."""

    @property
    def commenters(self):
        return '#' if self.state == ' ' else ''

    @commenters.setter
    def commenters(self, value):
        pass   # shlex's own `__init__` assigns it


def _lexer(text):
    lexer = _Lexer(_Source(text), posix=True, punctuation_chars=OPERATOR_CHARS)
    lexer.whitespace_split = True
    lexer.whitespace = lexer.whitespace.replace('\n', '')
    return lexer


def lex(text):
    """shlex tokens for a command string, with newlines separating rather than
    vanishing. Raises ValueError on an unbalanced quote."""
    return list(_lexer(text))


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


# bash's own separators. `\s` and `isspace` would add a carriage return, which
# bash keeps in a word, a delimiter included.
_BREAKS = ' \t' + OPERATOR_CHARS

_PLAIN_RE = re.compile(r'''[^\s;()<>|&\\'"`$#}]+''')
_SINGLE_RE = re.compile(r"'[^']*'")
_ANSI_C_RE = re.compile(r"\$'(?:\\.|[^'\\])*'", re.S)
_BACKTICK_RE = re.compile(r'`(?:\\.|[^`\\])*`', re.S)
_FUNSUB_RE = re.compile(r'\$\{[ \t\n|]')   # bash 5.3's `${ command; }`
_HEREDOC_RE = re.compile(r'<<(-?)(?:[ \t]|\\\n)*')
_DELIMITER_RE = re.compile(
    r"""(?:\\.|\$?'[^']*'|\$?"(?:\\.|[^"\\])*"|\$\([^)]*\)|`[^`]*`"""
    r"""|[^ \t\n;()<>|&'"\\`])+""", re.S)
_DELIMITER_QUOTES_RE = re.compile(
    r"""\$?'([^']*)'|\$?"((?:\\.|[^"\\])*)"|\\(.)""", re.S)
# A substitution bash runs in a body whose delimiter is unquoted.
_LIVE_RE = re.compile(r'(?<!\\)(?:\\\\)*(?:\$\(|`)')


class _HeredocScan:
    """One pass over a command, nesting quotes and substitutions as bash does,
    that copies it to `out` without its heredoc bodies.

    shlex does not nest, so it can neither find a body nor be shown one: an
    apostrophe in the text would open a quote. Raises ValueError where bash
    would still be looking for a closing quote or bracket."""

    def __init__(self, text):
        self.text, self.i, self.end = text, 0, len(text)
        self.out = []
        self.pending = []    # (delimiter, strips tabs, quoted) of each `<<` read
        self.double = 0      # the double quotes open around `i`

    def take(self, end):
        self.out.append(self.text[self.i:end])
        self.i = end

    def match(self, pattern):
        """Copy what `pattern` matches here, or raise."""
        m = pattern.match(self.text, self.i, self.end)
        if m is None:
            raise ValueError('unclosed at %d' % self.i)
        self.take(m.end())
        return m

    def at(self, prefix):
        return self.text.startswith(prefix, self.i, self.end)

    def commands(self, closer=''):
        """Copy commands up to and including `closer`, or to the end."""
        nest = []            # each `(`, `{` and `case` still open
        start = None         # where the word at `i` began
        first = True         # whether that word is in command position
        while self.i < self.end:
            c = self.text[self.i]
            if start is not None and c in _BREAKS:
                word = self.text[start:self.i]
                if first and word == 'case':
                    nest.append(word)
                elif first and word == 'esac' and nest[-1:] == ['case']:
                    nest.pop()
                elif first and word == '{' and closer == '}':
                    nest.append(word)
                start, first = None, first and word in RESERVED_PREFIX
            if c == '#' and start is None:
                newline = self.text.find('\n', self.i, self.end)
                self.take(self.end if newline < 0 else newline)
            elif c == '}' == closer and first and start is None:
                self.take(self.i + 1)
                if not nest:
                    return
                nest.pop()
                first = False
            elif c in _BREAKS:
                first = c not in ' \t<>' or first
                if self.at('<<'):
                    self.heredoc()
                elif self.at('((') and self.arithmetic(self.i + 2):
                    continue
                else:
                    self.take(self.i + 1)
                    if c == '\n':
                        self.bodies(closer)
                    elif c == '(':
                        nest.append(c)
                    elif c == ')' and nest[-1:] == ['(']:
                        nest.pop()
                    elif c == ')' == closer and not nest:
                        return
            else:
                if start is None:
                    start = self.i
                self.word_part()
        if closer:
            raise ValueError('unclosed substitution')

    def word_part(self):
        """Copy one quoted, escaped, substituted or plain stretch of a word."""
        if self.at("'"):
            self.match(_SINGLE_RE)
        elif self.at("$'"):
            self.match(_ANSI_C_RE)
        elif self.at('"'):
            self.double_quoted()
        elif not self.expansion():
            m = _PLAIN_RE.match(self.text, self.i, self.end)
            self.take(m.end() if m else self.i + 1)

    def expansion(self):
        """Copy an escape or a substitution and return True, if one is here."""
        if self.at('\\'):
            self.take(min(self.i + 2, self.end))
        elif self.at('`'):
            self.backticks()
        elif self.at('$((') and self.arithmetic(self.i + 3):
            pass
        elif self.at('$('):
            self.substitution(')')
        elif _FUNSUB_RE.match(self.text, self.i, self.end):
            self.substitution('}')
        elif self.at('${'):
            self.take(self.i + 2)
            while not self.at('}'):
                if self.i >= self.end:
                    raise ValueError('unclosed parameter expansion')
                self.word_part()
            self.take(self.i + 1)
        else:
            return False
        return True

    def substitution(self, closer):
        self.take(self.i + 2)
        outer, self.pending = self.pending, []
        self.commands(closer)
        self.pending += outer

    def double_quoted(self):
        self.take(self.i + 1)
        self.double += 1
        while not self.at('"'):
            if self.i >= self.end:
                raise ValueError('unclosed double quote')
            if not self.expansion():
                self.take(self.i + 1)
        self.take(self.i + 1)
        self.double -= 1

    def backticks(self):
        """Copy a backtick substitution. bash finds its end first, so a heredoc
        inside cannot reach past it."""
        m = _BACKTICK_RE.match(self.text, self.i, self.end)
        if m is None:
            raise ValueError('unclosed backtick')
        self.take(self.i + 1)
        outer = self.pending, self.end
        self.pending, self.end = [], m.end() - 1
        self.commands()
        self.pending, self.end = outer
        self.take(m.end())

    def arithmetic(self, i):
        """Copy an arithmetic `((…))` whose text starts at `i`, where `<<` is a
        shift, and return True. False when the brackets close apart, which
        makes it a subshell."""
        depth = 2
        while i < self.end:
            c = self.text[i]
            depth += (c == '(') - (c == ')')
            i += 2 if c == '\\' else 1
            if depth == 1:
                if not self.text.startswith(')', i, self.end):
                    return False
                self.take(i + 1)
                return True
        return False

    def heredoc(self):
        """Copy a `<<` and its delimiter. A here-string's `<<<` has none."""
        dash = self.match(_HEREDOC_RE).group(1)
        m = _DELIMITER_RE.match(self.text, self.i, self.end)
        if m is None:
            return
        self.take(m.end())
        delimiter = _DELIMITER_QUOTES_RE.sub(
            lambda q: q.group(1) or q.group(2) or q.group(3) or '', m.group())
        self.pending.append((delimiter, bool(dash), delimiter != m.group()))

    def bodies(self, closer):
        """Read past the body of each heredoc opened on the line just ended. A
        delimiter that never appears takes the rest, as in bash.

        A body inside double quotes is part of a word a classifier reads, as in
        `--body "$(cat <<'EOF' …)"`, so it is kept, with the quotes in it
        escaped for shlex. One holding a `$(…)` that bash runs is left as
        written, since escaping would hide a command shlex splits out of it."""
        pending, self.pending = self.pending, []
        for delimiter, dash, quoted in pending:
            start = self.i
            while self.i < self.end:
                line = self.line(joins=not quoted)
                text = line.replace('\\\n', '') if not quoted else line
                text = text.lstrip('\t') if dash else text
                if text.rstrip('\n') == delimiter:
                    self.i += len(line)
                    break
                if closer == ')' and text.startswith(delimiter) \
                        and text[len(delimiter):].lstrip(' \t')[:1] == ')':
                    self.i += line.index(delimiter) + len(delimiter)
                    break            # `EOF)` closes both
                self.i += len(line)
            body = self.text[start:self.i]
            if self.double and self.shlex_in_quotes():
                if quoted or not _LIVE_RE.search(body):
                    body = re.sub(r'(["\\])', r'\\\1', body)
                self.out.append(body)

    def line(self, joins):
        """The line at `i`, with its newline, and with the lines a trailing
        backslash `joins` to it."""
        end = self.i
        while True:
            end = self.text.find('\n', end, self.end) + 1
            if not end:
                return self.text[self.i:self.end]
            line = self.text[self.i:end]
            slashes = len(line) - 1 - len(line[:-1].rstrip('\\'))
            if not joins or slashes % 2 == 0:
                return line

    def shlex_in_quotes(self):
        """Whether shlex, which does not nest, has a double quote open here."""
        lexer = _lexer(''.join(self.out))
        try:
            list(lexer)
        except ValueError:
            return lexer.state == '"'
        return False


def shell_tokens(command, lenient=False):
    """`lex` over a command string without its heredoc bodies. A quote bash
    could not balance either raises ValueError, or with `lenient` is retried a
    line at a time."""
    scan = _HeredocScan(command)
    try:
        if '<<' in command:
            scan.commands()
            command = ''.join(scan.out)
        return lex(command)
    except ValueError:
        if not lenient:
            raise
    if '<<' in command:
        command = ''.join(scan.out) + scan.text[scan.i:]
    return lex_by_line(command)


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

# Words that open a compound command, the ones that close it, and the ones that
# start a new branch or loop body inside it.
_OPENS = frozenset(('{', 'if', 'while', 'until', 'for', 'select', 'case'))
_CLOSES = frozenset(('}', 'fi', 'done', 'esac'))
_BRANCHES = frozenset(('then', 'elif', 'else', 'do'))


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
        elif word == 'coproc' and _OPENS.intersection(argv[i + 1:i + 2]):
            i += 1               # `coproc NAME { …; }`
        elif word == 'time':
            while i < len(argv) and argv[i] in ('-p', '--'):
                i += 1
    return list(argv[:i]), list(argv[i:])


_ASSIGNMENT_RE = re.compile(r'\A[A-Za-z_][A-Za-z0-9_]*=')

# A command that runs its arguments as a command. `valued` holds the short
# options that take a value, `inert` the ones after which it runs nothing a
# classifier can name: `command -v` only looks the word up, `env -S` hides the
# command inside one string, and `env -C` moves it somewhere the hook cannot
# follow. The `long` pair is the same for `--name` options, and `operands`
# counts the words that come before the command. Options may follow those too,
# as uutils, Ubuntu's coreutils, allows: `timeout 5 -s KILL git push`.
Wrapper = collections.namedtuple(
    'Wrapper', 'valued inert long_valued long_inert operands',
    defaults=('', '', (), (), 0))

# Options from bash 5.3's builtins, from macOS and GNU coreutils 9.11 for the
# programs, and from sudo's manual, whose `-r` and `-t` are Linux's.
WRAPPERS = {
    'command': Wrapper(inert='vV'),
    'exec': Wrapper(valued='a'),
    'nohup': Wrapper(),
    'env': Wrapper('auLPU', 'CS', ('unset', 'argv0'), ('chdir', 'split-string')),
    'nice': Wrapper('n', long_valued=('adjustment',)),
    'stdbuf': Wrapper('eio', long_valued=('error', 'input', 'output')),
    'time': Wrapper('fo', long_valued=('format', 'output')),
    'timeout': Wrapper('ks', long_valued=('kill-after', 'signal'), operands=1),
    # `-i` starts in the target user's home, and `-D` and `-R` move too.
    'sudo': Wrapper(
        'CghprtTu', 'DRiel',
        ('close-from', 'command-timeout', 'group', 'host', 'prompt', 'role',
         'type', 'user'),
        ('chdir', 'chroot', 'edit', 'list', 'login')),
}
# Homebrew's names for the GNU programs.
for _name in ('nice', 'nohup', 'stdbuf', 'time', 'timeout'):
    WRAPPERS['g' + _name] = WRAPPERS[_name]

# Every wrapper but the two builtins execs a program, so a builtin after one
# runs in a child process: `env cd x` moves nothing, and there is no `exec`
# binary at all.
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
        child = child or word not in ('command', 'exec')
        wrapper = WRAPPERS[word]
        i, operands = 1, wrapper.operands
        while i < len(rest) and (operands or rest[i].startswith('-')):
            arg = rest[i]
            i += 1
            if not arg.startswith('-'):
                operands -= 1
                continue
            if arg == '--':
                break
            if arg == '-' and word != 'env':
                i -= 1
                break
            if arg.startswith('--'):
                # GNU programs and sudo take any unambiguous prefix of a name.
                name, given, _ = arg[2:].partition('=')
                if any(o.startswith(name) for o in wrapper.long_valued):
                    i += not given
                elif any(o.startswith(name) for o in
                         wrapper.long_inert + ('help', 'version')):
                    return out
                continue
            for j, c in enumerate(arg[1:], 1):
                if c in wrapper.inert:
                    return out
                if c in wrapper.valued:
                    i += j == len(arg) - 1   # the value is the next word
                    break
        rest = rest[i + operands:]
        assigns = word in ('env', 'sudo')


def split_command(argv):
    """(prefix, rest): `split_reserved`, then `strip_wrappers` over the rest —
    the command word every classifier should read."""
    prefix, rest = split_reserved(argv)
    return prefix, strip_wrappers(rest)


def _separates(token):
    """Whether an operator token ends a command, so the word after it is in
    command position. A redirect does not: the word after `>` is a file."""
    return (_is_operator(token) and not any(c in token for c in '<>')
            and any(c in token for c in ';&|\n()'))


def _body_end(tokens, j):
    """The index just past the `{ … }` or `( … )` body opening at
    `tokens[j]`, or None when it never closes."""
    if j < len(tokens) and tokens[j] == '{':
        depth, at_command = 0, True
        for k in range(j, len(tokens)):
            token = tokens[k]
            if _is_operator(token):
                at_command = _separates(token)
                continue
            if at_command and token in ('{', '}'):
                depth += 1 if token == '{' else -1
                if depth == 0:
                    return k + 1
            at_command = at_command and token in RESERVED_PREFIX
    elif (j < len(tokens) and tokens[j].startswith('(')
          and _is_operator(tokens[j])):
        depth = 0
        for k in range(j, len(tokens)):
            if _is_operator(tokens[k]):
                depth += tokens[k].count('(') - tokens[k].count(')')
                if depth <= 0:
                    return k + 1
    return None


def _function_spans(tokens):
    """(name, start, end) for each top-level function definition —
    `function NAME`, `NAME ()` or both, then its body — so `tokens[start:end]`
    is the whole definition."""
    spans, at_command, i = [], True, 0
    while i < len(tokens):
        token = tokens[i]
        if _is_operator(token):
            at_command = _separates(token)
            i += 1
            continue
        nxt = tokens[i + 1:i + 3]
        j = None
        if at_command and token == 'function' and nxt \
                and not _is_operator(nxt[0]):
            j = i + 2 + (tokens[i + 2:i + 3] == ['()'])
            name = nxt[0]
        elif at_command and nxt[:1] == ['()']:
            j, name = i + 2, token
        elif at_command and nxt == ['(', ')']:
            j, name = i + 3, token
        while j is not None and j < len(tokens) and set(tokens[j]) == {'\n'}:
            j += 1
        end = _body_end(tokens, j) if j is not None else None
        if end is None:
            at_command = at_command and token in RESERVED_PREFIX
            i += 1
            continue
        spans.append((name, i, end))
        at_command, i = True, end
    return spans


def _mentioned(tokens, names):
    """The `names` appearing as a whole word in any token. A call need not be
    in command position — `eval f`, `trap f EXIT`, `$(f)`, `g=f; $g` all run
    `f` — so any mention keeps a definition, and `echo f` keeps one too."""
    found = set()
    for name in names:
        word = re.compile(r'(?<![\w.-])%s(?![\w.-])' % re.escape(name))
        if any(word.search(token) for token in tokens):
            found.add(name)
    return found


def strip_uncalled_functions(tokens):
    """`tokens` without the definitions of functions the string never names
    (Q87). A body is shell bash only runs when the function is called, so
    `f() { gh pr checks 5 --watch; }` alone polls nothing while `…; f` does.
    A name counts outside any definition, or inside the body of a function
    that is itself named."""
    spans = _function_spans(tokens)
    if not spans:
        return tokens
    names = {name for name, _, _ in spans}

    def without(keep):
        out, last = [], 0
        for name, start, end in spans:
            if name not in keep:
                # `:` keeps the joins on both sides of the definition.
                out += tokens[last:start] + [':']
                last = end
        return out + tokens[last:]

    called, reached = _mentioned(without(set()), names), set()
    while True:
        new = [span for span in spans
               if span[0] in called and span not in reached]
        if not new:
            return without(called)
        for name, start, end in new:
            reached.add((name, start, end))
            body = tokens[start:end]
            called |= _mentioned(body, names - {name})


def simple_commands(command, lenient=False):
    """Split a bash command string into simple commands — a list of argv lists
    — on the operators that separate them (`&&`, `||`, `|`, `;`, `(`, `)`,
    redirects, newlines), with heredoc bodies and uncalled function bodies
    removed.

    `lenient` picks what an unbalanced quote costs: False returns `[]` so the
    caller defers on the whole string, True retries line by line.
    """
    return [argv for _, _, argv, _ in joined_commands(command, lenient)]


def _join(token):
    """'&&' or '||' for the operator that makes the next command conditional,
    None for a redirect, which runs nothing, and '' for any other separator."""
    if '<' in token or '>' in token:
        return None
    token = token.replace('\n', '')
    return token if token in ('&&', '||') else ''


class _Bodies:
    """The compound commands open around each simple command, innermost last:
    0 for one that runs whenever it is reached, a fresh number for each body
    that may not run, None for one that runs elsewhere — a function's, wherever
    it is called, or a `coproc`'s, in a subshell."""

    def __init__(self):
        self.stack = []
        self.count = 0
        self.defining = False   # `function f` or `f()` read, body still to open

    def open(self, unsure):
        self.count += 1
        self.stack.append(self.count if unsure else 0)

    def branch(self):
        """Start the next branch of the innermost compound command."""
        if self.stack[-1:] != [None]:
            del self.stack[-1:]
            self.open(True)

    def enter(self, join, argv):
        """The body `argv` sits in, after the reserved words that open it."""
        i = 0
        while i < len(argv) and argv[i] in _CLOSES:
            del self.stack[-1:]
            i += 1
        prefix, rest = split_reserved(argv[i:])
        elsewhere, self.defining = self.defining, False
        for word in prefix + rest[:1]:
            if word in ('function', 'coproc'):
                elsewhere = True
            elif word in _BRANCHES:
                self.branch()
            elif word in _OPENS and elsewhere:
                self.stack.append(None)
            elif word in _OPENS:
                self.open(join or word == 'case')
        self.defining = not rest and prefix[-2:-1] == ['function']
        if elsewhere or None in self.stack:
            return None
        return tuple(body for body in self.stack if body)


def left_body(moved_in, body):
    """Whether a command in `body` is outside `moved_in`, the body a `cd` ran
    in, so it may run without that `cd` having done so."""
    return (body or ())[:len(moved_in)] != moved_in


# The operators in one token, since the lexer joins a run of them: `&&(`. A
# redirect's `&` or `|` is matched with it, so it is not read as a job or pipe.
_OPERATOR_RE = re.compile(
    r'&>>?|[<>]&|>\||[<>]+|&&|\|\||\|&|;;&|;[;&]|[;&|()\n]')


class _Shells:
    """The subshells in a command, as `spans`: each a (start, end) range of
    the simple commands that run in it. A `( … )` or `$(…)` is one, and so are
    each stage of a pipe and the list before a `&`."""

    def __init__(self):
        self.spans = []
        self.frames = []
        self.last = ''
        self.open('', 0)

    def open(self, kind, at):
        """Enter a `(`, or a compound command (`{`), whose first is `at`."""
        self.frames.append({'kind': kind, 'start': at, 'list': at,
                            'stage': at, 'piped': False})

    def end_stage(self, at, piped=False):
        frame = self.frames[-1]
        if piped or frame['piped']:
            self.spans.append((frame['stage'], at))
        frame['stage'], frame['piped'] = at, piped

    def enter(self, depth, at):
        """Match the compound commands open around command `at` to `depth`."""
        while sum(f['kind'] == '{' for f in self.frames) < depth:
            self.open('{', at)
        while self.frames[-1]['kind'] == '{' and \
                sum(f['kind'] == '{' for f in self.frames) > depth:
            self.frames.pop()
        self.last = ''

    def operator(self, token, at):
        """Read an operator token that follows the first `at` commands."""
        for op in _OPERATOR_RE.findall(token):
            if op == '\n' and self.last in ('|', '|&', '&&', '||'):
                continue             # the list goes on over the line break
            self.last = op
            if op in ('|', '|&'):
                self.end_stage(at, piped=True)
            elif op == '(':
                self.open('(', at)
            elif '<' not in op and '>' not in op:
                self.end_stage(at)
                frame = self.frames[-1]
                if op == '&':
                    self.spans.append((frame['list'], at))
                if op not in ('&&', '||', ')'):
                    frame['list'] = at
                if op == ')' and frame['kind'] == '(':   # else a `case` pattern
                    self.spans.append((self.frames.pop()['start'], at))


def subshells(command, lenient=False):
    """The (start, end) ranges of `joined_commands(command)` that each run in a
    subshell. A `cd` in one moves only the commands in the same range."""
    return _parse(command, lenient)[1]


def joined_commands(command, lenient=False):
    """`simple_commands`, each as (join, body, argv, end). `join` is '&&' or '||'
    when the command is the right side of one, else ''. A redirect's target is
    split off as a group of its own and keeps the join of the command it
    belongs to, and a newline after `&&` or `||` continues the list, as in bash.
    `body` names the branches and loop bodies the command sits in, outermost
    first, `()` for none, or is None in a function's or `coproc`'s body, whose
    `cd` does not move the shell that runs the next command. `end` is the
    operator token that follows, '' for the last."""
    return _parse(command, lenient)[0]


def _parse(command, lenient):
    """(`joined_commands`, `subshells`) for a command string."""
    try:
        tokens = shell_tokens(command, lenient)
    except ValueError:
        return [], []
    groups, cur, join = [], [], ''
    bodies, body, target = _Bodies(), (), False
    shells = _Shells()
    for token in strip_uncalled_functions(tokens):
        if not _is_operator(token):
            cur.append(token)
            continue
        flushed = bool(cur)
        if cur:
            body = body if target else bodies.enter(join, cur)
            shells.enter(len(bodies.stack), len(groups))
            groups.append((join, body, cur, token))
            cur = []
        shells.operator(token, len(groups))
        if token.startswith('()') and flushed \
                and not groups[-1][2][-1].endswith(('$', '=')):
            bodies.defining = True
        if ';;' in token or ';&' in token:
            bodies.branch()      # the next arm of a `case`
        kind = _join(token)
        target = kind is None
        if kind is not None and (flushed or kind or token.strip('\n')):
            join = kind
    if cur:
        body = body if target else bodies.enter(join, cur)
        groups.append((join, body, cur, ''))
    return groups, shells.spans
