---
reaches: users
gate: merge
reviewers: solo
merge: agent
human-review: breaking, feature, interface, security, performance, architecture, scope, gate-weakening, dependencies, scripts/**, hooks/**, commands/**, .claude-plugin/**, README.md, PRIVACY.md, docs/DESIGN.md, docs/ROADMAP.md, LICENSE, Makefile, .githooks/**, .mdreflow.yaml, skills/**, SKILL.md, agents/**, bin/**, monitors/**, output-styles/**, workflows/**, themes/**, .mcp.json, .lsp.json
---

# Merge posture

Read by `session-orchestrator`'s smart review mode, which routes each pull request (PR) either to an agent merge or to the maintainer.
The schema and the routing command are the `session-review-mode` skill's `references/posture.md`.

**`reaches: users`.** The marketplace entry in `.claude-plugin/marketplace.json` names this repository with no `ref` or `sha`, so a fresh install takes the default branch as it stands.
Claude Code's plugin docs ("Versions and updates") say a manifest that pins `version` keeps an installed user on their cached copy until the string changes, so existing users move only at a release bump.
New users get `main` the moment a PR merges, labelled with the last released version.

**`gate: merge`.** That fresh-install path makes the merge, not the release, the last point before code runs as a hook in somebody's session.
The release process (`docs/development/release-process.md`) does re-read every merged PR against the PR template before tagging, but by then a fresh install has already been running that code.

**`reviewers: solo`.** One maintainer, and every agent session authenticates as that same account.
`main` has neither classic branch protection nor a ruleset requiring an approving review, and there is no CODEOWNERS file.

**`merge: agent`.** The orchestrator may merge a PR that the list above does not catch, once an independent reviewer has cleared it at the head being merged.
That leaves backlog rows, plans, contributor docs and tests that only add coverage.

## What still goes to the maintainer

The `session-review-mode` skill's routing script always sends `.claude/**` (this file included), any `CLAUDE.md` or `AGENTS.md`, and `.github/workflows/**` to the maintainer, so they are not repeated here.
Its hook floor reads `.claude/settings.json`, and this plugin registers its hooks in `hooks/hooks.json` instead, so the list has to name them.

- **Everything that runs in a user's session.** `scripts/**` is the watcher, the hook dispatcher and its handlers, the friction report and the migration helper; `hooks/**` registers them; `commands/**` holds the slash commands users invoke.
  This plugin is a guard, so nearly any change here moves a verdict a user relies on, and the `security` class alone would leave that call to the agent's judgement.
- **What ships and how it is labelled.** `.claude-plugin/**` holds the manifest and the marketplace entry.
  Claude Code also loads plugin components found at the repository root with no manifest entry, so a PR adding `skills/**`, a root `SKILL.md`, `agents/**`, `bin/**` (put on the user's PATH), `monitors/**`, `output-styles/**`, `workflows/**`, `themes/**`, `.mcp.json` or `.lsp.json` ships new behaviour to every fresh install; none exists today.
- **The security promises.** `PRIVACY.md` names every read the plugin takes, and `README.md` and `docs/DESIGN.md` state what it will never do.
  `docs/ROADMAP.md` states what it is for.
- **What green means.** `Makefile`, `.githooks/**` and `.mdreflow.yaml` decide which gates run and what the backlog lint and the Markdown reflow accept.
- **Classes.** `breaking` and `feature` read off the title and `dependencies` off the paths (`tools/go.mod` pins the Markdown reflow tool).
  The rest are judged on the diff, so a test deleted or loosened reaches the maintainer through `gate-weakening` even though `tests/**` is not listed.

Deliberately not listed: `docs/queue/`, `docs/plan/`, `docs/development/`, `docs/releases/` and `tests/`.
Nearly every PR closes a backlog row, so listing the queue would route everything to the maintainer, and none of these reach a user's session.
