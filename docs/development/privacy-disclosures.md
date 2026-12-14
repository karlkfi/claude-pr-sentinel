# Writing a PRIVACY.md disclosure

`PRIVACY.md` is read by someone deciding whether to let this plugin run.
They cannot check any sentence in it, so each one is a claim they take on trust.
The disclosure tests in `tests/test_watcher.py` check part of what the file says, and this page covers what they check and the part a reviewer has to check instead.

## What the gates check

Each gate asks one question: does something the code does appear in the component's own section of `PRIVACY.md`?

| Gate | What it looks for |
|---|---|
| `undisclosed_reads` | a GraphQL object or enum the watcher's queries traverse |
| `undisclosed_rest_reads` | a literal segment of a `gh api` REST path |
| `undisclosed_json_fields` | each field of a `gh --json` list, inside a backtick code span |
| `undisclosed_globs` | a glob pattern a component opens files by |
| `undisclosed_components` | a section for every script the plugin runs |
| `undisclosed_writes` | the watcher's `PR_SENTINEL_STATE_DIR` write knob, and no "writes nothing to disk" left beside it |
| `undisclosed_component_writes` | for every component that writes, a sentence saying it writes to disk and none denying it, and no "only component that writes" while two do |

They catch the miss that keeps recurring: a read nobody mentioned at all.
None of them can tell whether the sentence around the name is true.
The sentence might describe the read wrongly, or be about something else, and the gate passes either way, because the name occurs.

Two cases, both from the branch that added the watcher's `compare` read (2026-09-18):

- The first draft said "No commit message, author, or file list is requested — only that one word."
  The watcher reads only `.status`.
  But `gh`'s `-q` filters on this machine after the response arrives, and the response carried 105,840 bytes of commit messages, author names and patches for a seven-commit comparison.
  The gate saw `compare` in the section and passed.
- Deleting the bullet that described the read also left the gate green, because a one-line sentence elsewhere in the section contained the word `compare`.
  One unrelated mention of a name anywhere in a section discharges that name for good.

No test can fix this.
Comparing an English sentence against what an HTTP response carries would need the response, so the gate would have to make the call it is auditing.

## An absolute negative names its evidence

A sentence saying something did **not** happen is a claim about everything the code doesn't do: "no X is requested", "reads nothing else", "writes nothing to disk", "the only component that does".
Reading the code that runs can't confirm a claim like that.
Two such sentences went false in one branch, the one that gave the watcher its first disk write.
The watcher's own "It writes nothing to disk" was falsified by that write.
The migration helper's "the only component that does" was falsified by the same change, though it sat in another component's section.
No gate noticed either one.

So a disclosure may state an absolute negative only when it names what established it:

- **a measurement**: what was measured, against what, and when.
  The `compare` bullet's "106 KB for a seven-commit comparison, measured 2026-09-18" is the model;
- **or the test that enforces it.** A test can back a claim about what the code *asks for*.
  `test_never_queries_comments_or_body` backs "never requests the PR body".
  It cannot back a claim about what a response *carries*, which is the `compare` case above.

A reviewer can check this in one pass.
Look for each negative in the diff and for the evidence named beside it.
A negative with no evidence is either measured before merge or reworded into what the code positively does.

The sentences written before this rule were audited on 2026-12-13.
Each negative now names a test or a dated reading, or was reworded into what the code does.

`tests/test_privacy.py` backs most of the "no network access" and "writes nothing to disk" claims.
It runs each Python component with network access refused, and records every connection attempt, process start and file write.
It covers only the inputs it drives.
A new code path that writes or connects needs a case there before a disclosure can cite the test for it.
