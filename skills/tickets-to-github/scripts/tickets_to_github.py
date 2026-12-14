#!/usr/bin/env python3
"""Publish local `to-tickets` files to GitHub issues and a Project board.

The files are the source of truth. Without --apply nothing is written to GitHub.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote

TODO, IN_PROGRESS, IN_REVIEW, DONE = "Todo", "In Progress", "In Review", "Done"
COLUMNS = (TODO, IN_PROGRESS, IN_REVIEW, DONE)
READY_LABEL, MILESTONE_LABEL = "ready-for-agent", "milestone"
TYPES = ("task", "feature", "bugfix", "hotfix", "performance_improvement")
DEFAULT_TYPE = "feature"
TYPE_COLOURS = ("c5def5", "1d76db", "d93f0b", "b60205", "fbca04")
LABEL_COLOURS = {READY_LABEL: "0e8a16", MILESTONE_LABEL: "5319e7"} | {
    f"type:{name}": colour for name, colour in zip(TYPES, TYPE_COLOURS)
}
MANAGED_LABELS = set(LABEL_COLOURS)
MARKER_RE = re.compile(r"<!-- tickets-to-github: (.+?) -->")
BODY_LIMIT = 65536
WRITE_PAUSE_SECONDS = 1.0

MARKDOWN_RE = re.compile(
    r"(?P<fence>^[ \t]*(?P<tick>```|~~~).*?(?:^[ \t]*(?P=tick)|\Z))"
    r"|(?P<code>`[^`\n]*`)"
    r"|(?P<link>(?P<bang>!?)\[(?P<text>(?:[^\[\]]|\[[^\]]*\])*)\]\((?P<target>[^)\s]+)\))"
    r"|(?P<mention>(?<![\w`/.])@[A-Za-z0-9][\w-]*(?:/[\w.-]+)?)",
    re.MULTILINE | re.DOTALL,
)
LINK_RE = re.compile(r"\[(?:[^\[\]]|\[[^\]]*\])*\]\(([^)\s]+)\)")


class Stop(Exception):
    """A problem the person must fix. Nothing further is done."""


@dataclass
class Ticket:
    key: str
    folder: str
    number: int
    number_text: str
    title: str
    column: str
    content: str
    blocked_by_text: str
    blockers: list[str] = field(default_factory=list)
    type: str = DEFAULT_TYPE


@dataclass
class Milestone:
    key: str
    folder: str
    title: str
    readme: str | None
    intro: str
    column: str
    tickets: list[Ticket]


def short_name(folder: str) -> str:
    return folder.removeprefix("milestone-")


def issue_title(ticket: Ticket) -> str:
    return f"{short_name(ticket.folder)}-{ticket.number_text}: {ticket.title}"


# ---------------------------------------------------------------- reading files


def column_for(status: str) -> str | None:
    value = status.strip().lower()
    if value == "ready-for-agent":
        return TODO
    if value.startswith("implemented"):
        return IN_PROGRESS
    if value == "in-review":
        return IN_REVIEW
    if value == "done":
        return DONE
    return None


def read_ticket(root: Path, path: Path, problems: list[str]) -> Ticket | None:
    key = path.relative_to(root).as_posix()
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    status = re.search(r"^\*\*Status:?\*\*:?[ \t]*(.*)$", text, re.MULTILINE)
    if not status:
        if re.search(r"^\*\*What to build", text, re.MULTILINE):
            problems.append(f"{key}: looks like a ticket but has no **Status:** line")
        return None
    heading = re.search(r"^#[ \t]+(\d+)[ \t]*[:.\u2013\u2014-][ \t]*(.+?)[ \t]*$", text, re.MULTILINE)
    if not heading:
        problems.append(f"{key}: no '# NN: Title' heading")
        return None
    column = column_for(status.group(1))
    if column is None:
        problems.append(f"{key}: unknown status '{status.group(1).strip()}'")
        return None
    kind = re.search(r"^\*\*Type:?\*\*:?[ \t]*(.*)$", text, re.MULTILINE)
    ticket_type = kind.group(1).strip().lower() if kind else DEFAULT_TYPE
    if ticket_type not in TYPES:
        problems.append(f"{key}: unknown type '{ticket_type}'; use one of {', '.join(TYPES)}")
    blocked = re.search(
        r"^\*\*Blocked by:?\*\*:?(.*(?:\n(?![ \t]*$|\*\*|#).*)*)", text, re.MULTILINE
    )
    if not blocked or not blocked.group(1).strip():
        problems.append(f"{key}: missing or empty **Blocked by:**")
    content = (text[: heading.start()] + text[heading.end() :]).strip()
    return Ticket(
        key=key,
        folder=path.parent.parent.name,
        number=int(heading.group(1)),
        number_text=heading.group(1),
        title=heading.group(2),
        column=column,
        content=content,
        blocked_by_text=blocked.group(1).strip() if blocked else "",
        type=ticket_type,
    )


def resolve_blockers(ticket: Ticket, tickets: dict[str, Ticket], problems: list[str]) -> None:
    found: list[str] = []
    rest = ticket.blocked_by_text
    for target in LINK_RE.findall(rest):
        key = posixpath.normpath(
            posixpath.join(posixpath.dirname(ticket.key), unquote(target.split("#")[0]))
        )
        if key in tickets:
            found.append(key)
        else:
            problems.append(f"{ticket.key}: 'Blocked by' link is not a ticket: {target}")
    rest = LINK_RE.sub(" ", rest).strip()
    if not rest.lower().lstrip("-* ").startswith("none"):
        siblings = [t for t in tickets.values() if t.folder == ticket.folder]
        for other in sorted(siblings, key=lambda t: len(t.title), reverse=True):
            pattern = rf"(?:(?<!\d)0*{other.number}[ \t]*[:.-][ \t]*)?(?<!\w){re.escape(other.title)}(?!\w)"
            rest, count = re.subn(pattern, " ", rest, flags=re.IGNORECASE)
            if count:
                found.append(other.key)
        rest = re.sub(r"\([^()\d]*\)", " ", rest)
        by_number = {t.number: t.key for t in siblings}

        def take(match: re.Match[str]) -> str:
            number = int(match.group(1))
            if number not in by_number:
                return match.group(0)
            found.append(by_number[number])
            return " "

        rest = re.sub(r"(?<![\w.])#?(\d+)(?![\w])", take, rest)
        leftover = re.sub(r"\b(?:and|tickets?)\b|[\s,;.:&*+-]", "", rest, flags=re.IGNORECASE)
        if leftover:
            problems.append(f"{ticket.key}: cannot resolve 'Blocked by' text: {rest.strip()}")
    ticket.blockers = [k for k in dict.fromkeys(found) if k != ticket.key]


def readme_for(root: Path, tickets: list[Ticket]) -> str | None:
    counts: Counter[str] = Counter()
    for ticket in tickets:
        for target in LINK_RE.findall(ticket.content):
            path = target.split("#")[0]
            if "://" in path or posixpath.basename(path).lower() != "readme.md":
                continue
            key = posixpath.normpath(posixpath.join(posixpath.dirname(ticket.key), path))
            if "/" in key and not key.startswith("..") and (root / key).is_file():
                counts[key] += 1
    return counts.most_common(1)[0][0] if counts else None


def build_milestone(root: Path, folder: str, tickets: list[Ticket]) -> Milestone:
    readme = readme_for(root, tickets)
    title, intro = folder, ""
    if readme:
        text = (root / readme).read_text(encoding="utf-8-sig").replace("\r\n", "\n")
        heading = re.search(r"^#[ \t]+(.+?)[ \t]*$", text, re.MULTILINE)
        if heading:
            title = re.sub(
                r":\s*(?:implementation\s+)?(?:specification|spec|design)$",
                "",
                heading.group(1),
                flags=re.IGNORECASE,
            )
            paragraphs = text[heading.end() :].strip().split("\n\n")
            if paragraphs and not paragraphs[0].startswith(("#", "|")):
                intro = paragraphs[0]
    columns = {t.column for t in tickets}
    column = columns.pop() if columns in ({TODO}, {DONE}) else IN_PROGRESS
    return Milestone(f".scratch/{folder}", folder, title, readme, intro, column, tickets)


def load(root: Path) -> tuple[list[Milestone], dict[str, Ticket], list[str], list[str]]:
    problems: list[str] = []
    skipped: list[str] = []
    tickets: dict[str, Ticket] = {}
    for path in sorted(root.glob(".scratch/*/issues/*.md")):
        before = len(problems)
        ticket = read_ticket(root, path, problems)
        if ticket:
            tickets[ticket.key] = ticket
        elif len(problems) == before:
            skipped.append(path.relative_to(root).as_posix())
    for ticket in tickets.values():
        resolve_blockers(ticket, tickets, problems)
    folders: dict[str, list[Ticket]] = {}
    for ticket in sorted(tickets.values(), key=lambda t: (t.folder, t.number)):
        folders.setdefault(ticket.folder, []).append(ticket)
    for folder, group in folders.items():
        for number, count in Counter(t.number for t in group).items():
            if count > 1:
                problems.append(f"{folder}: ticket number {number} is used {count} times")
    milestones = [build_milestone(root, f, group) for f, group in folders.items()]
    return milestones, tickets, skipped, problems


# ---------------------------------------------------------------- issue bodies


class Links:
    def __init__(self, repo: str, branch: str, issues: dict[str, dict]) -> None:
        self.repo, self.branch, self.issues = repo, branch, issues
        self.file_targets: dict[str, str] = {}

    def rewrite(self, text: str, source: str, root: Path) -> str:
        def replace(match: re.Match[str]) -> str:
            if match.group("mention"):
                return f"`{match.group('mention')}`"
            if not match.group("link"):
                return match.group(0)
            target = match.group("target")
            if re.match(r"^(?:[a-z][a-z0-9+.-]*:|//)", target, re.IGNORECASE):
                return match.group(0)
            path, _, anchor = target.partition("#")
            if not path:
                if posixpath.basename(source).lower() != "readme.md":
                    return match.group(0)
                path = posixpath.basename(source)
            key = posixpath.normpath(posixpath.join(posixpath.dirname(source), unquote(path)))
            if key.startswith(".."):
                return match.group(0)
            if key in self.issues:
                url = f"https://github.com/{self.repo}/issues/{self.issues[key]['number']}"
            else:
                self.file_targets.setdefault(key, source)
                kind = "tree" if (root / key).is_dir() else "blob"
                url = f"https://github.com/{self.repo}/{kind}/{quote(self.branch)}/{quote(key)}"
                if match.group("bang"):
                    url += "?raw=true"
                if anchor:
                    url += f"#{anchor}"
            return f"{match.group('bang')}[{match.group('text')}]({url})"

        return MARKDOWN_RE.sub(replace, text)

    def ticket_body(self, ticket: Ticket, root: Path) -> str:
        body = self.rewrite(ticket.content, ticket.key, root)
        return f"<!-- tickets-to-github: {ticket.key} -->\n{body}"

    def milestone_body(self, milestone: Milestone, root: Path) -> str:
        parts = [f"<!-- tickets-to-github: {milestone.key} -->"]
        if milestone.readme:
            if milestone.intro:
                parts.append(self.rewrite(milestone.intro, milestone.readme, root))
            link = self.rewrite(f"[README]({posixpath.basename(milestone.readme)})", milestone.readme, root)
            parts.append(f"Design: {link}")
        else:
            parts.append("\n".join(f"- {issue_title(t)}" for t in milestone.tickets))
        return "\n\n".join(parts)


# ---------------------------------------------------------------- GitHub


def find_gh() -> str:
    found = shutil.which("gh")
    if found:
        return found
    fallback = Path(r"C:\Program Files\GitHub CLI\gh.exe")
    if fallback.is_file():
        return str(fallback)
    raise Stop(
        "GitHub CLI (gh) is not installed.\n"
        "  Install: winget install --id GitHub.cli   (or https://cli.github.com)\n"
        "  Then:    gh auth login -s project"
    )


def gh(*args: str, payload: object | None = None) -> str:
    command = [find_gh(), *args]
    data = None
    if payload is not None:
        command += ["--input", "-"]
        data = json.dumps(payload)
    reading = isinstance(payload, dict) and str(payload.get("query", "")).startswith("query")
    writing = "DELETE" in args or (payload is not None and not reading)
    for wait in (60, 120, 300, None):
        result = subprocess.run(command, input=data, capture_output=True, text=True, encoding="utf-8")
        if result.returncode == 0:
            if writing:
                time.sleep(WRITE_PAUSE_SECONDS)
            return result.stdout
        error = (result.stderr or result.stdout).strip()
        if wait is None or not re.search(r"rate limit|HTTP 429|submitted too quickly", error, re.IGNORECASE):
            break
        print(f"GitHub rate limit; waiting {wait}s", file=sys.stderr, flush=True)
        time.sleep(wait)
    raise Stop(f"gh {' '.join(args)} failed:\n{error}\nRunning the same command again resumes safely.")


def api(method: str, path: str, payload: object | None = None) -> dict:
    out = gh("api", "--method", method, path, payload=payload)
    return json.loads(out) if out.strip() else {}


def api_list(path: str) -> list:
    out = gh("api", "--paginate", path, "--jq", ".[]")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def graphql(query: str, **variables: object) -> dict:
    return json.loads(gh("api", "graphql", payload={"query": query, "variables": variables}))["data"]


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8")
    return result.stdout.strip() if result.returncode == 0 else ""


def origin_repo(root: Path) -> str:
    url = git(root, "remote", "get-url", "origin")
    match = re.search(r"github\.com[:/]([^/]+)/(.+?)(?:\.git)?/?$", url)
    if not match:
        raise Stop("This folder has no 'origin' remote on github.com.")
    return f"{match.group(1)}/{match.group(2)}"


def preflight(repo: str) -> dict:
    find_gh()
    try:
        headers = gh("api", "-i", "user")
    except Stop as error:
        raise Stop(f"gh is not logged in. Run: gh auth login -s project\n{error}") from None
    scopes = re.search(r"^x-oauth-scopes:[ \t]*(.*)$", headers, re.IGNORECASE | re.MULTILINE)
    if scopes and scopes.group(1).strip():
        granted = {s.strip() for s in scopes.group(1).split(",")}
        missing = {"repo", "project"} - granted
        if missing:
            raise Stop(f"gh token lacks scope(s) {sorted(missing)}. Run: gh auth refresh -s repo,project")
    info = api("GET", f"repos/{repo}")
    if not info.get("permissions", {}).get("push"):
        raise Stop(f"The logged-in gh account cannot write to {repo}. Check with: gh auth status")
    if not info.get("has_issues"):
        raise Stop(f"Issues are turned off for {repo}. Turn them on in the repository settings.")
    return info


def existing_issues(repo: str) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for issue in api_list(f"repos/{repo}/issues?state=all&per_page=100"):
        if "pull_request" in issue:
            continue
        marker = MARKER_RE.search(issue.get("body") or "")
        if not marker:
            continue
        key = marker.group(1)
        if key in found:
            raise Stop(
                f"Issues #{found[key]['number']} and #{issue['number']} both claim {key}. "
                "Remove the marker comment from one of them."
            )
        found[key] = issue
    return found


class Board:
    def __init__(self, owner: str, repo: str, wanted: str) -> None:
        self.owner, self.repo = owner, repo
        projects = json.loads(
            gh("project", "list", "--owner", owner, "--format", "json", "--limit", "200")
        )["projects"]
        matches = [
            p for p in projects
            if (str(p["number"]) == wanted if wanted.isdigit() else p["title"] == wanted)
        ]
        if len(matches) > 1:
            raise Stop(f"Several boards are called '{wanted}'. Pass --project <number>.")
        if not matches and wanted.isdigit():
            raise Stop(f"{owner} has no project number {wanted}.")
        self.title = matches[0]["title"] if matches else wanted
        self.id = matches[0]["id"] if matches else None
        self.field_id: str | None = None
        self.options: list[dict] = []
        self.items: dict[str, tuple[str, str | None]] = {}  # issue node id -> (item id, column)
        self.item_count = 0
        if self.id:
            self.read()

    def read(self) -> None:
        data = graphql(
            "query($id: ID!) { node(id: $id) { ... on ProjectV2 { field(name: \"Status\") {"
            " ... on ProjectV2SingleSelectField { id options { id name color description } } } } } }",
            id=self.id,
        )
        status = data["node"]["field"]
        if not status:
            raise Stop(f"Board '{self.title}' has no single-select 'Status' field.")
        self.field_id, self.options = status["id"], status["options"]
        cursor = None
        self.item_count = 0
        while True:
            page = graphql(
                "query($id: ID!, $cursor: String) { node(id: $id) { ... on ProjectV2 {"
                " items(first: 100, after: $cursor) { pageInfo { hasNextPage endCursor } nodes { id"
                " fieldValueByName(name: \"Status\") { ... on ProjectV2ItemFieldSingleSelectValue { name } }"
                " content { ... on Issue { id } } } } } } }",
                id=self.id,
                cursor=cursor,
            )["node"]["items"]
            for item in page["nodes"]:
                self.item_count += 1
                if item["content"] and item["content"].get("id"):
                    value = item["fieldValueByName"]
                    self.items[item["content"]["id"]] = (item["id"], value["name"] if value else None)
            if not page["pageInfo"]["hasNextPage"]:
                return
            cursor = page["pageInfo"]["endCursor"]

    def missing_columns(self) -> list[str]:
        have = {o["name"].lower() for o in self.options}
        return [c for c in COLUMNS if c.lower() not in have]

    def column_of(self, node_id: str) -> str | None:
        item = self.items.get(node_id)
        return item[1] if item else None

    def prepare(self) -> None:
        if not self.id:
            created = json.loads(
                gh("project", "create", "--owner", self.owner, "--title", self.title, "--format", "json")
            )
            self.id = created["id"]
            gh("project", "link", str(created["number"]), "--owner", self.owner, "--repo", self.repo)
            self.read()
        if self.missing_columns():
            self.add_columns()
            self.read()

    def add_columns(self) -> None:
        schema = graphql(
            "query { __type(name: \"ProjectV2SingleSelectFieldOptionInput\") { inputFields { name } } }"
        )
        keeps_ids = any(f["name"] == "id" for f in schema["__type"]["inputFields"])
        if not keeps_ids and self.item_count:
            raise Stop(
                f"Add the column(s) {self.missing_columns()} to the Status field of '{self.title}' "
                "on github.com, then run again. Adding them from here would clear existing columns."
            )
        options = []
        for option in self.options:
            entry = {k: option[k] for k in ("name", "color", "description")}
            if keeps_ids:
                entry["id"] = option["id"]
            options.append(entry)
        for name in self.missing_columns():
            entry = {"name": name, "color": "GRAY", "description": ""}
            before_done = next(
                (i for i, o in enumerate(options) if o["name"].lower() == "done"), len(options)
            )
            options.insert(len(options) if name == DONE else before_done, entry)
        graphql(
            "mutation($field: ID!, $options: [ProjectV2SingleSelectFieldOptionInput!]) {"
            " updateProjectV2Field(input: {fieldId: $field, singleSelectOptions: $options})"
            " { clientMutationId } }",
            field=self.field_id,
            options=options,
        )

    def place(self, node_id: str, column: str) -> None:
        item = self.items.get(node_id)
        if item and (item[1] or "").lower() == column.lower():
            return
        item_id = item[0] if item else graphql(
            "mutation($project: ID!, $content: ID!) { addProjectV2ItemById("
            "input: {projectId: $project, contentId: $content}) { item { id } } }",
            project=self.id,
            content=node_id,
        )["addProjectV2ItemById"]["item"]["id"]
        option = next(o["id"] for o in self.options if o["name"].lower() == column.lower())
        graphql(
            "mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {"
            " updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,"
            " value: {singleSelectOptionId: $option}}) { clientMutationId } }",
            project=self.id,
            item=item_id,
            field=self.field_id,
            option=option,
        )
        self.items[node_id] = (item_id, column)


# ---------------------------------------------------------------- planning


@dataclass
class Wanted:
    key: str
    title: str
    column: str
    is_milestone: bool
    source: Milestone | Ticket

    def labels(self) -> set[str]:
        if self.is_milestone:
            return {MILESTONE_LABEL}
        labels = {f"type:{self.source.type}"}  # type: ignore[union-attr]
        return labels | {READY_LABEL} if self.column == TODO else labels

    def body(self, links: Links, root: Path) -> str:
        if isinstance(self.source, Milestone):
            return links.milestone_body(self.source, root)
        return links.ticket_body(self.source, root)


def wanted_issues(milestones: list[Milestone], only: set[str] | None = None) -> list[Wanted]:
    result = [Wanted(m.key, m.title, m.column, True, m) for m in milestones]
    for m in milestones:
        result += [
            Wanted(t.key, issue_title(t), t.column, False, t)
            for t in m.tickets
            if only is None or t.key in only
        ]
    return result


def pick_tickets(milestones: list[Milestone], specs: list[str]) -> set[str]:
    """Resolve '1c-01', 'milestone-1c/01', a file slug or a path to exactly one ticket each."""
    everything = [t for m in milestones for t in m.tickets]
    picked: set[str] = set()
    for spec in specs:
        wanted = spec.strip().lower().removesuffix(".md")
        matches = [
            t for t in everything
            if wanted in (
                f"{short_name(t.folder)}-{t.number_text}",
                f"{t.folder}/{t.number_text}",
                posixpath.basename(t.key).removesuffix(".md"),
                t.key.removesuffix(".md"),
            )
        ]
        if len(matches) != 1:
            raise Stop(f"--ticket '{spec}' matches {len(matches)} tickets; use the form 1c-01.")
        picked.add(matches[0].key)
    return picked


def differences(want: Wanted, issue: dict, body: str) -> list[str]:
    changes = []
    if issue["title"] != want.title:
        changes.append("title")
    if (issue.get("body") or "").replace("\r\n", "\n").strip() != body.strip():
        changes.append("body")
    if (issue["state"] == "closed") != (want.column == DONE):
        changes.append("close" if want.column == DONE else "reopen")
    managed = {label["name"] for label in issue["labels"]} & MANAGED_LABELS
    if managed != want.labels():
        changes.append("labels")
    return changes


def link_changes(
    repo: str,
    milestones: list[Milestone],
    tickets: dict[str, Ticket],
    selected: set[str],
    issues: dict[str, dict],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]], list[str]]:
    """Return sub-issues to add, blockers to add, blockers to remove, and blockers not yet published."""
    key_by_id = {i["id"]: k for k, i in issues.items()}
    available = set(issues) | selected
    subs: list[tuple[str, str]] = []
    for m in milestones:
        if m.key not in selected:
            continue
        have = set()
        if m.key in issues:
            have = {i["id"] for i in api_list(f"repos/{repo}/issues/{issues[m.key]['number']}/sub_issues?per_page=100")}
        subs += [
            (m.key, t.key) for t in m.tickets
            if t.key in selected and (t.key not in issues or issues[t.key]["id"] not in have)
        ]
    add: list[tuple[str, str]] = []
    remove: list[tuple[str, str]] = []
    deferred: list[str] = []
    for ticket in tickets.values():
        touched = ticket.key in selected or any(b in selected for b in ticket.blockers)
        if not touched:
            continue
        if ticket.key not in available:
            deferred += [f"{ticket.key} <- {b}" for b in ticket.blockers if b in selected]
            continue
        have = set()
        if ticket.key in issues:
            path = f"repos/{repo}/issues/{issues[ticket.key]['number']}/dependencies/blocked_by?per_page=100"
            have = {key_by_id.get(i["id"]) for i in api_list(path)} - {None}
        for blocker in ticket.blockers:
            if blocker not in available:
                deferred.append(f"{ticket.key} <- {blocker}")
            elif blocker not in have:
                add.append((ticket.key, blocker))
        if ticket.key in selected:
            remove += [(ticket.key, b) for b in sorted(have - set(ticket.blockers)) if b in tickets]
    return subs, add, remove, deferred


def published_files(root: Path, repo: str, branch: str, offline: bool) -> set[str] | None:
    if offline:
        listing = git(root, "-c", "core.quotepath=false", "ls-tree", "-r", "-t", "--name-only", f"origin/{branch}")
        return set(listing.splitlines()) or None
    tree = api("GET", f"repos/{repo}/git/trees/{quote(branch)}?recursive=1")
    return None if tree.get("truncated") else {entry["path"] for entry in tree.get("tree", [])}


# ---------------------------------------------------------------- run


def run(options: argparse.Namespace) -> int:
    root = Path(git(Path(options.root), "rev-parse", "--show-toplevel") or options.root).resolve()
    milestones, tickets, skipped, problems = load(root)
    if not tickets and not problems:
        raise Stop(f"No tickets found under {root}/.scratch/*/issues/.")

    chosen = milestones
    if options.milestone:
        names = set(options.milestone)
        chosen = [m for m in milestones if m.folder in names or short_name(m.folder) in names]
        unknown = names - {m.folder for m in chosen} - {short_name(m.folder) for m in chosen}
        if unknown:
            raise Stop(f"Unknown milestone(s): {sorted(unknown)}. Have: {[m.folder for m in milestones]}")
    if problems:
        raise Stop("Fix these ticket files first. Nothing was written:\n  " + "\n  ".join(problems))
    only = None
    if options.ticket:
        if options.milestone:
            raise Stop("Use --ticket or --milestone, not both.")
        only = pick_tickets(milestones, options.ticket)
        chosen = [m for m in milestones if any(t.key in only for t in m.tickets)]

    repo = origin_repo(root)
    owner, repo_name = repo.split("/")
    if options.offline:
        if options.apply:
            raise Stop("--offline cannot be combined with --apply.")
        head = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        branch = head.removeprefix("origin/") or "main"
        public, issues, board = False, {}, None
    else:
        info = preflight(repo)
        branch, public = info["default_branch"], not info["private"]
        issues = existing_issues(repo)
        board = Board(owner, repo, options.project or repo_name)

    wanted = wanted_issues(chosen, only)
    selected = {w.key for w in wanted}
    links = Links(repo, branch, issues)
    creates: list[Wanted] = []
    updates: list[tuple[Wanted, list[str]]] = []
    too_long = []
    for want in wanted:
        body = want.body(links, root)
        if len(body) > BODY_LIMIT:
            too_long.append(want.key)
        if want.key not in issues:
            creates.append(want)
            continue
        changes = differences(want, issues[want.key], body)
        current = board.column_of(issues[want.key]["node_id"]) if board else None
        if (current or "").lower() != want.column.lower():
            changes.append(f"column {current or 'none'} -> {want.column}")
        if changes:
            updates.append((want, changes))
    if too_long:
        raise Stop(f"Longer than GitHub's {BODY_LIMIT} character limit: {too_long}")

    if options.offline:
        subs = [(m.key, t.key) for m in chosen for t in m.tickets if t.key in selected]
        add = [(t.key, b) for t in tickets.values() if t.key in selected for b in t.blockers if b in selected]
        remove = []
        deferred = [
            f"{t.key} <- {b}" for t in tickets.values() if t.key in selected
            for b in t.blockers if b not in selected
        ]
    else:
        subs, add, remove, deferred = link_changes(repo, milestones, tickets, selected, issues)

    # report
    lines = [f"Repository: {repo} (branch {branch}){'  [OFFLINE: GitHub not read]' if options.offline else ''}"]
    if public:
        lines.append("WARNING: this repository is PUBLIC. Whole ticket files, including review notes, will be public.")
    if board:
        state = "existing" if board.id else "will be created"
        lines.append(f"Board: {board.title} ({state})")
        if board.id and board.missing_columns():
            lines.append(f"  columns to add: {', '.join(board.missing_columns())}")
    lines.append(f"\nCreate {len(creates)} issue(s):")
    lines += [f"  [{w.column}] {w.title}" for w in creates]
    lines.append(f"\nOverwrite {len(updates)} existing issue(s) with the file contents:")
    lines += [f"  #{issues[w.key]['number']} {w.title}: {', '.join(c)}" for w, c in updates]
    lines.append(f"\nLinks: {len(subs)} sub-issue, {len(add)} blocked-by to add; {len(remove)} blocked-by to remove")
    lines += [f"  remove: {a} <- {b}" for a, b in remove]
    if deferred:
        lines.append(f"\nBlockers not linked until the other milestone is published ({len(deferred)}):")
        lines += [f"  {d}" for d in deferred]
    if skipped:
        lines.append("\nSkipped (no Status line, so not a ticket):")
        lines += [f"  {s}" for s in skipped]
    orphans = [
        f"#{i['number']} {k}" for k, i in issues.items()
        if not (root / k).exists()
    ]
    if orphans:
        lines.append("\nIssues whose ticket file is gone (left untouched; close them yourself if wanted):")
        lines += [f"  {o}" for o in orphans]
    absent = sorted((k, s) for k, s in links.file_targets.items() if not (root / k).exists())
    if absent:
        lines.append("\nLinks to files that do not exist (fix the link in the source file):")
        lines += [f"  {k}  (linked from {s})" for k, s in absent]
    published = published_files(root, repo, branch, options.offline)
    if published is None:
        lines.append("\nCould not check whether linked files are on GitHub.")
    else:
        unpushed = sorted(k for k in links.file_targets if k not in published and (root / k).exists())
        if unpushed:
            lines.append(f"\nLinked files not on {branch} on GitHub, so these links are broken until pushed:")
            lines += [f"  {m}" for m in unpushed]

    report = "\n".join(lines)
    content = [(w.key, w.title, w.column, w.body(links, root)) for w in wanted]
    approved = json.dumps([report, content, subs, add, remove])
    token = hashlib.sha256(approved.encode()).hexdigest()[:12]
    print(report)
    nothing = not (creates or updates or subs or add or remove)
    if nothing:
        print("\nGitHub already matches the files. Nothing to do.")
        return 0
    if not options.apply:
        if not options.offline:
            print(f"\nNothing written. To apply exactly this plan: --apply {token}")
        return 0
    if options.apply != token:
        raise Stop("The plan differs from the one approved. Show the new preview and ask again.")

    apply(root, repo, board, wanted, links, issues, subs, add, remove)
    print(f"\nDone. https://github.com/{repo}/issues")
    return 0


def apply(
    root: Path,
    repo: str,
    board: Board,
    wanted: list[Wanted],
    links: Links,
    issues: dict[str, dict],
    subs: list[tuple[str, str]],
    add: list[tuple[str, str]],
    remove: list[tuple[str, str]],
) -> None:
    labels = {label["name"] for label in api_list(f"repos/{repo}/labels?per_page=100")}
    for name, colour in LABEL_COLOURS.items():
        if name not in labels:
            api("POST", f"repos/{repo}/labels", {"name": name, "color": colour})
    board.prepare()

    for want in wanted:
        if want.key not in issues:
            issues[want.key] = api(
                "POST",
                f"repos/{repo}/issues",
                {"title": want.title, "body": want.body(links, root), "labels": sorted(want.labels())},
            )
            print(f"created #{issues[want.key]['number']} {want.title}", flush=True)

    # Second pass: every issue number is now known, so ticket links can point at issues.
    for want in wanted:
        issue = issues[want.key]
        body = want.body(links, root)
        changes = differences(want, issue, body)
        if not changes:
            continue
        path = f"repos/{repo}/issues/{issue['number']}"
        patch: dict[str, object] = {}
        if "title" in changes:
            patch["title"] = want.title
        if "body" in changes:
            patch["body"] = body
        if "close" in changes:
            patch.update(state="closed", state_reason="completed")
        if "reopen" in changes:
            patch["state"] = "open"
        if "labels" in changes:
            others = {label["name"] for label in issue["labels"]} - MANAGED_LABELS
            patch["labels"] = sorted(others | want.labels())
        api("PATCH", path, patch)
        print(f"updated #{issue['number']} {want.title}", flush=True)

    for parent, child in subs:
        api(
            "POST",
            f"repos/{repo}/issues/{issues[parent]['number']}/sub_issues",
            {"sub_issue_id": issues[child]["id"], "replace_parent": True},
        )
    for ticket, blocker in add:
        api(
            "POST",
            f"repos/{repo}/issues/{issues[ticket]['number']}/dependencies/blocked_by",
            {"issue_id": issues[blocker]["id"]},
        )
    for ticket, blocker in remove:
        gh(
            "api",
            "--method",
            "DELETE",
            f"repos/{repo}/issues/{issues[ticket]['number']}/dependencies/blocked_by/{issues[blocker]['id']}",
        )
    print("links done; placing cards on the board", flush=True)

    # Last, so that board automation triggered by closing or adding cannot override the column.
    for want in wanted:
        board.place(issues[want.key]["node_id"], want.column)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="repository folder")
    parser.add_argument("--milestone", action="append", help="folder or short name; repeatable; default all")
    parser.add_argument("--ticket", action="append", help="one ticket, e.g. 1c-01; repeatable; with its milestone's parent")
    parser.add_argument("--project", help="board title or number; default the repository name")
    parser.add_argument("--apply", metavar="TOKEN", help="write the plan whose preview printed TOKEN")
    parser.add_argument("--offline", action="store_true", help="check the files without contacting GitHub")
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        return run(parser.parse_args(argv))
    except Stop as stop:
        print(f"STOPPED: {stop}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
