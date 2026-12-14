# Agent reference: testing practice

The suites, and how to run them, are listed in `CLAUDE.md`.
This page covers a practice none of the suites can enforce: proving that a new test can fail, without committing the broken code you proved it with.

## Prove a new test can fail

A test that passes on the first run has shown nothing yet.
It may pass because the code is right, or because it never reaches the code.
So for each test you add, break the product code it covers in place, run the suite, and expect red.
Then restore the code and expect green.
This is called inversion testing here, and a run over several mutations in a row is a mutation sweep.

## Restore from a backup, and check by comparison

A mutation sweep rewrites a tracked file in place.
Between its first mutation and its last restore, the working tree holds code that is broken on purpose, and git reports that tree as ordinary work in progress.
`git status` says `M scripts/pr-sentinel-watch.sh` for both.
`git diff --stat` does not separate them either when the mutated line is one you have not committed yet: blanking a string inside a line that is already an insertion leaves the insertion count unchanged.

1. Before the first mutation, copy every file the sweep will touch to a directory outside the repo, such as your session's scratch directory.
2. After each mutation, restore by copying the backup back over the file, not by undoing the edit by hand.
3. Before any commit, compare each file byte for byte with its backup: `cmp scripts/pr-sentinel-watch.sh <scratch>/pr-sentinel-watch.sh`.
   Where the work you mean to keep is already committed, read the full `git diff` against that commit instead.

Do step 3 whenever the sweep ends early, and not only after a crash.
Both recorded cases came from the same branch on 2026-09-19, the one adding the watcher's base-comparison report:

- A sweep killed by an overnight restart left mutation 3 of 8 in place, with one reason string blanked.
  `git diff --stat` read `206 insertions, 3 deletions`, the same as the honest diff, so an instruction to commit the surviving work would have committed the mutant.
- A sweep stopped on purpose four minutes in, to free the machine, left both conditions of `base_comparison_note` replaced by `false`.
  `git status` showed one modified file and nothing else.

The comparison is the author's check, and a reviewer cannot do it for you.
Shown `BASE_UNRESOLVED=""` without knowing what that line should hold, a reader has no expectation for it to violate.

A harness could write a marker file that the pre-commit hook refuses to commit beside.
That would work, and it is not built: this page is the first rung, and the hook is the next one if the page turns out not to hold.
