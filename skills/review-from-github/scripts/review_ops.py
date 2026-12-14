#!/usr/bin/env python3
"""Mechanics for review-from-github: find the PR and ticket, make a worktree, post a review, mark done.

Prints JSON. Only `post --apply` and `mark-done` write anything, and neither changes code.
The GitHub helpers come from the tickets-to-github and implement-from-github skills beside this one.

  review_ops.py find [PR]
  review_ops.py worktree-add --pr N [--sha SHA]
  review_ops.py worktree-remove --path DIR
  review_ops.py post --pr N --file review.json [--apply]
  review_ops.py mark-done --key .scratch/<folder>/issues/<file>.md
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILLS / "tickets-to-github" / "scripts"))
sys.path.insert(0, str(SKILLS / "implement-from-github" / "scripts"))
import ticket_ops as ops  # noqa: E402
import tickets_to_github as t  # noqa: E402  (always called as t.x so tests can replace t.gh)

LABEL, LABEL_COLOUR = "needs-changes", "d93f0b"
MARKER = re.compile(r"<!-- ticket: (.+?) -->")
CLOSES = re.compile(r"\bCloses #(\d+)")
TEST_FILE = re.compile(
    r"(^|/)(tests?|__tests__)/|[._](test|spec)\.[jt]sx?$|(^|/)test_[^/]*\.py$|_test\.py$"
)
REVIEW_LIMIT = 65536


def pr_number(text: str) -> int:
    found = re.search(r"/pull/(\d+)", text) or re.fullmatch(r"#?(\d+)", text.strip())
    if not found:
        raise t.Stop(f"'{text}' is not a pull request number or URL.")
    return int(found.group(1))


def pull(repo: str, number: int) -> dict:
    return t.api("GET", f"repos/{repo}/pulls/{number}")


def summary(pr: dict) -> dict:
    return {
        "number": pr["number"],
        "url": pr["html_url"],
        "title": pr["title"],
        "state": pr["state"],
        "merged": bool(pr.get("merged") or pr.get("merged_at")),
        "base": pr["base"]["ref"],
        "head": pr["head"]["ref"],
        "head_sha": pr["head"]["sha"],
        "body": pr.get("body") or "",
    }


# ---------------------------------------------------------------- find


def find(args: argparse.Namespace) -> dict:
    root = Path(args.root)
    repo = t.origin_repo(root)
    info = t.preflight(repo)
    ctx = ops.Context(repo, info["default_branch"], args.project)
    if not args.pr:
        candidates = []
        for item in sorted((i for i in ctx.items if i.column == t.IN_REVIEW), key=lambda i: (i.milestone, i.number)):
            for request in ctx.pull_requests(item):
                if request["state"] == "OPEN":
                    candidates.append({"pr": request["number"], "url": request["url"], "ticket": item.summary()})
        return {"result": "choose", "candidates": candidates}

    number = pr_number(args.pr)
    try:
        request = summary(pull(repo, number))
    except t.Stop:
        return {"result": "not_found", "pr": number}
    out: dict = {"pr": request, "default_branch": info["default_branch"]}
    marker = MARKER.search(request["body"])
    closes = CLOSES.search(request["body"])
    item = next((i for i in ctx.items if marker and i.key == marker.group(1)), None)
    if item is None and closes:
        item = next((i for i in ctx.items if i.issue["number"] == int(closes.group(1))), None)
    if item is None:
        return out | {"result": "no_ticket"}
    out |= {"ticket": item.summary(), "spec": item.issue.get("body") or ""}
    if request["merged"]:
        return out | {"result": "merged"}
    if request["state"] != "open":
        return out | {"result": "closed_unmerged"}
    if request["base"] != info["default_branch"]:
        return out | {"result": "wrong_base"}
    if item.column != t.IN_REVIEW:
        return out | {"result": "not_in_review"}
    return out | {"result": "reviewable"}


# ---------------------------------------------------------------- worktree


def worktree_add(args: argparse.Namespace) -> dict:
    root = Path(args.root)
    repo = t.origin_repo(root)
    default = t.preflight(repo)["default_branch"]
    for step in (["fetch", "origin", default], ["fetch", "origin", f"pull/{args.pr}/head"]):
        code, message = ops.run_git(root, *step)
        if code:
            raise t.Stop(f"git {' '.join(step)} failed: {message}")
    code, head_sha = ops.run_git(root, "rev-parse", "FETCH_HEAD")  # the pull request head, fetched last
    if code or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise t.Stop(f"Could not read the head of pull request {args.pr}.")
    if args.sha and args.sha != head_sha:
        raise t.Stop("The pull request has new commits since it was found. Run find again.")
    path = Path(tempfile.gettempdir()) / f"review-pr-{args.pr}-{head_sha[:7]}"
    if path.exists():
        ops.run_git(root, "worktree", "remove", "--force", str(path))
        shutil.rmtree(path, ignore_errors=True)
    code, message = ops.run_git(root, "worktree", "add", "--detach", str(path), head_sha)
    if code:
        raise t.Stop(f"git worktree add failed: {message}")
    base = f"origin/{default}"
    _, names = ops.run_git(path, "diff", "--name-status", f"{base}...HEAD")
    changed = []
    for line in names.splitlines():
        status, _, name = line.partition("\t")
        changed.append({"status": status[0], "path": name.split("\t")[-1]})
    tests = [c["path"] for c in changed if c["status"] != "D" and TEST_FILE.search(c["path"])]
    return {
        "path": str(path),
        "head_sha": head_sha,
        "base": base,
        "diff": f"git diff {base}...HEAD",
        "changed": changed,
        "changed_tests": tests,
        "backend_tests": [x for x in tests if x.startswith("backend/")],
        "web_tests": [x for x in tests if x.startswith("web/")],
    }


def worktree_remove(args: argparse.Namespace) -> dict:
    root = Path(args.root)
    path = Path(args.path)
    if not path.name.startswith("review-pr-"):
        raise t.Stop("Refusing to remove a folder this skill did not create.")
    ops.run_git(root, "worktree", "remove", "--force", str(path))
    shutil.rmtree(path, ignore_errors=True)
    ops.run_git(root, "worktree", "prune")
    return {"removed": not path.exists()}


# ---------------------------------------------------------------- post


def diff_lines(patch: str) -> set[int]:
    """Lines of the new file that a review comment can attach to (added and context lines)."""
    found: set[int] = set()
    current = 0
    for line in patch.splitlines():
        hunk = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if hunk:
            current = int(hunk.group(1))
        elif line.startswith("\\"):
            continue
        elif current and line.startswith("-"):
            continue
        elif current:
            found.add(current)
            current += 1
    return found


def post(args: argparse.Namespace) -> dict:
    root = Path(args.root)
    repo = t.origin_repo(root)
    t.preflight(repo)
    spec = json.loads(Path(args.file).read_text(encoding="utf-8"))
    request = pull(repo, args.pr)
    if spec.get("commit") != request["head"]["sha"]:
        raise t.Stop("The pull request has new commits since this review. Review it again.")
    if spec.get("label", "none") not in ("add", "remove", "none"):
        raise t.Stop("label must be add, remove or none")

    files = t.api_list(f"repos/{repo}/pulls/{args.pr}/files?per_page=100")
    commentable = {f["filename"]: diff_lines(f.get("patch") or "") for f in files}
    seen = {
        (c["path"], c.get("line"), c["body"])
        for c in t.api_list(f"repos/{repo}/pulls/{args.pr}/comments?per_page=100")
    }
    inline, moved, duplicates = [], [], 0
    for c in spec.get("comments", []):
        if (c["path"], c["line"], c["body"]) in seen:
            duplicates += 1
        elif c["line"] in commentable.get(c["path"], set()):
            inline.append({"path": c["path"], "line": c["line"], "side": "RIGHT", "body": c["body"]})
        else:
            moved.append(c)
    body = spec["body"]
    if moved:
        body += "\n\n## Findings without a line in this diff\n" + "\n".join(
            f"- `{c['path']}:{c['line']}`: {c['body']}" for c in moved
        )
    if len(body) > REVIEW_LIMIT:
        raise t.Stop(f"The review body is {len(body)} characters; GitHub allows {REVIEW_LIMIT}.")

    labels = {x["name"] for x in t.api("GET", f"repos/{repo}/issues/{args.pr}")["labels"]}
    wanted = spec.get("label", "none")
    label_change = "none"
    if wanted == "add" and LABEL not in labels:
        label_change = "add"
    elif wanted == "remove" and LABEL in labels:
        label_change = "remove"
    plan = {
        "pr": args.pr,
        "commit": request["head"]["sha"],
        "inline_comments": len(inline),
        "moved_to_body": [f"{c['path']}:{c['line']}" for c in moved],
        "skipped_duplicates": duplicates,
        "label": label_change,
        "applied": False,
    }
    if not args.apply:
        return plan

    t.api(
        "POST",
        f"repos/{repo}/pulls/{args.pr}/reviews",
        {"commit_id": request["head"]["sha"], "body": body, "event": "COMMENT", "comments": inline},
    )
    if label_change == "add":
        existing = {x["name"] for x in t.api_list(f"repos/{repo}/labels?per_page=100")}
        if LABEL not in existing:
            t.api("POST", f"repos/{repo}/labels", {"name": LABEL, "color": LABEL_COLOUR})
        t.api("POST", f"repos/{repo}/issues/{args.pr}/labels", {"labels": [LABEL]})
    elif label_change == "remove":
        t.gh("api", "--method", "DELETE", f"repos/{repo}/issues/{args.pr}/labels/{LABEL}")
    return plan | {"applied": True}


# ---------------------------------------------------------------- done


def mark_done(args: argparse.Namespace) -> dict:
    root = Path(args.root).resolve()
    path = (root / args.key).resolve()
    if not ops.TICKET_KEY.match(args.key) or root not in path.parents or not path.is_file():
        raise t.Stop(f"{args.key} is not a ticket file in this repository.")
    text = path.read_bytes().decode("utf-8")
    status = re.search(r"^(\*\*Status:?\*\*:?[ \t]*)(.*?)([ \t]*\r?)$", text, re.MULTILINE)
    if not status:
        raise t.Stop(f"{args.key} has no **Status:** line.")
    previous = status.group(2)
    if previous.strip().lower() == "done":
        return {"key": args.key, "previous": previous, "changed": False}
    path.write_bytes((text[: status.start(2)] + "done" + text[status.end(2) :]).encode("utf-8"))
    return {"key": args.key, "previous": previous, "changed": True, "expected_previous": "in-review"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".", help="repository folder")
    parser.add_argument("--project", help="board title or number; default the repository name")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("find").add_argument("pr", nargs="?", help="pull request number or URL")
    add = sub.add_parser("worktree-add")
    add.add_argument("--pr", type=int, required=True)
    add.add_argument("--sha", help="head commit seen by find; stops if the PR has moved")
    sub.add_parser("worktree-remove").add_argument("--path", required=True)
    one = sub.add_parser("post")
    one.add_argument("--pr", type=int, required=True)
    one.add_argument("--file", required=True)
    one.add_argument("--apply", action="store_true", help="write; without it only the plan is printed")
    sub.add_parser("mark-done").add_argument("--key", required=True)
    options = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    handlers = {
        "find": find, "worktree-add": worktree_add, "worktree-remove": worktree_remove,
        "post": post, "mark-done": mark_done,
    }
    try:
        result = handlers[options.command](options)
    except t.Stop as stop:
        print(f"STOPPED: {stop}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
