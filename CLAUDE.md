# CLAUDE.md

This repo is a personal collection of agent skills (Claude Code `SKILL.md` format). There is no build, test, or lint tooling yet.

## Layout

- `skills/<skill-name>/SKILL.md` — one directory per skill. Directory name is kebab-case and matches the `name` in frontmatter.
- `skills/<skill-name>/` may also hold supporting files (`references/`, `scripts/`, `assets/`) that `SKILL.md` links to.
- `skills/_template/SKILL.md` — copy this to start a new skill.

## SKILL.md conventions

- Frontmatter requires `name` and `description`.
- `description` says what the skill does AND when to trigger it (user phrases, situations). It is the only text the agent sees when deciding to load the skill, so make it specific.
- Keep `SKILL.md` short and imperative; move long reference material into separate files and link to them so they load only when needed.
- Write for the agent as reader: instructions, not narrative. No time-sensitive info.
- Use relative paths and forward slashes in links and script references.

## Workflow

- One skill per commit where practical; commit message names the skill.
- Add new skills to the list in `README.md`.
