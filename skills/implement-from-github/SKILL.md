---
name: implement-from-github
description: Implement the next unblocked GitHub ticket, or a named one, on its own branch and raise a pull request.
argument-hint: "[#27 | 1c-01 | title words | 1c] [feature|task|bugfix|hotfix|performance_improvement]"
disable-model-invocation: true
---

# Implement from GitHub

Build one ticket per run: one branch, one commit, one pull request. GitHub decides which ticket and whether it is blocked; the repo's `CLAUDE.md` decides how to test it. `scripts/ticket_ops.py` (beside this file, with `gh` and `tickets-to-github`) reads GitHub and git and prints JSON; it writes nothing.

The first argument names the ticket (`#27`, `1c-01`, a bare number, title words) or a milestone (`1c`). A second word that is a type filters milestone runs and defaults to `feature`. Pass them on as `pick [target] [--type <type>]`.

## 1. Pick

```
python "<skill dir>/scripts/ticket_ops.py" --root "<repo>" pick [target] [--type <type>]
```

On `STOPPED:`, report its message and fix and end there (gh install, login and scopes are the person's to run: `! gh auth login -s project`). Otherwise act on `result`:

| result | do |
|---|---|
| `ready` | Go to step 2 with `ticket` and `body` |
| `need_milestone` | Ask which of `milestones` |
| `ambiguous` | Ask which of `matches` (more than four: list them and ask the person to retype) |
| `not_found` | Say so and end |
| `not_todo` | Report the ticket's column and `pull_requests`, then end. Reviewing and marking done belong to the review skill |
| `type_mismatch` | Ask: use the ticket's own type, or stop |
| `none_left` | Report `todo_by_type` and end |
| `blocked`, `all_blocked` | Below |

**Blocked.** Never build around a blocker. List each unsatisfied blocker with its `reason`.
- A blocker with `needs_merge`: tell the person to merge its pull request, then end.
- A blocker with `startable: true`: ask whether to implement it first, or stop. On yes, run `pick <its ticket_id>` and carry on from step 2 with that ticket. The original ticket gets a fresh run once the blocker's pull request is merged.
- Otherwise end with the list.

Done when one ticket is chosen and every blocker is satisfied.

## 2. Start clean

```
python "<skill dir>/scripts/ticket_ops.py" --root "<repo>" git-state --branch "<ticket.branch>"
```

- `dirty_count` above 0, or `on_default` false: ask what to do (stash, commit, abort) and wait.
- `fetched` false, or `fast_forwardable` false: report and end.
- A `pull_requests` entry that is open or merged: report it and end.
- `branch_exists_local` or `branch_exists_remote`: ask whether to resume on it or stop.
- `behind` above 0: `git merge --ff-only origin/<default>`.

Then tag the branch to the ticket on GitHub, so it shows under the issue's Development section:

```
python "<skill dir>/scripts/ticket_ops.py" --root "<repo>" link-branch --issue <ticket.number> --branch <ticket.branch>
```

This creates the branch on GitHub from the default branch, linked to the issue, and switches to it locally. It is the one step that writes to GitHub before the approval in step 7, because tagging the ticket is its purpose.

A resumed branch: `git switch <ticket.branch>`, then `link-branch ... --check-only`. When `linked` is false, tell the person: GitHub can only link a branch it creates itself, so this one stays untagged until its pull request, whose `Closes #<ticket.number>` links the issue.

Done when the working tree is clean, current with `origin`, on the ticket branch, and `linked` is true (or the person has been told it is not).

## 3. Build

The spec is `body`: What to build, the Design links and the acceptance criteria. Read the Design links' docs first, in the repo's `docs/`, then `CONTEXT.md` terms and the ADRs they touch.

Work test-first (`/mattpocock-skills:tdd`) at seams you choose from the criteria. Run the typecheck and single test files as you go. Finish with every check in `CLAUDE.md` under "Before reporting any change as done", including its Docker and performance-test rules.

If a check stays red or Docker will not start: no commit, no push, no status change. Leave the changes on the branch and report exactly what failed and what was skipped. A later run resumes through step 2.

Done when every acceptance criterion is implemented or recorded as an open item, and every `CLAUDE.md` check is green.

## 4. Review

Run `/mattpocock-skills:code-review` over the changes since the default branch, giving it as the spec: `body`, the Design links' docs, `CONTEXT.md`, the ADRs in the area, and `docs/coding-style.md`. Fix real problems and re-run the affected checks. Keep the rest as open items.

Done when no real problem is outstanding and the checks are green again.

## 5. Record

In the ticket file `<ticket.key>`:
- `- [ ]` becomes `- [x]` only for a criterion with evidence (a passing test or a verified behaviour).
- Add or extend `## Review notes` with the open items (unticked criteria, review nits).
- Set `**Status:**` to `in-review`.

## 6. Commit

One commit. The subject is `<milestone>: <slug>` (for example `1c: 01-mutual-fund-folio-instruments-and-lump-sum-purchase`), the message starts on line 2 and says what the ticket delivers and what is left open.

## 7. Approve, raise, sync

Preview the board and issue update, which also shows anything it would overwrite:

```
python "<skill dir>/../tickets-to-github/scripts/tickets_to_github.py" --root "<repo>" --ticket <ticket_id>
```

Show the person one summary: branch, commit subject, the pull request title and body below, the push, and that preview. Wait for a yes. Then:

1. `git push -u origin <ticket.branch>`
2. `gh pr create --base <default> --head <ticket.branch> --title "<issue title>" --body-file <temp file>`
3. The same sync command with `--apply <token>`. A token mismatch means something changed: preview again and ask again.

The pull request is ready for review (not draft). Its title is the issue title, for example `1c-01: Mutual fund folio, Instruments and lump-sum purchase`. The body is these sections, then the marker:

```
## Summary
<what the ticket delivers>

## Acceptance criteria
<each criterion, ticked or not, as in the ticket file>

## Checks run
<each CLAUDE.md check and its result>

## Open items
<unticked criteria and unfixed review findings, or "None">

Closes #<ticket.number>
<!-- ticket: <ticket.key> -->
```

`Closes #n` makes the merge close the issue. The review skill finds the pull request through that link or the marker.

## 8. Finish

`git switch <default>`. Done when the tree is clean on the default branch. Report the pull request URL, the board column now In Review, and the open items. Marking the ticket `done` is the review skill's job after the merge.
