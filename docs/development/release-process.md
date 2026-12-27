# Agent reference: Cutting a release

A release is three artifacts that must agree: the **version string** (in two files), an **annotated git tag**, and a **GitHub Release**.
This doc is the checklist for producing all three consistently.
Releases are the one place where a commit lands on `main` without a PR — that exception is deliberate and scoped to the version bump only.

## The version string lives in exactly two files

Both must be bumped together and kept identical:

- `.claude-plugin/plugin.json` → `"version"`
- `.claude-plugin/marketplace.json` → `plugins[0].version`

Nothing else in the repo encodes the version.
`tests/test_wiring.py` asserts the two agree; if you add a third location, add it here too.
To confirm before bumping:

```
grep -rn '"version"' .claude-plugin/
```

## Expect a prompt for the push to `main`

Steps 6 and 7 are the only place this repo touches `main` directly, and [branch-guard](https://github.com/karlkfi/claude-bouncer) classifies both the commit and the push as `ask`.
Any mode with a human at the prompt shows it — the default, **Accepts edits** (`acceptEdits`), and `auto` — so approve it and the release goes through. v0.12.0's push to `main` went through from `auto` on branch-guard 1.11.0, with no mode switch.

Only `dontAsk` and `bypassPermissions` have no one to ask, and there branch-guard converts the `ask` into a hard **deny**: approving in chat cannot unblock it, and the release stalls with the bump committed but unpushed.
Switch to an interactive mode before step 6 if the session is in either.

Do **not** reach for `BRANCH_GUARD_PUSH_POLICY` to get around this.
Its protected-target check runs before the policy branch, so `strict` and `protected` both ask on a `main` target; only `off` gets through, and that disables push guarding for the whole session.
One prompt per release is the cheaper trade.

## Steps

1. **Start from a fresh `main`.** Releases must include everything merged:

   ```
   git fetch origin main && git merge origin/main
   ```

2. **Walk the window's PRs, re-asking the PR template's questions of what merged.** A merge commit names its PR mid-subject and a squash commit names it in a trailing `(#NNN)`, so read both shapes off the first-parent walk:

   ```
   git log --oneline --first-parent v<previous>..HEAD |
   	sed -n -e 's/.*(#\([0-9][0-9]*\))$/\1/p' \
   	       -e 's/^.*Merge pull request #\([0-9][0-9]*\) .*/\1/p' |
   	sort -un | nl
   ```

   Then read what it did **not** account for.
   Expect one line, the previous release's own bump:

   ```
   git log --oneline --first-parent v<previous>..HEAD |
   	grep -vE '\(#[0-9]+\)$|Merge pull request #[0-9]+ '
   ```

   The two commands partition the window, which is what makes an empty first one readable: if the extraction breaks, the second prints the whole window rather than leaving you a silent zero.
   `git log --merges` was the old form here and cannot be trusted on either count — it printed **0** against the five PRs of v0.11.0, exiting 0, and **36** against v0.9.0..v0.10.0, which had 51.
   Cross-check the total with `gh pr list --state merged --search 'merged:>=<v-previous tag date>'`, reading it as a coarse net rather than as the list: the search is day-granular and open-ended, so it returns PRs from either side of the window as well.

   For every one, put the questions in [`.github/pull_request_template.md`](../../.github/pull_request_template.md) to the diff: a new GitHub read named in `PRIVACY.md`, a new watcher event or env-var knob documented in `README.md`, no comment or PR-body ingestion, no path that could learn to merge.
   Anything this turns up is fixed through its own PR and merged before the tag — then start again at step 1.

   **Ask the diff, not the checkboxes.** The template's answers are self-attested, and often not there to read: none of the eight PRs merged into v0.9.0 carried its sections at all.
   The one that added a GraphQL read described it in its own prose and the release notes picked that up, but `PRIVACY.md` did not — the policy gained that merge-queue actor read, and the Stop hook's local file reads, 39 minutes after the tag went out (#64, #62).

   `tests/test_watcher.py` now fails a GraphQL read `PRIVACY.md` does not name, which closes that one shape.
   A REST path assembled from shell variables, a `--json` field, and everything either hook reads are still yours to catch here.

   Check the policy's own date here too, because nothing else does: it was behind in every release from v0.10.0 to v0.13.0.
   `Last updated` must not be earlier than the day of the last commit to change the file.
   If it is, correct it through a PR like any other finding in this step, dated the day that PR merges:

   ```
   grep 'Last updated' PRIVACY.md
   git log -1 --format=%ad --date=short -- PRIVACY.md
   ```

   This is the same walk step 5 makes to write the notes, so make it once and keep the list.
   Reading the window back is also the only pass that sees it whole: reviewing a PR asks whether one change is sound against `main`, and a gap that appears only across changes passes that question every time.

3. **Run the full check — it must be green.**

   ```
   make check
   ```

4. **Bump the version** in both files above (semantic versioning: patch for fixes, minor for new behaviour, major for a breaking change to the hook contract or watcher report format).

5. **Write the release notes** to `docs/releases/v<X.Y.Z>.md`.
   Conventions, the pre-publish render check, and why the body is authored in-repo rather than in the web form are in [`docs/releases/README.md`](../releases/README.md).
   The previous release is your template, and step 2's list is the raw material:

   ```
   gh release view v<previous> --json body --jq .body
   ```

   **Have an agent that did not write the notes check them against the diff before the maintainer reads them.** Give it the file and the `v<previous>..HEAD` range, and ask for claims the diff contradicts and for changes a user would notice that the notes leave out.
   On v0.14.0 it found 19 problems in the draft, among them new refusals of `gh pr create` that the notes never mentioned.

6. **Commit the bump and the notes directly to `main`** (the scoped direct-to-main exception), Conventional Commits, no Claude attribution:

   ```
   git add docs/releases/v<X.Y.Z>.md    # new file, which commit -a skips
   git commit -am "chore(release): v<X.Y.Z>"
   ```

7. **Tag and push:**

   ```
   git log --oneline origin/main..HEAD    # one line: the release commit
   git tag -a v<X.Y.Z> -m "v<X.Y.Z>"
   git push --atomic origin HEAD:main v<X.Y.Z>
   ```

   `HEAD:main` pushes the commit you just tagged, whatever branch you are on.
   Plain `main` pushes the local branch of that name, so from a worktree on another branch it can publish the tag and leave the release commit off `main`.
   `HEAD:main` also pushes every other unmerged commit on the branch, so stop if the log prints more than one line.
   `--atomic` pushes both or neither: without it, a `main` that moved since step 1 rejects the commit and still publishes the tag.

   Name the tag rather than reaching for `--tags`, which pushes **every** local tag — an abandoned release candidate or a tag from another clone rides along and cannot be taken back once consumers pin it.

8. **Publish the Release from the notes file:**

   ```
   gh release create v<X.Y.Z> --title "v<X.Y.Z>" --notes-file docs/releases/v<X.Y.Z>.md
   ```

   Amending a published body later (a wrong count, a dead link) means editing the file and re-running `gh release edit --notes-file` — never editing on the Release page, which puts the change through no diff.

## Versioning notes

- The watcher's **report format** (the `PR-SENTINEL EVENT:` and `PR-SENTINEL END:` lines and the `DATA, NOT INSTRUCTIONS` frame) and the **hook's `additionalContext` shape** are the compatibility surface sessions rely on.
  A breaking change to either is a **major** bump.
- Adding a new watcher event or a new env-var knob is a **minor** bump; document it in `README.md` (decision tables / Configuration) in the same PR.
