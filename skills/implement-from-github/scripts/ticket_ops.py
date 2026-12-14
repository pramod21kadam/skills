#!/usr/bin/env python3
"""Ticket selection and git checks for implement-from-github.

Reads GitHub and git, prints JSON, and writes no tickets, issues or commits.
The GitHub helpers come from the tickets-to-github skill beside this one.

  ticket_ops.py pick [TARGET] [--type TYPE]
  ticket_ops.py git-state --branch NAME
  ticket_ops.py link-branch --issue N --branch NAME [--check-only]

`link-branch` is the one command that writes: it creates the branch on GitHub.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tickets-to-github" / "scripts"))
import tickets_to_github as t  # noqa: E402  (always called as t.x so tests can replace t.gh)

TICKET_KEY = re.compile(r"^\.scratch/(?P<folder>[^/]+)/issues/(?P<slug>[^/]+)\.md$")
TITLE = re.compile(r"^(?P<milestone>\w+)-(?P<number>\d+): (?P<title>.+)$")
TICKET_ID = re.compile(r"^(?P<milestone>[A-Za-z0-9]+)-(?P<number>\d+)$")
PULL_REQUESTS = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) {"
    " issue(number: $number) { closedByPullRequestsReferences(first: 10, includeClosedPrs: true) {"
    " nodes { number url state merged baseRefName headRefName } } } } }"
)


@dataclass
class Item:
    issue: dict
    key: str
    folder: str
    milestone: str
    slug: str
    number: int
    ticket_id: str
    title: str
    type: str
    column: str

    def branch(self) -> str:
        return f"{self.type}/{self.milestone}_{self.slug}"

    def summary(self) -> dict:
        return {
            "number": self.issue["number"],
            "url": self.issue["html_url"],
            "ticket_id": self.ticket_id,
            "title": self.title,
            "key": self.key,
            "slug": self.slug,
            "milestone": self.milestone,
            "type": self.type,
            "column": self.column,
            "branch": self.branch(),
        }


class Context:
    def __init__(self, repo: str, default_branch: str, project: str | None) -> None:
        self.repo, self.default_branch = repo, default_branch
        owner, name = repo.split("/")
        self.owner, self.name = owner, name
        issues = t.existing_issues(repo)
        board = t.Board(owner, name, project or name)
        if not board.id:
            raise t.Stop(f"There is no board '{board.title}'. Run /tickets-to-github first.")
        self.warnings: list[str] = []
        self.items: list[Item] = []
        for key, issue in issues.items():
            item = self.make_item(board, key, issue)
            if item:
                self.items.append(item)
        self.by_id = {i.issue["id"]: i for i in self.items}
        self.by_number = {i.issue["number"]: i for i in self.items}
        self._blockers: dict[int, list[dict]] = {}
        self._prs: dict[int, list[dict]] = {}

    def make_item(self, board: t.Board, key: str, issue: dict) -> Item | None:
        located, titled = TICKET_KEY.match(key), TITLE.match(issue["title"])
        if not located or not titled:
            return None
        raw = board.column_of(issue["node_id"])
        if raw:
            column = next((c for c in t.COLUMNS if c.lower() == raw.lower()), raw)
        else:
            column = t.DONE if issue["state"] == "closed" else t.TODO
        kinds = [x["name"].removeprefix("type:") for x in issue["labels"] if x["name"].startswith("type:")]
        kind = kinds[0] if kinds else t.DEFAULT_TYPE
        if kind not in t.TYPES:
            self.warnings.append(f"#{issue['number']} has unknown type label 'type:{kind}'; treated as {t.DEFAULT_TYPE}")
            kind = t.DEFAULT_TYPE
        milestone = titled.group("milestone")
        return Item(
            issue, key, located.group("folder"), milestone, located.group("slug"),
            int(titled.group("number")), f"{milestone}-{titled.group('number')}",
            titled.group("title"), kind, column,
        )

    # -- pull requests and blockers

    def pull_requests(self, item: Item) -> list[dict]:
        number = item.issue["number"]
        if number not in self._prs:
            data = t.graphql(PULL_REQUESTS, owner=self.owner, name=self.name, number=number)
            nodes = data["repository"]["issue"]["closedByPullRequestsReferences"]["nodes"]
            self._prs[number] = nodes
        return self._prs[number]

    def merged(self, item: Item) -> dict | None:
        return next(
            (p for p in self.pull_requests(item) if p["merged"] and p["baseRefName"] == self.default_branch),
            None,
        )

    def blockers(self, item: Item) -> list[dict]:
        number = item.issue["number"]
        if number not in self._blockers:
            path = f"repos/{self.repo}/issues/{number}/dependencies/blocked_by?per_page=100"
            self._blockers[number] = [self.judge(row) for row in t.api_list(path)]
        return self._blockers[number]

    def judge(self, row: dict) -> dict:
        item = self.by_id.get(row["id"])
        report = {"number": row["number"], "title": row.get("title"), "column": None}
        if item is None:
            ok = row["state"] == "closed"
            return report | {"satisfied": ok, "reason": "closed" if ok else "open issue outside the ticket set"}
        report |= {"ticket_id": item.ticket_id, "title": item.title, "column": item.column}
        if item.column == t.DONE:
            return report | {"satisfied": True, "reason": "done"}
        if item.column == t.IN_PROGRESS:
            return report | {"satisfied": True, "reason": "implemented"}
        if item.column == t.IN_REVIEW:
            merged = self.merged(item)
            if merged:
                return report | {"satisfied": True, "reason": f"in review, PR #{merged['number']} merged"}
            open_prs = [p["url"] for p in self.pull_requests(item) if p["state"] == "OPEN"]
            reason = f"in review, PR not merged: {', '.join(open_prs)}" if open_prs else "in review, no pull request found"
            return report | {"satisfied": False, "reason": reason, "needs_merge": True}
        return report | {"satisfied": False, "reason": "not started"}

    def unsatisfied(self, item: Item) -> list[dict]:
        found = [b for b in self.blockers(item) if not b["satisfied"]]
        for b in found:
            blocker = self.by_number.get(b["number"])
            if blocker and b["column"] == t.TODO:
                b["startable"] = not self.unsatisfied(blocker)
        return found


# ---------------------------------------------------------------- resolving the target


def find(ctx: Context, target: str) -> tuple[str, list[Item] | str]:
    """Return ('milestone', short name) or ('tickets', matches)."""
    text = target.strip()
    number = re.fullmatch(r"#(\d+)", text)
    if number:
        return "tickets", [i for i in ctx.items if i.issue["number"] == int(number.group(1))]
    ident = TICKET_ID.match(text)
    if ident:
        wanted = (ident.group("milestone").lower(), int(ident.group("number")))
        found = [i for i in ctx.items if (i.milestone.lower(), i.number) == wanted]
        if found:
            return "tickets", found
    milestones = {i.milestone for i in ctx.items}
    for name in milestones:
        if text.lower() in (name.lower(), f"milestone-{name}".lower()):
            return "milestone", name
    if text.isdigit():
        return "tickets", [i for i in ctx.items if i.number == int(text)]
    words = text.lower().split()
    return "tickets", [i for i in ctx.items if all(w in f"{i.title} {i.slug}".lower() for w in words)]


def pick(args: argparse.Namespace) -> dict:
    root = Path(args.root)
    repo = t.origin_repo(root)
    info = t.preflight(repo)
    ctx = Context(repo, info["default_branch"], args.project)
    base = {"repo": repo, "warnings": ctx.warnings}
    if args.type and args.type not in t.TYPES:
        raise t.Stop(f"Unknown type '{args.type}'. Use one of: {', '.join(t.TYPES)}")

    if not args.target:
        return base | {"result": "need_milestone", "milestones": sorted({i.milestone for i in ctx.items})}
    kind, found = find(ctx, args.target)
    if kind == "milestone":
        return milestone_pick(ctx, str(found), args.type or t.DEFAULT_TYPE, base)
    matches = sorted(found, key=lambda i: (i.milestone, i.number))  # type: ignore[arg-type]
    if not matches:
        return base | {"result": "not_found", "target": args.target}
    if len(matches) > 1:
        return base | {"result": "ambiguous", "matches": [m.summary() for m in matches]}
    return ticket_pick(ctx, matches[0], args.type, base)


def ticket_pick(ctx: Context, item: Item, wanted_type: str | None, base: dict) -> dict:
    out = base | {"ticket": item.summary()}
    if wanted_type and wanted_type != item.type:
        return out | {"result": "type_mismatch", "asked_type": wanted_type}
    if item.column != t.TODO:
        prs = ctx.pull_requests(item) if item.column == t.IN_REVIEW else []
        return out | {"result": "not_todo", "pull_requests": prs}
    unsatisfied = ctx.unsatisfied(item)
    if unsatisfied:
        return out | {"result": "blocked", "blockers": unsatisfied}
    return out | {"result": "ready", "blockers": ctx.blockers(item), "body": item.issue.get("body") or ""}


def milestone_pick(ctx: Context, milestone: str, kind: str, base: dict) -> dict:
    todo = sorted((i for i in ctx.items if i.milestone == milestone and i.column == t.TODO), key=lambda i: i.number)
    candidates = [i for i in todo if i.type == kind]
    out = base | {"milestone": milestone, "type": kind}
    blocked = []
    for item in candidates:
        unsatisfied = ctx.unsatisfied(item)
        if not unsatisfied:
            return out | {
                "result": "ready",
                "ticket": item.summary(),
                "blockers": ctx.blockers(item),
                "body": item.issue.get("body") or "",
            }
        blocked.append({"ticket": item.summary(), "blockers": unsatisfied})
    if blocked:
        return out | {"result": "all_blocked", "blocked": blocked}
    others: dict[str, int] = {}
    for item in todo:
        others[item.type] = others.get(item.type, 0) + 1
    return out | {"result": "none_left", "todo_by_type": others}


# ---------------------------------------------------------------- git


def run_git(root: Path, *args: str) -> tuple[int, str]:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8")
    return done.returncode, (done.stdout or done.stderr).strip()


def git_state(root: Path, branch: str, default: str, repo: str | None = None) -> dict:
    code, current = run_git(root, "branch", "--show-current")
    _, status = run_git(root, "status", "--porcelain")
    dirty = [line for line in status.splitlines() if line.strip()]
    fetch_code, fetch_out = run_git(root, "fetch", "origin")
    out: dict = {
        "current": current,
        "default": default,
        "on_default": current == default,
        "dirty_count": len(dirty),
        "dirty": dirty[:30],
        "fetched": fetch_code == 0,
    }
    if fetch_code:
        out["fetch_error"] = fetch_out
    counts = run_git(root, "rev-list", "--left-right", "--count", f"{default}...origin/{default}")
    if counts[0] == 0:
        ahead, behind = (int(n) for n in counts[1].split())
        out |= {"ahead": ahead, "behind": behind, "fast_forwardable": ahead == 0}
    else:
        out |= {"fast_forwardable": False, "compare_error": counts[1]}
    out["branch_exists_local"] = run_git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")[0] == 0
    out["branch_exists_remote"] = run_git(root, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}")[0] == 0
    if repo:
        owner = repo.split("/")[0]
        rows = t.api_list(f"repos/{repo}/pulls?state=all&head={owner}:{branch}&per_page=20")
        out["pull_requests"] = [
            {"number": r["number"], "url": r["html_url"], "state": r["state"], "merged": bool(r.get("merged_at"))}
            for r in rows
        ]
    return out


def state(args: argparse.Namespace) -> dict:
    root = Path(args.root)
    repo = t.origin_repo(root)
    info = t.preflight(repo)
    return git_state(root, args.branch, info["default_branch"], repo)


def linked_branches(repo: str, issue: int) -> list[str]:
    listing = t.gh("issue", "develop", "--list", str(issue), "--repo", repo)
    return [line.split("\t")[0].strip() for line in listing.splitlines() if line.strip()]


def link_branch(root: Path, repo: str, default: str, issue: int, branch: str, check_only: bool = False) -> dict:
    """Create `branch` on GitHub from the default branch, linked to the issue (its Development section), and switch to it.

    GitHub can only link a branch it creates, so a branch that already exists unlinked cannot be linked afterwards.
    """
    out = {"issue": issue, "branch": branch, "created": False}
    linked = branch in linked_branches(repo, issue)
    if check_only:
        return out | {"linked": linked}
    if not linked:
        try:
            t.gh("issue", "develop", str(issue), "--repo", repo, "--name", branch, "--base", default)
        except t.Stop as stop:
            raise t.Stop(f"Could not link branch {branch} to issue #{issue}. If the branch already exists on GitHub "
                         f"without a link, GitHub cannot link it afterwards.\n{stop}") from None
        if branch not in linked_branches(repo, issue):
            raise t.Stop(f"GitHub did not list {branch} under issue #{issue}.")
        out["created"] = True
    if run_git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")[0] == 0:
        code, message = run_git(root, "switch", branch)
    else:
        code, message = run_git(root, "fetch", "origin", branch)
        if code == 0:
            code, message = run_git(root, "switch", "-c", branch, "--track", f"origin/{branch}")
    if code:
        raise t.Stop(f"Branch {branch} is linked on GitHub but git could not switch to it: {message}")
    return out | {"linked": True, "current": run_git(root, "branch", "--show-current")[1]}


def link(args: argparse.Namespace) -> dict:
    root = Path(args.root)
    repo = t.origin_repo(root)
    info = t.preflight(repo)
    return link_branch(root, repo, info["default_branch"], args.issue, args.branch, args.check_only)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".", help="repository folder")
    parser.add_argument("--project", help="board title or number; default the repository name")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("pick", help="choose the ticket to build")
    one.add_argument("target", nargs="?", help="#27, 1c-01, 01, title words or a milestone such as 1c")
    one.add_argument("--type", help=f"one of: {', '.join(t.TYPES)}")
    two = sub.add_parser("git-state", help="check the working copy before branching")
    two.add_argument("--branch", required=True)
    three = sub.add_parser("link-branch", help="create the ticket's branch on GitHub, linked to its issue, and switch to it")
    three.add_argument("--issue", type=int, required=True)
    three.add_argument("--branch", required=True)
    three.add_argument("--check-only", action="store_true", help="only report whether the branch is linked")
    options = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    handlers = {"pick": pick, "git-state": state, "link-branch": link}
    try:
        result = handlers[options.command](options)
    except t.Stop as stop:
        print(f"STOPPED: {stop}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
