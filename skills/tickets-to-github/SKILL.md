---
name: tickets-to-github
description: Publish the local ticket files written by to-tickets, grouped by milestone, to GitHub issues and a Project board.
argument-hint: "[milestone ... | --ticket 1c-01] [--project <title or number>]"
disable-model-invocation: true
---

# Tickets to GitHub

`scripts/tickets_to_github.py` (beside this file; Python 3.10+, standard library, `gh`) does all reading and writing. The ticket files are the source of truth and the sync is one-way: files to GitHub. Make every GitHub change through the script, so that re-runs stay consistent.

Arguments: each milestone name becomes `--milestone <name>` (folder name or the part after `milestone-`; none means all). `--ticket <id>` (for example `1c-01`; repeatable; not with `--milestone`) syncs only that ticket and its milestone's parent issue. `--project` passes through; the default board is named after the repository.

## 1. Preview

```
python "<skill dir>/scripts/tickets_to_github.py" --root "<repo>" [--milestone 1c] [--project ...]
```

It checks that `gh` is installed, logged in, scoped for `repo` and `project`, and can write to the `origin` repository, then prints the plan and an apply token. It writes nothing.

On `STOPPED:`, report the message and its fix to the person and end there. `gh auth login` and `gh auth refresh` are interactive, so the person runs them (`! gh auth login -s project`). For ticket-file problems, offer the exact edits and make them only once the person agrees. `--offline` checks the files alone when `gh` is not ready.

## 2. Approval

Show the person the plan: the counts, and in full every overwrite, link removal, warning, deferred blocker, skipped file and broken link. Then ask for a yes. Overwrites discard edits made on GitHub to title, body, state, column and blocked-by links; an edit worth keeping goes into the ticket file first.

Done when the person has approved this plan.

## 3. Apply

Run the same command with `--apply <token>`. A token mismatch means files or GitHub changed: preview and ask again. GitHub rate limits can make a large first run take many minutes, so run it in the background; after any failure, preview again and the run resumes where it stopped.

Finish by running the preview once more. Done when it prints `Nothing to do`; report any remaining difference.

## How files map to GitHub

- `.scratch/<folder>/issues/NN-slug.md` with a `**Status:**` line is a ticket, titled `<folder minus "milestone-">-NN: <heading>`. Each folder gets one parent issue, with the tickets as its sub-issues; its title and intro come from the README the tickets link to.
- Status to column: `ready-for-agent` → Todo, `implemented…` → In Progress, `in-review` → In Review, `done` → Done and closed. Any other value stops the run. A parent is Todo or Done when all its tickets are, otherwise In Progress.
- Native blocked-by links come from `**Blocked by:**` alone; `**Blocks:**` is ignored.
- Labels `ready-for-agent` (Todo tickets), `milestone` (parents) and `type:<type>` are managed; comments and other labels are left alone.
- A ticket's optional `**Type:**` line (`task`, `feature`, `bugfix`, `hotfix` or `performance_improvement`) becomes the `type:` label; without it the type is `feature`. Any other value stops the run.
- A hidden `<!-- tickets-to-github: path -->` marker identifies each issue. A renamed file therefore creates a new issue; the old one is reported and kept.
