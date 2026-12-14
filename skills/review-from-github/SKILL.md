---
name: review-from-github
description: Review the pull request that implement-from-github raised, or mark its ticket done once you have merged it.
argument-hint: "[<PR number or URL> [full] | done <PR number>]"
disable-model-invocation: true
---

# Review from GitHub

Review one pull request along three separate axes (Standards, Spec, Tests), post the result on the PR, and leave the code unchanged. After you merge the PR yourself, `done` marks its ticket done. This skill never merges, approves or edits code. `scripts/review_ops.py` (beside this file, with `gh`, `tickets-to-github` and `implement-from-github`) does the GitHub and git mechanics and prints JSON.

All commands: `python "<skill dir>/scripts/review_ops.py" --root "<repo>" <command>`. On `STOPPED:`, report the message and its fix and end there (`! gh auth login -s project` is the person's to run).

## Review

### 1. Find

Run `find <PR>` (no PR: `find`, then ask which of `candidates`). Act on `result`:

| result | do |
|---|---|
| `reviewable` | Step 2 |
| `choose` | Ask which PR, then `find` it |
| `merged` | Say so and point to `done <PR>` |
| `closed_unmerged`, `wrong_base`, `not_in_review`, `not_found` | Say so and end |
| `no_ticket` | The PR lacks the ticket marker and `Closes #n`: ask which ticket, or end |

Keep `spec` (the issue body), `pr.body` (its Checks run and Open items) and `pr.head_sha`.

### 2. Worktree

`worktree-add --pr <N> --sha <head_sha>`. It returns the worktree `path`, the `diff` command, `changed_tests`, `backend_tests` and `web_tests`. Your own working copy stays untouched. Remove the worktree at the end of every run, including runs that stop early.

### 3. Run the checks

Work inside the worktree. Install what the tests need there (`uv sync` in `backend/`, `pnpm install` in `web/`), start Docker only if the selected tests need it, and follow `CLAUDE.md` for Docker.

- Default: the added or changed tests only (`backend_tests` through `uv run pytest`, `web_tests` through the web test runner), then `uv run mypy`, `uv run ruff check` and `uv run lint-imports`.
- When the request says `full` (or asks to run everything): the entire list under "Before reporting any change as done" in `CLAUDE.md`, with its rules for the performance tests, Docker and clean-up.

A failing check is a finding. Done when every selected check has a result, or a stated reason it could not run.

### 4. Review in parallel

Start three sub-agents at once, each told the `diff` command (run in the worktree), the changed file list and what to return: findings as `axis | real or note | path:line (when exact) | text`.

- **Standards**: the documented standards (`CLAUDE.md`, `docs/coding-style.md`, `CONTEXT.md` terms, the ADRs in the area, `.github/copilot-instructions.md`) plus [references/smells.md](references/smells.md) pasted in full. A breach of a documented standard can be `real`; a smell is always a `note`.
- **Spec**: `spec`, and `pr.body`'s Open items as already known. Return one row per acceptance criterion (ticked with evidence in the diff, ticked without evidence, unticked and listed under open items, unticked and unlisted), plus missing, wrong and unrequested behaviour with the spec line quoted. A missing or wrong requirement, or a ticked criterion without evidence, is `real`.
- **Tests**: whether the added tests exercise the criteria; whether the property tests, cross-Workspace case and Audit Record checks that `CLAUDE.md` requires are present; and the check results from step 3. A failing check is `real`.

Keep the three reports separate. Done when each axis has reported.

### 5. Show and approve

Show the person: the commit reviewed (`head_sha`), one verdict line (any `real` finding means "needs changes"), the three sections, what was not checked (for example the performance tests), and the known open items apart. Then write the review file and preview what would be posted:

```
{ "commit": "<head_sha>", "body": "<markdown>", "label": "add|remove|none",
  "comments": [ { "path": "...", "line": 12, "body": "..." } ] }
```

`post --pr <N> --file <file>` prints the plan: inline comments, findings moved to the body because their line is not in the diff, duplicates skipped, and the label change. Use `add` when any finding is `real`, otherwise `remove`. Ask for one yes.

The body has the sections `## Standards`, `## Spec` (the criteria table) and `## Tests`, then `## Not checked` and `## Already known`, opening with `Reviewed <sha7>: <verdict>`. Inline comments go on findings with an exact line.

### 6. Post and clean up

`post --pr <N> --file <file> --apply` posts one comment review (the only kind GitHub allows on your own PR) and changes the `needs-changes` label. Then `worktree-remove --path <path>` and stop any Docker containers this run started. Report the review's result and the label state.

## Done

`done <PR>` runs after you have merged the pull request.

1. `find <PR>`. Only `merged` continues; say why otherwise and end.
2. `git-state` from `implement-from-github` (`ticket_ops.py git-state --branch <pr.head>`): `main` must be current and clean. Then `git switch <default>` and `git merge --ff-only origin/<default>` as needed.
3. `mark-done --key <ticket.key>`. If `previous` is not `in-review`, tell the person before going on.
4. Commit only that file: subject `<milestone>: <slug>`, message from line 2, for example `Marks the ticket done after the merge of pull request 27.`
5. Preview `tickets_to_github.py --ticket <ticket_id>` (in `../tickets-to-github/scripts/`), show it with the commit, and ask once. On yes, run it with `--apply <token>` and ask before `git push`. Branches stay as they are: GitHub removes the merged one.

Done when the preview prints `Nothing to do`, and the commit is on local `main`.
